from datetime import date, timedelta
from decimal import Decimal
import re
import sqlite3

import pytest

from app import (
    calculate_bill,
    classify_customer,
    create_app,
    format_inr,
    parse_non_negative_decimal,
    parse_phone,
)
from seed import seed_database, seed_sample_customers
from festivals import is_solemn_day, resolve_active_theme
from offers_engine import check_offer_below_cost, compute_auto_offers


def get_csrf(client, path="/setup") -> str:
    resp = client.get(path, follow_redirects=True)
    assert resp.status_code == 200
    match = re.search(rb'name="csrf_token"\s+value="([^"]+)"', resp.data)
    assert match, f"No CSRF token found on {path}"
    return match.group(1).decode("utf-8")


@pytest.fixture
def client(tmp_path):
    app = create_app()
    app.config["TESTING"] = True
    app.config["DB"] = str(tmp_path / "bakery_test.db")
    c = app.test_client()
    return c, app


@pytest.fixture
def auth_client(client):
    c, app = client
    token = get_csrf(c, "/setup")
    resp = c.post(
        "/setup",
        data={
            "csrf_token": token,
            "username": "owner",
            "password": "secret-password",
            "confirm_password": "secret-password",
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"New Bill" in resp.data
    return c, app


def post_with_csrf(c, path, data, page="/products", **kwargs):
    token = get_csrf(c, page)
    payload = {"csrf_token": token, **data}
    return c.post(path, data=payload, **kwargs)


def test_format_inr():
    assert format_inr(0) == "₹0.00"
    assert format_inr(75.6) == "₹75.60"
    assert format_inr(1234.5) == "₹1,234.50"
    assert format_inr(123456.5) == "₹1,23,456.50"
    assert format_inr(-20) == "-₹20.00"


def test_secret_key_from_env(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "test-env-secret-12345")
    app = create_app()
    assert app.secret_key == "test-env-secret-12345"
    assert not app.config.get("EPHEMERAL_SECRET")


def test_setup_login_password_hashing_and_csrf(client):
    c, app = client

    # Unauthenticated visit redirects to setup when no user exists
    r = c.get("/billing")
    assert r.status_code == 302
    assert "/setup" in r.headers["Location"]

    # Missing CSRF token is rejected
    r = c.post("/setup", data={"username": "owner", "password": "secret-password", "confirm_password": "secret-password"})
    assert r.status_code == 400

    # Password mismatch rejected
    token = get_csrf(c, "/setup")
    r = c.post(
        "/setup",
        data={
            "csrf_token": token,
            "username": "owner",
            "password": "secret-password",
            "confirm_password": "wrong-password",
        },
        follow_redirects=True,
    )
    assert b"Passwords do not match" in r.data

    # Valid setup creates hashed password
    r = c.post(
        "/setup",
        data={
            "csrf_token": token,
            "username": "owner",
            "password": "secret-password",
            "confirm_password": "secret-password",
        },
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert b"Owner account created" in r.data

    con = sqlite3.connect(app.config["DB"])
    pw_hash = con.execute("SELECT password_hash FROM users WHERE username='owner'").fetchone()[0]
    con.close()
    assert pw_hash != "secret-password"
    assert ":" in pw_hash  # Werkzeug hash format (method:salt:hash)

    # Setup is disabled after first account
    r = c.get("/setup")
    assert r.status_code == 302

    # Logout requires CSRF
    assert c.post("/logout").status_code == 400

    # Proper logout then login checks
    post_with_csrf(c, "/logout", {}, page="/billing")
    assert "/login" in c.get("/billing").headers["Location"]

    # Bad password rejected
    r = post_with_csrf(
        c,
        "/login",
        {"username": "owner", "password": "wrong", "next": "https://evil.example"},
        page="/login",
        follow_redirects=True,
    )
    assert b"didn&#39;t match" in r.data or b"didn't match" in r.data

    # Good password logs in and ignores external next URL
    r = post_with_csrf(
        c,
        "/login",
        {"username": "owner", "password": "secret-password", "next": "https://evil.example"},
        page="/login",
        follow_redirects=False,
    )
    assert r.status_code == 302
    assert r.headers["Location"] == "/billing"


def test_percent_discount_tax_waste_and_profit(auth_client):
    c, app = auth_client

    # Add Puff: cost 10, price 20, stock 10
    r = post_with_csrf(
        c, "/products", {"name": "Puff", "cost": "10", "price": "20", "stock": "10"}, follow_redirects=True
    )
    assert b"Added Puff" in r.data

    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Puff'").fetchone()[0]
    con.close()

    # Bill 4 Puff, 10% discount, 5% tax
    # Subtotal = 80, Discount = 8, Taxable = 72, Tax = 3.60, Total = 75.60
    r = post_with_csrf(
        c,
        "/billing",
        {
            f"q{pid}": "4",
            "discount_type": "percent",
            "discount_value": "10",
            "tax_percent": "5",
        },
        page="/billing",
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert b"Bill #1" in r.data
    assert "₹80.00".encode() in r.data
    assert "₹8.00".encode() in r.data
    assert "₹72.00".encode() in r.data
    assert "₹3.60".encode() in r.data
    assert "₹75.60".encode() in r.data
    assert b"Print bill" in r.data

    # Waste 2 Puff (cost = 20)
    r = post_with_csrf(c, f"/waste/{pid}", {"qty": "2"}, follow_redirects=True)
    assert b"Recorded 2 wasted Puff" in r.data

    # Trying to sell more than remaining stock (4) is blocked
    r = post_with_csrf(c, "/billing", {f"q{pid}": "5"}, page="/billing", follow_redirects=True)
    assert b"cannot sell 5" in r.data

    # Check stock is still 4
    con = sqlite3.connect(app.config["DB"])
    stock = con.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()[0]
    con.close()
    assert stock == 4

    # Check daily & monthly profit = 72 - (40 + 20) = 12.00
    today = date.today().isoformat()
    r = c.get(f"/reports?day={today}")
    assert r.status_code == 200
    html = r.data.decode("utf-8")
    assert "Puff" in html
    assert "₹72.00" in html
    assert "₹60.00" in html
    assert "₹3.60" in html
    assert "Profit ₹12.00" in html
    assert today[:7] in html


def test_flat_discount_and_rounding_allocation():
    items = [
        ({"id": 1, "name": "Bun", "cost": 5, "price": 10}, 1),
        ({"id": 2, "name": "Cake", "cost": 5, "price": 10}, 1),
        ({"id": 3, "name": "Roll", "cost": 5, "price": 10}, 1),
    ]
    res = calculate_bill(items, "flat", Decimal("1.00"), Decimal("5"))
    assert res["subtotal"] == Decimal("30.00")
    assert res["discount_amount"] == Decimal("1.00")
    assert res["taxable_amount"] == Decimal("29.00")
    assert res["tax_amount"] == Decimal("1.45")
    assert res["total"] == Decimal("30.45")
    # Rounding remainders land cleanly on the last item
    assert sum(i["line_discount"] for i in res["items"]) == res["discount_amount"]
    assert sum(i["line_sales"] for i in res["items"]) == res["taxable_amount"]
    assert sum(i["line_tax"] for i in res["items"]) == res["tax_amount"]


def test_product_edit_and_delete_preserve_old_bills_and_reports(auth_client):
    c, app = auth_client

    post_with_csrf(
        c, "/products", {"name": "Puff", "cost": "10", "price": "20", "stock": "10"}, follow_redirects=True
    )
    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Puff'").fetchone()[0]
    con.close()

    # Create bill #1 with original price 20 and cost 10
    post_with_csrf(
        c,
        "/billing",
        {f"q{pid}": "2", "discount_type": "flat", "discount_value": "5", "tax_percent": "5"},
        page="/billing",
        follow_redirects=True,
    )
    # Subtotal = 40, Discount = 5, Taxable = 35, Tax = 1.75, Total = 36.75, Cost = 20, Profit = 15

    # Edit product: rename and change cost & price dramatically
    r = post_with_csrf(
        c,
        f"/products/{pid}/edit",
        {"name": "Veg Puff", "cost": "30", "price": "60", "stock": "20", "seen_stock": "8"},
        page=f"/products/{pid}/edit",
        follow_redirects=True,
    )
    assert b"Updated Veg Puff" in r.data

    # Delete the product completely
    r = post_with_csrf(c, f"/products/{pid}/delete", {}, follow_redirects=True)
    assert b"Deleted Veg Puff" in r.data

    # Old bill #1 must stay completely unchanged
    bill_html = c.get("/bills/1").data.decode("utf-8")
    assert "Puff" in bill_html
    assert "Veg Puff" not in bill_html
    assert "₹20.00" in bill_html
    assert "₹40.00" in bill_html
    assert "₹5.00" in bill_html
    assert "₹1.75" in bill_html
    assert "₹36.75" in bill_html

    # Reports must also keep original snapshot values
    rep_html = c.get("/reports").data.decode("utf-8")
    assert "Puff" in rep_html
    assert "Veg Puff" not in rep_html
    assert "₹35.00" in rep_html
    assert "₹20.00" in rep_html
    assert "Profit ₹15.00" in rep_html


def test_reject_negative_and_invalid_values(auth_client):
    c, app = auth_client

    # Negative/invalid product values
    for bad in (
        {"name": "X", "cost": "-1", "price": "10", "stock": "5"},
        {"name": "X", "cost": "10", "price": "-5", "stock": "5"},
        {"name": "X", "cost": "10", "price": "20", "stock": "-2"},
        {"name": "X", "cost": "NaN", "price": "20", "stock": "5"},
        {"name": "X", "cost": "10", "price": "inf", "stock": "5"},
        {"name": "", "cost": "10", "price": "20", "stock": "5"},
    ):
        r = post_with_csrf(c, "/products", bad, follow_redirects=True)
        assert b"Added" not in r.data

    # Add valid item and check duplicate name rejection (case-insensitive)
    post_with_csrf(c, "/products", {"name": "Bun", "cost": "5", "price": "12", "stock": "5"})
    r = post_with_csrf(
        c, "/products", {"name": "bun", "cost": "6", "price": "15", "stock": "5"}, follow_redirects=True
    )
    assert b"already exists" in r.data

    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Bun'").fetchone()[0]
    con.close()

    # Negative qty, non-integer qty, oversell, empty bill
    assert b"whole number" in post_with_csrf(c, "/billing", {f"q{pid}": "-1"}, page="/billing", follow_redirects=True).data
    assert b"whole number" in post_with_csrf(c, "/billing", {f"q{pid}": "1.5"}, page="/billing", follow_redirects=True).data
    assert b"cannot sell 99" in post_with_csrf(c, "/billing", {f"q{pid}": "99"}, page="/billing", follow_redirects=True).data
    assert b"at least one item" in post_with_csrf(c, "/billing", {f"q{pid}": "0"}, page="/billing", follow_redirects=True).data

    # Invalid discount and tax
    r = post_with_csrf(
        c,
        "/billing",
        {f"q{pid}": "1", "discount_type": "percent", "discount_value": "120", "tax_percent": "0"},
        page="/billing",
        follow_redirects=True,
    )
    assert b"between 0% and 100%" in r.data

    r = post_with_csrf(
        c,
        "/billing",
        {f"q{pid}": "1", "discount_type": "flat", "discount_value": "50", "tax_percent": "0"},
        page="/billing",
        follow_redirects=True,
    )
    assert b"cannot exceed the subtotal" in r.data

    r = post_with_csrf(
        c,
        "/billing",
        {f"q{pid}": "1", "discount_type": "percent", "discount_value": "-5", "tax_percent": "0"},
        page="/billing",
        follow_redirects=True,
    )
    assert b"0 or more" in r.data

    r = post_with_csrf(
        c,
        "/billing",
        {f"q{pid}": "1", "discount_type": "percent", "discount_value": "0", "tax_percent": "105"},
        page="/billing",
        follow_redirects=True,
    )
    assert b"between 0 and 100" in r.data

    # Invalid waste values
    assert b"between 1 and 5" in post_with_csrf(c, f"/waste/{pid}", {"qty": "0"}, follow_redirects=True).data
    assert b"between 1 and 5" in post_with_csrf(c, f"/waste/{pid}", {"qty": "-2"}, follow_redirects=True).data
    assert b"between 1 and 5" in post_with_csrf(c, f"/waste/{pid}", {"qty": "6"}, follow_redirects=True).data

    # Confirm stock was never touched by any failed action
    con = sqlite3.connect(app.config["DB"])
    stock = con.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()[0]
    bill_count = con.execute("SELECT COUNT(*) FROM bills").fetchone()[0]
    waste_count = con.execute("SELECT COUNT(*) FROM waste").fetchone()[0]
    con.close()
    assert stock == 5
    assert bill_count == 0
    assert waste_count == 0


def test_monthly_reports_and_pure_waste_loss(auth_client):
    c, app = auth_client

    con = sqlite3.connect(app.config["DB"])
    with con:
        con.execute(
            """INSERT INTO bills(id, day, subtotal, discount_type, discount_value,
               discount_amount, taxable_amount, tax_percent, tax_amount, total, created_at)
               VALUES(1, '2026-11-10', 100, 'percent', 0, 0, 100, 5, 5, 105, '2026-11-10T10:00:00')"""
        )
        con.execute(
            """INSERT INTO bill_items(bill_id, product_id, product_name, qty, unit_cost,
               unit_price, line_subtotal, line_discount, line_sales, line_tax, line_cost)
               VALUES(1, NULL, 'Bread', 2, 30, 50, 100, 0, 100, 5, 60)"""
        )
        con.execute(
            """INSERT INTO waste(day, product_id, product_name, qty, unit_cost, cost, created_at)
               VALUES('2026-12-05', NULL, 'Bread', 1, 30, 30, '2026-12-05T18:00:00')"""
        )
    con.close()

    # Check November day report: Profit ₹40.00
    nov_html = c.get("/reports?day=2026-11-10").data.decode("utf-8")
    assert "Profit ₹40.00" in nov_html
    assert "2026-11" in nov_html
    # Full range includes both months
    range_html = c.get("/reports?from=2026-11-01&to=2026-12-31").data.decode("utf-8")
    assert "2026-11" in range_html
    assert "2026-12" in range_html

    # Check December pure-waste day: Loss ₹30.00
    dec_html = c.get("/reports?day=2026-12-05").data.decode("utf-8")
    assert "Loss ₹30.00" in dec_html

    # Bills list filter works
    bills_html = c.get("/bills?day=2026-11-10").data.decode("utf-8")
    assert "#1" in bills_html
    assert "₹105.00" in bills_html
    empty_bills = c.get("/bills?day=2026-12-05").data.decode("utf-8")
    assert "No orders found" in empty_bills


def test_decimal_parser_rejects_sci_and_extra_decimals():
    assert parse_non_negative_decimal("10") == Decimal("10")
    assert parse_non_negative_decimal("10.5") == Decimal("10.5")
    assert parse_non_negative_decimal("10.55") == Decimal("10.55")
    assert parse_non_negative_decimal("10.555") is None
    assert parse_non_negative_decimal("1e3") is None
    assert parse_non_negative_decimal("-1") is None
    assert parse_non_negative_decimal("NaN") is None


def test_idempotency_prevents_duplicate_bill(auth_client):
    c, app = auth_client
    post_with_csrf(c, "/products", {"name": "Puff", "cost": "10", "price": "20", "stock": "10"})
    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Puff'").fetchone()[0]
    con.close()

    page = c.get("/billing")
    csrf = re.search(rb'name="csrf_token"\s+value="([^"]+)"', page.data).group(1).decode()
    idem = re.search(rb'name="idempotency_key"\s+value="([^"]+)"', page.data).group(1).decode()

    payload = {
        "csrf_token": csrf,
        "idempotency_key": idem,
        f"q{pid}": "3",
        "discount_type": "percent",
        "discount_value": "0",
        "tax_percent": "5",
    }
    r1 = c.post("/billing", data=payload, follow_redirects=True)
    r2 = c.post("/billing", data=payload, follow_redirects=True)
    assert b"Bill #1 saved" in r1.data
    assert b"Bill #1 was already saved" in r2.data

    con = sqlite3.connect(app.config["DB"])
    bill_count = con.execute("SELECT COUNT(*) FROM bills").fetchone()[0]
    stock = con.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()[0]
    con.close()
    assert bill_count == 1
    assert stock == 7


def test_strict_seen_stock_blocks_missing_and_stale(auth_client):
    c, app = auth_client
    post_with_csrf(c, "/products", {"name": "Roll", "cost": "10", "price": "25", "stock": "10"})
    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Roll'").fetchone()[0]
    con.close()

    # Missing seen_stock must be blocked (no silent bypass)
    r = post_with_csrf(
        c,
        f"/products/{pid}/edit",
        {"name": "Roll", "cost": "10", "price": "25", "stock": "50"},
        page=f"/products/{pid}/edit",
        follow_redirects=True,
    )
    assert b"Could not verify the current stock" in r.data

    # Non-integer seen_stock must be blocked
    r = post_with_csrf(
        c,
        f"/products/{pid}/edit",
        {"name": "Roll", "cost": "10", "price": "25", "stock": "50", "seen_stock": "abc"},
        page=f"/products/{pid}/edit",
        follow_redirects=True,
    )
    assert b"Could not verify the current stock" in r.data

    # Stale seen_stock must be blocked
    r = post_with_csrf(
        c,
        f"/products/{pid}/edit",
        {"name": "Roll", "cost": "10", "price": "25", "stock": "50", "seen_stock": "9"},
        page=f"/products/{pid}/edit",
        follow_redirects=True,
    )
    assert b"Stock changed while you were editing" in r.data

    # Matching seen_stock succeeds
    r = post_with_csrf(
        c,
        f"/products/{pid}/edit",
        {"name": "Paneer Roll", "cost": "12", "price": "30", "stock": "15", "seen_stock": "10"},
        page=f"/products/{pid}/edit",
        follow_redirects=True,
    )
    assert b"Updated Paneer Roll" in r.data


def test_login_rate_limiting_and_change_password(auth_client):
    c, app = auth_client

    # Change password validates current password & updates hash
    r = post_with_csrf(
        c,
        "/account/password",
        {"current_password": "wrong", "new_password": "newpassword1", "confirm_password": "newpassword1"},
        page="/account/password",
        follow_redirects=True,
    )
    assert b"Current password is incorrect" in r.data

    r = post_with_csrf(
        c,
        "/account/password",
        {"current_password": "secret-password", "new_password": "newpassword1", "confirm_password": "newpassword1"},
        page="/account/password",
        follow_redirects=True,
    )
    assert b"Password updated successfully" in r.data

    post_with_csrf(c, "/logout", {}, page="/billing")

    # Trigger lockout after 5 wrong attempts
    for _ in range(5):
        post_with_csrf(c, "/login", {"username": "owner", "password": "bad"}, page="/login")
    r_locked = post_with_csrf(
        c, "/login", {"username": "owner", "password": "newpassword1"}, page="/login"
    )
    assert r_locked.status_code == 429
    assert b"Too many failed login attempts" in r_locked.data

    # Clear attempts and confirm new password works
    app.config["LOGIN_ATTEMPTS"].clear()
    r_ok = post_with_csrf(
        c, "/login", {"username": "owner", "password": "newpassword1"}, page="/login", follow_redirects=True
    )
    assert b"Welcome back, owner." in r_ok.data


def test_void_bill_restores_stock_and_excludes_from_reports(auth_client):
    c, app = auth_client
    post_with_csrf(c, "/products", {"name": "Puff", "cost": "10", "price": "20", "stock": "10"})
    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Puff'").fetchone()[0]
    con.close()

    post_with_csrf(
        c, "/billing", {f"q{pid}": "4", "discount_type": "percent", "discount_value": "0", "tax_percent": "5"}, page="/billing"
    )
    # Void bill #1
    r = post_with_csrf(
        c, "/bills/1/void", {"reason": "Entered wrong item"}, page="/bills/1", follow_redirects=True
    )
    assert b"Bill #1 voided" in r.data
    assert b"VOIDED" in r.data
    assert b"Entered wrong item" in r.data

    # Voiding again is safe and keeps stock accurate
    r2 = post_with_csrf(c, "/bills/1/void", {}, page="/bills/1", follow_redirects=True)
    assert b"already voided" in r2.data

    con = sqlite3.connect(app.config["DB"])
    stock = con.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()[0]
    con.close()
    assert stock == 10

    # Voided bill is excluded from reports
    rep_html = c.get("/reports").data.decode("utf-8")
    assert "Nothing recorded for" in rep_html


def test_restock_undo_waste_and_below_cost_warning(auth_client):
    c, app = auth_client
    r = post_with_csrf(
        c, "/products", {"name": "Bun", "cost": "20", "price": "15", "stock": "5"}, follow_redirects=True
    )
    assert b"Added Bun" in r.data
    assert b"below its cost" in r.data

    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Bun'").fetchone()[0]
    con.close()

    # Restock invalid then valid
    assert b"1 or more" in post_with_csrf(c, f"/products/{pid}/restock", {"qty": "0"}, follow_redirects=True).data
    assert b"Added 10 to Bun stock" in post_with_csrf(c, f"/products/{pid}/restock", {"qty": "10"}, follow_redirects=True).data

    # Waste 3 then undo it
    post_with_csrf(c, f"/waste/{pid}", {"qty": "3"})
    con = sqlite3.connect(app.config["DB"])
    wid = con.execute("SELECT id FROM waste ORDER BY id DESC LIMIT 1").fetchone()[0]
    stock_after_waste = con.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()[0]
    con.close()
    assert stock_after_waste == 12

    r_undo = post_with_csrf(c, f"/waste/{wid}/undo", {}, follow_redirects=True)
    assert b"Undid waste record" in r_undo.data
    con = sqlite3.connect(app.config["DB"])
    stock_after_undo = con.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()[0]
    con.close()
    assert stock_after_undo == 15


def test_branding_csp_and_empty_billing_page(auth_client):
    c, _app = auth_client
    r = c.get("/billing")
    assert r.status_code == 200
    html = r.data.decode("utf-8")
    assert "SARANYA BAKERY" in html
    assert "AS PURE AS SWAMIJI BLESSINGS" in html
    assert "const dTypeEl = document.getElementById(\"discount_type\");" in html
    csp = r.headers.get("Content-Security-Policy", "")
    assert "script-src 'self' 'nonce-" in csp
    assert "frame-ancestors 'none'" in csp


def test_seed_database_is_idempotent_and_preserves_users(tmp_path):
    db_path = str(tmp_path / "seeded.db")
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE, password_hash TEXT, created_at TEXT)"
    )
    con.execute(
        "INSERT INTO users(username, password_hash, created_at) VALUES('test_owner', 'hash123', '2026-12-01T00:00:00')"
    )
    con.commit()
    con.close()

    first = seed_database(db_path)
    assert first == {"skipped": False, "products": 10, "bills": 12, "waste": 4}
    second = seed_database(db_path)
    assert second["skipped"] is True

    con = sqlite3.connect(db_path)
    assert [r[0] for r in con.execute("SELECT username FROM users")] == ["test_owner"]
    assert con.execute("SELECT COUNT(*) FROM bills WHERE status='active'").fetchone()[0] == 11
    assert con.execute("SELECT COUNT(*) FROM bills WHERE status='voided'").fetchone()[0] == 1
    con.close()


def test_phone_parsing_and_normalization():
    assert parse_phone("") == (None, True)
    assert parse_phone("   ") == (None, True)
    assert parse_phone("9876543210") == ("9876543210", True)
    assert parse_phone("+91 98765-43210") == ("9876543210", True)
    assert parse_phone("12345") == (None, False)
    assert parse_phone("abc1234567") == (None, False)


def test_category_limits_and_progress_boundaries():
    s = {
        "category_window_days": 90,
        "star_min_orders": 10,
        "star_min_spend": 5000.0,
        "regular_min_orders": 4,
        "star_plan_price": 499.0,
        "star_plan_days": 365,
    }
    # Normal boundaries (0 and 3 orders, no subscription)
    n0 = classify_customer(0, Decimal("0.00"), s)
    assert n0["category"] == "Normal" and n0["badge"] == "Bronze"
    assert n0["orders_to_next"] == 4
    assert "4 more orders" in n0["progress_text"]
    assert "Star Membership" in n0["progress_text"]

    n3 = classify_customer(3, Decimal("4999.99"), s)
    assert n3["category"] == "Normal" and n3["badge"] == "Bronze"
    assert n3["orders_to_next"] == 1

    # High spend/orders WITHOUT subscription does NOT grant Star anymore!
    no_sub_high = classify_customer(12, Decimal("15000.00"), s)
    assert no_sub_high["category"] == "Regular" and no_sub_high["badge"] == "Silver"
    assert "Star Membership" in no_sub_high["progress_text"]

    # Regular boundaries (4+ orders, no active subscription)
    r4 = classify_customer(4, Decimal("1200.00"), s)
    assert r4["category"] == "Regular" and r4["badge"] == "Silver"
    assert r4["next_level"] == "Star"

    # Active Star subscription grants Gold · Star regardless of order count
    st_sub = classify_customer(
        0, Decimal("0.00"), s, active_subscription={"end_date": "2027-12-28"}
    )
    assert st_sub["category"] == "Star" and st_sub["badge"] == "Gold"
    assert "Active Star Subscription until 2027-12-28" in st_sub["progress_text"]


def test_customer_details_require_login(auth_client):
    c, app = auth_client
    post_with_csrf(
        c, "/customers", {"name": "Private Person", "phone": "9000001234"}, page="/customers"
    )
    post_with_csrf(c, "/logout", {}, page="/billing")

    for path in ("/customers", "/customers/1", "/customers/1/edit", "/settings", "/bills", "/reports"):
        resp = c.get(path, follow_redirects=False)
        assert resp.status_code == 302, f"{path} should redirect to login"
        assert "/login" in resp.headers["Location"]
        assert b"Private Person" not in resp.data
        assert b"9000001234" not in resp.data


def test_90_day_window_void_exclusion_and_dynamic_settings(auth_client):
    c, app = auth_client
    post_with_csrf(
        c, "/customers", {"name": "Priya Test", "phone": "9000000099"}, page="/customers"
    )
    con = sqlite3.connect(app.config["DB"])
    cid = con.execute("SELECT id FROM customers WHERE name='Priya Test'").fetchone()[0]
    today = date.today()
    in_window = (today - timedelta(days=89)).isoformat()
    out_window = (today - timedelta(days=90)).isoformat()

    with con:
        # 3 active orders inside 90-day window (total ₹1,500)
        for i in range(3):
            bday = in_window if i == 0 else today.isoformat()
            con.execute(
                """INSERT INTO bills(day, customer_id, customer_name, subtotal, discount_type,
                   discount_value, discount_amount, taxable_amount, tax_percent, tax_amount,
                   total, status, created_at)
                   VALUES(?, ?, 'Priya Test', 500, 'percent', 0, 0, 500, 0, 0, 500, 'active', ?)""",
                (bday, cid, f"{bday}T10:00:00"),
            )
        # 1 order exactly 90 days ago (OUTSIDE inclusive 90-day window!)
        con.execute(
            """INSERT INTO bills(day, customer_id, customer_name, subtotal, discount_type,
               discount_value, discount_amount, taxable_amount, tax_percent, tax_amount,
               total, status, created_at)
               VALUES(?, ?, 'Priya Test', 6000, 'percent', 0, 0, 6000, 0, 0, 6000, 'active', ?)""",
            (out_window, cid, f"{out_window}T10:00:00"),
        )
        # 1 voided order today (MUST NOT count!)
        con.execute(
            """INSERT INTO bills(day, customer_id, customer_name, subtotal, discount_type,
               discount_value, discount_amount, taxable_amount, tax_percent, tax_amount,
               total, status, created_at)
               VALUES(?, ?, 'Priya Test', 9000, 'percent', 0, 0, 9000, 0, 0, 9000, 'voided', ?)""",
            (today.isoformat(), cid, f"{today.isoformat()}T11:00:00"),
        )
    con.close()

    # With defaults (Regular >= 4 orders, Star = subscription), Priya has 3 orders -> Bronze · Normal
    html = c.get(f"/customers/{cid}").data.decode("utf-8")
    assert "Bronze · Normal" in html
    assert "1 more order in 90 days to reach Regular (Silver)" in html

    # Reject invalid settings where regular_min_orders >= star_min_orders
    bad = post_with_csrf(
        c,
        "/settings",
        {
            "category_window_days": "90",
            "star_min_orders": "5",
            "star_min_spend": "5000",
            "regular_min_orders": "5",
            "bulk_min_items": "25",
        },
        page="/settings",
        follow_redirects=True,
    )
    assert b"must be less than Star minimum orders" in bad.data

    # Lower Regular limit to 3 -> Priya becomes Silver · Regular (still NOT Star without subscription!)
    post_with_csrf(
        c,
        "/settings",
        {
            "category_window_days": "90",
            "star_min_orders": "8",
            "star_min_spend": "1500",
            "regular_min_orders": "3",
            "bulk_min_items": "25",
            "star_plan_price": "499",
            "star_plan_days": "365",
        },
        page="/settings",
        follow_redirects=True,
    )
    html_reg = c.get(f"/customers/{cid}").data.decode("utf-8")
    assert "Silver · Regular" in html_reg

    # Activate Star Membership subscription -> Priya becomes Gold · Star immediately!
    post_with_csrf(
        c,
        f"/customers/{cid}/subscription",
        {"action": "activate", "days": "365", "price": "499"},
        page=f"/customers/{cid}",
        follow_redirects=True,
    )
    html_after = c.get(f"/customers/{cid}").data.decode("utf-8")
    assert "Gold · Star" in html_after


def test_customer_crud_snapshots_and_walkin_default(auth_client):
    c, app = auth_client
    post_with_csrf(c, "/products", {"name": "Puff", "cost": "10", "price": "20", "stock": "50"})
    post_with_csrf(c, "/customers", {"name": "Amit Patel", "phone": "+91 98765-43210"}, page="/customers")

    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Puff'").fetchone()[0]
    cid = con.execute("SELECT id FROM customers WHERE name='Amit Patel'").fetchone()[0]
    phone = con.execute("SELECT phone FROM customers WHERE id=?", (cid,)).fetchone()[0]
    con.close()
    assert phone == "9876543210"

    # Bill #1 with default (Walk-in customer)
    post_with_csrf(c, "/billing", {f"q{pid}": "2", "customer_id": ""}, page="/billing")
    assert "Walk-in customer" in c.get("/bills/1").data.decode("utf-8")

    # Bill #2 assigned to Amit Patel
    post_with_csrf(c, "/billing", {f"q{pid}": "3", "customer_id": str(cid)}, page="/billing")
    assert "Amit Patel" in c.get("/bills/2").data.decode("utf-8")

    # Rename & delete customer -> old Bill #2 receipt keeps snapshot name 'Amit Patel'
    post_with_csrf(
        c, f"/customers/{cid}/edit", {"name": "Amit Updated", "phone": "9876543210"}, page=f"/customers/{cid}/edit"
    )
    post_with_csrf(c, f"/customers/{cid}/delete", {}, page="/customers", follow_redirects=True)
    b2_html = c.get("/bills/2").data.decode("utf-8")
    receipt_part = b2_html.split('<article class="card receipt">', 1)[1].split("</article>", 1)[0]
    assert "Amit Patel" in receipt_part
    assert "Amit Updated" not in receipt_part


def test_bulk_orders_and_combined_filters(auth_client):
    c, app = auth_client
    post_with_csrf(c, "/products", {"name": "Bun", "cost": "5", "price": "10", "stock": "200"})
    post_with_csrf(c, "/customers", {"name": "Kiran Rao", "phone": "9000000022"}, page="/customers")

    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Bun'").fetchone()[0]
    cid = con.execute("SELECT id FROM customers WHERE name='Kiran Rao'").fetchone()[0]
    con.close()

    # Bill #1: 24 items -> Regular (default bulk limit is 25)
    post_with_csrf(c, "/billing", {f"q{pid}": "24", "customer_id": str(cid)}, page="/billing")
    # Bill #2: 25 items -> Bulk
    post_with_csrf(c, "/billing", {f"q{pid}": "25", "customer_id": str(cid)}, page="/billing")
    # Bill #3: Walk-in 30 items -> Bulk
    post_with_csrf(c, "/billing", {f"q{pid}": "30", "customer_id": ""}, page="/billing")

    assert "Regular order (24 items)" in c.get("/bills/1").data.decode("utf-8")
    assert "Bulk order (25 items)" in c.get("/bills/2").data.decode("utf-8")

    # Combined filters on /bills
    kiran_bulk = c.get(f"/bills?customer={cid}&type=bulk").data.decode("utf-8")
    assert "<strong>#2</strong>" in kiran_bulk
    assert "<strong>#1</strong>" not in kiran_bulk
    assert "<strong>#3</strong>" not in kiran_bulk

    walkin_only = c.get("/bills?customer=walkin&type=bulk").data.decode("utf-8")
    assert "<strong>#3</strong>" in walkin_only
    assert "<strong>#2</strong>" not in walkin_only

    # Lower bulk limit to 20 -> Bill #1 becomes Bulk automatically!
    post_with_csrf(
        c,
        "/settings",
        {
            "category_window_days": "90",
            "star_min_orders": "10",
            "star_min_spend": "5000",
            "regular_min_orders": "4",
            "bulk_min_items": "20",
        },
        page="/settings",
    )
    assert "Bulk order (24 items)" in c.get("/bills/1").data.decode("utf-8")


def test_graph_totals_match_bill_records_including_losses(auth_client):
    c, app = auth_client
    con = sqlite3.connect(app.config["DB"])
    with con:
        # Day 1 (Nov): profit = 80 - 40 = +40
        con.execute(
            """INSERT INTO bills(id, day, subtotal, discount_type, discount_value,
               discount_amount, taxable_amount, tax_percent, tax_amount, total, status, created_at)
               VALUES(1, '2026-11-15', 100, 'percent', 20, 20, 80, 5, 4, 84, 'active', '2026-11-15T10:00:00')"""
        )
        con.execute(
            """INSERT INTO bill_items(bill_id, product_id, product_name, qty, unit_cost,
               unit_price, line_subtotal, line_discount, line_sales, line_tax, line_cost)
               VALUES(1, NULL, 'Cake', 2, 20, 50, 100, 20, 80, 4, 40)"""
        )
        # Day 2 (Dec): pure waste loss = -30
        con.execute(
            """INSERT INTO waste(day, product_id, product_name, qty, unit_cost, cost, created_at)
               VALUES('2026-12-10', NULL, 'Bread', 1, 30, 30, '2026-12-10T18:00:00')"""
        )
        # Day 3 (Dec): profit = 60 - 20 = +40
        con.execute(
            """INSERT INTO bills(id, day, subtotal, discount_type, discount_value,
               discount_amount, taxable_amount, tax_percent, tax_amount, total, status, created_at)
               VALUES(2, '2026-12-12', 60, 'percent', 0, 0, 60, 5, 3, 63, 'active', '2026-12-12T10:00:00')"""
        )
        con.execute(
            """INSERT INTO bill_items(bill_id, product_id, product_name, qty, unit_cost,
               unit_price, line_subtotal, line_discount, line_sales, line_tax, line_cost)
               VALUES(2, NULL, 'Puff', 2, 10, 30, 60, 0, 60, 3, 20)"""
        )
        # Voided bill must NOT affect charts
        con.execute(
            """INSERT INTO bills(id, day, subtotal, discount_type, discount_value,
               discount_amount, taxable_amount, tax_percent, tax_amount, total, status, created_at)
               VALUES(3, '2026-12-12', 999, 'percent', 0, 0, 999, 0, 0, 999, 'voided', '2026-12-12T12:00:00')"""
        )
        con.execute(
            """INSERT INTO bill_items(bill_id, product_id, product_name, qty, unit_cost,
               unit_price, line_subtotal, line_discount, line_sales, line_tax, line_cost)
               VALUES(3, NULL, 'Ghost', 1, 0, 999, 999, 0, 999, 0, 0)"""
        )
    con.close()

    resp = c.get("/reports?from=2026-11-01&to=2026-12-31")
    html = resp.data.decode("utf-8")
    # Reconcile total: sales = 80 + 60 = 140, cost = 40 + 30 + 20 = 90, profit = 50
    assert "₹140.00" in html
    assert "₹90.00" in html
    assert "Profit ₹50.00" in html
    assert "Ghost" not in html

    # Verify non-color-only loss markers & hatching appear on SVGs
    assert "svg-loss-mark" in html
    assert "loss-hatch-prod" in html
    assert "Loss ₹30.00" in html
    assert "2026-11: Profit ₹40.00" in html
    assert "2026-12: Profit ₹10.00" in html
    assert "2026-12-10: Loss ₹30.00" in html
    assert "2026-12-12: Profit ₹40.00" in html


def test_migration_turns_old_bills_into_walkin_orders(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT, created_at TEXT);
        CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT UNIQUE, cost REAL, price REAL, stock INTEGER);
        CREATE TABLE bills (
            id INTEGER PRIMARY KEY, day TEXT, subtotal REAL, discount_type TEXT,
            discount_value REAL, discount_amount REAL, taxable_amount REAL,
            tax_percent REAL, tax_amount REAL, total REAL, created_at TEXT
        );
        CREATE TABLE bill_items (
            id INTEGER PRIMARY KEY, bill_id INTEGER, product_id INTEGER, product_name TEXT,
            qty INTEGER, unit_cost REAL, unit_price REAL, line_subtotal REAL,
            line_discount REAL, line_sales REAL, line_tax REAL, line_cost REAL
        );
        INSERT INTO bills VALUES(1, '2026-12-01', 40, 'percent', 0, 0, 40, 5, 2, 42, '2026-12-01T10:00:00');
        INSERT INTO bill_items VALUES(1, 1, NULL, 'Old Puff', 2, 10, 20, 40, 0, 40, 2, 20);
        """
    )
    con.commit()
    con.close()

    app = create_app()
    app.config["TESTING"] = True
    app.config["DB"] = db_path
    c = app.test_client()
    token = get_csrf(c, "/setup")
    c.post(
        "/setup",
        data={"csrf_token": token, "username": "owner", "password": "password123", "confirm_password": "password123"},
    )
    bill_html = c.get("/bills/1").data.decode("utf-8")
    assert "Old Puff" in bill_html
    assert "Walk-in customer" in bill_html


def test_seed_sample_customers_creates_all_tiers_and_bulk(tmp_path):
    db_path = str(tmp_path / "full_sample.db")
    seed_database(db_path)
    res = seed_sample_customers(db_path)
    assert res["skipped"] is False
    assert res["customers"] == 5
    # Idempotent second call
    assert seed_sample_customers(db_path)["skipped"] is True

    app = create_app()
    app.config["TESTING"] = True
    app.config["DB"] = db_path
    c = app.test_client()
    token = get_csrf(c, "/setup")
    c.post(
        "/setup",
        data={"csrf_token": token, "username": "owner", "password": "password123", "confirm_password": "password123"},
    )
    cust_html = c.get("/customers").data.decode("utf-8")
    assert "Gold · Star" in cust_html
    assert "Silver · Regular" in cust_html
    assert "Bronze · Normal" in cust_html
    assert "Ananya" in cust_html
    assert "Karthik" in cust_html
    assert "Meera" in cust_html
    assert "Rohan" in cust_html
    assert "Divya" in cust_html
    assert "Demo" not in cust_html


def test_sankranti_theme_auto_dates_preview_off_and_animations(auth_client):
    c, app = auth_client

    # Default on non-festival day (2026-12-27) -> normal design (theme_mode='auto')
    con = sqlite3.connect(app.config["DB"])
    con.row_factory = sqlite3.Row
    settings = dict(con.execute("SELECT * FROM settings WHERE id=1").fetchone())
    assert resolve_active_theme(con, settings, "2026-12-27") is None
    normal_html = c.get("/billing").data.decode("utf-8")
    assert "theme-sankranti" not in normal_html

    # Direct date-resolution checks across 2026 & 2027 Sankranti ranges
    con = sqlite3.connect(app.config["DB"])
    con.row_factory = sqlite3.Row
    settings = dict(con.execute("SELECT * FROM settings WHERE id=1").fetchone())
    assert resolve_active_theme(con, settings, "2026-01-12") is None
    assert resolve_active_theme(con, settings, "2026-01-14")["key"] == "sankranti"
    assert resolve_active_theme(con, settings, "2027-01-15")["key"] == "sankranti"
    assert resolve_active_theme(con, settings, "2027-01-18") is None

    # Mode 'off' suppresses theme even during Sankranti dates
    settings_off = {**settings, "theme_mode": "off"}
    assert resolve_active_theme(con, settings_off, "2027-01-15") is None
    con.close()

    # Enable Sankranti preview with animations ON
    r = post_with_csrf(
        c,
        "/settings",
        {"form_kind": "theme", "theme_mode": "sankranti", "animations_enabled": "1"},
        page="/settings",
        follow_redirects=True,
    )
    html = r.data.decode("utf-8")
    assert "theme-sankranti" in html
    assert "Happy Sankranti &amp; Pongal!" in html
    assert "సంక్రాంతి శుభాకాంక్షలు!" in html
    assert "Preview" in html
    assert "fest-muggu" in html
    assert "fest-cane" in html
    assert "fest-pot" in html
    assert "fest-kite" in html
    assert "fest-opened-sankranti" in html

    # Billing math unchanged with festive theme ON + one-time celebration on save
    post_with_csrf(c, "/products", {"name": "Puff", "cost": "10", "price": "20", "stock": "10"})
    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Puff'").fetchone()[0]
    con.close()
    bill_resp = post_with_csrf(
        c,
        "/billing",
        {f"q{pid}": "4", "discount_type": "percent", "discount_value": "10", "tax_percent": "5"},
        page="/billing",
        follow_redirects=True,
    )
    bill_html = bill_resp.data.decode("utf-8")
    assert "₹75.60" in bill_html
    assert "fest-celebrate" in bill_html

    # Refreshing receipt does NOT replay the bill-saved animation
    refresh_html = c.get("/bills/1").data.decode("utf-8")
    assert "fest-celebrate" not in refresh_html

    # Turn animations OFF
    post_with_csrf(
        c,
        "/settings",
        {"form_kind": "theme", "theme_mode": "sankranti"},
        page="/settings",
        follow_redirects=True,
    )
    no_anim_html = c.get("/billing").data.decode("utf-8")
    assert "theme-sankranti" in no_anim_html
    assert "fest-opened-sankranti" not in no_anim_html

    # Validate festival date editing rejects start > end
    con = sqlite3.connect(app.config["DB"])
    rows = con.execute("SELECT id, start_date, end_date FROM festival_dates").fetchall()
    con.close()
    bad_dates = {"form_kind": "dates"}
    for fid, sd, ed in rows:
        bad_dates[f"start_{fid}"] = sd
        bad_dates[f"end_{fid}"] = ed
    first_id = rows[0][0]
    bad_dates[f"start_{first_id}"] = "2026-01-20"
    bad_dates[f"end_{first_id}"] = "2026-01-10"
    bad_resp = post_with_csrf(c, "/settings", bad_dates, page="/settings", follow_redirects=True)
    assert b"start date cannot be after end date" in bad_resp.data

    # CSS safety checks: reduced-motion + non-blocking pointer-events
    css = c.get("/static/festivals.css").data.decode("utf-8")
    assert "prefers-reduced-motion: reduce" in css
    assert "pointer-events: none" in css


def test_all_festive_themes_preview_cleanly(auth_client):
    c, _app = auth_client
    expected = {
        "sankranti": "సంక్రాంతి శుభాకాంక్షలు!",
        "ugadi": "ఉగాది శుభాకాంక్షలు!",
        "vinayaka": "వినాయక చవితి శుభాకాంక్షలు!",
        "onam": "ఓనం శుభాకాంక్షలు!",
        "dasara": "దసరా శుభాకాంక్షలు!",
        "deepavali": "దీపావళి శుభాకాంక్షలు!",
        "eid_fitr": "ఈద్ ముబారక్!",
        "christmas": "క్రిస్మస్ శుభాకాంక్షలు!",
    }
    for key, te_text in expected.items():
        resp = post_with_csrf(
            c,
            "/settings",
            {"form_kind": "theme", "theme_mode": key, "animations_enabled": "1"},
            page="/settings",
            follow_redirects=True,
        )
        html = resp.data.decode("utf-8")
        assert f"theme-{key}" in html
        assert te_text in html


def test_solemn_days_block_animations_and_offers(auth_client):
    c, app = auth_client
    post_with_csrf(
        c, "/products", {"name": "Cake", "cost": "20", "price": "50", "stock": "10", "dietary_type": "eggless"}
    )
    con = sqlite3.connect(app.config["DB"])
    con.row_factory = sqlite3.Row
    prod = dict(con.execute("SELECT * FROM products WHERE name='Cake'").fetchone())
    # Create active offer covering Good Friday (2026-04-03) and Muharram (2026-06-26)
    with con:
        con.execute(
            """INSERT INTO offers(name, offer_type, value, product_id, start_date, end_date,
               is_active, created_at) VALUES('Fest 20%', 'percent', 20, ?, '2026-01-01', '2026-12-31', 1, '2026-01-01')""",
            (prod["id"],),
        )
    settings = dict(con.execute("SELECT * FROM settings WHERE id=1").fetchone())

    # Good Friday (2026-04-03) & Muharram (2026-06-26) are solemn
    for sday in ("2026-04-03", "2026-06-26"):
        assert is_solemn_day(con, sday) is not None
        theme = resolve_active_theme(con, settings, sday)
        assert theme["key"] == "solemn"
        assert theme["animations_enabled"] is False
        res = compute_auto_offers(con, [(prod, 2)], True, sday, False)
        assert res["blocked_solemn"] is True
        assert res["applied"] == []
        assert res["total_saving"] == Decimal("0.00")

    # Normal day applies the offer cleanly
    res_ok = compute_auto_offers(con, [(prod, 2)], True, "2026-04-05", False)
    assert res_ok["blocked_solemn"] is False
    assert res_ok["total_saving"] == Decimal("20.00")
    con.close()


def test_offer_dates_stacking_below_cost_and_profit(auth_client):
    c, app = auth_client
    post_with_csrf(
        c, "/products", {"name": "Sweet Pongal", "cost": "25", "price": "50", "stock": "20", "dietary_type": "eggless"}
    )
    con = sqlite3.connect(app.config["DB"])
    con.row_factory = sqlite3.Row
    prod = dict(con.execute("SELECT * FROM products WHERE name='Sweet Pongal'").fetchone())
    today = date.today()
    s_day = (today - timedelta(days=1)).isoformat()
    e_day = (today + timedelta(days=1)).isoformat()

    # Two competing offers on same item: 10% (₹5/unit) and ₹15 flat total -> best is ₹15 flat
    post_with_csrf(
        c,
        "/offers",
        {
            "action": "add",
            "name": "Small 10%",
            "offer_type": "percent",
            "value": "10",
            "product_id": str(prod["id"]),
            "start_date": s_day,
            "end_date": e_day,
        },
        page="/offers",
    )
    post_with_csrf(
        c,
        "/offers",
        {
            "action": "add",
            "name": "Better Flat 15",
            "offer_type": "flat",
            "value": "15",
            "product_id": str(prod["id"]),
            "start_date": s_day,
            "end_date": e_day,
        },
        page="/offers",
    )
    # Also test below-cost warning detection (70% off ₹50 = ₹15 < ₹25 cost)
    warn = check_offer_below_cost(
        con,
        {"name": "Huge 70%", "offer_type": "percent", "value": 70, "product_id": prod["id"]},
    )
    assert warn is not None and "below its cost" in warn

    # Offer date boundaries
    assert compute_auto_offers(con, [(prod, 2)], False, (today - timedelta(days=2)).isoformat(), False)["applied"] == []
    assert compute_auto_offers(con, [(prod, 2)], False, (today + timedelta(days=2)).isoformat(), False)["applied"] == []

    # Default allow_stacking=False -> picks 1 best offer (₹15 flat over ₹10 percent for qty 2)
    single = compute_auto_offers(con, [(prod, 2)], False, today.isoformat(), False)
    assert len(single["applied"]) == 1
    assert single["applied"][0]["name"] == "Better Flat 15"
    assert single["total_saving"] == Decimal("15.00")

    # With stacking=True -> both apply (15 + 10 = 25)
    stacked = compute_auto_offers(con, [(prod, 2)], False, today.isoformat(), True)
    assert len(stacked["applied"]) == 2
    assert stacked["total_saving"] == Decimal("25.00")
    con.close()

    # Save a bill for 2x Sweet Pongal (subtotal ₹100, offer ₹15 -> net ₹85, GST 5% = ₹4.25, total ₹89.25)
    # Cost = ₹50 -> Profit = 85 - 50 = ₹35.00
    r = post_with_csrf(
        c, "/billing", {f"q{prod['id']}": "2", "tax_percent": "5"}, page="/billing", follow_redirects=True
    )
    bill_html = r.data.decode("utf-8")
    assert "Better Flat 15" in bill_html
    assert "₹89.25" in bill_html
    assert "−₹15.00" in bill_html

    # Delete the offer -> old bill #1 and reports remain unchanged!
    con = sqlite3.connect(app.config["DB"])
    oids = [row[0] for row in con.execute("SELECT id FROM offers").fetchall()]
    con.close()
    for oid in oids:
        post_with_csrf(c, "/offers", {"action": "delete", "oid": str(oid)}, page="/offers")

    assert "₹89.25" in c.get("/bills/1").data.decode("utf-8")
    rep_html = c.get(f"/reports?day={today.isoformat()}").data.decode("utf-8")
    assert "₹85.00" in rep_html
    assert "Profit ₹35.00" in rep_html


def test_star_only_offer_enforced_server_side(auth_client):
    c, app = auth_client
    today_iso = date.today().isoformat()
    post_with_csrf(
        c, "/products", {"name": "Date Cake", "cost": "70", "price": "160", "stock": "20", "dietary_type": "eggless"}
    )
    post_with_csrf(c, "/customers", {"name": "Normal Cust", "phone": "9000000011"}, page="/customers")
    post_with_csrf(c, "/customers", {"name": "Star Cust", "phone": "9000000012"}, page="/customers")

    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Date Cake'").fetchone()[0]
    norm_id = con.execute("SELECT id FROM customers WHERE name='Normal Cust'").fetchone()[0]
    star_id = con.execute("SELECT id FROM customers WHERE name='Star Cust'").fetchone()[0]
    # Activate Star Membership subscription for Star Cust (NOT spend goal)
    post_with_csrf(
        c,
        f"/customers/{star_id}/subscription",
        {"action": "activate", "days": "365", "price": "499"},
        page=f"/customers/{star_id}",
        follow_redirects=True,
    )

    # Create Star-only ₹40 flat offer
    post_with_csrf(
        c,
        "/offers",
        {
            "action": "add",
            "name": "Star Eid Special",
            "offer_type": "flat",
            "value": "40",
            "product_id": str(pid),
            "star_only": "1",
            "start_date": today_iso,
            "end_date": today_iso,
        },
        page="/offers",
    )
    con = sqlite3.connect(app.config["DB"])
    oid = con.execute("SELECT id FROM offers WHERE name='Star Eid Special'").fetchone()[0]
    con.close()

    # Forged star-only offer request for non-Star customer MUST be rejected
    bad = post_with_csrf(
        c,
        "/billing",
        {f"q{pid}": "1", "customer_id": str(norm_id), "require_star_offer_id": str(oid)},
        page="/billing",
        follow_redirects=True,
    )
    assert b"only for Star (Gold) subscribers" in bad.data

    # Normal customer buying without flag does NOT get the Star offer (pays full ₹160.00)
    r_norm = post_with_csrf(
        c, "/billing", {f"q{pid}": "1", "customer_id": str(norm_id)}, page="/billing", follow_redirects=True
    )
    assert "₹160.00" in r_norm.data.decode("utf-8")
    assert "Star Eid Special" not in r_norm.data.decode("utf-8")

    # Star customer DOES get the Star offer automatically (pays ₹120.00)
    r_star = post_with_csrf(
        c, "/billing", {f"q{pid}": "1", "customer_id": str(star_id)}, page="/billing", follow_redirects=True
    )
    star_html = r_star.data.decode("utf-8")
    assert "Star Eid Special" in star_html
    assert "₹120.00" in star_html

    # Star Events page shows Star Cust as eligible and Normal Cust with how-to-reach guidance
    ev_html = c.get("/star-events").data.decode("utf-8")
    assert "Star Eid Special" in ev_html
    assert "Star Cust" in ev_html
    assert "Normal Cust" in ev_html
    assert "to reach Regular" in ev_html


def test_stage1_customer_auth_rbac_and_isolation(auth_client):
    owner_c, app = auth_client
    today_iso = date.today().isoformat()

    # Owner adds a product with cost price ₹45 and selling price ₹90
    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Honey Cake", "cost": "45", "price": "90", "stock": "15", "dietary_type": "egg"},
    )
    # Owner adds a pre-existing in-store customer with phone 9876543210
    post_with_csrf(
        owner_c,
        "/customers",
        {"name": "Store Existing", "phone": "9876543210"},
        page="/customers",
    )

    # Guest can browse /shop WITHOUT logging in, and sees NO cost/profit
    guest = app.test_client()
    shop_resp = guest.get("/shop")
    assert shop_resp.status_code == 200
    shop_html = shop_resp.data.decode("utf-8")
    assert "Honey Cake" in shop_html
    assert "₹90.00" in shop_html
    assert "₹45.00" not in shop_html
    assert "Cost" not in shop_html
    assert "Profit" not in shop_html

    # Guest cannot access customer account or owner routes
    assert guest.get("/customer/account").status_code == 302
    assert "/login" in guest.get("/customer/account").headers["Location"]
    assert guest.get("/billing").status_code == 302
    assert "/login" in guest.get("/billing").headers["Location"]

    # Customer registration rejects phone already stored in bakery (no history takeover)
    cust_a = app.test_client()
    csrf = get_csrf(cust_a, "/customer/register")
    dup_phone = cust_a.post(
        "/customer/register",
        data={
            "csrf_token": csrf,
            "name": "Alice Shopper",
            "email": "alice@example.com",
            "phone": "9876543210",
            "password": "alicepassword",
            "confirm_password": "alicepassword",
        },
        follow_redirects=True,
    )
    assert b"already registered at the bakery" in dup_phone.data

    # Valid Customer A registration creates hashed password + role='customer'
    reg_a = cust_a.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cust_a, "/customer/register"),
            "name": "Alice Shopper",
            "email": "alice@example.com",
            "phone": "9111111111",
            "password": "alicepassword",
            "confirm_password": "alicepassword",
        },
        follow_redirects=True,
    )
    assert reg_a.status_code == 200
    assert b"Welcome to SARANYA BAKERY, Alice Shopper!" in reg_a.data

    # Duplicate email registration is rejected
    cust_dup = app.test_client()
    dup_email = cust_dup.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cust_dup, "/customer/register"),
            "name": "Fake Alice",
            "email": "ALICE@example.com",
            "phone": "",
            "password": "password123",
            "confirm_password": "password123",
        },
        follow_redirects=True,
    )
    assert b"already exists" in dup_email.data

    # Valid Customer B registration
    cust_b = app.test_client()
    cust_b.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cust_b, "/customer/register"),
            "name": "Bob Shopper",
            "email": "bob@example.com",
            "phone": "9222222222",
            "password": "bobpassword",
            "confirm_password": "bobpassword",
        },
        follow_redirects=True,
    )

    # Check password is stored hashed and roles are separated
    con = sqlite3.connect(app.config["DB"])
    a_user = con.execute(
        "SELECT id, role, password_hash, customer_id FROM users WHERE email='alice@example.com'"
    ).fetchone()
    b_user = con.execute(
        "SELECT id, role, customer_id FROM users WHERE email='bob@example.com'"
    ).fetchone()
    assert a_user[1] == "customer"
    assert a_user[2] != "alicepassword" and "alicepassword" not in a_user[2]
    # Insert one bill for Alice (₹123.00) and one bill for Bob (₹777.00)
    with con:
        con.execute(
            """INSERT INTO bills(day, customer_id, customer_name, subtotal, discount_type,
               discount_value, discount_amount, taxable_amount, tax_percent, tax_amount,
               total, status, created_at)
               VALUES(?, ?, 'Alice Shopper', 123, 'percent', 0, 0, 123, 0, 0, 123, 'active', ?)""",
            (today_iso, a_user[3], f"{today_iso}T10:00:00"),
        )
        alice_bill_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
        con.execute(
            """INSERT INTO bills(day, customer_id, customer_name, subtotal, discount_type,
               discount_value, discount_amount, taxable_amount, tax_percent, tax_amount,
               total, status, created_at)
               VALUES(?, ?, 'Bob Shopper', 777, 'percent', 0, 0, 777, 0, 0, 777, 'active', ?)""",
            (today_iso, b_user[2], f"{today_iso}T11:00:00"),
        )
        bob_bill_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.close()

    # Alice sees ONLY Alice's bill and NEVER Bob's bill, cost, or profit
    acc_a = cust_a.get("/customer/account")
    assert acc_a.status_code == 200
    acc_a_html = acc_a.data.decode("utf-8")
    assert "₹123.00" in acc_a_html
    assert "₹777.00" not in acc_a_html
    assert "Bronze · Normal" in acc_a_html
    assert "Profit" not in acc_a_html
    assert "Cost" not in acc_a_html

    # Strict server-side RBAC: Customer A gets 403 on ALL owner routes (GET & POST)
    owner_get_routes = [
        "/billing",
        "/bills",
        f"/bills/{alice_bill_id}",
        f"/bills/{bob_bill_id}",
        "/customers",
        f"/customers/{a_user[3]}",
        f"/customers/{b_user[2]}",
        f"/customers/{b_user[2]}/edit",
        "/products",
        "/offers",
        "/star-events",
        "/festivals",
        "/reports",
        "/settings",
    ]
    for path in owner_get_routes:
        r_blk = cust_a.get(path)
        assert r_blk.status_code == 302, f"Expected 302 redirect on GET {path}, got {r_blk.status_code}"
        assert r_blk.headers["Location"] == "/shop", f"Expected redirect to /shop on GET {path}"
        follow = cust_a.get(path, follow_redirects=True)
        assert b"only for the bakery owner" in follow.data
        assert b"Profit" not in follow.data

    csrf_a = get_csrf(cust_a, "/customer/account")
    assert cust_a.post(
        "/products",
        data={"csrf_token": csrf_a, "name": "Hack", "cost": "1", "price": "2", "stock": "5"},
    ).status_code == 403
    assert cust_a.post(
        f"/bills/{bob_bill_id}/void",
        data={"csrf_token": csrf_a, "reason": "hack"},
    ).status_code == 403

    # Owner visiting customer-only /customer/account is redirected gently to owner panel (/)
    own_acc = owner_c.get("/customer/account")
    assert own_acc.status_code == 302
    assert own_acc.headers["Location"] == "/billing"

    # Server decides role from DB account regardless of WHICH card was clicked!
    anon_c = app.test_client()
    as_cust_via_owner_card = anon_c.post(
        "/login",
        data={
            "csrf_token": get_csrf(anon_c, "/login"),
            "card": "owner",
            "username": "alice@example.com",
            "password": "alicepassword",
        },
        follow_redirects=False,
    )
    assert as_cust_via_owner_card.status_code == 302
    assert as_cust_via_owner_card.headers["Location"] == "/shop"
    shop_after = anon_c.get("/shop").data.decode("utf-8")
    assert "Bronze · Normal" in shop_after

    anon_o = app.test_client()
    as_owner_via_cust_card = anon_o.post(
        "/customer/login",
        data={
            "csrf_token": get_csrf(anon_o, "/customer/login"),
            "card": "customer",
            "email": "owner",
            "password": "secret-password",
        },
        follow_redirects=False,
    )
    assert as_owner_via_cust_card.status_code == 302
    assert as_owner_via_cust_card.headers["Location"] == "/billing"

    # Customer login rate limiting (5 fails -> 429 on 6th)
    rl_client = app.test_client()
    rl_csrf = get_csrf(rl_client, "/customer/login")
    for _ in range(5):
        rl_client.post(
            "/customer/login",
            data={"csrf_token": rl_csrf, "email": "alice@example.com", "password": "wrong"},
        )
    r_429 = rl_client.post(
        "/customer/login",
        data={"csrf_token": rl_csrf, "email": "alice@example.com", "password": "wrong"},
    )
    assert r_429.status_code == 429

    # Customer logout redirects to /customer/login
    out = cust_a.post("/logout", data={"csrf_token": get_csrf(cust_a, "/customer/account")})
    assert out.status_code == 302
    assert "/customer/login" in out.headers["Location"]


def test_stage1_password_reset_hashed_single_use_and_role_scoped(auth_client, monkeypatch):
    owner_c, app = auth_client
    sent = []

    def fake_send_email(to_addr, subject, text_body, html_body=None):
        sent.append({"to": to_addr, "subject": subject, "body": text_body})
        return True, "sent"

    import mailer
    monkeypatch.setattr(mailer, "send_email", fake_send_email)

    # Set owner recovery email via /account/password
    post_with_csrf(
        owner_c,
        "/account/password",
        {"action": "email", "email": "owner@saranyabakery.test"},
        page="/account/password",
    )

    # Register a customer
    cust = app.test_client()
    cust.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cust, "/customer/register"),
            "name": "Priya",
            "email": "priya@example.com",
            "phone": "9333333333",
            "password": "oldpassword",
            "confirm_password": "oldpassword",
        },
    )

    # Request password reset for owner (response must NOT contain token)
    anon = app.test_client()
    resp = anon.post(
        "/forgot-password",
        data={"csrf_token": get_csrf(anon, "/forgot-password"), "identifier": "owner@saranyabakery.test"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert len(sent) == 1
    assert sent[0]["to"] == "owner@saranyabakery.test"
    import re
    m = re.search(r"/reset-password/([A-Za-z0-9_\-]+)", sent[0]["body"])
    assert m, "Reset URL missing from email"
    owner_token = m.group(1)
    assert owner_token not in resp.data.decode("utf-8")

    # DB stores ONLY SHA-256 hash, never plaintext token
    con = sqlite3.connect(app.config["DB"])
    stored_hashes = [r[0] for r in con.execute("SELECT token_hash FROM password_resets").fetchall()]
    con.close()
    assert owner_token not in stored_hashes
    assert len(stored_hashes) == 1 and len(stored_hashes[0]) == 64

    # Owner token MUST NOT work on customer reset route
    cross = anon.get(f"/customer/reset-password/{owner_token}", follow_redirects=True)
    assert b"invalid or has expired" in cross.data

    # Valid reset updates password
    anon.post(
        f"/reset-password/{owner_token}",
        data={
            "csrf_token": get_csrf(anon, f"/reset-password/{owner_token}"),
            "new_password": "newownerpassword",
            "confirm_password": "newownerpassword",
        },
        follow_redirects=True,
    )

    # Reusing the same token MUST fail (single-use)
    reuse = anon.get(f"/reset-password/{owner_token}", follow_redirects=True)
    assert b"invalid or has expired" in reuse.data

    # Old password fails, new password succeeds
    login_old = anon.post(
        "/login",
        data={"csrf_token": get_csrf(anon, "/login"), "username": "owner", "password": "secret-password"},
        follow_redirects=True,
    )
    assert b"didn&#39;t match" in login_old.data or b"didn't match" in login_old.data
    login_new = anon.post(
        "/login",
        data={"csrf_token": get_csrf(anon, "/login"), "username": "owner", "password": "newownerpassword"},
        follow_redirects=True,
    )
    assert b"Welcome back, owner." in login_new.data

    # Customer reset + expiry enforcement
    sent.clear()
    anon_c = app.test_client()
    anon_c.post(
        "/customer/forgot-password",
        data={"csrf_token": get_csrf(anon_c, "/customer/forgot-password"), "identifier": "priya@example.com"},
    )
    assert len(sent) == 1
    mc = re.search(r"/customer/reset-password/([A-Za-z0-9_\-]+)", sent[0]["body"])
    assert mc
    cust_token = mc.group(1)

    # Backdate expiry to test expired token rejection
    con = sqlite3.connect(app.config["DB"])
    with con:
        con.execute(
            "UPDATE password_resets SET expires_at = '2020-01-01T00:00:00' WHERE used_at IS NULL"
        )
    con.close()
    expired = anon_c.get(f"/customer/reset-password/{cust_token}", follow_redirects=True)
    assert b"invalid or has expired" in expired.data

    # Updating customer recovery email syncs users.email and customers.email
    post_with_csrf(
        cust,
        "/account/password",
        {"action": "email", "email": "priya.new@example.com"},
        page="/account/password",
    )
    con = sqlite3.connect(app.config["DB"])
    u_email = con.execute("SELECT email FROM users WHERE role='customer'").fetchone()[0]
    c_email = con.execute("SELECT email FROM customers WHERE name='Priya'").fetchone()[0]
    con.close()
    assert u_email == "priya.new@example.com"
    assert c_email == "priya.new@example.com"


def test_stage2_admin_orders_transitions_cancel_and_payment_guards(auth_client):
    owner_c, app = auth_client
    today_iso = date.today().isoformat()

    # Add product (stock 10, cost 20, price 50)
    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Plum Slice", "cost": "20", "price": "50", "stock": "10", "dietary_type": "egg"},
    )
    # Add customer & register customer user for RBAC check
    cust_c = app.test_client()
    cust_c.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cust_c, "/customer/register"),
            "name": "Devika Online",
            "email": "devika@example.com",
            "phone": "9444444444",
            "password": "devikapassword",
            "confirm_password": "devikapassword",
        },
    )

    # Create one in-store bill first (must NOT appear in /admin/orders)
    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Plum Slice'").fetchone()[0]
    cid = con.execute("SELECT id FROM customers WHERE name='Devika Online'").fetchone()[0]
    con.close()
    post_with_csrf(owner_c, "/billing", {f"q{pid}": "1"}, page="/billing", follow_redirects=True)

    # Insert 3 simulated online orders (stock decremented to match: 10 - 1 in-store - 2 - 2 - 1 = 4)
    con = sqlite3.connect(app.config["DB"])
    with con:
        con.execute("UPDATE products SET stock = 4 WHERE id = ?", (pid,))
        # Order A: new, pickup, cash_on_pickup
        con.execute(
            """INSERT INTO bills(day, customer_id, customer_name, subtotal, discount_type,
               discount_value, discount_amount, taxable_amount, tax_percent, tax_amount, total,
               status, order_source, fulfillment_type, order_status, payment_method, payment_status,
               delivery_phone, created_at)
               VALUES(?, ?, 'Devika Online', 100, 'percent', 0, 0, 100, 0, 0, 100,
               'active', 'online', 'pickup', 'new', 'cash_on_pickup', 'cash_on_pickup',
               '9444444444', ?)""",
            (today_iso, cid, f"{today_iso}T09:00:00"),
        )
        oid_a = con.execute("SELECT last_insert_rowid()").fetchone()[0]
        con.execute(
            """INSERT INTO bill_items(bill_id, product_id, product_name, qty, unit_cost,
               unit_price, line_subtotal, line_discount, line_sales, line_tax, line_cost)
               VALUES(?, ?, 'Plum Slice', 2, 20, 50, 100, 0, 100, 0, 40)""",
            (oid_a, pid),
        )
        # Order B: new, delivery, razorpay unpaid
        con.execute(
            """INSERT INTO bills(day, customer_id, customer_name, subtotal, discount_type,
               discount_value, discount_amount, taxable_amount, tax_percent, tax_amount, total,
               status, order_source, fulfillment_type, order_status, payment_method, payment_status,
               delivery_address, delivery_phone, created_at)
               VALUES(?, ?, 'Devika Online', 100, 'percent', 0, 0, 100, 0, 0, 100,
               'active', 'online', 'delivery', 'new', 'razorpay', 'unpaid',
               '12 MG Road, Vizag', '9444444444', ?)""",
            (today_iso, cid, f"{today_iso}T09:15:00"),
        )
        oid_b = con.execute("SELECT last_insert_rowid()").fetchone()[0]
        con.execute(
            """INSERT INTO bill_items(bill_id, product_id, product_name, qty, unit_cost,
               unit_price, line_subtotal, line_discount, line_sales, line_tax, line_cost)
               VALUES(?, ?, 'Plum Slice', 2, 20, 50, 100, 0, 100, 0, 40)""",
            (oid_b, pid),
        )
        # Order C: preparing, delivery, razorpay PAID (cancel should warn manual refund)
        con.execute(
            """INSERT INTO bills(day, customer_id, customer_name, subtotal, discount_type,
               discount_value, discount_amount, taxable_amount, tax_percent, tax_amount, total,
               status, order_source, fulfillment_type, order_status, payment_method, payment_status,
               razorpay_payment_id, delivery_address, delivery_phone, created_at)
               VALUES(?, ?, 'Devika Online', 50, 'percent', 0, 0, 50, 0, 0, 50,
               'active', 'online', 'delivery', 'preparing', 'razorpay', 'paid',
               'pay_test123', '45 Beach Rd', '9444444444', ?)""",
            (today_iso, cid, f"{today_iso}T09:30:00"),
        )
        oid_c = con.execute("SELECT last_insert_rowid()").fetchone()[0]
        con.execute(
            """INSERT INTO bill_items(bill_id, product_id, product_name, qty, unit_cost,
               unit_price, line_subtotal, line_discount, line_sales, line_tax, line_cost)
               VALUES(?, ?, 'Plum Slice', 1, 20, 50, 50, 0, 50, 0, 20)""",
            (oid_c, pid),
        )
    con.close()

    # In-store bill #1 is NOT listed in /admin/orders; nav shows 2 new online orders
    queue_html = owner_c.get("/admin/orders").data.decode("utf-8")
    assert f"#{oid_a}" in queue_html
    assert f"#{oid_b}" in queue_html
    assert f"#{oid_c}" in queue_html
    assert "<strong>#1</strong>" not in queue_html
    assert "12 MG Road, Vizag" in queue_html
    assert "2 new" in queue_html

    # Filters work accurately
    filt_deliv = owner_c.get("/admin/orders?fulfillment=delivery&payment_status=unpaid").data.decode("utf-8")
    assert f"<strong>#{oid_b}</strong>" in filt_deliv
    assert f"<strong>#{oid_a}</strong>" not in filt_deliv
    assert f"<strong>#{oid_c}</strong>" not in filt_deliv

    # Customer GET /admin/orders redirects to /shop with friendly message; POST stays 403
    adm_get = cust_c.get("/admin/orders")
    assert adm_get.status_code == 302
    assert adm_get.headers["Location"] == "/shop"
    adm_follow = cust_c.get("/admin/orders", follow_redirects=True)
    assert b"only for the bakery owner" in adm_follow.data
    csrf_c = get_csrf(cust_c, "/customer/account")
    assert cust_c.post(
        f"/admin/orders/{oid_a}/status",
        data={"csrf_token": csrf_c, "new_status": "preparing"},
    ).status_code == 403
    assert cust_c.post(
        f"/admin/orders/{oid_a}/mark-paid",
        data={"csrf_token": csrf_c},
    ).status_code == 403

    # Invalid jump new -> delivered is rejected
    bad_jump = post_with_csrf(
        owner_c,
        f"/admin/orders/{oid_a}/status",
        {"new_status": "delivered"},
        page="/admin/orders",
        follow_redirects=True,
    )
    assert b"cannot move from Placed to Delivered" in bad_jump.data

    # Valid workflow on Order A: new -> preparing -> ready -> delivered
    for st in ("preparing", "ready", "delivered"):
        ok = post_with_csrf(
            owner_c,
            f"/admin/orders/{oid_a}/status",
            {"new_status": st},
            page="/admin/orders",
            follow_redirects=True,
        )
        assert f"Order #{oid_a} marked as".encode("utf-8") in ok.data

    # Terminal state delivered cannot move back to preparing
    term = post_with_csrf(
        owner_c,
        f"/admin/orders/{oid_a}/status",
        {"new_status": "preparing"},
        page="/admin/orders",
        follow_redirects=True,
    )
    assert b"cannot move from Delivered to Preparing" in term.data

    # Mark cash_on_pickup Order A as paid succeeds; unpaid Razorpay Order B MUST fail
    paid_ok = post_with_csrf(
        owner_c,
        f"/admin/orders/{oid_a}/mark-paid",
        {},
        page="/admin/orders",
        follow_redirects=True,
    )
    assert b"marked as paid (cash received)" in paid_ok.data

    paid_rzp = post_with_csrf(
        owner_c,
        f"/admin/orders/{oid_b}/mark-paid",
        {},
        page="/admin/orders",
        follow_redirects=True,
    )
    assert b"Only cash-on-pickup orders can be marked paid manually" in paid_rzp.data

    # Cancel Order B (qty 2) twice -> stock restored EXACTLY ONCE (4 -> 6, NOT 8)
    cancel1 = post_with_csrf(
        owner_c,
        f"/admin/orders/{oid_b}/status",
        {"new_status": "cancelled"},
        page="/admin/orders",
        follow_redirects=True,
    )
    assert b"Restored 2 items to stock" in cancel1.data
    cancel2 = post_with_csrf(
        owner_c,
        f"/admin/orders/{oid_b}/status",
        {"new_status": "cancelled"},
        page="/admin/orders",
        follow_redirects=True,
    )
    assert b"cannot move from Cancelled to Cancelled" in cancel2.data

    con = sqlite3.connect(app.config["DB"])
    stock_after_b = con.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()[0]
    con.close()
    assert stock_after_b == 6

    # Cancel PAID Order C -> warns manual refund, restores qty 1 (6 -> 7)
    cancel_c = post_with_csrf(
        owner_c,
        f"/admin/orders/{oid_c}/status",
        {"new_status": "cancelled"},
        page="/admin/orders",
        follow_redirects=True,
    )
    assert b"handle refund manually" in cancel_c.data
    con = sqlite3.connect(app.config["DB"])
    stock_after_c = con.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()[0]
    c_pay_status = con.execute("SELECT payment_status FROM bills WHERE id=?", (oid_c,)).fetchone()[0]
    con.close()
    assert stock_after_c == 7
    assert c_pay_status == "paid"  # Does not invent a fake bank refund

    # Cancelled orders B & C excluded from P&L reports (in-store #1 = ₹50 + Order A = ₹100 = ₹150 sales)
    rep_html = owner_c.get(f"/reports?day={today_iso}").data.decode("utf-8")
    assert "₹150.00" in rep_html
    assert "Profit ₹90.00" in rep_html

    # Bill #1 void also sets order_status = 'cancelled'
    post_with_csrf(owner_c, "/bills/1/void", {"reason": "mistake"}, page="/bills/1")
    con = sqlite3.connect(app.config["DB"])
    b1_os = con.execute("SELECT order_status FROM bills WHERE id=1").fetchone()[0]
    con.close()
    assert b1_os == "cancelled"

    # Bill print view shows online order controls for online orders
    bp_html = owner_c.get(f"/bills/{oid_a}").data.decode("utf-8")
    assert "Online Order Controls" in bp_html
    assert "Pickup" in bp_html


def test_stage3_guest_cart_checkout_tamper_star_and_download(auth_client):
    owner_c, app = auth_client
    today_iso = date.today().isoformat()

    # Owner adds product (cost ₹40, price ₹100, stock 10) + one Star-only offer ₹20 off
    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Pista Cake", "cost": "40", "price": "100", "stock": "10", "dietary_type": "eggless"},
    )
    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Pista Cake'").fetchone()[0]
    con.close()
    post_with_csrf(
        owner_c,
        "/offers",
        {
            "action": "add",
            "name": "Star Pista ₹20",
            "offer_type": "flat",
            "value": "20",
            "product_id": str(pid),
            "star_only": "1",
            "start_date": today_iso,
            "end_date": today_iso,
        },
        page="/offers",
    )

    # Guest browses /shop, adds 2 Pista Cakes to cart, sees cart preview
    guest = app.test_client()
    shop_html = guest.get("/shop").data.decode("utf-8")
    assert "Pista Cake" in shop_html
    assert "Star Pista ₹20" in shop_html
    assert "₹40.00" not in shop_html  # cost hidden
    guest.post(
        "/cart/add",
        data={"csrf_token": get_csrf(guest, "/shop"), "product_id": str(pid), "qty": "2"},
        follow_redirects=True,
    )
    cart_html = guest.get("/cart").data.decode("utf-8")
    assert "Pista Cake" in cart_html
    assert "₹200.00" in cart_html
    assert "Sign in to Checkout" in cart_html

    # Guest trying /checkout redirects to /login?next=/checkout (never 403)
    chk_redir = guest.get("/checkout")
    assert chk_redir.status_code == 302
    assert "/login" in chk_redir.headers["Location"]
    assert "next=/checkout" in chk_redir.headers["Location"]

    # Guest registers at /customer/register?next=/checkout -> cart MUST be preserved!
    reg = guest.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(guest, "/customer/register?next=/checkout"),
            "next": "/checkout",
            "name": "Sneha Shopper",
            "email": "sneha@example.com",
            "phone": "9666611111",
            "password": "snehapassword",
            "confirm_password": "snehapassword",
        },
        follow_redirects=True,
    )
    assert reg.status_code == 200
    assert b"Checkout" in reg.data
    assert b"Pista Cake" in reg.data

    # Reject cash_on_pickup with delivery on server
    bad_pay = guest.post(
        "/checkout",
        data={
            "csrf_token": get_csrf(guest, "/checkout"),
            "fulfillment_type": "delivery",
            "payment_method": "cash_on_pickup",
            "delivery_phone": "9666611111",
            "delivery_address": "15 Jubilee Hills Road, Hyderabad",
        },
        follow_redirects=True,
    )
    assert b"Cash on pickup is only available for pickup orders" in bad_pay.data

    # Tampered price/total/discount MUST be ignored; Bronze shopper must NOT get Star-only offer!
    # Server total = 2 * ₹100 = ₹200 + 5% GST (₹10) + ₹5 platform fee (pickup) = ₹215.00
    idem = "idem-stage3-sneha-1"
    placed = guest.post(
        "/checkout",
        data={
            "csrf_token": get_csrf(guest, "/checkout"),
            "idempotency_key": idem,
            "fulfillment_type": "pickup",
            "payment_method": "cash_on_pickup",
            "delivery_phone": "9666611111",
            "order_notes": "Pack fresh",
            # Tampered fields (must be ignored completely):
            "price": "1",
            "total": "2",
            "subtotal": "2",
            "discount_amount": "199",
            "tax_percent": "0",
        },
        follow_redirects=True,
    )
    placed_html = placed.data.decode("utf-8")
    assert "₹215.00" in placed_html
    assert "Platform fee" in placed_html and "₹5.00" in placed_html
    assert "Star Pista ₹20" not in placed_html
    assert "Cash on pickup" in placed_html
    assert "Placed" in placed_html

    # Duplicate submit with same idempotency_key does NOT create a second bill or double-deduct stock
    con = sqlite3.connect(app.config["DB"])
    bill_id = con.execute("SELECT id FROM bills WHERE idempotency_key=?", (idem,)).fetchone()[0]
    stock_now = con.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()[0]
    con.close()
    assert stock_now == 8  # 10 - 2

    # Download bill omits cost price & profit completely and sets attachment header
    dl = guest.get(f"/my-orders/{bill_id}/download")
    assert dl.status_code == 200
    assert "attachment" in dl.headers.get("Content-Disposition", "")
    assert f"saranya-bakery-bill-{bill_id}.html" in dl.headers.get("Content-Disposition", "")
    dl_html = dl.data.decode("utf-8")
    assert "₹215.00" in dl_html
    assert "₹40.00" not in dl_html
    assert "unit_cost" not in dl_html
    assert "Profit" not in dl_html

    # Another customer (Customer B) CANNOT view or download Sneha's bill (404)
    other = app.test_client()
    other.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(other, "/customer/register"),
            "name": "Other User",
            "email": "other@example.com",
            "phone": "9777722222",
            "password": "otherpassword",
            "confirm_password": "otherpassword",
        },
    )
    assert other.get(f"/my-orders/{bill_id}").status_code == 404
    assert other.get(f"/my-orders/{bill_id}/download").status_code == 404

    # Online order shows up in owner's /admin/orders queue!
    admin_html = owner_c.get("/admin/orders").data.decode("utf-8")
    assert f"<strong>#{bill_id}</strong>" in admin_html
    assert "Sneha Shopper" in admin_html


def test_stage3_concurrent_last_item_race_prevents_oversell(auth_client):
    import threading

    owner_c, app = auth_client
    # Create product with ONLY 1 item in stock
    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Last Truffle", "cost": "100", "price": "250", "stock": "1", "dietary_type": "eggless"},
    )
    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Last Truffle'").fetchone()[0]
    con.close()

    # Register two separate customers and add that last 1 item to BOTH carts
    c1 = app.test_client()
    c2 = app.test_client()
    for client, name, email, phone in (
        (c1, "Buyer One", "b1@example.com", "9100000001"),
        (c2, "Buyer Two", "b2@example.com", "9100000002"),
    ):
        client.post(
            "/customer/register",
            data={
                "csrf_token": get_csrf(client, "/customer/register"),
                "name": name,
                "email": email,
                "phone": phone,
                "password": "password123",
                "confirm_password": "password123",
            },
        )
        client.post(
            "/cart/add",
            data={"csrf_token": get_csrf(client, "/shop"), "product_id": str(pid), "qty": "1"},
        )

    csrf1 = get_csrf(c1, "/checkout")
    csrf2 = get_csrf(c2, "/checkout")
    barrier = threading.Barrier(2)
    results = []

    def buy(client, csrf_tok, idx):
        barrier.wait()
        r = client.post(
            "/checkout",
            data={
                "csrf_token": csrf_tok,
                "idempotency_key": f"race-key-{idx}",
                "fulfillment_type": "pickup",
                "payment_method": "cash_on_pickup",
            },
            follow_redirects=True,
        )
        results.append(r.data.decode("utf-8"))

    t1 = threading.Thread(target=buy, args=(c1, csrf1, 1))
    t2 = threading.Thread(target=buy, args=(c2, csrf2, 2))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # EXACTLY ONE succeeded and ONE was blocked with out-of-stock!
    placed_count = sum("placed! Please pay cash on pickup." in h for h in results)
    oos_count = sum("only has 0 left in stock" in h for h in results)
    assert placed_count == 1, f"Expected exactly 1 order placed, got {placed_count}"
    assert oos_count == 1, f"Expected exactly 1 out-of-stock, got {oos_count}"

    con = sqlite3.connect(app.config["DB"])
    final_stock = con.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()[0]
    bill_count = con.execute("SELECT COUNT(*) FROM bills WHERE order_source='online'").fetchone()[0]
    con.close()
    assert final_stock == 0
    assert bill_count == 1


def test_stage4_razorpay_test_mode_verification_and_csp(auth_client, monkeypatch):
    import hashlib
    import hmac
    import mailer
    import payments

    owner_c, app = auth_client

    # Live Razorpay keys MUST be rejected!
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_live_123456")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "supersecret")
    live_cfg = payments.get_razorpay_config()
    assert live_cfg["configured"] is False
    assert "rzp_test_" in live_cfg["error"]

    # Configure valid test-mode keys
    test_secret = "test_secret_abc123"
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_dummykey")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", test_secret)
    assert payments.get_razorpay_config()["configured"] is True

    # Add product (cost ₹40, price ₹100, stock 10)
    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Choco Truffle", "cost": "40", "price": "100", "stock": "10", "dietary_type": "eggless"},
    )
    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Choco Truffle'").fetchone()[0]
    con.close()

    # Customer places a Delivery order choosing Razorpay (2 * ₹100 + 5% GST = ₹210.00 = 21000 paise)
    cust = app.test_client()
    cust.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cust, "/customer/register"),
            "name": "Lakshmi R",
            "email": "lakshmi@example.com",
            "phone": "9888812345",
            "password": "lakshmipassword",
            "confirm_password": "lakshmipassword",
        },
    )
    cust.post(
        "/cart/add",
        data={"csrf_token": get_csrf(cust, "/shop"), "product_id": str(pid), "qty": "2"},
    )
    cust.post(
        "/checkout",
        data={
            "csrf_token": get_csrf(cust, "/checkout"),
            "idempotency_key": "rzp-stage4-1",
            "fulfillment_type": "delivery",
            "payment_method": "razorpay",
            "delivery_phone": "9888812345",
            "delivery_address": "101MVP Colony, Visakhapatnam",
        },
        follow_redirects=True,
    )
    con = sqlite3.connect(app.config["DB"])
    bill_id = con.execute("SELECT id FROM bills WHERE idempotency_key='rzp-stage4-1'").fetchone()[0]
    con.close()

    # Per-route CSP allows Razorpay ONLY on unpaid Razorpay order page, NOT on /shop or /reports
    detail_resp = cust.get(f"/my-orders/{bill_id}")
    assert detail_resp.status_code == 200
    assert "checkout.razorpay.com" in detail_resp.headers["Content-Security-Policy"]
    assert "Pay with Razorpay (Test Mode)" in detail_resp.data.decode("utf-8")
    assert "checkout.razorpay.com" not in cust.get("/shop").headers["Content-Security-Policy"]
    assert "checkout.razorpay.com" not in owner_c.get("/reports").headers["Content-Security-Policy"]

    # Mock Razorpay server-side order creation
    seen_amounts = []

    def fake_create_order(amount_paise, receipt, notes=None):
        seen_amounts.append(amount_paise)
        return True, {"id": "order_test_ABC123", "amount": amount_paise, "currency": "INR"}

    monkeypatch.setattr(payments, "create_razorpay_order", fake_create_order)
    csrf_c = get_csrf(cust, f"/my-orders/{bill_id}")
    ord_resp = cust.post(
        f"/my-orders/{bill_id}/razorpay/order",
        headers={"X-CSRF-Token": csrf_c},
    )
    assert ord_resp.status_code == 200
    ord_json = ord_resp.get_json()
    assert ord_json["ok"] is True
    assert ord_json["order_id"] == "order_test_ABC123"
    assert ord_json["amount"] == 24500
    assert test_secret not in ord_resp.data.decode("utf-8")  # NEVER leak secret!
    assert seen_amounts == [24500]

    # Another customer CANNOT create/verify payment on Lakshmi's order (404)
    other = app.test_client()
    other.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(other, "/customer/register"),
            "name": "Intruder",
            "email": "intruder@example.com",
            "phone": "9999900000",
            "password": "password123",
            "confirm_password": "password123",
        },
    )
    csrf_o = get_csrf(other, "/shop")
    assert other.post(f"/my-orders/{bill_id}/razorpay/order", headers={"X-CSRF-Token": csrf_o}).status_code == 404
    assert other.post(
        f"/my-orders/{bill_id}/razorpay/verify",
        headers={"X-CSRF-Token": csrf_o},
        json={"razorpay_order_id": "order_test_ABC123", "razorpay_payment_id": "pay_1", "razorpay_signature": "bad"},
    ).status_code == 404

    # Tampered signature MUST fail and keep order unpaid
    bad_sig = cust.post(
        f"/my-orders/{bill_id}/razorpay/verify",
        headers={"X-CSRF-Token": csrf_c},
        json={
            "razorpay_order_id": "order_test_ABC123",
            "razorpay_payment_id": "pay_test_999",
            "razorpay_signature": "0" * 64,
        },
    )
    assert bad_sig.status_code == 400
    con = sqlite3.connect(app.config["DB"])
    assert con.execute("SELECT payment_status FROM bills WHERE id=?", (bill_id,)).fetchone()[0] == "unpaid"
    con.close()

    # Swapped order_id (even with valid signature for a different order) MUST fail!
    wrong_order = "order_other_XYZ"
    wrong_sig = hmac.new(
        test_secret.encode("utf-8"),
        f"{wrong_order}|pay_test_999".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    swap_resp = cust.post(
        f"/my-orders/{bill_id}/razorpay/verify",
        headers={"X-CSRF-Token": csrf_c},
        json={
            "razorpay_order_id": wrong_order,
            "razorpay_payment_id": "pay_test_999",
            "razorpay_signature": wrong_sig,
        },
    )
    assert swap_resp.status_code == 400
    con = sqlite3.connect(app.config["DB"])
    assert con.execute("SELECT payment_status FROM bills WHERE id=?", (bill_id,)).fetchone()[0] == "unpaid"
    con.close()

    # Valid signature marks order PAID and saves payment ref + paid_at
    valid_sig = hmac.new(
        test_secret.encode("utf-8"),
        b"order_test_ABC123|pay_test_999",
        hashlib.sha256,
    ).hexdigest()
    ok_resp = cust.post(
        f"/my-orders/{bill_id}/razorpay/verify",
        headers={"X-CSRF-Token": csrf_c},
        json={
            "razorpay_order_id": "order_test_ABC123",
            "razorpay_payment_id": "pay_test_999",
            "razorpay_signature": valid_sig,
        },
    )
    assert ok_resp.status_code == 200
    assert ok_resp.get_json()["payment_status"] == "paid"
    con = sqlite3.connect(app.config["DB"])
    pay_st, pay_id, paid_at = con.execute(
        "SELECT payment_status, razorpay_payment_id, paid_at FROM bills WHERE id=?", (bill_id,)
    ).fetchone()
    con.close()
    assert pay_st == "paid"
    assert pay_id == "pay_test_999"
    assert paid_at is not None

    # Customer cannot call owner email route (403)
    assert cust.post(
        f"/admin/orders/{bill_id}/email",
        data={"csrf_token": csrf_c, "recipient_email": "lakshmi@example.com"},
    ).status_code == 403

    # Owner emails bill (mocked SMTP) -> zero cost/profit, records emailed_at
    sent = []

    def fake_send(to_addr, subject, text_body, html_body=None):
        sent.append({"to": to_addr, "subject": subject, "text": text_body, "html": html_body})
        return True, "sent"

    monkeypatch.setattr(mailer, "send_email", fake_send)
    em_resp = post_with_csrf(
        owner_c,
        f"/admin/orders/{bill_id}/email",
        {"recipient_email": "lakshmi@example.com"},
        page=f"/bills/{bill_id}",
        follow_redirects=True,
    )
    assert b"emailed to lakshmi@example.com" in em_resp.data
    assert len(sent) == 1
    assert "₹245.00" in sent[0]["text"] and "₹245.00" in sent[0]["html"]
    assert "Platform Fee: ₹5.00" in sent[0]["text"] and "Delivery Fee: ₹30.00" in sent[0]["text"]
    assert "₹40.00" not in sent[0]["text"] and "₹40.00" not in sent[0]["html"]
    assert "Profit" not in sent[0]["text"] and "Profit" not in sent[0]["html"]

    con = sqlite3.connect(app.config["DB"])
    em_at, em_err = con.execute("SELECT emailed_at, email_error FROM bills WHERE id=?", (bill_id,)).fetchone()
    con.close()
    assert em_at is not None and em_err is None

    # WhatsApp share URL on owner bill view is formatted cleanly with 91 prefix and no cost/profit
    bp_html = owner_c.get(f"/bills/{bill_id}").data.decode("utf-8")
    assert "https://wa.me/919888812345?text=" in bp_html
    assert "Share on WhatsApp" in bp_html
    assert "Send Bill to Customer" in bp_html
    # Verify receipt head stays outside .no-print cards
    assert bp_html.index("Tax Invoice / Cash Memo") < bp_html.index("Online Order Controls")
    assert bp_html.index("Online Order Controls") < bp_html.index("Send Bill to Customer")

    # Failed SMTP send records email_error honestly
    monkeypatch.setattr(mailer, "send_email", lambda *a, **kw: (False, "SMTP connection refused"))
    fail_em = post_with_csrf(
        owner_c,
        f"/admin/orders/{bill_id}/email",
        {"recipient_email": "lakshmi@example.com"},
        page=f"/bills/{bill_id}",
        follow_redirects=True,
    )
    assert b"SMTP connection refused" in fail_em.data
    con = sqlite3.connect(app.config["DB"])
    em_err2 = con.execute("SELECT email_error FROM bills WHERE id=?", (bill_id,)).fetchone()[0]
    con.close()
    assert "SMTP connection refused" in em_err2


def test_unified_login_flow_visitor_customer_owner_and_redirects(auth_client):
    import time
    from app import safe_next_url

    owner_c, app = auth_client

    # Verify open-redirect protection against malicious URLs
    with app.test_request_context():
        for bad in (
            "https://evil.example/phish",
            "http://evil.example",
            "//evil.example/path",
            "/\\evil.example",
            "javascript:alert(1)",
            "/reports\r\nSet-Cookie: evil=1",
            "/login",
            "/customer/login",
            "/logout",
            "/setup",
        ):
            assert safe_next_url(bad, fallback="/shop") == "/shop", f"Allowed unsafe URL: {bad}"
        assert safe_next_url("/reports?preset=7", fallback="/shop") == "/reports?preset=7"
        assert safe_next_url("/checkout", fallback="/shop") == "/checkout"

    # Two-column /login page shows Version C [S]aranya logo, both tabs, and Sign up link
    visitor = app.test_client()
    login_html = visitor.get("/login").data.decode("utf-8")
    assert 'data-brand-logo="version-c"' in login_html
    assert "Freshly baked." in login_html
    assert "Sign in as Customer" in login_html
    assert "New customer?" in login_html and ">Sign up</a>" in login_html
    assert 'data-role="customer"' in login_html and 'data-role="owner"' in login_html
    assert 'id="sl-pw-toggle"' in login_html
    # Guest /shop, owner /, and customer /shop all render Version C logo
    assert 'data-brand-logo="version-c"' in visitor.get("/shop").data.decode("utf-8")
    assert 'data-brand-logo="version-c"' in owner_c.get("/billing").data.decode("utf-8")
    assert 'data-brand-logo="version-c"' in visitor.get("/customer/login").data.decode("utf-8")

    # Register a customer and bump them to Silver (4 active orders)
    cust_reg = app.test_client()
    cust_reg.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cust_reg, "/customer/register"),
            "name": "Nandini Loyalty",
            "email": "nandini@example.com",
            "phone": "9444412345",
            "password": "nandinipassword",
            "confirm_password": "nandinipassword",
        },
    )
    today_iso = date.today().isoformat()
    con = sqlite3.connect(app.config["DB"])
    cid = con.execute("SELECT id FROM customers WHERE name='Nandini Loyalty'").fetchone()[0]
    with con:
        for i in range(4):
            con.execute(
                """INSERT INTO bills(day, customer_id, customer_name, subtotal, discount_type,
                   discount_value, discount_amount, taxable_amount, tax_percent, tax_amount,
                   total, status, created_at)
                   VALUES(?, ?, 'Nandini Loyalty', 100, 'percent', 0, 0, 100, 0, 0, 100, 'active', ?)""",
                (today_iso, cid, f"{today_iso}T10:0{i}:00"),
            )
    con.close()

    # 1) VISITOR opening protected pages directly -> NEVER 403, redirected to /login?next=...
    for protected in ("/billing", "/reports", "/products", "/customers", "/admin/orders", "/settings", "/my-orders", "/checkout"):
        v = app.test_client()
        r = v.get(protected)
        assert r.status_code == 302, f"Visitor got {r.status_code} on {protected}"
        assert "/login" in r.headers["Location"]
        assert "next=" in r.headers["Location"]

    # Visitor redirected from /reports returns to /reports after owner login!
    v_own = app.test_client()
    redir_rep = v_own.get("/reports")
    assert "/login?next=/reports" in redir_rep.headers["Location"]
    after_own = v_own.post(
        "/login",
        data={
            "csrf_token": get_csrf(v_own, redir_rep.headers["Location"]),
            "next": "/reports",
            "card": "customer",  # Intentionally use WRONG card! Server MUST still decide role = owner!
            "email": "owner",
            "password": "secret-password",
        },
        follow_redirects=False,
    )
    assert after_own.status_code == 302
    assert after_own.headers["Location"] == "/reports"

    # Visitor redirected from /my-orders returns to /my-orders after customer login!
    v_cust = app.test_client()
    redir_my = v_cust.get("/my-orders")
    assert "/login?next=/my-orders" in redir_my.headers["Location"]
    after_cust = v_cust.post(
        "/login",
        data={
            "csrf_token": get_csrf(v_cust, redir_my.headers["Location"]),
            "next": "/my-orders",
            "card": "owner",  # Intentionally use WRONG card! Server MUST still decide role = customer!
            "role": "owner",  # Tampered role field MUST be ignored!
            "username": "nandini@example.com",
            "password": "nandinipassword",
        },
        follow_redirects=True,
    )
    after_html = after_cust.data.decode("utf-8")
    assert "My Orders" in after_html
    assert "Silver · Regular" in after_html

    # 2) Customer trying to log in with ?next=/reports -> lands safely on /shop (not bounced to owner page)
    c_sneak = app.test_client()
    sneak_resp = c_sneak.post(
        "/login",
        data={
            "csrf_token": get_csrf(c_sneak, "/login?next=/reports"),
            "next": "/reports",
            "card": "owner",
            "username": "nandini@example.com",
            "password": "nandinipassword",
        },
        follow_redirects=True,
    )
    sneak_html = sneak_resp.data.decode("utf-8")
    assert "Fresh Bakery Menu" in sneak_html
    assert "Silver · Regular" in sneak_html
    assert "only for the bakery owner" in sneak_html

    # 3) Shared rate limit across both cards (3 wrong on owner card + 2 on customer card -> 6th is 429)
    rl = app.test_client()
    rl_csrf = get_csrf(rl, "/login")
    for _ in range(3):
        rl.post("/login", data={"csrf_token": rl_csrf, "card": "owner", "username": "nandini@example.com", "password": "bad"})
    for _ in range(2):
        rl.post("/login", data={"csrf_token": rl_csrf, "card": "customer", "email": "nandini@example.com", "password": "bad"})
    r429 = rl.post("/login", data={"csrf_token": rl_csrf, "card": "owner", "username": "nandini@example.com", "password": "bad"})
    assert r429.status_code == 429

    # 4) Expired idle session shows friendly message and redirects to /login?next=...
    exp = app.test_client()
    exp.post(
        "/login",
        data={"csrf_token": get_csrf(exp, "/login"), "card": "owner", "username": "owner", "password": "secret-password"},
    )
    with exp.session_transaction() as sess:
        sess["last_active_ts"] = time.time() - 7200  # 2 hours ago (> 60m default)
    exp_resp = exp.get("/products", follow_redirects=True)
    assert b"Your session expired. Please sign in again." in exp_resp.data
    assert b"Sign in as Customer" in exp_resp.data

    # 5) Stale cookie (deleted user id) also shows friendly session-expired message
    stale = app.test_client()
    with stale.session_transaction() as sess:
        sess["user_id"] = 999999
        sess["last_active_ts"] = time.time()
    stale_resp = stale.get("/my-orders", follow_redirects=True)
    assert b"Your session expired. Please sign in again." in stale_resp.data
    assert b"Sign in as Customer" in stale_resp.data


def test_part1_owner_setup_code_and_one_time_invites(tmp_path):
    import re as _re

    # 1) Non-testing app with NO OWNER_SETUP_CODE locks public /setup!
    locked_app = create_app()
    locked_app.config["DB"] = str(tmp_path / "locked.db")
    locked_app.config["TESTING"] = False
    locked_app.config["OWNER_SETUP_CODE"] = ""
    lc = locked_app.test_client()
    assert b"OWNER_SETUP_CODE" in lc.get("/setup").data
    assert lc.post(
        "/setup",
        data={
            "csrf_token": get_csrf(lc, "/setup"),
            "username": "hacker",
            "password": "password123",
            "confirm_password": "password123",
        },
    ).status_code == 403

    # 2) Fresh DB with OWNER_SETUP_CODE set -> Owner tab shows first-time setup link
    app = create_app()
    app.config["TESTING"] = True
    app.config["DB"] = str(tmp_path / "invites.db")
    app.config["OWNER_SETUP_CODE"] = "BAKERY-INIT-2026"
    c = app.test_client()

    login_before = c.get("/login").data.decode("utf-8")
    assert "First-time owner?" in login_before
    assert "Sign up with setup code" in login_before

    # Wrong or missing setup code MUST fail (403)
    bad_code = c.post(
        "/setup",
        data={
            "csrf_token": get_csrf(c, "/setup"),
            "setup_code": "WRONG-CODE",
            "username": "firstowner",
            "password": "password123",
            "confirm_password": "password123",
        },
    )
    assert bad_code.status_code == 403
    assert b"Invalid secret setup code" in bad_code.data

    # Correct setup code creates first owner
    ok_setup = c.post(
        "/setup",
        data={
            "csrf_token": get_csrf(c, "/setup"),
            "setup_code": "BAKERY-INIT-2026",
            "username": "firstowner",
            "email": "first@example.com",
            "password": "password123",
            "confirm_password": "password123",
        },
        follow_redirects=True,
    )
    assert ok_setup.status_code == 200
    assert b"Owner account created" in ok_setup.data

    # After first owner exists -> public /setup is closed (403) and Owner tab shows secret-code /owner/signup
    anon = app.test_client()
    login_after = anon.get("/login").data.decode("utf-8")
    assert "First-time owner?" not in login_after
    assert "New owner?" in login_after
    assert "/owner/signup" in login_after
    assert anon.post(
        "/setup",
        data={
            "csrf_token": get_csrf(anon, "/login"),
            "setup_code": "BAKERY-INIT-2026",
            "username": "secondtry",
            "password": "password123",
            "confirm_password": "password123",
        },
    ).status_code == 403

    # /owner/signup with WRONG code fails (403)
    bad_os = anon.post(
        "/owner/signup",
        data={
            "csrf_token": get_csrf(anon, "/owner/signup"),
            "setup_code": "WRONG-CODE",
            "username": "coowner1",
            "password": "password123",
            "confirm_password": "password123",
        },
    )
    assert bad_os.status_code == 403
    assert b"Invalid secret setup code" in bad_os.data

    # /owner/signup with CORRECT code creates additional owner with hashed password
    ok_os = anon.post(
        "/owner/signup",
        data={
            "csrf_token": get_csrf(anon, "/owner/signup"),
            "setup_code": "BAKERY-INIT-2026",
            "username": "coowner1",
            "email": "coowner1@example.com",
            "password": "coownerpassword",
            "confirm_password": "coownerpassword",
        },
        follow_redirects=True,
    )
    assert ok_os.status_code == 200
    assert b"Owner account created for coowner1" in ok_os.data
    assert anon.get("/reports").status_code == 200

    # /owner/signup is LOCKED (403) when OWNER_SETUP_CODE is unset
    assert lc.post(
        "/owner/signup",
        data={
            "csrf_token": get_csrf(lc, "/owner/signup"),
            "setup_code": "anything",
            "username": "unauth",
            "password": "password123",
            "confirm_password": "password123",
        },
    ).status_code == 403

    # Customer blocked from /admin/invites
    cust = app.test_client()
    cust.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cust, "/customer/register"),
            "name": "Shopper",
            "email": "shopper@example.com",
            "phone": "9000012345",
            "password": "password123",
            "confirm_password": "password123",
        },
    )
    assert cust.get("/admin/invites").status_code == 302
    assert cust.post(
        "/admin/invites",
        data={"csrf_token": get_csrf(cust, "/customer/account"), "expires_hours": "24"},
    ).status_code == 403

    # Owner creates one-time invite -> DB stores ONLY hash; raw token shown only once
    inv_resp = post_with_csrf(
        c,
        "/admin/invites",
        {"label": "Shift Lead", "email": "lead@example.com", "expires_hours": "24"},
        page="/admin/invites",
    )
    assert inv_resp.status_code == 200
    inv_html = inv_resp.data.decode("utf-8")
    m = _re.search(r"/owner/invite/([A-Za-z0-9_\-]+)", inv_html)
    assert m, "Invite link missing"
    raw_token = m.group(1)

    # Reloading /admin/invites does NOT expose raw token again
    assert raw_token not in c.get("/admin/invites").data.decode("utf-8")
    con = sqlite3.connect(app.config["DB"])
    stored = con.execute("SELECT token_hash FROM owner_invites").fetchone()[0]
    con.close()
    assert stored != raw_token and len(stored) == 64

    # Invited person accepts link -> creates role='owner'
    co_owner = app.test_client()
    acc = co_owner.post(
        f"/owner/invite/{raw_token}",
        data={
            "csrf_token": get_csrf(co_owner, f"/owner/invite/{raw_token}"),
            "username": "manager1",
            "email": "lead@example.com",
            "password": "managerpassword",
            "confirm_password": "managerpassword",
        },
        follow_redirects=True,
    )
    assert acc.status_code == 200
    assert b"Owner account created for manager1" in acc.data
    assert co_owner.get("/reports").status_code == 200

    # Reusing the same invite link fails cleanly
    reuse = app.test_client().get(f"/owner/invite/{raw_token}", follow_redirects=True)
    assert b"invalid, expired, revoked, or already used" in reuse.data

    # Create & REVOKE another invite -> cannot be used
    inv2_html = post_with_csrf(
        c, "/admin/invites", {"label": "Revoke Me", "expires_hours": "12"}, page="/admin/invites"
    ).data.decode("utf-8")
    tok2 = _re.search(r"/owner/invite/([A-Za-z0-9_\-]+)", inv2_html).group(1)
    con = sqlite3.connect(app.config["DB"])
    inv2_id = con.execute("SELECT id FROM owner_invites WHERE label='Revoke Me'").fetchone()[0]
    con.close()
    post_with_csrf(c, f"/admin/invites/{inv2_id}/revoke", {}, page="/admin/invites")
    rev_check = app.test_client().get(f"/owner/invite/{tok2}", follow_redirects=True)
    assert b"invalid, expired, revoked, or already used" in rev_check.data

    # Create & EXPIRE another invite -> cannot be used
    inv3_html = post_with_csrf(
        c, "/admin/invites", {"label": "Expire Me", "expires_hours": "1"}, page="/admin/invites"
    ).data.decode("utf-8")
    tok3 = _re.search(r"/owner/invite/([A-Za-z0-9_\-]+)", inv3_html).group(1)
    con = sqlite3.connect(app.config["DB"])
    with con:
        con.execute("UPDATE owner_invites SET expires_at='2020-01-01T00:00:00' WHERE label='Expire Me'")
    con.close()
    exp_check = app.test_client().get(f"/owner/invite/{tok3}", follow_redirects=True)
    assert b"invalid, expired, revoked, or already used" in exp_check.data


def test_part2_star_subscription_birthday_offers_and_offer_crud(auth_client):
    from app import parse_birth_day_month

    owner_c, app = auth_client
    today = date.today()
    today_iso = today.isoformat()
    tomorrow = today + timedelta(days=1)

    # 1) Birth day/month validation (leap day allowed, invalid dates rejected, no year stored)
    assert parse_birth_day_month("", "") == (None, None, True)
    assert parse_birth_day_month("29", "2") == (29, 2, True)
    assert parse_birth_day_month("30", "2") == (None, None, False)
    assert parse_birth_day_month("31", "4") == (None, None, False)
    assert parse_birth_day_month("15", "") == (None, None, False)
    assert parse_birth_day_month("", "8") == (None, None, False)

    # Confirm customers table has NO birth_year column
    con = sqlite3.connect(app.config["DB"])
    cust_cols = {r[1] for r in con.execute("PRAGMA table_info(customers)").fetchall()}
    con.close()
    assert "birth_day" in cust_cols and "birth_month" in cust_cols
    assert "birth_year" not in cust_cols

    # Add product (cost 40, price 100, stock 20)
    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Birthday Truffle", "cost": "40", "price": "100", "stock": "20", "dietary_type": "eggless"},
    )
    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Birthday Truffle'").fetchone()[0]
    con.close()

    # Reject combo type for birthday offers
    bad_bday_offer = post_with_csrf(
        owner_c,
        "/offers",
        {
            "action": "add",
            "name": "Bad Bday Combo",
            "offer_type": "combo",
            "value": "20",
            "product_id": str(pid),
            "is_birthday": "1",
            "start_date": today_iso,
            "end_date": today_iso,
        },
        page="/offers",
        follow_redirects=True,
    )
    assert b"Birthday offers must use Percentage or Flat discount" in bad_bday_offer.data

    # Create valid birthday offer (25% off, is_birthday=1 forces star_only=1)
    post_with_csrf(
        owner_c,
        "/offers",
        {
            "action": "add",
            "name": "Star Birthday 25%",
            "offer_type": "percent",
            "value": "25",
            "product_id": str(pid),
            "event_label": "Member Birthday",
            "is_birthday": "1",
            "start_date": (today - timedelta(days=2)).isoformat(),
            "end_date": (today + timedelta(days=2)).isoformat(),
        },
        page="/offers",
        follow_redirects=True,
    )
    con = sqlite3.connect(app.config["DB"])
    off_row = con.execute(
        "SELECT id, is_birthday, star_only, event_label FROM offers WHERE name='Star Birthday 25%'"
    ).fetchone()
    con.close()
    assert off_row is not None
    oid, is_bday, star_only, ev_lbl = off_row
    assert is_bday == 1 and star_only == 1 and ev_lbl == "Member Birthday"

    # Public /shop & owner /star-events clearly show Birthday · Star Only and event label
    shop_html = app.test_client().get("/shop").data.decode("utf-8")
    assert "Birthday · Star Only" in shop_html
    assert "Member Birthday" in shop_html
    ev_html = owner_c.get("/star-events").data.decode("utf-8")
    assert "Star Birthday 25%" in ev_html and "Birthday · Star Only" in ev_html

    # Register Customer A (exact birthday TODAY, NO subscription yet)
    cust_a = app.test_client()
    cust_a.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cust_a, "/customer/register"),
            "name": "Bday Guest",
            "email": "bday@example.com",
            "phone": "9555500001",
            "birth_day": str(today.day),
            "birth_month": str(today.month),
            "password": "password123",
            "confirm_password": "password123",
        },
    )
    con = sqlite3.connect(app.config["DB"])
    cid_a = con.execute("SELECT id FROM customers WHERE name='Bday Guest'").fetchone()[0]
    con.close()

    # Non-Star customer on EXACT birthday does NOT get the birthday offer (pays full ₹100.00)
    r_non_star = post_with_csrf(
        owner_c, "/billing", {f"q{pid}": "1", "customer_id": str(cid_a)}, page="/billing", follow_redirects=True
    )
    assert "₹100.00" in r_non_star.data.decode("utf-8")
    assert "Star Birthday 25%" not in r_non_star.data.decode("utf-8")

    # Activate Star Membership for Customer A
    post_with_csrf(
        owner_c,
        f"/customers/{cid_a}/subscription",
        {"action": "activate", "days": "30", "price": "499"},
        page=f"/customers/{cid_a}",
        follow_redirects=True,
    )

    # Temporarily move birthday to TOMORROW -> Star customer on WRONG day does NOT get offer
    cust_a.post(
        "/customer/birthday",
        data={
            "csrf_token": get_csrf(cust_a, "/customer/account"),
            "birth_day": str(tomorrow.day),
            "birth_month": str(tomorrow.month),
        },
    )
    r_wrong_day = post_with_csrf(
        owner_c, "/billing", {f"q{pid}": "1", "customer_id": str(cid_a)}, page="/billing", follow_redirects=True
    )
    assert "₹100.00" in r_wrong_day.data.decode("utf-8")
    assert "Star Birthday 25%" not in r_wrong_day.data.decode("utf-8")

    # Move birthday back to TODAY -> Star customer gets 25% off ONCE (online checkout test!)
    cust_a.post(
        "/customer/birthday",
        data={
            "csrf_token": get_csrf(cust_a, "/customer/account"),
            "birth_day": str(today.day),
            "birth_month": str(today.month),
        },
    )
    cust_a.post(
        "/cart/add",
        data={"csrf_token": get_csrf(cust_a, "/shop"), "product_id": str(pid), "qty": "1"},
    )
    first_bday = cust_a.post(
        "/checkout",
        data={
            "csrf_token": get_csrf(cust_a, "/checkout"),
            "idempotency_key": "bday-once-1",
            "fulfillment_type": "pickup",
            "payment_method": "cash_on_pickup",
        },
        follow_redirects=True,
    )
    first_html = first_bday.data.decode("utf-8")
    assert "Star Birthday 25%" in first_html
    # ₹100 - ₹25 = ₹75 + 5% GST (₹3.75) + ₹5 platform fee = ₹83.75
    assert "₹83.75" in first_html

    # Second bill on the SAME birthday in the SAME year -> BLOCKED (pays full ₹100.00)!
    second_bday = post_with_csrf(
        owner_c, "/billing", {f"q{pid}": "1", "customer_id": str(cid_a)}, page="/billing", follow_redirects=True
    )
    assert "₹100.00" in second_bday.data.decode("utf-8")
    assert "Star Birthday 25%" not in second_bday.data.decode("utf-8")

    # Cancel the 1st online birthday order -> redemption MUST be restored!
    con = sqlite3.connect(app.config["DB"])
    bday_bill_id = con.execute("SELECT id FROM bills WHERE idempotency_key='bday-once-1'").fetchone()[0]
    con.close()
    post_with_csrf(
        owner_c,
        f"/admin/orders/{bday_bill_id}/status",
        {"new_status": "cancelled"},
        page="/admin/orders",
    )
    con = sqlite3.connect(app.config["DB"])
    assert con.execute("SELECT COUNT(*) FROM offer_redemptions WHERE customer_id=?", (cid_a,)).fetchone()[0] == 0
    con.close()

    # Now Star customer CAN redeem birthday offer again (in-store billing pays ₹75.00)!
    reused = post_with_csrf(
        owner_c, "/billing", {f"q{pid}": "1", "customer_id": str(cid_a)}, page="/billing", follow_redirects=True
    )
    reused_html = reused.data.decode("utf-8")
    assert "Star Birthday 25%" in reused_html
    assert "₹75.00" in reused_html

    # Cancel subscription -> customer loses Gold · Star immediately
    post_with_csrf(
        owner_c,
        f"/customers/{cid_a}/subscription",
        {"action": "cancel"},
        page=f"/customers/{cid_a}",
    )
    assert "Gold · Star" not in owner_c.get(f"/customers/{cid_a}").data.decode("utf-8")

    # Edit offer (rename & change % to 50%) -> old bill keeps 'Star Birthday 25%' and ₹75.00!
    post_with_csrf(
        owner_c,
        f"/offers/{oid}/edit",
        {
            "name": "Renamed Birthday 50%",
            "offer_type": "percent",
            "value": "50",
            "product_id": str(pid),
            "event_label": "Updated Label",
            "is_birthday": "1",
            "is_active": "1",
            "start_date": today_iso,
            "end_date": today_iso,
        },
        page=f"/offers/{oid}/edit",
        follow_redirects=True,
    )
    con = sqlite3.connect(app.config["DB"])
    latest_bill_id = con.execute("SELECT MAX(id) FROM bills").fetchone()[0]
    edited_name = con.execute("SELECT name FROM offers WHERE id=?", (oid,)).fetchone()[0]
    con.close()
    assert edited_name == "Renamed Birthday 50%"
    old_bill_html = owner_c.get(f"/bills/{latest_bill_id}").data.decode("utf-8")
    assert "Star Birthday 25%" in old_bill_html
    assert "₹75.00" in old_bill_html
    assert "Renamed Birthday 50%" not in old_bill_html


def test_part3_menu_groups_combos_pnl_and_atomic_race(auth_client):
    import threading

    owner_c, app = auth_client
    today_iso = date.today().isoformat()

    # Add products in distinct menu groups
    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Veg Puff", "cost": "10", "price": "20", "stock": "10", "dietary_type": "eggless", "menu_group": "for_1"},
    )
    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Choco Pastry", "cost": "28", "price": "55", "stock": "5", "dietary_type": "egg", "menu_group": "for_2"},
    )
    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Party Box Mini", "cost": "120", "price": "220", "stock": "4", "dietary_type": "eggless", "menu_group": "parties"},
    )
    con = sqlite3.connect(app.config["DB"])
    puff_id = con.execute("SELECT id FROM products WHERE name='Veg Puff'").fetchone()[0]
    pastry_id = con.execute("SELECT id FROM products WHERE name='Choco Pastry'").fetchone()[0]
    con.close()

    # Storefront occasion filtering works
    f1_html = app.test_client().get("/shop?group=for_1").data.decode("utf-8")
    assert "Veg Puff" in f1_html and "Party Box Mini" not in f1_html
    parties_html = app.test_client().get("/shop?group=parties").data.decode("utf-8")
    assert "Party Box Mini" in parties_html and "Veg Puff" not in parties_html

    # Reject combo with only 1 product (even if repeated twice!)
    bad_same = post_with_csrf(
        owner_c,
        "/admin/combos",
        {
            "name": "Fake Single Combo",
            "menu_group": "for_2",
            "combo_price": "30",
            "item_pid": [str(puff_id), str(puff_id)],
            "item_qty": ["1", "2"],
        },
        page="/admin/combos",
        follow_redirects=True,
    )
    assert b"at least 2 different products" in bad_same.data

    # Create valid combo: 2x Veg Puff + 1x Choco Pastry (regular ₹95, cost ₹48, combo price ₹80 -> Save ₹15)
    ok_combo = post_with_csrf(
        owner_c,
        "/admin/combos",
        {
            "name": "Evening Tea Pair",
            "description": "Warm snacks to share",
            "menu_group": "for_2",
            "combo_price": "80",
            "item_pid": [str(puff_id), str(pastry_id)],
            "item_qty": ["2", "1"],
        },
        page="/admin/combos",
        follow_redirects=True,
    )
    ok_html = ok_combo.data.decode("utf-8")
    assert "Created combo &#39;Evening Tea Pair&#39;" in ok_html or "Created combo 'Evening Tea Pair'" in ok_html
    assert "Save ₹15.00" in ok_html

    # Below-cost warning triggered when combo_price (₹30) < component cost (₹48)
    bc_combo = post_with_csrf(
        owner_c,
        "/admin/combos",
        {
            "name": "Loss Combo",
            "menu_group": "house_parties",
            "combo_price": "30",
            "item_pid": [str(puff_id), str(pastry_id)],
            "item_qty": ["2", "1"],
        },
        page="/admin/combos",
        follow_redirects=True,
    )
    assert b"Below-cost warning" in bc_combo.data

    con = sqlite3.connect(app.config["DB"])
    combo_id = con.execute("SELECT id FROM combos WHERE name='Evening Tea Pair'").fetchone()[0]
    loss_id = con.execute("SELECT id FROM combos WHERE name='Loss Combo'").fetchone()[0]
    con.close()
    # Delete the loss combo so storefront stays clean
    post_with_csrf(owner_c, f"/admin/combos/{loss_id}/delete", {}, page="/admin/combos")

    # Public /shop shows combo price, savings, dietary label ('Contains Egg' since pastry has egg), ZERO cost!
    shop_for2 = app.test_client().get("/shop?group=for_2").data.decode("utf-8")
    assert "Evening Tea Pair" in shop_for2
    assert "₹80.00" in shop_for2
    assert "Save ₹15.00" in shop_for2
    assert "Contains Egg" in shop_for2
    assert "₹48.00" not in shop_for2  # cost hidden!
    assert "₹28.00" not in shop_for2

    # Add a 10% offer on Veg Puff -> must apply ONLY to standalone Puff, NOT stack onto combo!
    post_with_csrf(
        owner_c,
        "/offers",
        {
            "action": "add",
            "name": "Puff 10%",
            "offer_type": "percent",
            "value": "10",
            "product_id": str(puff_id),
            "start_date": today_iso,
            "end_date": today_iso,
        },
        page="/offers",
    )

    # Customer registers, adds 1 standalone Veg Puff + 1 Evening Tea Pair combo
    cust = app.test_client()
    cust.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cust, "/customer/register"),
            "name": "Combo Buyer",
            "email": "combo@example.com",
            "phone": "9333300001",
            "password": "password123",
            "confirm_password": "password123",
        },
    )
    # RBAC: customer cannot open or mutate /admin/combos
    assert cust.get("/admin/combos").status_code == 302
    assert cust.post(
        f"/admin/combos/{combo_id}/delete",
        data={"csrf_token": get_csrf(cust, "/shop")},
    ).status_code == 403

    cust.post(
        "/cart/add",
        data={"csrf_token": get_csrf(cust, "/shop"), "product_id": str(puff_id), "qty": "1"},
    )
    cust.post(
        "/cart/combo/add",
        data={"csrf_token": get_csrf(cust, "/shop"), "combo_id": str(combo_id), "qty": "1"},
    )
    cart_html = cust.get("/cart").data.decode("utf-8")
    assert "Evening Tea Pair" in cart_html
    assert "Combo saving: −₹15.00" in cart_html

    # Checkout:
    # Standalone Puff = ₹20 - 10% offer (₹2) = ₹18.00
    # Combo = ₹95 - ₹15 combo saving = ₹80.00 (NO extra 10% Puff offer stacked!)
    # Taxable = ₹98.00, GST 5% = ₹4.90 + ₹5.00 platform fee (pickup) = ₹107.90
    order_resp = cust.post(
        "/checkout",
        data={
            "csrf_token": get_csrf(cust, "/checkout"),
            "idempotency_key": "part3-combo-order-1",
            "fulfillment_type": "pickup",
            "payment_method": "cash_on_pickup",
        },
        follow_redirects=True,
    )
    order_html = order_resp.data.decode("utf-8")
    assert "₹107.90" in order_html
    assert "Combo: Evening Tea Pair" in order_html

    # Verify COMBINED stock deducted: Puff 10 - (1 + 2) = 7; Pastry 5 - 1 = 4
    con = sqlite3.connect(app.config["DB"])
    puff_stock, pastry_stock = (
        con.execute("SELECT stock FROM products WHERE id=?", (puff_id,)).fetchone()[0],
        con.execute("SELECT stock FROM products WHERE id=?", (pastry_id,)).fetchone()[0],
    )
    bill_id = con.execute("SELECT id FROM bills WHERE idempotency_key='part3-combo-order-1'").fetchone()[0]
    con.close()
    assert puff_stock == 7
    assert pastry_stock == 4

    # Verify exact P&L: Sales = ₹98.00, Cost = (3×10 + 1×28) = ₹58.00, Profit = ₹40.00
    rep_html = owner_c.get(f"/reports?day={today_iso}").data.decode("utf-8")
    assert "₹98.00" in rep_html
    assert "₹58.00" in rep_html
    assert "Profit ₹40.00" in rep_html

    # Download receipt shows Combo tag and hides cost/profit
    dl_html = cust.get(f"/my-orders/{bill_id}/download").data.decode("utf-8")
    assert "Combo: Evening Tea Pair" in dl_html
    assert "₹107.90" in dl_html
    assert "₹28.00" not in dl_html and "Profit" not in dl_html

    # Edit combo name & price -> old bill stays completely unchanged!
    post_with_csrf(
        owner_c,
        f"/admin/combos/{combo_id}/edit",
        {
            "name": "Renamed Combo",
            "menu_group": "parties",
            "combo_price": "99",
            "is_active": "1",
            "item_pid": [str(puff_id), str(pastry_id)],
            "item_qty": ["2", "1"],
        },
        page=f"/admin/combos/{combo_id}/edit",
    )
    assert "Evening Tea Pair" in owner_c.get(f"/bills/{bill_id}").data.decode("utf-8")
    assert "Renamed Combo" not in owner_c.get(f"/bills/{bill_id}").data.decode("utf-8")

    # Cancel order -> restores ALL 3 Puffs & 1 Pastry cleanly (7->10, 4->5)!
    post_with_csrf(
        owner_c,
        f"/admin/orders/{bill_id}/status",
        {"new_status": "cancelled"},
        page="/admin/orders",
    )
    con = sqlite3.connect(app.config["DB"])
    assert con.execute("SELECT stock FROM products WHERE id=?", (puff_id,)).fetchone()[0] == 10
    assert con.execute("SELECT stock FROM products WHERE id=?", (pastry_id,)).fetchone()[0] == 5
    # Drop pastry stock to EXACTLY 1 for single-item vs combo atomic race test!
    with con:
        con.execute("UPDATE products SET stock = 1 WHERE id=?", (pastry_id,))
    con.close()

    # Race test: Buyer 1 buys single Choco Pastry (qty 1), Buyer 2 buys combo containing 1x Choco Pastry!
    b1 = app.test_client()
    b2 = app.test_client()
    for client, name, email, phone in (
        (b1, "Race Single", "rs@example.com", "9111100001"),
        (b2, "Race Combo", "rc@example.com", "9111100002"),
    ):
        client.post(
            "/customer/register",
            data={
                "csrf_token": get_csrf(client, "/customer/register"),
                "name": name,
                "email": email,
                "phone": phone,
                "password": "password123",
                "confirm_password": "password123",
            },
        )
    b1.post("/cart/add", data={"csrf_token": get_csrf(b1, "/shop"), "product_id": str(pastry_id), "qty": "1"})
    b2.post("/cart/combo/add", data={"csrf_token": get_csrf(b2, "/shop"), "combo_id": str(combo_id), "qty": "1"})

    csrf1 = get_csrf(b1, "/checkout")
    csrf2 = get_csrf(b2, "/checkout")
    barrier = threading.Barrier(2)
    outcomes = []

    def place(cli, tok, key):
        barrier.wait()
        r = cli.post(
            "/checkout",
            data={
                "csrf_token": tok,
                "idempotency_key": key,
                "fulfillment_type": "pickup",
                "payment_method": "cash_on_pickup",
            },
            follow_redirects=True,
        )
        outcomes.append(r.data.decode("utf-8"))

    t1 = threading.Thread(target=place, args=(b1, csrf1, "race-sc-1"))
    t2 = threading.Thread(target=place, args=(b2, csrf2, "race-sc-2"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    won = sum("placed! Please pay cash on pickup." in h for h in outcomes)
    lost = sum("only has 0 left in stock" in h for h in outcomes)
    assert won == 1, f"Expected exactly 1 winner, got {won}"
    assert lost == 1, f"Expected exactly 1 out-of-stock, got {lost}"

    con = sqlite3.connect(app.config["DB"])
    final_pastry = con.execute("SELECT stock FROM products WHERE id=?", (pastry_id,)).fetchone()[0]
    con.close()
    assert final_pastry == 0


def test_part4_separate_bulk_menu_seed_and_approval_gate(tmp_path, monkeypatch):
    import payments
    from seed import seed_sample_bulk_menu

    db_path = str(tmp_path / "bulk_test.db")
    seed_database(db_path)
    bres1 = seed_sample_bulk_menu(db_path)
    assert bres1["skipped"] is False
    assert bres1["bulk_options"] == 10
    # Idempotent second call
    assert seed_sample_bulk_menu(db_path)["skipped"] is True

    app = create_app()
    app.config["TESTING"] = True
    app.config["DB"] = db_path
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_bulkkey")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "bulk_test_secret")

    owner = app.test_client()
    owner.post(
        "/setup",
        data={
            "csrf_token": get_csrf(owner, "/setup"),
            "username": "owner",
            "password": "password123",
            "confirm_password": "password123",
        },
    )

    # Strict separation: bulk options appear on /bulk-orders, NEVER on regular /shop!
    guest = app.test_client()
    shop_html = guest.get("/shop").data.decode("utf-8")
    bulk_html = guest.get("/bulk-orders").data.decode("utf-8")
    assert "Grand Event All-in-One Pack" in bulk_html
    assert "Grand Event All-in-One Pack" not in shop_html
    assert "Office Tea Break Combo" in bulk_html
    assert "Office Tea Break Combo" not in shop_html
    # Zero cost/profit leakage on public /bulk-orders
    assert "Total Cost" not in bulk_html and "Profit" not in bulk_html

    # Register a customer
    cust = app.test_client()
    cust.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cust, "/customer/register"),
            "name": "Event Host",
            "email": "host@example.com",
            "phone": "9444400001",
            "password": "password123",
            "confirm_password": "password123",
        },
    )
    # Customer blocked from /admin/bulk
    assert cust.get("/admin/bulk").status_code == 302
    assert cust.post(
        "/admin/bulk/orders/1/accept",
        data={"csrf_token": get_csrf(cust, "/bulk-orders")},
    ).status_code == 403

    con = sqlite3.connect(db_path)
    office_id = con.execute("SELECT id FROM combos WHERE name='Office Tea Break Combo'").fetchone()[0]
    puff_before = con.execute("SELECT stock FROM products WHERE name='Veg Puff'").fetchone()[0]
    bun_before = con.execute("SELECT stock FROM products WHERE name='Masala Bun'").fetchone()[0]
    con.close()

    today = date.today()
    # Reject qty below min_qty (20)
    bad_qty = cust.post(
        "/bulk-orders/request",
        data={
            "csrf_token": get_csrf(cust, "/bulk-orders"),
            "combo_id": str(office_id),
            "qty": "5",
            "preferred_date": (today + timedelta(days=2)).isoformat(),
            "fulfillment_type": "delivery",
            "payment_method": "razorpay",
            "delivery_phone": "9444400001",
            "delivery_address": "22 Event Hall Road, Vizag",
        },
        follow_redirects=True,
    )
    assert b"Minimum order quantity" in bad_qty.data

    # Reject preferred_date violating 24h notice period (today)
    bad_date = cust.post(
        "/bulk-orders/request",
        data={
            "csrf_token": get_csrf(cust, "/bulk-orders"),
            "combo_id": str(office_id),
            "qty": "20",
            "preferred_date": today.isoformat(),
            "fulfillment_type": "delivery",
            "payment_method": "razorpay",
            "delivery_phone": "9444400001",
            "delivery_address": "22 Event Hall Road, Vizag",
        },
        follow_redirects=True,
    )
    assert b"requires at least 24 hours notice" in bad_date.data

    # Valid bulk request (20 packs of Office Tea Break Combo: ₹34 each = ₹680 + 5% GST = ₹714.00)
    req_resp = cust.post(
        "/bulk-orders/request",
        data={
            "csrf_token": get_csrf(cust, "/bulk-orders"),
            "idempotency_key": "bulk-req-1",
            "combo_id": str(office_id),
            "qty": "20",
            "preferred_date": (today + timedelta(days=2)).isoformat(),
            "fulfillment_type": "delivery",
            "payment_method": "razorpay",
            "delivery_phone": "9444400001",
            "delivery_address": "22 Event Hall Road, Vizag",
            "order_notes": "Pack warm before 4 PM",
        },
        follow_redirects=True,
    )
    req_html = req_resp.data.decode("utf-8")
    assert "Awaiting owner approval" in req_html
    assert "Pay with Razorpay" not in req_html
    assert "₹714.00" in req_html

    con = sqlite3.connect(db_path)
    req_id = con.execute("SELECT id FROM bills WHERE idempotency_key='bulk-req-1'").fetchone()[0]
    # Stock MUST NOT be deducted while awaiting approval!
    assert con.execute("SELECT stock FROM products WHERE name='Veg Puff'").fetchone()[0] == puff_before
    assert con.execute("SELECT stock FROM products WHERE name='Masala Bun'").fetchone()[0] == bun_before
    con.close()

    # Server MUST block Razorpay order & verify while awaiting approval!
    csrf_c = get_csrf(cust, f"/my-orders/{req_id}")
    blk_ord = cust.post(f"/my-orders/{req_id}/razorpay/order", headers={"X-CSRF-Token": csrf_c})
    assert blk_ord.status_code == 400
    assert b"Owner must accept this bulk order before payment" in blk_ord.data
    blk_ver = cust.post(
        f"/my-orders/{req_id}/razorpay/verify",
        headers={"X-CSRF-Token": csrf_c},
        json={"razorpay_order_id": "x", "razorpay_payment_id": "y", "razorpay_signature": "z"},
    )
    assert blk_ver.status_code == 400

    # Pending bulk request MUST NOT count in reports or customer order count!
    assert "Event Host" not in owner.get(f"/reports?day={today.isoformat()}").data.decode("utf-8")
    con = sqlite3.connect(db_path)
    # Seeded Veg Puff stock is 32, Masala Bun is 28 -> plenty for 20 of each!
    con.close()

    # Owner ACCEPTS the bulk request -> deducts 20 Veg Puff + 20 Masala Bun atomically & unlocks payment!
    acc_resp = post_with_csrf(
        owner, f"/admin/bulk/orders/{req_id}/accept", {}, page="/admin/bulk", follow_redirects=True
    )
    assert b"accepted! Stock deducted and customer payment is now unlocked" in acc_resp.data

    con = sqlite3.connect(db_path)
    assert con.execute("SELECT stock FROM products WHERE name='Veg Puff'").fetchone()[0] == puff_before - 20
    assert con.execute("SELECT stock FROM products WHERE name='Masala Bun'").fetchone()[0] == bun_before - 20
    con.close()

    # Now customer sees Razorpay payment button on /my-orders/<req_id>!
    detail_after = cust.get(f"/my-orders/{req_id}").data.decode("utf-8")
    assert "Pay with Razorpay (Test Mode)" in detail_after
    assert "Accepted by the bakery!" in detail_after

    # Mock Razorpay order creation -> now returns 200 with exact 71400 paise!
    monkeypatch.setattr(
        payments,
        "create_razorpay_order",
        lambda amount_paise, receipt, notes=None: (True, {"id": "order_bulk_ok", "amount": amount_paise}),
    )
    ok_rzp = cust.post(f"/my-orders/{req_id}/razorpay/order", headers={"X-CSRF-Token": csrf_c})
    assert ok_rzp.status_code == 200
    assert ok_rzp.get_json()["amount"] == 71400

    # Reject flow test: submit 2nd pending request, owner REJECTS -> NO stock changed!
    con = sqlite3.connect(db_path)
    p_now = con.execute("SELECT stock FROM products WHERE name='Veg Puff'").fetchone()[0]
    b_now = con.execute("SELECT stock FROM products WHERE name='Masala Bun'").fetchone()[0]
    con.close()
    cust.post(
        "/bulk-orders/request",
        data={
            "csrf_token": get_csrf(cust, "/bulk-orders"),
            "idempotency_key": "bulk-req-2",
            "combo_id": str(office_id),
            "qty": "20",
            "preferred_date": (today + timedelta(days=3)).isoformat(),
            "fulfillment_type": "pickup",
            "payment_method": "cash_on_pickup",
            "delivery_phone": "9444400001",
        },
    )
    con = sqlite3.connect(db_path)
    req2_id = con.execute("SELECT id FROM bills WHERE idempotency_key='bulk-req-2'").fetchone()[0]
    con.close()
    rej = post_with_csrf(
        owner, f"/admin/bulk/orders/{req2_id}/reject", {"reason": "Oven booked"}, page="/admin/bulk", follow_redirects=True
    )
    assert b"No stock was deducted" in rej.data
    con = sqlite3.connect(db_path)
    assert con.execute("SELECT stock FROM products WHERE name='Veg Puff'").fetchone()[0] == p_now
    assert con.execute("SELECT stock FROM products WHERE name='Masala Bun'").fetchone()[0] == b_now
    con.close()


def test_public_home_events_and_role_nav_links(auth_client):
    owner_c, app = auth_client
    today_iso = date.today().isoformat()

    # Seed one product (cost ₹45, price ₹110), one festival offer, one private customer
    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Festive Laddu Box", "cost": "45", "price": "110", "stock": "10", "dietary_type": "eggless"},
    )
    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Festive Laddu Box'").fetchone()[0]
    con.close()
    post_with_csrf(
        owner_c,
        "/offers",
        {
            "action": "add",
            "name": "Festival 15% Off",
            "offer_type": "percent",
            "value": "15",
            "product_id": str(pid),
            "start_date": today_iso,
            "end_date": today_iso,
        },
        page="/offers",
    )
    post_with_csrf(
        owner_c,
        "/customers",
        {"name": "Private VIP Name", "phone": "9888877777"},
        page="/customers",
    )

    # 1) VISITOR sees public Home (/) with all 4 main cards and ZERO owner links / secrets
    visitor = app.test_client()
    home_resp = visitor.get("/")
    assert home_resp.status_code == 200
    home_html = home_resp.data.decode("utf-8")
    for link in ("/shop", "/bulk-orders", "/events", "/login"):
        assert link in home_html, f"Missing {link} on public home page"
    assert "127.0.0.1" not in home_html and "localhost" not in home_html
    assert "Reports" not in home_html and "Private VIP Name" not in home_html

    # 2) Public /events page leaks ZERO cost, profit, below-cost warnings, or customer PII
    ev_resp = visitor.get("/events")
    assert ev_resp.status_code == 200
    ev_html = ev_resp.data.decode("utf-8")
    assert "Festival 15% Off" in ev_html
    assert "Star Membership" in ev_html
    assert "Private VIP Name" not in ev_html and "9888877777" not in ev_html
    assert "₹45.00" not in ev_html and "Profit" not in ev_html and "Below-cost" not in ev_html
    assert "Home" in ev_html

    # 3) Visitor visiting /billing redirects to /login?next=/billing (never 403)
    b_redir = visitor.get("/billing")
    assert b_redir.status_code == 302
    assert "/login?next=/billing" in b_redir.headers["Location"]

    # 4) Customer sees Home, Menu, Bulk Orders, Events & Offers, My Orders, My Account — NO owner nav links
    cust = app.test_client()
    cust.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cust, "/customer/register"),
            "name": "Nav Checker",
            "email": "navcheck@example.com",
            "phone": "9000011223",
            "password": "password123",
            "confirm_password": "password123",
        },
    )
    cust_home = cust.get("/").data.decode("utf-8")
    assert "My Account" in cust_home and "Owner navigation" not in cust_home
    assert "Reports" not in cust_home and "127.0.0.1" not in cust_home
    assert cust.get("/billing").status_code == 302

    # 5) Owner sees Home + Owner panel links on / and /billing
    own_home = owner_c.get("/").data.decode("utf-8")
    assert "Owner Panel" in own_home and "Billing" in own_home and "Home" in own_home
    assert "127.0.0.1" not in own_home
    assert owner_c.get("/billing").status_code == 200


def test_stage1_customer_eye_toggle_and_reduced_motion_css(client):
    c, _app = client
    # Customer sign-in has eye toggle
    login_html = c.get("/login").data.decode("utf-8")
    assert 'id="sl-pw-toggle"' in login_html
    assert 'aria-label="Show password"' in login_html

    # Customer sign-up has eye toggles on BOTH password and confirm password
    reg_html = c.get("/customer/register").data.decode("utf-8")
    assert 'data-pw-toggle="reg-password"' in reg_html
    assert 'data-pw-toggle="reg-confirm-password"' in reg_html
    assert 'onclick=' not in reg_html
    assert "/static/customer.css" in reg_html

    # Animations CSS loads cleanly and strictly respects prefers-reduced-motion
    css_resp = c.get("/static/customer.css")
    assert css_resp.status_code == 200
    css = css_resp.data.decode("utf-8")
    assert "sbFadeUp" in css
    assert "sbCardIn" in css
    assert "sbCartPop" in css
    assert "prefers-reduced-motion: reduce" in css


def test_stage2_photos_descriptions_reminders_and_wishlist(auth_client):
    import io

    owner_c, app = auth_client

    # Reject fake image (txt renamed to .jpg -> magic bytes check fails!)
    bad_img = post_with_csrf(
        owner_c,
        "/products",
        {
            "name": "Fake Photo Bun",
            "cost": "10",
            "price": "20",
            "stock": "0",
            "image": (io.BytesIO(b"not really an image"), "fake.jpg"),
        },
        page="/products",
        follow_redirects=True,
    )
    assert b"do not match a valid JPG, PNG, or WebP" in bad_img.data

    # Valid minimal PNG upload + description + stock=0 (Out of stock)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    ok_add = post_with_csrf(
        owner_c,
        "/products",
        {
            "name": "Photo Croissant",
            "cost": "20",
            "price": "45",
            "stock": "0",
            "dietary_type": "egg",
            "description": "Flaky butter pastry baked every morning",
            "image": (io.BytesIO(png_bytes), "croissant.png"),
        },
        page="/products",
        follow_redirects=True,
    )
    assert b"Added Photo Croissant" in ok_add.data

    # Also add a product WITHOUT a photo -> should render clearly labelled placeholder
    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Plain Bun", "cost": "5", "price": "15", "stock": "5", "description": "Soft milk bun"},
        page="/products",
    )

    con = sqlite3.connect(app.config["DB"])
    crois_id, img_name = con.execute(
        "SELECT id, image_path FROM products WHERE name='Photo Croissant'"
    ).fetchone()
    bun_id = con.execute("SELECT id FROM products WHERE name='Plain Bun'").fetchone()[0]
    con.close()
    assert img_name and img_name.endswith(".png") and "croissant" not in img_name

    # Serving uploaded image works with nosniff; path traversal blocked (404)
    img_resp = owner_c.get(f"/uploads/products/{img_name}")
    assert img_resp.status_code == 200
    assert img_resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert owner_c.get("/uploads/products/../../app.py").status_code == 404

    # Public /shop shows photo, description, Out of stock + disabled button, and placeholder for Plain Bun
    guest_shop = app.test_client().get("/shop").data.decode("utf-8")
    assert f"/uploads/products/{img_name}" in guest_shop
    assert "Flaky butter pastry baked every morning" in guest_shop
    assert "Photo placeholder" in guest_shop
    assert "Out of stock" in guest_shop
    assert "Remind me" in guest_shop

    # Register Customer A and Customer B (test wishlist isolation & one-time reminder!)
    ca = app.test_client()
    cb = app.test_client()
    for cli, name, email, phone in (
        (ca, "Wish Alice", "wa@example.com", "9111122221"),
        (cb, "Wish Bob", "wb@example.com", "9111122222"),
    ):
        cli.post(
            "/customer/register",
            data={
                "csrf_token": get_csrf(cli, "/customer/register"),
                "name": name,
                "email": email,
                "phone": phone,
                "password": "password123",
                "confirm_password": "password123",
            },
        )

    # Alice saves Photo Croissant to wishlist; Bob must NOT see it on his /wishlist!
    ca.post(
        f"/wishlist/toggle/{crois_id}",
        data={"csrf_token": get_csrf(ca, "/shop"), "next": "/shop"},
        follow_redirects=True,
    )
    assert "Photo Croissant" in ca.get("/wishlist").data.decode("utf-8")
    assert "Photo Croissant" not in cb.get("/wishlist").data.decode("utf-8")

    # Alice sets Remind me on out-of-stock Photo Croissant (duplicate request deduplicated)
    r_rem1 = ca.post(
        f"/products/{crois_id}/remind",
        data={"csrf_token": get_csrf(ca, "/shop"), "next": "/shop"},
        follow_redirects=True,
    )
    assert b"notify you in the app once" in r_rem1.data
    r_rem2 = ca.post(
        f"/products/{crois_id}/remind",
        data={"csrf_token": get_csrf(ca, "/shop"), "next": "/shop"},
        follow_redirects=True,
    )
    assert b"already have a restock reminder" in r_rem2.data

    # Owner restocks 0 -> 5 -> sends ONE notification to Alice (and zero to Bob!)
    post_with_csrf(owner_c, f"/products/{crois_id}/restock", {"qty": "5"}, page="/products")
    # Restock AGAIN (5 -> 10) -> must NOT send a duplicate alert!
    post_with_csrf(owner_c, f"/products/{crois_id}/restock", {"qty": "5"}, page="/products")

    con = sqlite3.connect(app.config["DB"])
    notif_count = con.execute("SELECT COUNT(*) FROM customer_notifications").fetchone()[0]
    con.close()
    assert notif_count == 1

    # Alice sees alert on /shop and /customer/account; dismissing clears it
    alice_shop = ca.get("/shop").data.decode("utf-8")
    assert "Restock Alerts (1)" in alice_shop
    assert "Photo Croissant" in alice_shop and "back in stock" in alice_shop
    assert "Restock Alerts" not in cb.get("/shop").data.decode("utf-8")

    ca.post(
        "/notifications/read",
        data={"csrf_token": get_csrf(ca, "/customer/account"), "next": "/customer/account"},
    )
    assert "Restock Alerts" not in ca.get("/customer/account").data.decode("utf-8")

    # Remove from wishlist toggles cleanly
    ca.post(
        f"/wishlist/toggle/{crois_id}",
        data={"csrf_token": get_csrf(ca, "/wishlist"), "next": "/wishlist"},
    )
    wl_after = ca.get("/wishlist").data.decode("utf-8")
    assert "Your wishlist is empty" in wl_after
    assert "Removed" in wl_after
    assert bun_id > 0


def test_stage3_cart_api_stepper_and_floating_bar(auth_client):
    owner_c, app = auth_client
    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Crispy Puff", "cost": "10", "price": "25", "stock": "3", "dietary_type": "eggless"},
    )
    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Crispy Puff'").fetchone()[0]
    con.close()

    # Owner blocked from customer cart API (403)
    owner_csrf = get_csrf(owner_c, "/products")
    assert owner_c.post(
        "/cart/api/set",
        headers={"X-CSRF-Token": owner_csrf},
        json={"product_id": pid, "qty": 1},
    ).status_code == 403

    guest = app.test_client()
    csrf = get_csrf(guest, "/shop")
    # Initial shop shows floating '+' button and hidden floating cart bar
    shop_0 = guest.get("/shop").data.decode("utf-8")
    assert f'data-cart-add="{pid}"' in shop_0
    assert 'id="floating-cart-bar"' in shop_0
    assert "is-hidden" in shop_0

    # Add qty 1 -> returns ok, qty=1, cart_count=1, thumbs populated, zero cost leakage
    r1 = guest.post(
        "/cart/api/set",
        headers={"X-CSRF-Token": csrf},
        json={"product_id": pid, "qty": 1},
    )
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1["ok"] is True and d1["qty"] == 1 and d1["cart_count"] == 1
    assert "cost" not in str(d1)
    assert d1["thumbs"][0]["name"] == "Crispy Puff"

    # Reloading /shop renders '− 1 +' stepper AND visible floating bottom CART bar!
    shop_1 = guest.get("/shop").data.decode("utf-8")
    assert "fab-stepper" in shop_1
    assert f'data-cart-qty="{pid}"' in shop_1
    assert "1 ITEM" in shop_1

    # Trying qty 99 clamps to live stock (3) with warning
    r_max = guest.post(
        "/cart/api/set",
        headers={"X-CSRF-Token": csrf},
        json={"product_id": pid, "qty": 99},
    )
    dm = r_max.get_json()
    assert dm["ok"] is True and dm["qty"] == 3 and dm["warning"] is not None

    # Setting qty 0 removes from cart cleanly
    r0 = guest.post(
        "/cart/api/set",
        headers={"X-CSRF-Token": csrf},
        json={"product_id": pid, "qty": 0},
    )
    assert r0.get_json()["cart_count"] == 0


def test_stage4_preorders_and_customer_cancellation(auth_client):
    from datetime import datetime, timedelta
    owner_c, app = auth_client
    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Event Truffle Cake", "cost": "200", "price": "500", "stock": "2", "dietary_type": "eggless"},
    )
    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Event Truffle Cake'").fetchone()[0]
    con.close()

    # Owner sets preorder_notice_hours = 48 in /settings
    post_with_csrf(
        owner_c,
        "/settings",
        {
            "form_kind": "loyalty",
            "category_window_days": "90",
            "star_min_orders": "10",
            "star_min_spend": "5000",
            "regular_min_orders": "4",
            "bulk_min_items": "25",
            "star_plan_price": "499",
            "star_plan_days": "365",
            "preorder_notice_hours": "48",
        },
        page="/settings",
    )

    # Register two customers
    ca = app.test_client()
    ca.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(ca, "/customer/register"),
            "name": "Priya Event",
            "email": "priya.event@example.com",
            "phone": "9888811111",
            "password": "eventpass123",
            "confirm_password": "eventpass123",
        },
    )
    cb = app.test_client()
    cb.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cb, "/customer/register"),
            "name": "Other Buyer",
            "email": "other.event@example.com",
            "phone": "9888822222",
            "password": "eventpass456",
            "confirm_password": "eventpass456",
        },
    )

    # Put all 2 cakes in Priya's cart
    post_with_csrf(ca, "/cart/add", {"product_id": str(pid), "qty": "2"}, page="/shop")

    # 1) Too-soon pre-order (12 hours ahead < 48 hours notice) MUST be rejected
    soon_str = (datetime.now() + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M")
    r_soon = post_with_csrf(
        ca,
        "/checkout",
        {
            "fulfillment_type": "pickup",
            "payment_method": "cash_on_pickup",
            "delivery_phone": "9888811111",
            "is_preorder": "1",
            "scheduled_for": soon_str,
        },
        page="/checkout",
    )
    assert b"at least 48 hours" in r_soon.data
    con = sqlite3.connect(app.config["DB"])
    assert con.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()[0] == 2
    con.close()

    # 2) Valid pre-order (72 hours ahead) succeeds
    later_str = (datetime.now() + timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M")
    r_ok = post_with_csrf(
        ca,
        "/checkout",
        {
            "fulfillment_type": "pickup",
            "payment_method": "cash_on_pickup",
            "delivery_phone": "9888811111",
            "is_preorder": "1",
            "scheduled_for": later_str,
        },
        page="/checkout",
        follow_redirects=True,
    )
    ok_html = r_ok.data.decode("utf-8")
    assert "Event Pre-Order" in ok_html
    assert later_str.replace("T", " ") in ok_html
    assert "Cancel Order" in ok_html

    con = sqlite3.connect(app.config["DB"])
    bill_id, is_pre, sched = con.execute(
        "SELECT id, is_preorder, scheduled_for FROM bills ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert is_pre == 1 and sched == later_str
    assert con.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()[0] == 0
    con.close()

    # Check my_orders, download bill, and admin_orders display pre-order info
    assert "Pre-order" in ca.get("/my-orders").data.decode("utf-8")
    assert "Event Pre-Order For" in ca.get(f"/my-orders/{bill_id}/download").data.decode("utf-8")
    assert "Pre-order" in owner_c.get("/admin/orders").data.decode("utf-8")

    # Other customer cannot cancel Priya's order (404); owner blocked (403)
    assert cb.post(
        f"/my-orders/{bill_id}/cancel",
        data={"csrf_token": get_csrf(cb, "/shop")},
    ).status_code == 404
    assert owner_c.post(
        f"/my-orders/{bill_id}/cancel",
        data={"csrf_token": get_csrf(owner_c, "/admin/orders")},
    ).status_code == 403

    # Priya cancels while 'new' -> stock restored from 0 -> 2 ONCE
    c_resp = post_with_csrf(
        ca,
        f"/my-orders/{bill_id}/cancel",
        {"reason": "Date postponed"},
        page=f"/my-orders/{bill_id}",
        follow_redirects=True,
    )
    assert b"cancelled" in c_resp.data.lower()
    con = sqlite3.connect(app.config["DB"])
    st, ord_st, c_by, stock_after = con.execute(
        "SELECT b.status, b.order_status, b.cancelled_by, p.stock FROM bills b, products p WHERE b.id=? AND p.id=?",
        (bill_id, pid),
    ).fetchone()
    con.close()
    assert (st, ord_st, c_by, stock_after) == ("voided", "cancelled", "customer", 2)

    # Double-cancelling does NOT double-restore stock
    post_with_csrf(ca, f"/my-orders/{bill_id}/cancel", {}, page=f"/my-orders/{bill_id}")
    con = sqlite3.connect(app.config["DB"])
    assert con.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()[0] == 2
    con.close()

    # 3) Paid order cancelled while 'new' records refund_due_amount & refund_status='pending'
    post_with_csrf(ca, "/cart/add", {"product_id": str(pid), "qty": "1"}, page="/shop")
    post_with_csrf(
        ca,
        "/checkout",
        {
            "fulfillment_type": "pickup",
            "payment_method": "cash_on_pickup",
            "delivery_phone": "9888811111",
        },
        page="/checkout",
    )
    con = sqlite3.connect(app.config["DB"])
    paid_id, paid_total = con.execute("SELECT id, total FROM bills ORDER BY id DESC LIMIT 1").fetchone()
    with con:
        con.execute("UPDATE bills SET payment_method='razorpay', payment_status='paid' WHERE id=?", (paid_id,))
    con.close()

    p_cancel = post_with_csrf(
        ca,
        f"/my-orders/{paid_id}/cancel",
        {"reason": "Change of plan"},
        page=f"/my-orders/{paid_id}",
        follow_redirects=True,
    )
    p_html = p_cancel.data.decode("utf-8")
    assert "Refund Pending" in p_html
    assert "manually" in p_html.lower()
    con = sqlite3.connect(app.config["DB"])
    rdue, rstat = con.execute(
        "SELECT refund_due_amount, refund_status FROM bills WHERE id=?", (paid_id,)
    ).fetchone()
    con.close()
    assert abs(rdue - paid_total) < 0.01 and rstat == "pending"

    # Owner marks refund done
    assert "Mark Refund Done" in owner_c.get("/admin/orders").data.decode("utf-8")
    post_with_csrf(
        owner_c,
        f"/admin/orders/{paid_id}/refund-done",
        {"next": "/admin/orders"},
        page="/admin/orders",
    )
    con = sqlite3.connect(app.config["DB"])
    rstat2, pstat2, rcomp = con.execute(
        "SELECT refund_status, payment_status, refund_completed_at FROM bills WHERE id=?", (paid_id,)
    ).fetchone()
    con.close()
    assert (rstat2, pstat2) == ("completed", "refunded") and rcomp is not None

    # 4) Once preparation starts ('preparing'), customer cancellation MUST be blocked
    post_with_csrf(ca, "/cart/add", {"product_id": str(pid), "qty": "1"}, page="/shop")
    post_with_csrf(
        ca,
        "/checkout",
        {
            "fulfillment_type": "pickup",
            "payment_method": "cash_on_pickup",
            "delivery_phone": "9888811111",
        },
        page="/checkout",
    )
    con = sqlite3.connect(app.config["DB"])
    prep_id = con.execute("SELECT id FROM bills ORDER BY id DESC LIMIT 1").fetchone()[0]
    con.close()
    post_with_csrf(
        owner_c,
        f"/admin/orders/{prep_id}/status",
        {"new_status": "preparing", "next": "/admin/orders"},
        page="/admin/orders",
    )
    assert "Cancel Order" not in ca.get(f"/my-orders/{prep_id}").data.decode("utf-8")
    blocked = post_with_csrf(
        ca,
        f"/my-orders/{prep_id}/cancel",
        {"reason": "Too late"},
        page=f"/my-orders/{prep_id}",
        follow_redirects=True,
    )
    assert b"Preparation has already started" in blocked.data
    con = sqlite3.connect(app.config["DB"])
    st_prep, ord_prep, stock_prep = con.execute(
        "SELECT b.status, b.order_status, p.stock FROM bills b, products p WHERE b.id=? AND p.id=?",
        (prep_id, pid),
    ).fetchone()
    con.close()
    assert (st_prep, ord_prep, stock_prep) == ("active", "preparing", 1)


def test_stage5_online_charges_and_reports(auth_client, monkeypatch):
    import payments
    from app import build_plain_text_receipt, build_whatsapp_share_url

    owner_c, app = auth_client
    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Honey Almond Cake", "cost": "80", "price": "200", "stock": "20", "dietary_type": "eggless"},
    )
    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Honey Almond Cake'").fetchone()[0]
    con.close()

    # In-store bill has ZERO platform/delivery fees!
    post_with_csrf(
        owner_c,
        "/billing",
        {
            "day": date.today().isoformat(),
            "discount_type": "percent",
            "discount_value": "0",
            "tax_percent": "0",
            f"q{pid}": "1",
        },
        page="/billing",
    )
    con = sqlite3.connect(app.config["DB"])
    in_id, in_pf, in_df, in_tot = con.execute(
        "SELECT id, platform_fee, delivery_fee, total FROM bills ORDER BY id DESC LIMIT 1"
    ).fetchone()
    con.close()
    assert (in_pf, in_df, in_tot) == (0.0, 0.0, 200.0)

    # Owner configures fees: platform=7, delivery=40, free_delivery_min=500
    post_with_csrf(
        owner_c,
        "/settings",
        {
            "form_kind": "loyalty",
            "category_window_days": "90",
            "star_min_orders": "10",
            "star_min_spend": "5000",
            "regular_min_orders": "4",
            "bulk_min_items": "25",
            "star_plan_price": "499",
            "star_plan_days": "365",
            "preorder_notice_hours": "24",
            "platform_fee": "7",
            "delivery_fee": "40",
            "free_delivery_min": "500",
        },
        page="/settings",
    )

    cust = app.test_client()
    cust.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cust, "/customer/register"),
            "name": "Ravi Fees",
            "email": "ravi.fees@example.com",
            "phone": "9888877777",
            "password": "feespassword",
            "confirm_password": "feespassword",
        },
    )

    # Add 1 cake (₹200 < ₹500 free delivery min)
    r_api = cust.post(
        "/cart/api/set",
        headers={"X-CSRF-Token": get_csrf(cust, "/shop")},
        json={"product_id": pid, "qty": 1},
    )
    d_api = r_api.get_json()
    assert d_api["free_delivery_unlocked"] is False
    assert abs(d_api["amount_to_free_delivery"] - 300.0) < 0.01

    shop_html = cust.get("/shop").data.decode("utf-8")
    assert "₹300.00" in shop_html and "free delivery" in shop_html.lower()
    cart_html = cust.get("/cart").data.decode("utf-8")
    assert "₹300.00" in cart_html and "free delivery" in cart_html.lower()
    assert "Platform fee" in cart_html and "₹7.00" in cart_html and "₹40.00" in cart_html
    co_html = cust.get("/checkout").data.decode("utf-8")
    assert "₹300.00" in co_html and "Platform fee" in co_html

    # 1) Delivery order below threshold is ACCEPTED with platform_fee=7 & delivery_fee=40
    tax_pct = float(app.config["ONLINE_TAX_PERCENT"])
    expected_tax_1 = round(200.0 * tax_pct / 100.0, 2)
    expected_tot_1 = round(200.0 + expected_tax_1 + 7.0 + 40.0, 2)
    post_with_csrf(
        cust,
        "/checkout",
        {
            "fulfillment_type": "delivery",
            "payment_method": "razorpay",
            "delivery_phone": "9888877777",
            "delivery_address": "12 Temple Street, Vijayawada",
        },
        page="/checkout",
    )
    con = sqlite3.connect(app.config["DB"])
    con.row_factory = sqlite3.Row
    b1 = con.execute("SELECT * FROM bills ORDER BY id DESC LIMIT 1").fetchone()
    b1_items = con.execute("SELECT * FROM bill_items WHERE bill_id=?", (b1["id"],)).fetchall()
    con.close()
    assert abs(b1["platform_fee"] - 7.0) < 0.01
    assert abs(b1["delivery_fee"] - 40.0) < 0.01
    assert abs(b1["total"] - expected_tot_1) < 0.01

    # Verify Razorpay order amount includes fees in paise!
    captured = {}
    monkeypatch.setattr(
        payments,
        "get_razorpay_config",
        lambda: {"configured": True, "key_id": "rzp_test_dummy", "key_secret": "dummy", "error": ""},
    )

    def fake_rzp_order(amount_paise, receipt, notes):
        captured["amount_paise"] = amount_paise
        return True, {"id": "order_test_fees_1"}

    monkeypatch.setattr(payments, "create_razorpay_order", fake_rzp_order)
    rz_resp = cust.post(
        f"/my-orders/{b1['id']}/razorpay/order",
        headers={"X-CSRF-Token": get_csrf(cust, f"/my-orders/{b1['id']}")},
    )
    assert rz_resp.status_code == 200
    assert captured["amount_paise"] == int(round(expected_tot_1 * 100))

    # Every bill representation shows Platform fee & Delivery fee separately
    for html in (
        cust.get(f"/my-orders/{b1['id']}").data.decode("utf-8"),
        cust.get(f"/my-orders/{b1['id']}/download").data.decode("utf-8"),
        owner_c.get(f"/bills/{b1['id']}").data.decode("utf-8"),
    ):
        assert "Platform fee" in html and "₹7.00" in html
        assert "Delivery fee" in html and "₹40.00" in html
    plain = build_plain_text_receipt(b1, b1_items, "SARANYA BAKERY", "CAP")
    wa_url = build_whatsapp_share_url(b1, b1_items, "SARANYA BAKERY", "9888877777")
    assert "Platform Fee: ₹7.00" in plain and "Delivery Fee: ₹40.00" in plain
    assert "Platform" in wa_url and "Delivery" in wa_url

    # 2) Pickup order has platform_fee=7, delivery_fee=0
    post_with_csrf(cust, "/cart/add", {"product_id": str(pid), "qty": "1"}, page="/shop")
    post_with_csrf(
        cust,
        "/checkout",
        {
            "fulfillment_type": "pickup",
            "payment_method": "cash_on_pickup",
            "delivery_phone": "9888877777",
        },
        page="/checkout",
    )
    con = sqlite3.connect(app.config["DB"])
    b2_pf, b2_df = con.execute("SELECT platform_fee, delivery_fee FROM bills ORDER BY id DESC LIMIT 1").fetchone()
    con.close()
    assert (b2_pf, b2_df) == (7.0, 0.0)

    # 3) Delivery order >= ₹500 (3 cakes = ₹600) unlocks FREE delivery!
    post_with_csrf(cust, "/cart/add", {"product_id": str(pid), "qty": "3"}, page="/shop")
    assert "Free delivery unlocked" in cust.get("/cart").data.decode("utf-8")
    post_with_csrf(
        cust,
        "/checkout",
        {
            "fulfillment_type": "delivery",
            "payment_method": "razorpay",
            "delivery_phone": "9888877777",
            "delivery_address": "12 Temple Street, Vijayawada",
        },
        page="/checkout",
    )
    con = sqlite3.connect(app.config["DB"])
    b3_id, b3_pf, b3_df = con.execute("SELECT id, platform_fee, delivery_fee FROM bills ORDER BY id DESC LIMIT 1").fetchone()
    con.close()
    assert (b3_pf, b3_df) == (7.0, 0.0)
    assert "Free" in cust.get(f"/my-orders/{b3_id}").data.decode("utf-8")

    # 4) Changing fee settings later MUST NOT change old bills!
    post_with_csrf(
        owner_c,
        "/settings",
        {
            "form_kind": "loyalty",
            "category_window_days": "90",
            "star_min_orders": "10",
            "star_min_spend": "5000",
            "regular_min_orders": "4",
            "bulk_min_items": "25",
            "star_plan_price": "499",
            "star_plan_days": "365",
            "preorder_notice_hours": "24",
            "platform_fee": "99",
            "delivery_fee": "99",
            "free_delivery_min": "9999",
        },
        page="/settings",
    )
    con = sqlite3.connect(app.config["DB"])
    old_in = con.execute("SELECT platform_fee, delivery_fee FROM bills WHERE id=?", (in_id,)).fetchone()
    old_b1 = con.execute("SELECT platform_fee, delivery_fee, total FROM bills WHERE id=?", (b1["id"],)).fetchone()
    con.close()
    assert old_in == (0.0, 0.0)
    assert old_b1 == (7.0, 40.0, expected_tot_1)

    # 5) /reports keeps product profit exact & shows fees separately!
    rep_html = owner_c.get("/reports?preset=7").data.decode("utf-8")
    # Sold 1+1+1+3 = 6 cakes @ price 200 (sales 1200), cost 80 (cost 480) -> Profit 720.00!
    assert "₹1,200.00" in rep_html
    assert "₹480.00" in rep_html
    assert "Profit ₹720.00" in rep_html
    # Platform fees: 0 + 7 + 7 + 7 = ₹21.00; Delivery fees: 0 + 40 + 0 + 0 = ₹40.00
    assert "Platform Fees Collected" in rep_html and "₹21.00" in rep_html
    assert "Delivery Fees Collected" in rep_html and "₹40.00" in rep_html
    assert "Grand Total Collected" in rep_html


def test_menu_update_combos_bulk_gatherings_and_preorder_combo(auth_client):
    from datetime import datetime, timedelta
    from seed import seed_database, seed_menu_update

    owner_c, app = auth_client
    db_path = app.config["DB"]
    seed_database(db_path)
    res1 = seed_menu_update(db_path)
    assert res1["products_added"] == 13
    assert res1["regular_combos_added"] == 8
    assert res1["bulk_combos_added"] == 6
    # Repeat run is 100% idempotent
    res2 = seed_menu_update(db_path)
    assert res2 == {"products_added": 0, "regular_combos_added": 0, "bulk_combos_added": 0}

    # Renamed menu groups AND "Other Events" KEPT on /, /shop, /admin/combos
    for url in ("/", "/shop"):
        html = app.test_client().get(url).data.decode("utf-8")
        assert "Combo for 1 Person" in html
        assert "Combo for 2 People" in html
        assert "Parties" in html
        assert "House Parties" in html
        assert "Other Events" in html
    ac_html = owner_c.get("/admin/combos").data.decode("utf-8")
    assert "Combo for 1 Person" in ac_html and "Other Events" in ac_html

    # Selecting Other Events shows ALL 5 Events FIRST, and THEN the combos for each event!
    oe_html = app.test_client().get("/shop?group=other_events").data.decode("utf-8")
    idx_header = oe_html.index("All Events &amp; Gatherings")
    for ev_label in (
        "College &amp; School Functions",
        "Office Meetings",
        "Weddings &amp; Receptions",
        "Religious &amp; Community Gatherings",
        "Birthday &amp; Anniversary Functions",
    ):
        assert ev_label in oe_html, f"Missing event card: {ev_label}"
    assert idx_header < oe_html.index("College &amp; School Functions — Combos")
    assert oe_html.index("College &amp; School Functions — Combos") < oe_html.index("Student Snack Box")
    assert oe_html.index("Office Meetings — Combos") < oe_html.index("Executive Meeting Break")
    assert oe_html.index("Weddings &amp; Receptions — Combos") < oe_html.index("Wedding Tiered Cake &amp; Sweets")
    assert oe_html.index("Religious &amp; Community Gatherings — Combos") < oe_html.index("Prasadam &amp; Savoury Pack")
    assert oe_html.index("Birthday &amp; Anniversary Functions — Combos") < oe_html.index("Celebration Party Pack")
    # Filtering by single event inside Other Events works
    oe_wed = app.test_client().get("/shop?group=other_events&event=weddings_receptions").data.decode("utf-8")
    assert "Wedding Tiered Cake &amp; Sweets" in oe_wed
    assert "Student Snack Box" not in oe_wed

    # Shop shows all 8 new regular combos
    shop_html = app.test_client().get("/shop").data.decode("utf-8")
    for cname in (
        "Quick Puff &amp; Coffee",
        "Cupcake Tea Break",
        "Duo Sandwich &amp; Coffee",
        "Duo Pastry &amp; Tea",
        "Classic Party Feast (10 people)",
        "Cupcake &amp; Pizza Party (10 people)",
        "Cozy House Party Box (6 people)",
        "Sandwich &amp; Brownie Night (6 people)",
    ):
        assert cname in shop_html, f"Missing combo: {cname}"

    # Bulk Orders menu shows all 5 gathering categories and filters cleanly
    bulk_all = app.test_client().get("/bulk-orders").data.decode("utf-8")
    for cat_label in (
        "College &amp; School Functions",
        "Office Meetings",
        "Weddings &amp; Receptions",
        "Religious &amp; Community Gatherings",
        "Birthday &amp; Anniversary Functions",
    ):
        assert cat_label in bulk_all, f"Missing bulk category: {cat_label}"
    wed_html = app.test_client().get("/bulk-orders?category=weddings_receptions").data.decode("utf-8")
    assert "Wedding Tiered Cake &amp; Sweets" in wed_html
    assert "Student Snack Box" not in wed_html

    # Owner can EDIT a bulk combo (price, min qty, notice, category, components)
    con = sqlite3.connect(db_path)
    sb_id = con.execute("SELECT id FROM combos WHERE name='Student Snack Box' AND menu_scope='bulk'").fetchone()[0]
    puff_id = con.execute("SELECT id FROM products WHERE name='Veg Puff'").fetchone()[0]
    juice_id = con.execute("SELECT id FROM products WHERE name='Fruit Juice Box'").fetchone()[0]
    con.close()
    assert f"/admin/bulk/items/{sb_id}/edit" in owner_c.get("/admin/bulk").data.decode("utf-8")
    post_with_csrf(
        owner_c,
        f"/admin/bulk/items/{sb_id}/edit",
        {
            "name": "Student Snack Box Plus",
            "description": "Updated school snack box",
            "bulk_category": "college_school",
            "combo_price": "75.00",
            "min_qty": "20",
            "notice_hours": "36",
            "is_active": "1",
            "item_pid": [str(puff_id), str(juice_id)],
            "item_qty": ["2", "1"],
        },
        page=f"/admin/bulk/items/{sb_id}/edit",
    )
    con = sqlite3.connect(db_path)
    edited = con.execute("SELECT name, combo_price, min_qty, notice_hours FROM combos WHERE id=?", (sb_id,)).fetchone()
    con.close()
    assert edited == ("Student Snack Box Plus", 75.0, 20, 36)

    # Out-of-stock combo pre-order rule:
    # Make 'Quick Puff & Coffee' out of stock by setting Cold Coffee stock = 0
    con = sqlite3.connect(db_path)
    qp_id = con.execute("SELECT id FROM combos WHERE name='Quick Puff & Coffee' AND menu_scope='regular'").fetchone()[0]
    cc_id = con.execute("SELECT id FROM products WHERE name='Cold Coffee'").fetchone()[0]
    with con:
        con.execute("UPDATE products SET stock=0 WHERE id=?", (cc_id,))
        con.execute("UPDATE combos SET allow_preorder=0, notice_hours=24 WHERE id=?", (qp_id,))
    con.close()

    # Case A: allow_preorder=0 -> Unavailable & blocked from cart!
    assert "Unavailable (Out of stock)" in app.test_client().get("/shop").data.decode("utf-8")
    cust = app.test_client()
    cust.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cust, "/customer/register"),
            "name": "Meera Combo",
            "email": "meera.combo@example.com",
            "phone": "9888833333",
            "password": "combopassword",
            "confirm_password": "combopassword",
        },
    )
    blk = post_with_csrf(cust, "/cart/combo/add", {"combo_id": str(qp_id), "qty": "1"}, page="/shop", follow_redirects=True)
    assert b"out of stock and unavailable" in blk.data.lower()

    # Case B: allow_preorder=1 (48h notice) -> allowed ONLY with valid Event Pre-Order!
    con = sqlite3.connect(db_path)
    with con:
        con.execute("UPDATE combos SET allow_preorder=1, notice_hours=48 WHERE id=?", (qp_id,))
    con.close()
    s_pre = cust.get("/shop").data.decode("utf-8")
    assert "Pre-order only" in s_pre and "Pre-order combo" in s_pre
    post_with_csrf(cust, "/cart/combo/add", {"combo_id": str(qp_id), "qty": "1"}, page="/shop")
    assert "Pre-order required" in cust.get("/cart").data.decode("utf-8")

    # Reject checkout without is_preorder=1
    no_pre = post_with_csrf(
        cust,
        "/checkout",
        {"fulfillment_type": "pickup", "payment_method": "cash_on_pickup", "delivery_phone": "9888833333"},
        page="/checkout",
    )
    assert b"Event Pre-Order" in no_pre.data

    # Reject checkout when scheduled_for is too soon (12h < 48h notice)
    too_soon = (datetime.now() + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M")
    bad_dt = post_with_csrf(
        cust,
        "/checkout",
        {
            "fulfillment_type": "pickup",
            "payment_method": "cash_on_pickup",
            "delivery_phone": "9888833333",
            "is_preorder": "1",
            "scheduled_for": too_soon,
        },
        page="/checkout",
    )
    assert b"at least 48 hours" in bad_dt.data

    # Accept valid pre-order (72h ahead) without pushing stock negative!
    valid_dt = (datetime.now() + timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M")
    ok_pre = post_with_csrf(
        cust,
        "/checkout",
        {
            "fulfillment_type": "pickup",
            "payment_method": "cash_on_pickup",
            "delivery_phone": "9888833333",
            "is_preorder": "1",
            "scheduled_for": valid_dt,
        },
        page="/checkout",
        follow_redirects=True,
    )
    assert b"Event Pre-Order" in ok_pre.data
    con = sqlite3.connect(db_path)
    cc_stock = con.execute("SELECT stock FROM products WHERE id=?", (cc_id,)).fetchone()[0]
    b_pre, b_deducted = con.execute("SELECT is_preorder, stock_deducted FROM bills ORDER BY id DESC LIMIT 1").fetchone()
    con.close()
    assert cc_stock == 0
    assert (b_pre, b_deducted) == (1, 0)


def test_mobile_customer_panel_all_5_stages(auth_client):
    owner_c, app = auth_client
    db_path = app.config["DB"]
    today_iso = date.today().isoformat()

    # Seed 4 made-up products
    for pname, cost, price, stock, diet in (
        ("Butter Croissant", "20", "50", "15", "egg"),
        ("Veg Puff", "10", "20", "50", "eggless"),
        ("Masala Bun", "8", "18", "40", "eggless"),
        ("Almond Cookies", "60", "120", "10", "eggless"),
    ):
        post_with_csrf(
            owner_c,
            "/products",
            {"name": pname, "cost": cost, "price": price, "stock": stock, "dietary_type": diet},
        )
    con = sqlite3.connect(db_path)
    pmap = {r[0]: r[1] for r in con.execute("SELECT name, id FROM products").fetchall()}
    con.close()

    # Register two made-up customers
    ca = app.test_client()
    ca.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(ca, "/customer/register"),
            "name": "Ananya Mobile",
            "email": "ananya.mob@example.com",
            "phone": "9888811223",
            "password": "mobilepass123",
            "confirm_password": "mobilepass123",
        },
    )
    cb = app.test_client()
    cb.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cb, "/customer/register"),
            "name": "Other Mobile",
            "email": "other.mob@example.com",
            "phone": "9888899000",
            "password": "mobilepass456",
            "confirm_password": "mobilepass456",
        },
    )

    # 1) Fixed mobile bottom bar on customer pages; absent on owner pages
    for path in ("/", "/shop", "/wishlist", "/customer/account", "/cart"):
        html = ca.get(path).data.decode("utf-8")
        assert 'class="mobile-bottom-nav no-print"' in html, f"Missing bottom bar on {path}"
        assert "has-bottom-nav" in html
        for lbl in ("Home", "Menu", "Wishlist", "Account", "Cart"):
            assert f"<span>{lbl}</span>" in html
    assert "mobile-bottom-nav" not in owner_c.get("/billing").data.decode("utf-8")

    # 2) My Account hub + profile edit + ZERO loans / credit cards / cashback / EMI
    acct_html = ca.get("/customer/account").data.decode("utf-8")
    for label in ("Orders", "Wishlist", "Coupons", "Help", "Saved Addresses", "Payment Options", "Refunds", "Loyalty Badge", "Reminders", "Logout"):
        assert label in acct_html, f"Missing {label} in My Account"
    for banned in ("Instant Loan", "Credit Card", "EMI", "Cashback"):
        assert not re.search(rf"\b{re.escape(banned)}\b", acct_html, re.IGNORECASE), f"Unexpected {banned}"
    # Edit profile name & phone
    post_with_csrf(
        ca,
        "/customer/profile",
        {"name": "Ananya Updated", "phone": "9777766554"},
        page="/customer/account",
    )
    acct2 = ca.get("/customer/account").data.decode("utf-8")
    assert "Ananya Updated" in acct2 and "9777766554" in acct2

    # Info & utility pages render cleanly (and Payment Options has no loan/credit/EMI offers)
    pay_html = ca.get("/customer/payments").data.decode("utf-8")
    assert "Cash on Pickup" in pay_html and "Razorpay (Test Mode)" in pay_html
    assert "does not offer loans, credit cards, cashback wallets, or EMI" in pay_html
    assert "Quick Answers" in ca.get("/customer/help").data.decode("utf-8")
    assert "Restock Alerts" in ca.get("/customer/reminders").data.decode("utf-8")

    # 3) Saved Addresses CRUD, Share button, ownership isolation, Home & Checkout display
    post_with_csrf(
        ca,
        "/customer/addresses",
        {
            "label": "Hostel",
            "address_text": "Room 12, Lotus Ladies Hostel, Main Road, Sample City 500001",
            "landmark": "Near Central Park",
            "phone": "9777766554",
            "is_default": "1",
        },
        page="/customer/addresses",
    )
    post_with_csrf(
        ca,
        "/customer/addresses",
        {
            "label": "College",
            "address_text": "Block B, Sample Engineering College, Campus Road, Sample City 500002",
            "landmark": "Library Gate",
            "phone": "9777766554",
        },
        page="/customer/addresses",
    )
    addr_html = ca.get("/customer/addresses").data.decode("utf-8")
    assert "Hostel" in addr_html and "College" in addr_html
    assert "data-share-addr=" in addr_html

    con = sqlite3.connect(db_path)
    hostel_id, college_id = (
        con.execute("SELECT id FROM customer_addresses WHERE label='Hostel'").fetchone()[0],
        con.execute("SELECT id FROM customer_addresses WHERE label='College'").fetchone()[0],
    )
    con.close()

    # Other customer gets 404 on Ananya's address edit/delete/default
    assert cb.get(f"/customer/addresses/{hostel_id}/edit").status_code == 404
    assert cb.post(
        f"/customer/addresses/{hostel_id}/delete",
        data={"csrf_token": get_csrf(cb, "/customer/addresses")},
    ).status_code == 404

    # Edit College & switch default -> Home displays College address
    post_with_csrf(
        ca,
        f"/customer/addresses/{college_id}/edit",
        {
            "label": "Office",
            "address_text": "Suite 204, Bakery Park Tower, Sample City 500003",
            "landmark": "Metro Gate 2",
            "phone": "9666655443",
            "is_default": "1",
        },
        page=f"/customer/addresses/{college_id}/edit",
    )
    home_html = ca.get("/").data.decode("utf-8")
    assert "Deliver to Office" in home_html
    assert "Suite 204, Bakery Park Tower" in home_html
    assert "Search puffs, cakes" in home_html
    assert "Combo for 1 Person" in home_html and "Fresh Picks" in home_html

    # Product search on /shop?q=croissant
    srch_html = ca.get("/shop?q=croissant").data.decode("utf-8")
    assert "Butter Croissant" in srch_html
    assert "Masala Bun" not in srch_html

    # Checkout shows saved address chips
    post_with_csrf(ca, "/cart/add", {"product_id": str(pmap["Veg Puff"]), "qty": "1"}, page="/shop")
    co_html = ca.get("/checkout").data.decode("utf-8")
    assert "Choose a Saved Address" in co_html and "Office" in co_html and "Hostel" in co_html

    # Delete Hostel address cleanly
    post_with_csrf(ca, f"/customer/addresses/{hostel_id}/delete", {}, page="/customer/addresses")
    assert "Lotus Ladies Hostel" not in ca.get("/customer/addresses").data.decode("utf-8")

    # 4) Order history: Regular & Bulk tabs, '& X more', View more orders, Reorder, Rate order
    con = sqlite3.connect(db_path)
    cid_a = con.execute("SELECT id FROM customers WHERE email='ananya.mob@example.com'").fetchone()[0]
    with con:
        # Insert 6 regular orders (first one with 3 items -> '& 1 more') + 1 bulk order
        for i in range(6):
            ost = "delivered" if i == 0 else "new"
            cur = con.execute(
                """INSERT INTO bills(day, customer_id, customer_name, subtotal, discount_type,
                   discount_value, discount_amount, taxable_amount, tax_percent, tax_amount, total,
                   status, order_source, fulfillment_type, order_status, payment_method, payment_status,
                   created_at)
                   VALUES(?, ?, 'Ananya Updated', 100, 'percent', 0, 0, 100, 0, 0, 100, 'active', 'online', 'pickup', ?, 'cash_on_pickup', 'paid', ?)""",
                (today_iso, cid_a, ost, f"{today_iso}T10:0{i}:00"),
            )
            bid = cur.lastrowid
            con.execute(
                """INSERT INTO bill_items(bill_id, product_id, product_name, qty, unit_cost, unit_price, line_subtotal, line_discount, line_sales, line_tax, line_cost)
                   VALUES(?, ?, 'Veg Puff', 1, 10, 20, 20, 0, 20, 0, 10)""",
                (bid, pmap["Veg Puff"]),
            )
            if i == 0:
                deliv_bid = bid
                for nm in ("Butter Croissant", "Masala Bun"):
                    con.execute(
                        """INSERT INTO bill_items(bill_id, product_id, product_name, qty, unit_cost, unit_price, line_subtotal, line_discount, line_sales, line_tax, line_cost)
                           VALUES(?, ?, ?, 2, 10, 20, 40, 0, 40, 0, 20)""",
                        (bid, pmap[nm], nm),
                    )
            else:
                new_bid = bid
        # Bulk order request
        bcur = con.execute(
            """INSERT INTO bills(day, customer_id, customer_name, subtotal, discount_type,
               discount_value, discount_amount, taxable_amount, tax_percent, tax_amount, total,
               status, order_source, fulfillment_type, order_status, payment_method, payment_status,
               is_bulk_request, approval_status, created_at)
               VALUES(?, ?, 'Ananya Updated', 500, 'percent', 0, 0, 500, 0, 0, 500, 'active', 'online', 'pickup', 'new', 'cash_on_pickup', 'unpaid', 1, 'pending', ?)""",
            (today_iso, cid_a, f"{today_iso}T11:00:00"),
        )
        bulk_bid = bcur.lastrowid
        con.execute(
            """INSERT INTO bill_items(bill_id, product_id, product_name, qty, unit_cost, unit_price, line_subtotal, line_discount, line_sales, line_tax, line_cost)
               VALUES(?, ?, 'Veg Puff', 30, 10, 20, 600, 0, 600, 0, 300)""",
            (bulk_bid, pmap["Veg Puff"]),
        )
    con.close()

    # Regular tab defaults to 5 orders and shows 'View more orders'
    reg_p1 = ca.get("/my-orders?tab=regular").data.decode("utf-8")
    assert "Regular (6)" in reg_p1 and "Bulk (1)" in reg_p1
    assert "View more orders" in reg_p1
    # Limit=10 shows delivered order with '& 1 more' and 'Rate order'
    reg_all = ca.get("/my-orders?tab=regular&limit=10").data.decode("utf-8")
    assert "&amp; 1 more" in reg_all
    assert "Rate order" in reg_all
    # Bulk tab shows ONLY the bulk order
    bulk_html = ca.get("/my-orders?tab=bulk").data.decode("utf-8")
    assert f"Order #{bulk_bid}" in bulk_html
    assert f"Order #{deliv_bid}" not in bulk_html

    # Rating blocked BEFORE delivered
    bad_rate = post_with_csrf(
        ca,
        f"/my-orders/{new_bid}/rate",
        {"stars": "5", "note": "Too early"},
        page="/my-orders",
        follow_redirects=True,
    )
    assert b"only after it has been delivered" in bad_rate.data

    # Invalid rating value (6 stars) rejected on delivered order
    bad_star = post_with_csrf(
        ca,
        f"/my-orders/{deliv_bid}/rate",
        {"stars": "6"},
        page=f"/my-orders/{deliv_bid}",
        follow_redirects=True,
    )
    assert b"between 1 and 5 stars" in bad_star.data

    # Valid rating saved on delivered order
    ok_rate = post_with_csrf(
        ca,
        f"/my-orders/{deliv_bid}/rate",
        {"stars": "5", "note": "Fresh and tasty!"},
        page=f"/my-orders/{deliv_bid}",
        follow_redirects=True,
    )
    assert b"5-star rating" in ok_rate.data
    assert "Fresh and tasty!" in ca.get("/my-orders?tab=regular&limit=10").data.decode("utf-8")

    # Reorder re-adds available items from delivered order & skips out-of-stock item cleanly
    con = sqlite3.connect(db_path)
    with con:
        con.execute("UPDATE products SET stock=0 WHERE id=?", (pmap["Masala Bun"],))
    con.close()
    reord = post_with_csrf(
        ca,
        f"/my-orders/{deliv_bid}/reorder",
        {},
        page="/my-orders",
        follow_redirects=True,
    )
    reord_html = reord.data.decode("utf-8")
    assert "Added 2 items" in reord_html and "Masala Bun" in reord_html
    assert "Butter Croissant" in reord_html


def test_order_animations_and_delivery_tracking(auth_client):
    owner_c, app = auth_client
    db_path = app.config["DB"]

    # 1) Owner sets bakery location pin on /settings
    bad_loc = post_with_csrf(
        owner_c,
        "/settings",
        {"form_kind": "bakery_location", "bakery_lat": "999", "bakery_lng": "82.24"},
        page="/settings",
        follow_redirects=True,
    )
    assert b"valid latitude" in bad_loc.data

    ok_loc = post_with_csrf(
        owner_c,
        "/settings",
        {
            "form_kind": "bakery_location",
            "bakery_address_label": "Saranya Bakery Main",
            "bakery_lat": "16.989100",
            "bakery_lng": "82.247500",
        },
        page="/settings",
        follow_redirects=True,
    )
    assert b"Bakery location saved" in ok_loc.data
    assert "tile.openstreetmap.org" in owner_c.get("/settings").headers.get("Content-Security-Policy", "")

    # Seed product
    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Honey Cake", "cost": "25", "price": "60", "stock": "20", "dietary_type": "egg"},
    )
    con = sqlite3.connect(db_path)
    pid = con.execute("SELECT id FROM products WHERE name='Honey Cake'").fetchone()[0]
    con.close()

    # Register two customers
    ca = app.test_client()
    ca.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(ca, "/customer/register"),
            "name": "Priya Track",
            "email": "priya.track@example.com",
            "phone": "9888800111",
            "password": "trackpass123",
            "confirm_password": "trackpass123",
        },
    )
    cb = app.test_client()
    cb.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(cb, "/customer/register"),
            "name": "Other Track",
            "email": "other.track@example.com",
            "phone": "9888800222",
            "password": "trackpass456",
            "confirm_password": "trackpass456",
        },
    )

    # 2) Customer saves doorstep pin on /customer/addresses
    post_with_csrf(
        ca,
        "/customer/addresses",
        {
            "label": "Home",
            "address_text": "Plot 12, Sample Colony, Kakinada 533001",
            "landmark": "Near Park",
            "phone": "9888800111",
            "lat": "16.995500",
            "lng": "82.253300",
            "is_default": "1",
        },
        page="/customer/addresses",
        follow_redirects=True,
    )

    # 3) Customer places delivery order with doorstep pin -> Order Placed animation plays ONCE
    post_with_csrf(ca, "/cart/add", {"product_id": str(pid), "qty": "2"}, page="/shop")
    placed = post_with_csrf(
        ca,
        "/checkout",
        {
            "idempotency_key": "track-idem-1",
            "fulfillment_type": "delivery",
            "payment_method": "razorpay",
            "delivery_phone": "9888800111",
            "delivery_address": "Plot 12, Sample Colony, Kakinada 533001 (Near Park)",
            "delivery_lat": "16.995500",
            "delivery_lng": "82.253300",
        },
        page="/checkout",
        follow_redirects=True,
    )
    placed_html = placed.data.decode("utf-8")
    assert 'id="anim-placed"' in placed_html
    assert "Order Placed!" in placed_html
    assert 'id="order-track-map"' in placed_html
    assert "vendor/leaflet/leaflet.js" in placed_html

    con = sqlite3.connect(db_path)
    bill_id, dlat, dlng = con.execute(
        "SELECT id, delivery_lat, delivery_lng FROM bills WHERE idempotency_key='track-idem-1'"
    ).fetchone()
    addr_id = con.execute("SELECT id FROM customer_addresses WHERE label='Home'").fetchone()[0]
    con.close()
    assert abs(dlat - 16.9955) < 1e-5 and abs(dlng - 82.2533) < 1e-5

    # Reload does NOT replay Order Placed animation
    reload_html = ca.get(f"/my-orders/{bill_id}").data.decode("utf-8")
    assert 'id="anim-placed"' not in reload_html

    # Editing saved address pin does NOT change old bill's doorstep pin
    post_with_csrf(
        ca,
        f"/customer/addresses/{addr_id}/edit",
        {
            "label": "Home",
            "address_text": "New House 99, Other Street, Kakinada 533002",
            "lat": "17.010000",
            "lng": "82.300000",
            "is_default": "1",
        },
        page=f"/customer/addresses/{addr_id}/edit",
        follow_redirects=True,
    )
    con = sqlite3.connect(db_path)
    old_lat, old_lng = con.execute("SELECT delivery_lat, delivery_lng FROM bills WHERE id=?", (bill_id,)).fetchone()
    con.close()
    assert abs(old_lat - 16.9955) < 1e-5 and abs(old_lng - 82.2533) < 1e-5

    # 4) Owner creates two riders & assigns rider1 to bill_id
    post_with_csrf(
        owner_c,
        "/admin/riders",
        {"display_name": "Karthik Rider", "username": "rider1", "phone": "9000099111", "password": "riderpassword1"},
        page="/admin/riders",
        follow_redirects=True,
    )
    post_with_csrf(
        owner_c,
        "/admin/riders",
        {"display_name": "Ravi Rider", "username": "rider2", "phone": "9000099222", "password": "riderpassword2"},
        page="/admin/riders",
        follow_redirects=True,
    )
    con = sqlite3.connect(db_path)
    r1_id = con.execute("SELECT id FROM users WHERE username='rider1'").fetchone()[0]
    con.close()

    # Move status: new -> accepted -> preparing & assign rider1
    post_with_csrf(owner_c, f"/admin/orders/{bill_id}/status", {"new_status": "accepted"}, page="/admin/orders")
    post_with_csrf(owner_c, f"/admin/orders/{bill_id}/status", {"new_status": "preparing"}, page="/admin/orders")
    post_with_csrf(owner_c, f"/admin/orders/{bill_id}/assign-rider", {"rider_id": str(r1_id)}, page="/admin/orders")

    # Rider1 signs in on /login (even if wrong tab selected, DB role wins!)
    r1 = app.test_client()
    r1_login = r1.post(
        "/login",
        data={
            "csrf_token": get_csrf(r1, "/login"),
            "card": "customer",
            "identifier": "rider1",
            "password": "riderpassword1",
        },
        follow_redirects=True,
    )
    assert b"Delivery Dashboard" in r1_login.data
    assert f"Order #{bill_id}".encode("utf-8") in r1_login.data

    # Rider1 is redirected safely away from owner/customer pages
    assert r1.get("/billing", follow_redirects=False).status_code == 302
    assert r1.get("/my-orders", follow_redirects=False).status_code == 302

    # Rider2 sees NO orders and cannot start or post GPS for bill_id
    r2 = app.test_client()
    r2.post(
        "/login",
        data={"csrf_token": get_csrf(r2, "/login"), "card": "rider", "identifier": "rider2", "password": "riderpassword2"},
        follow_redirects=True,
    )
    assert f"Order #{bill_id}".encode("utf-8") not in r2.get("/rider").data
    assert r2.post(f"/rider/orders/{bill_id}/start", data={"csrf_token": get_csrf(r2, "/rider")}).status_code == 403

    # Before Start delivery, GPS update returns 409
    r1_csrf = get_csrf(r1, "/rider")
    pre_gps = r1.post(
        f"/api/rider/orders/{bill_id}/location",
        json={"lat": 16.991, "lng": 82.249},
        headers={"X-CSRF-Token": r1_csrf},
    )
    assert pre_gps.status_code == 409

    # 5) Rider1 starts delivery -> out_for_delivery + tracking_active=1
    started = post_with_csrf(r1, f"/rider/orders/{bill_id}/start", {}, page="/rider", follow_redirects=True)
    assert b"Out for delivery" in started.data

    # Invalid GPS coordinates rejected (400)
    bad_gps = r1.post(
        f"/api/rider/orders/{bill_id}/location",
        json={"lat": 999, "lng": 82.249},
        headers={"X-CSRF-Token": get_csrf(r1, "/rider")},
    )
    assert bad_gps.status_code == 400

    # Other rider / customer / owner rejected (403)
    assert r2.post(
        f"/api/rider/orders/{bill_id}/location",
        json={"lat": 16.992, "lng": 82.250},
        headers={"X-CSRF-Token": get_csrf(r2, "/rider")},
    ).status_code == 403
    assert ca.post(
        f"/api/rider/orders/{bill_id}/location",
        json={"lat": 16.992, "lng": 82.250},
        headers={"X-CSRF-Token": get_csrf(ca, f"/my-orders/{bill_id}")},
    ).status_code == 403

    # Valid GPS update succeeds
    good_gps = r1.post(
        f"/api/rider/orders/{bill_id}/location",
        json={"lat": 16.9925, "lng": 82.2505},
        headers={"X-CSRF-Token": get_csrf(r1, "/rider")},
    )
    assert good_gps.status_code == 200 and good_gps.get_json()["ok"] is True

    # Tracking read access: customer A, owner, assigned rider => 200; customer B => 403; anon => 401
    trk_a = ca.get(f"/api/orders/{bill_id}/tracking")
    assert trk_a.status_code == 200
    tdata = trk_a.get_json()
    assert tdata["tracking_active"] is True and tdata["location_available"] is True
    assert abs(tdata["rider"]["lat"] - 16.9925) < 1e-5
    assert owner_c.get(f"/api/orders/{bill_id}/tracking").status_code == 200
    assert r1.get(f"/api/orders/{bill_id}/tracking").status_code == 200
    assert cb.get(f"/api/orders/{bill_id}/tracking").status_code == 403
    assert r2.get(f"/api/orders/{bill_id}/tracking").status_code == 403
    assert app.test_client().get(f"/api/orders/{bill_id}/tracking").status_code == 401

    # Stale GPS (>45s) reports location_available=False honestly
    con = sqlite3.connect(db_path)
    with con:
        old_ts = (date.today() - timedelta(days=1)).isoformat() + "T10:00:00"
        con.execute("UPDATE bills SET rider_last_updated_at=? WHERE id=?", (old_ts, bill_id))
    con.close()
    stale = ca.get(f"/api/orders/{bill_id}/tracking").get_json()
    assert stale["location_available"] is False and stale["rider"]["updated_at"] == old_ts

    # 6) Rider1 marks Delivered -> tracking stops, GPS rejected (409)
    deliv = post_with_csrf(r1, f"/rider/orders/{bill_id}/deliver", {}, page="/rider", follow_redirects=True)
    assert b"Live location sharing stopped" in deliv.data
    after_gps = r1.post(
        f"/api/rider/orders/{bill_id}/location",
        json={"lat": 16.995, "lng": 82.253},
        headers={"X-CSRF-Token": get_csrf(r1, "/rider")},
    )
    assert after_gps.status_code == 409
    after_trk = ca.get(f"/api/orders/{bill_id}/tracking").get_json()
    assert after_trk["tracking_active"] is False and after_trk["rider"]["lat"] is None

    # 7) "Order delivered" celebration plays ONCE ever for customer
    first_deliv_view = ca.get(f"/my-orders/{bill_id}").data.decode("utf-8")
    assert 'id="anim-delivered"' in first_deliv_view and "Order Delivered!" in first_deliv_view
    second_deliv_view = ca.get(f"/my-orders/{bill_id}").data.decode("utf-8")
    assert 'id="anim-delivered"' not in second_deliv_view

    # 8) Deactivated rider cannot log in
    post_with_csrf(owner_c, f"/admin/riders/{r1_id}/toggle", {}, page="/admin/riders")
    r1_new = app.test_client()
    blocked = r1_new.post(
        "/login",
        data={"csrf_token": get_csrf(r1_new, "/login"), "card": "rider", "identifier": "rider1", "password": "riderpassword1"},
    )
    assert blocked.status_code == 403 and b"deactivated" in blocked.data

    # 9) Demo mode page is public, clearly labelled, and allows OSM tiles in CSP
    demo_resp = app.test_client().get("/demo-tracking")
    assert demo_resp.status_code == 200
    demo_html = demo_resp.data.decode("utf-8")
    assert "Demo Mode" in demo_html and "Simulated rider" in demo_html
    assert 'id="demo-map"' in demo_html and "vendor/leaflet/leaflet.js" in demo_html
    assert "tile.openstreetmap.org" in demo_resp.headers.get("Content-Security-Policy", "")


def test_legacy_db_migration_widens_roles_and_statuses(tmp_path):
    legacy_db = tmp_path / "legacy.db"
    con = sqlite3.connect(legacy_db)
    con.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE COLLATE NOCASE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'owner' CHECK (role IN ('owner', 'customer')),
            email TEXT COLLATE NOCASE,
            customer_id INTEGER,
            created_at TEXT NOT NULL
        );
        CREATE TABLE bills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            day TEXT NOT NULL,
            subtotal REAL NOT NULL,
            discount_type TEXT NOT NULL CHECK (discount_type IN ('percent', 'flat')),
            discount_value REAL NOT NULL,
            discount_amount REAL NOT NULL,
            taxable_amount REAL NOT NULL,
            tax_percent REAL NOT NULL,
            tax_amount REAL NOT NULL,
            total REAL NOT NULL,
            order_status TEXT NOT NULL DEFAULT 'delivered' CHECK (order_status IN ('new', 'preparing', 'ready', 'delivered', 'cancelled')),
            created_at TEXT NOT NULL
        );
        INSERT INTO users (username, password_hash, role, created_at) VALUES ('oldowner', 'hash', 'owner', '2026-01-01T00:00:00');
        INSERT INTO bills (day, subtotal, discount_type, discount_value, discount_amount, taxable_amount, tax_percent, tax_amount, total, order_status, created_at)
        VALUES ('2026-01-01', 100, 'flat', 0, 0, 100, 0, 0, 100, 'new', '2026-01-01T00:00:00');
        """
    )
    con.commit()
    con.close()

    app = create_app()
    app.config["TESTING"] = True
    app.config["DB"] = str(legacy_db)
    c = app.test_client()
    assert c.get("/demo-tracking").status_code == 200

    con = sqlite3.connect(legacy_db)
    assert con.execute("SELECT username FROM users WHERE id=1").fetchone()[0] == "oldowner"
    con.execute("INSERT INTO users (username, password_hash, role, created_at) VALUES ('newrider', 'h', 'rider', '2026-12-29T00:00:00')")
    con.execute("UPDATE bills SET order_status='out_for_delivery', tracking_active=1 WHERE id=1")
    con.commit()
    assert con.execute("SELECT order_status, tracking_active FROM bills WHERE id=1").fetchone() == ("out_for_delivery", 1)
    con.close()


def test_desktop_customer_panel_features(auth_client):
    owner_c, app = auth_client
    db_path = app.config["DB"]

    post_with_csrf(
        owner_c,
        "/products",
        {"name": "Butter Croissant", "cost": "22", "price": "55", "stock": "12", "dietary_type": "egg"},
    )
    con = sqlite3.connect(db_path)
    pid = con.execute("SELECT id FROM products WHERE name='Butter Croissant'").fetchone()[0]
    con.close()

    ca = app.test_client()
    ca.post(
        "/customer/register",
        data={
            "csrf_token": get_csrf(ca, "/customer/register"),
            "name": "Kavya Desktop",
            "email": "kavya.desk@example.com",
            "phone": "9888877766",
            "password": "deskpassword1",
            "confirm_password": "deskpassword1",
        },
    )
    post_with_csrf(
        ca,
        "/customer/addresses",
        {
            "label": "Home",
            "address_text": "18 Sample Avenue, Kakinada 533001",
            "phone": "9888877766",
            "is_default": "1",
        },
        page="/customer/addresses",
    )
    post_with_csrf(ca, "/cart/add", {"product_id": str(pid), "qty": "2"}, page="/shop")

    # 1) Desktop top bar present on customer pages & absent on owner pages
    home_html = ca.get("/").data.decode("utf-8")
    assert "Skip to main content" in home_html and 'id="main-content"' in home_html
    assert 'class="dt-topbar no-print"' in home_html
    assert "Deliver to Home" in home_html
    assert 'title="Wishlist"' in home_html and 'aria-label="Wishlist"' in home_html
    assert 'title="My Account"' in home_html and 'aria-label="My Account"' in home_html
    assert 'title="Cart"' in home_html and 'id="dt-cart-badge">2</span>' in home_html
    assert "dt-topbar" not in owner_c.get("/billing").data.decode("utf-8")

    # 2) Responsive product grid & Cart sticky side panel
    shop_html = ca.get("/shop").data.decode("utf-8")
    assert 'class="shop-prod-grid"' in shop_html
    assert "₹22.00" not in shop_html  # cost never leaked
    cart_html = ca.get("/cart").data.decode("utf-8")
    assert 'class="cart-layout"' in cart_html and "cart-summary-panel" in cart_html

    # 3) Shared My Account sidebar on every account section
    for path in (
        "/customer/account",
        "/my-orders",
        "/customer/addresses",
        "/wishlist",
        "/customer/reminders",
        "/customer/payments",
        "/customer/help",
    ):
        html = ca.get(path).data.decode("utf-8")
        assert 'class="acct-sidebar no-print"' in html, f"Missing sidebar on {path}"
        assert 'class="acct-side-head"' in html and "Kavya Desktop" in html, f"Missing sidebar profile header on {path}"
        for lbl in ("Orders", "Addresses", "Wishlist", "Coupons", "Loyalty Badge", "Reminders", "Help", "Logout"):
            assert lbl in html, f"Missing {lbl} in sidebar on {path}"

    assert "addr-layout" in ca.get("/customer/addresses").data.decode("utf-8")

    # 4) Place order & verify wider order-detail + tracking panel + orders-grid
    placed = post_with_csrf(
        ca,
        "/checkout",
        {
            "idempotency_key": "desk-idem-1",
            "fulfillment_type": "pickup",
            "payment_method": "cash_on_pickup",
            "delivery_phone": "9888877766",
        },
        page="/checkout",
        follow_redirects=True,
    )
    od_html = placed.data.decode("utf-8")
    assert "order-detail-layout" in od_html and "order-tracking-panel" in od_html
    assert "orders-grid" in ca.get("/my-orders").data.decode("utf-8")


def test_all_17_festival_themes_and_auto_2027_dates(auth_client):
    from festivals import FESTIVAL_META, get_theme_artwork, resolve_active_theme

    owner_c, app = auth_client
    expected_keys = {
        "sankranti", "ugadi", "vinayaka", "onam", "dasara", "deepavali",
        "eid_fitr", "christmas", "new_year", "mahavir_jayanti", "easter",
        "vaisakhi", "buddha_purnima", "eid_adha", "navroz", "milad_nabi", "guru_nanak",
    }
    assert expected_keys.issubset(set(FESTIVAL_META.keys()))
    for key in expected_keys:
        meta = FESTIVAL_META[key]
        assert meta["built"] is True
        assert meta["en_greeting"] and meta["te_greeting"]
        art = get_theme_artwork(key)
        for slot in ("left_primary", "left_secondary", "right_primary", "right_kite", "celebrate_1", "celebrate_2", "celebrate_3"):
            assert slot in art and "<svg" in str(art[slot]), f"Missing {slot} SVG for {key}"

    con = sqlite3.connect(app.config["DB"])
    con.row_factory = sqlite3.Row
    s_auto = {"theme_mode": "auto", "animations_enabled": 1}

    ny = resolve_active_theme(con, s_auto, "2027-01-01")
    assert ny and ny["key"] == "new_year" and "New Year" in ny["en_greeting"] and ny["animations_enabled"] is True

    sk = resolve_active_theme(con, s_auto, "2027-01-14")
    assert sk and sk["key"] == "sankranti" and sk["animations_enabled"] is True

    ea = resolve_active_theme(con, s_auto, "2027-03-28")
    assert ea and ea["key"] == "easter"

    gn = resolve_active_theme(con, s_auto, "2027-11-14")
    assert gn and gn["key"] == "guru_nanak"

    # Solemn days override all celebrations & animations
    for s_day in ("2027-03-26", "2027-06-16"):
        sol = resolve_active_theme(con, s_auto, s_day)
        assert sol and sol["key"] == "solemn" and sol["is_solemn"] is True and sol["animations_enabled"] is False
    con.close()

    # Preview New Year on / -> renders theme-new_year, greeting, Telugu text, and ambient layer
    post_with_csrf(
        owner_c,
        "/settings",
        {"form_kind": "theme", "theme_mode": "new_year", "animations_enabled": "1"},
        page="/settings",
        follow_redirects=True,
    )
    ny_html = app.test_client().get("/").data.decode("utf-8")
    assert "theme-new_year" in ny_html
    assert "Happy New Year!" in ny_html
    assert "నూతన సంవత్సర శుభాకాంక్షలు!" in ny_html
    assert 'class="fest-ambient-layer no-print"' in ny_html

    # Turning animations off removes ambient layer cleanly
    post_with_csrf(
        owner_c,
        "/settings",
        {"form_kind": "theme", "theme_mode": "new_year"},
        page="/settings",
        follow_redirects=True,
    )
    no_anim_html = app.test_client().get("/").data.decode("utf-8")
    assert "theme-new_year" in no_anim_html
    assert "fest-ambient-layer" not in no_anim_html


def test_festival_offer_auto_removed_after_festival_ends(auth_client):
    """Festival-tagged offers disappear and stop applying once the festival's end date passes."""
    from datetime import date, timedelta
    from offers_engine import festival_status_for_offer, is_offer_festival_ended

    c, app = auth_client
    con = sqlite3.connect(app.config["DB"])
    con.row_factory = sqlite3.Row

    # Ensure a product exists
    post_with_csrf(
        c,
        "/products",
        {"name": "Plum Cake Test", "cost": "100", "price": "300", "stock": "10"},
        page="/products",
    )
    prod = dict(con.execute("SELECT * FROM products WHERE name='Plum Cake Test'").fetchone())

    # 1. Direct unit checks against Christmas 2026 (2026-12-24..2026-12-26)
    xmas_offer = {
        "festival_key": "christmas",
        "start_date": "2026-12-24",
        "end_date": "2027-01-07",
    }
    assert is_offer_festival_ended(con, xmas_offer, "2026-12-25") is False
    assert is_offer_festival_ended(con, xmas_offer, "2026-12-26") is False
    ended, fest_end = festival_status_for_offer(con, xmas_offer, "2026-12-27")
    assert ended is True and fest_end == "2026-12-26"
    assert is_offer_festival_ended(con, xmas_offer, "2027-01-02") is True

    # Leftover offer starting right after Christmas ended is also flagged ended
    leftover_xmas = {
        "festival_key": "christmas",
        "start_date": "2026-12-27",
        "end_date": "2027-01-07",
    }
    assert is_offer_festival_ended(con, leftover_xmas, "2027-01-02") is True

    # Upcoming festival offer (before Sankranti 2027-01-14..2027-01-17) stays active
    sankranti_early = {
        "festival_key": "sankranti",
        "start_date": "2026-12-26",
        "end_date": "2027-01-07",
    }
    assert is_offer_festival_ended(con, sankranti_early, "2027-01-02") is False

    # General / non-festival offer is never auto-ended by festival dates
    assert is_offer_festival_ended(con, {"festival_key": None, "start_date": "2026-12-24", "end_date": "2027-01-07"}, "2027-01-02") is False

    # 2. Insert a past-festival offer whose own end_date is still in the future (today + 5d)
    today = date.today()
    past_start = (today - timedelta(days=5)).isoformat()
    past_end = (today - timedelta(days=2)).isoformat()
    future_end = (today + timedelta(days=5)).isoformat()

    con.execute(
        """INSERT INTO festival_dates(
               theme_key, year, name, religion, start_date, end_date,
               may_shift_lunar, is_solemn, is_enabled, special_suggestion, special_dietary
           ) VALUES('test_fest', ?, 'Test Ended Festival', 'Other', ?, ?, 0, 0, 1, '', 'eggless')""",
        (today.year, past_start, past_end),
    )
    con.execute(
        """INSERT INTO offers(
               name, offer_type, value, product_id, festival_key, star_only,
               start_date, end_date, is_active, created_at
           ) VALUES('Expired Festival Offer', 'flat', 40.0, ?, 'test_fest', 1, ?, ?, 1, ?)""",
        (prod["id"], past_start, future_end, f"{today.isoformat()}T09:00:00"),
    )
    con.execute(
        """INSERT INTO offers(
               name, offer_type, value, product_id, festival_key, star_only,
               start_date, end_date, is_active, created_at
           ) VALUES('General Active Offer', 'flat', 20.0, ?, NULL, 0, ?, ?, 1, ?)""",
        (prod["id"], today.isoformat(), future_end, f"{today.isoformat()}T09:00:00"),
    )
    con.commit()

    # Engine must skip the ended festival offer and apply only the general offer
    res = compute_auto_offers(con, [(prod, 1)], True, today.isoformat(), True)
    applied_names = {a["name"] for a in res["applied"]}
    assert "Expired Festival Offer" not in applied_names
    assert "General Active Offer" in applied_names

    # Customer-facing pages & billing & star events must hide the ended festival offer
    anon = app.test_client()
    for path in ("/", "/events", "/shop"):
        body = anon.get(path).data.decode("utf-8")
        assert "Expired Festival Offer" not in body
        if path in ("/", "/events"):
            assert "General Active Offer" in body

    for owner_path in ("/billing", "/star-events"):
        body = c.get(owner_path).data.decode("utf-8")
        assert "Expired Festival Offer" not in body

    # /offers shows 'Festival ended' and allows one-click cleanup via action=delete_ended
    offers_html = c.get("/offers").data.decode("utf-8")
    assert "Expired Festival Offer" in offers_html
    assert "Festival ended" in offers_html
    assert "Remove ended offers (1)" in offers_html

    post_with_csrf(c, "/offers", {"action": "delete_ended"}, page="/offers", follow_redirects=True)
    remaining = {r[0] for r in con.execute("SELECT name FROM offers").fetchall()}
    assert "Expired Festival Offer" not in remaining
    assert "General Active Offer" in remaining
    con.close()


def test_kalyani_qa_sheet_all_7_bugs_fixed(auth_client):
    """Covers BUG_01..BUG_07, TC_15 (-1 and 1.5), and TC_22 from Kalyani's QA spreadsheet."""
    from datetime import datetime, timedelta, timezone
    from app import IST, create_app, now_ist

    c, app = auth_client
    db_path = app.config["DB"]
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row

    # Seed products & combos (including legacy "(Placeholder price)" text for BUG_02)
    con.execute(
        "INSERT INTO products(name, cost, price, stock, menu_group, description) VALUES(?,?,?,?,?,?)",
        ("Veg Puff", 10, 20, 42, "for_1", "Flaky puff. (Placeholder price)"),
    )
    con.execute(
        "INSERT INTO products(name, cost, price, stock, menu_group, description) VALUES(?,?,?,?,?,?)",
        ("Milk Bread", 20, 40, 10, "for_1", "Soft bread."),
    )
    puff_id = con.execute("SELECT id FROM products WHERE name='Veg Puff'").fetchone()[0]
    bread_id = con.execute("SELECT id FROM products WHERE name='Milk Bread'").fetchone()[0]

    today_str = now_ist().date().isoformat()
    con.execute(
        "INSERT INTO combos(name, description, menu_scope, menu_group, combo_price, min_qty, notice_hours, is_active, created_at) "
        "VALUES('Quick Puff & Coffee', 'Puff combo. (Placeholder price)', 'regular', 'for_1', 70, 1, 0, 1, ?)",
        (f"{today_str}T10:00:00",),
    )
    c1 = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.execute("INSERT INTO combo_items(combo_id, product_id, qty) VALUES(?,?,1)", (c1, puff_id))
    con.execute(
        "INSERT INTO combos(name, description, menu_scope, menu_group, combo_price, min_qty, notice_hours, is_active, created_at) "
        "VALUES('Bread Breakfast Set', 'Morning bread. (Placeholder price)', 'regular', 'for_2', 90, 1, 0, 1, ?)",
        (f"{today_str}T10:00:00",),
    )
    c2 = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.execute("INSERT INTO combo_items(combo_id, product_id, qty) VALUES(?,?,1)", (c2, bread_id))

    # BUG_04: Offer on a product outside its availability window must NOT display on /, /events, /shop
    past_day = (now_ist().date() - timedelta(days=5)).isoformat()
    future_day = (now_ist().date() + timedelta(days=5)).isoformat()
    con.execute(
        "INSERT INTO products(name, cost, price, stock, menu_group, available_from, available_to) "
        "VALUES('Seasonal Ghost Cake', 100, 300, 5, 'parties', ?, ?)",
        (past_day, past_day),
    )
    ghost_pid = con.execute("SELECT id FROM products WHERE name='Seasonal Ghost Cake'").fetchone()[0]
    con.execute(
        "INSERT INTO offers(name, offer_type, value, product_id, start_date, end_date, is_active, created_at) "
        "VALUES('Hidden Cake Offer', 'flat', 40, ?, ?, ?, 1, ?)",
        (ghost_pid, past_day, future_day, f"{today_str}T09:00:00"),
    )
    con.commit()

    # Re-run create_app on same DB to verify startup cleanup strips "(Placeholder price)" (BUG_02)
    import os
    old_db_env = os.environ.get("BAKERY_DB")
    os.environ["BAKERY_DB"] = db_path
    try:
        app2 = create_app()
        app2.config["TESTING"] = True
        app2.config["SECRET_KEY"] = app.config["SECRET_KEY"]
    finally:
        if old_db_env is None:
            os.environ.pop("BAKERY_DB", None)
        else:
            os.environ["BAKERY_DB"] = old_db_env
    anon = app2.test_client()
    assert anon.get("/shop").status_code == 200
    assert "Placeholder price" not in (
        con.execute("SELECT description FROM products WHERE id=?", (puff_id,)).fetchone()[0] or ""
    )
    assert "Placeholder price" not in (
        con.execute("SELECT description FROM combos WHERE id=?", (c1,)).fetchone()[0] or ""
    )

    # BUG_01 (TC_02 & TC_03): Search filters BOTH products AND combos; random text shows no-results
    for q in ("puff", "PUFF"):
        html = anon.get(f"/shop?q={q}").data.decode("utf-8")
        assert "Veg Puff" in html
        assert "Quick Puff &amp; Coffee" in html
        assert "Milk Bread" not in html
        assert "Bread Breakfast Set" not in html
        assert "Placeholder price" not in html  # BUG_02
        assert 'id="menu-results"' in html and "scrollIntoView" in html  # BUG_03

    empty_html = anon.get("/shop?q=xyz123").data.decode("utf-8")
    assert "Veg Puff" not in empty_html
    assert "Quick Puff &amp; Coffee" not in empty_html
    assert "Bread Breakfast Set" not in empty_html
    assert "No items found for" in empty_html
    assert "No results found for" in empty_html

    # BUG_04: Offer on unavailable product is hidden everywhere
    for path in ("/", "/events", "/shop"):
        assert "Hidden Cake Offer" not in anon.get(path).data.decode("utf-8")

    # BUG_06: now_ist() matches UTC+05:30 wall clock
    expected_ist = datetime.now(timezone.utc).astimezone(IST).replace(tzinfo=None)
    assert abs((now_ist() - expected_ist).total_seconds()) < 5

    # Register & test TC_22 (customer signing in on Owner tab sees friendly explanation)
    cust_c = app2.test_client()
    post_with_csrf(
        cust_c,
        "/customer/register",
        {
            "name": "Kalyani",
            "email": "kalyani.qa@example.com",
            "phone": "9000000099",
            "password": "Password123!",
            "confirm_password": "Password123!",
        },
        page="/customer/register",
        follow_redirects=True,
    )
    post_with_csrf(cust_c, "/logout", {}, page="/shop")
    owner_tab_login = post_with_csrf(
        cust_c,
        "/login",
        {
            "card": "owner",
            "identifier": "kalyani.qa@example.com",
            "password": "Password123!",
        },
        page="/login",
        follow_redirects=True,
    ).data.decode("utf-8")
    assert "You signed in with a customer account" in owner_tab_login

    # TC_15: Cart rejects -1 and 1.5 cleanly
    post_with_csrf(cust_c, "/cart/add", {"product_id": str(puff_id), "qty": "2"}, page="/shop")
    for bad_qty in ("-1", "1.5"):
        resp_bad = post_with_csrf(
            cust_c,
            "/cart/update",
            {"product_id": str(puff_id), "qty": bad_qty},
            page="/cart",
            follow_redirects=True,
        ).data.decode("utf-8")
        assert "Please enter a valid quantity." in resp_bad

    # BUG_05 + BUG_06 + BUG_07: 200-char limit + counter + old >200 note wraps + explicit +05:30 IST + no double-shift + single payment label
    from app import format_ist_datetime, format_ist_time, now_ist_iso
    assert now_ist_iso().endswith("+05:30")
    # Zero double-shift checks
    assert format_ist_time("2027-01-02T09:21:00Z") == "14:51"
    assert format_ist_time("2027-01-02T09:21:00+00:00") == "14:51"
    assert format_ist_time("2027-01-02T14:51:00+05:30") == "14:51"
    assert format_ist_time("2027-01-02T14:51:00") == "14:51"
    assert format_ist_datetime("2027-01-02T14:51:00+05:30") == "2027-01-02 14:51"

    # Bug 03: 'All' pill includes ?group=all so JS keeps user at #menu-results
    assert 'href="/shop?group=all"' in anon.get("/shop").data.decode("utf-8")

    # Bug 05: Checkout & Bulk Orders show 0 / 200 counter and reject > 200 chars server-side
    con.execute(
        "INSERT INTO combos(name, description, menu_scope, menu_group, bulk_category, combo_price, min_qty, notice_hours, is_active, created_at) "
        "VALUES('Test Bulk Note Box', 'Bulk desc', 'bulk', 'parties', 'college_school', 70, 5, 24, 1, ?)",
        (f"{today_str}T10:00:00",),
    )
    tb_cid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.execute("INSERT INTO combo_items(combo_id, product_id, qty) VALUES(?,?,1)", (tb_cid, puff_id))
    con.commit()

    co_html = cust_c.get("/checkout").data.decode("utf-8")
    assert 'maxlength="200"' in co_html and "0 / 200" in co_html
    bulk_html_c = cust_c.get("/bulk-orders").data.decode("utf-8")
    assert 'data-note-counter=' in bulk_html_c

    over_resp = post_with_csrf(
        cust_c,
        "/checkout",
        {
            "fulfillment_type": "pickup",
            "payment_method": "cash_on_pickup",
            "delivery_phone": "9000000099",
            "order_notes": "X" * 201,
        },
        page="/checkout",
        follow_redirects=True,
    ).data.decode("utf-8")
    assert "200 characters or fewer" in over_resp

    # Valid <= 200-char order stores explicit +05:30 timestamp
    r_co = post_with_csrf(
        cust_c,
        "/checkout",
        {
            "fulfillment_type": "pickup",
            "payment_method": "cash_on_pickup",
            "delivery_phone": "9000000099",
            "order_notes": "A" * 195,
        },
        page="/checkout",
        follow_redirects=True,
    )
    cust_detail = r_co.data.decode("utf-8")
    bill_row = con.execute("SELECT id, created_at FROM bills ORDER BY id DESC LIMIT 1").fetchone()
    bill_id = bill_row[0]
    assert bill_row[1].endswith("+05:30")
    assert "Cash on pickup (Cash on pickup)" not in cust_detail
    assert "Cash on pickup" in cust_detail
    assert " IST" in cust_detail
    assert "wrap-text" in cust_detail

    # Old >200-char single-word note wraps cleanly in screen & print/download views
    old_long_note = "W" * 260
    con.execute("UPDATE bills SET order_notes=? WHERE id=?", (old_long_note, bill_id))
    con.commit()
    dl_html = cust_c.get(f"/my-orders/{bill_id}/download").data.decode("utf-8")
    assert "overflow-wrap: anywhere" in dl_html
    assert old_long_note in dl_html
    assert " IST" in dl_html
    assert "Cash on pickup (Cash on pickup)" not in dl_html

    owner_bill = c.get(f"/bills/{bill_id}").data.decode("utf-8")
    assert "Cash on pickup (Cash on pickup)" not in owner_bill
    assert " IST" in owner_bill
    assert "wrap-text" in owner_bill
    assert old_long_note in owner_bill

    # Bug 07: Verify single payment label on in-store cash, online paid, and online unpaid bills
    con.execute(
        """INSERT INTO bills(day, subtotal, discount_type, discount_value, discount_amount,
           taxable_amount, tax_percent, tax_amount, total, status, order_source,
           fulfillment_type, order_status, payment_method, payment_status, created_at)
           VALUES(?, 100, 'percent', 0, 0, 100, 5, 5, 105, 'active', 'in_store',
                  'in_store', 'delivered', 'cash', 'paid', ?)""",
        (today_str, now_ist_iso()),
    )
    instore_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.execute(
        """INSERT INTO bills(day, subtotal, discount_type, discount_value, discount_amount,
           taxable_amount, tax_percent, tax_amount, total, status, order_source,
           fulfillment_type, order_status, payment_method, payment_status, created_at)
           VALUES(?, 100, 'percent', 0, 0, 100, 5, 5, 105, 'active', 'online',
                  'delivery', 'new', 'razorpay', 'unpaid', ?)""",
        (today_str, now_ist_iso()),
    )
    rzp_unpaid_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.commit()
    instore_html = c.get(f"/bills/{instore_id}").data.decode("utf-8")
    assert "Paid (Cash)" in instore_html
    rzp_html = c.get(f"/bills/{rzp_unpaid_id}").data.decode("utf-8")
    assert "Unpaid (Razorpay)" in rzp_html
    assert "Unpaid (Unpaid)" not in rzp_html
    con.close()


def test_combo_images_and_5_demo_riders(auth_client):
    """Covers all 26 combo images, placeholder fallback, upload/remove, 5 demo riders, Picked Up->Out->Delivered, and strict isolation."""
    import io
    import os
    from app import DEFAULT_COMBO_IMAGES, create_app
    from seed import seed_demo_riders

    c, app = auth_client
    db_path = app.config["DB"]
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row

    # 1. Verify all 26 combo image files exist, are small (<= 75 KB), and CREDITS.md exists
    img_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "combo_images")
    assert len(DEFAULT_COMBO_IMAGES) == 26
    for cname, fname in DEFAULT_COMBO_IMAGES.items():
        fpath = os.path.join(img_dir, fname)
        assert os.path.isfile(fpath), f"Missing combo image for '{cname}': {fname}"
        assert os.path.getsize(fpath) <= 75 * 1024, f"Combo image too large: {fname}"
    assert os.path.isfile(os.path.join(img_dir, "CREDITS.md"))

    # 2. Seed products + combos (incl. one combo with NO built-in image to verify placeholder fallback)
    con.execute("INSERT INTO products(name, cost, price, stock, menu_group) VALUES('Veg Puff', 10, 20, 50, 'for_1')")
    con.execute("INSERT INTO products(name, cost, price, stock, menu_group) VALUES('Cold Coffee', 25, 60, 50, 'for_1')")
    puff_id = con.execute("SELECT id FROM products WHERE name='Veg Puff'").fetchone()[0]
    coffee_id = con.execute("SELECT id FROM products WHERE name='Cold Coffee'").fetchone()[0]

    now_str = "2027-01-02T10:00:00"
    con.execute(
        "INSERT INTO combos(name, description, menu_scope, menu_group, combo_price, min_qty, notice_hours, is_active, created_at) "
        "VALUES('Quick Puff & Coffee', 'Puff + coffee', 'regular', 'for_1', 70, 1, 0, 1, ?)",
        (now_str,),
    )
    reg_cid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.execute("INSERT INTO combo_items(combo_id, product_id, qty) VALUES(?,?,1)", (reg_cid, puff_id))
    con.execute("INSERT INTO combo_items(combo_id, product_id, qty) VALUES(?,?,1)", (reg_cid, coffee_id))

    con.execute(
        "INSERT INTO combos(name, description, menu_scope, menu_group, combo_price, min_qty, notice_hours, is_active, created_at) "
        "VALUES('Custom Mystery Combo', 'No built-in image', 'regular', 'for_2', 99, 1, 0, 1, ?)",
        (now_str,),
    )
    miss_cid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.execute("INSERT INTO combo_items(combo_id, product_id, qty) VALUES(?,?,1)", (miss_cid, puff_id))
    con.execute("INSERT INTO combo_items(combo_id, product_id, qty) VALUES(?,?,1)", (miss_cid, coffee_id))

    con.execute(
        "INSERT INTO combos(name, description, menu_scope, menu_group, bulk_category, combo_price, min_qty, notice_hours, is_active, created_at) "
        "VALUES('Student Snack Box', 'Snack box', 'bulk', 'parties', 'college_school', 70, 10, 24, 1, ?)",
        (now_str,),
    )
    bulk_cid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.execute("INSERT INTO combo_items(combo_id, product_id, qty) VALUES(?,?,1)", (bulk_cid, puff_id))
    con.commit()

    anon = app.test_client()
    shop_html = anon.get("/shop").data.decode("utf-8")
    assert "/static/combo_images/quick-puff-coffee.jpg" in shop_html
    assert 'alt="Quick Puff &amp; Coffee' in shop_html
    assert 'loading="lazy"' in shop_html
    assert "Photo placeholder" in shop_html  # Custom Mystery Combo fallback

    bulk_html = anon.get("/bulk-orders").data.decode("utf-8")
    assert "/static/combo_images/student-snack-box.svg" in bulk_html
    assert 'alt="Student Snack Box' in bulk_html

    # 3. Owner uploads and then removes a custom combo photo (valid 1x1 PNG magic bytes)
    tiny_png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    csrf_edit = get_csrf(c, f"/admin/combos/{reg_cid}/edit")
    r_up = c.post(
        f"/admin/combos/{reg_cid}/edit",
        data={
            "csrf_token": csrf_edit,
            "name": "Quick Puff & Coffee",
            "menu_group": "for_1",
            "combo_price": "70",
            "notice_hours": "0",
            "allow_preorder": "1",
            "is_active": "1",
            "description": "Updated photo combo",
            "item_pid": [str(puff_id), str(coffee_id)],
            "item_qty": ["1", "1"],
            "image": (io.BytesIO(tiny_png), "combo.png"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert r_up.status_code == 200
    uploaded_name = con.execute("SELECT image_path FROM combos WHERE id=?", (reg_cid,)).fetchone()[0]
    assert uploaded_name and uploaded_name.endswith(".png")
    assert f"/uploads/products/{uploaded_name}" in anon.get("/shop").data.decode("utf-8")

    # Remove uploaded photo -> falls back cleanly to built-in combo image
    post_with_csrf(
        c,
        f"/admin/combos/{reg_cid}/edit",
        {
            "name": "Quick Puff & Coffee",
            "menu_group": "for_1",
            "combo_price": "70",
            "notice_hours": "0",
            "allow_preorder": "1",
            "is_active": "1",
            "description": "Updated photo combo",
            "item_pid": [str(puff_id), str(coffee_id)],
            "item_qty": ["1", "1"],
            "remove_image": "1",
        },
        page=f"/admin/combos/{reg_cid}/edit",
        follow_redirects=True,
    )
    assert con.execute("SELECT image_path FROM combos WHERE id=?", (reg_cid,)).fetchone()[0] is None
    assert "/static/combo_images/quick-puff-coffee.jpg" in anon.get("/shop").data.decode("utf-8")

    # 4. Seed 5 demo riders with runtime-generated temp passwords
    rres = seed_demo_riders(db_path)
    assert len(rres["created"]) == 5
    riders = rres["created"]
    pw_map = {r["username"]: r["temp_password"] for r in riders}
    assert len(set(pw_map.values())) == 5  # all distinct random passwords

    # Assign 5 distinct delivery orders (one per rider)
    order_ids = {}
    for idx, r in enumerate(riders, start=1):
        rid = con.execute("SELECT id FROM users WHERE username=?", (r["username"],)).fetchone()[0]
        con.execute(
            """INSERT INTO bills(
                   day, customer_name, subtotal, discount_type, discount_value, discount_amount,
                   taxable_amount, tax_percent, tax_amount, total, status,
                   order_source, fulfillment_type, order_status, payment_method, payment_status,
                   delivery_address, delivery_phone, rider_id, tracking_active, created_at
               ) VALUES('2027-01-02', ?, 100, 'percent', 0, 0, 100, 5, 5, 105, 'active',
                        'online', 'delivery', 'ready', 'razorpay', 'paid', ?, '9000099999', ?, 0, '2027-01-02T12:00:00')""",
            (f"Customer {idx}", f"{idx} Bakery Street, Kakinada", rid),
        )
        order_ids[r["username"]] = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    con.commit()

    # 5. Each of the 5 riders logs in, sees ONLY their own order, cannot access owner/report pages,
    #    walks Picked Up -> Out for Delivery -> GPS update -> Delivered -> Logout
    for i, r in enumerate(riders):
        rc = app.test_client()
        uname = r["username"]
        my_oid = order_ids[uname]
        other_uname = riders[(i + 1) % 5]["username"]
        other_oid = order_ids[other_uname]

        r_login = post_with_csrf(
            rc,
            "/login",
            {"card": "rider", "identifier": uname, "password": pw_map[uname]},
            page="/login",
            follow_redirects=True,
        )
        dash = r_login.data.decode("utf-8")
        assert f"Order #{my_oid}" in dash
        assert f"Order #{other_oid}" not in dash
        assert "Mark Picked Up" in dash
        assert "Out for Delivery" in dash

        # Rider blocked from owner pages and profit reports
        for owner_url in ("/billing", "/reports", "/products", "/customers", "/admin/orders", "/admin/riders", "/settings"):
            blocked_html = rc.get(owner_url, follow_redirects=True).data.decode("utf-8")
            assert "Delivery Dashboard" in blocked_html
            assert "Profit" not in blocked_html

        # Rider CANNOT touch another rider's order
        csrf_r = get_csrf(rc, "/rider")
        assert rc.post(f"/rider/orders/{other_oid}/pickup", data={"csrf_token": csrf_r}).status_code == 403
        assert rc.post(f"/rider/orders/{other_oid}/start", data={"csrf_token": csrf_r}).status_code == 403
        assert rc.post(f"/rider/orders/{other_oid}/deliver", data={"csrf_token": csrf_r}).status_code == 403
        assert rc.post(f"/api/rider/orders/{other_oid}/location", json={"lat": 16.99, "lng": 82.25}, headers={"X-CSRF-Token": csrf_r}).status_code == 403

        # Mark Picked Up -> GPS sharing still REJECTED (409) before Out for Delivery!
        post_with_csrf(rc, f"/rider/orders/{my_oid}/pickup", {}, page="/rider", follow_redirects=True)
        assert con.execute("SELECT picked_up_at, tracking_active FROM bills WHERE id=?", (my_oid,)).fetchone()[0] is not None
        assert con.execute("SELECT tracking_active FROM bills WHERE id=?", (my_oid,)).fetchone()[0] == 0
        assert rc.post(f"/api/rider/orders/{my_oid}/location", json={"lat": 16.99, "lng": 82.25}, headers={"X-CSRF-Token": csrf_r}).status_code == 409

        # Out for Delivery -> GPS update SUCCEEDS (200)!
        post_with_csrf(rc, f"/rider/orders/{my_oid}/start", {}, page="/rider", follow_redirects=True)
        gps_ok = rc.post(f"/api/rider/orders/{my_oid}/location", json={"lat": 16.9912, "lng": 82.2485}, headers={"X-CSRF-Token": csrf_r})
        assert gps_ok.status_code == 200 and gps_ok.get_json()["ok"] is True

        # Delivered -> tracking_active=0 and further GPS updates REJECTED (409)!
        post_with_csrf(rc, f"/rider/orders/{my_oid}/deliver", {}, page="/rider", follow_redirects=True)
        row_done = con.execute("SELECT order_status, tracking_active, delivered_at FROM bills WHERE id=?", (my_oid,)).fetchone()
        assert row_done[0] == "delivered" and row_done[1] == 0 and row_done[2] is not None
        assert rc.post(f"/api/rider/orders/{my_oid}/location", json={"lat": 16.992, "lng": 82.249}, headers={"X-CSRF-Token": csrf_r}).status_code == 409

        # Logout
        post_with_csrf(rc, "/logout", {}, page="/rider")
        assert rc.get("/rider").status_code == 302

    # 6. Disabled rider cannot log in (and active session invalidated immediately)
    last_rider = riders[-1]
    last_rid = con.execute("SELECT id FROM users WHERE username=?", (last_rider["username"],)).fetchone()[0]
    rc_dis = app.test_client()
    post_with_csrf(rc_dis, "/login", {"card": "rider", "identifier": last_rider["username"], "password": pw_map[last_rider["username"]]}, page="/login", follow_redirects=True)
    assert rc_dis.get("/rider").status_code == 200
    post_with_csrf(c, f"/admin/riders/{last_rid}/toggle", {}, page="/admin/riders", follow_redirects=True)
    # Active session immediately invalidated
    assert rc_dis.get("/rider").status_code == 302
    # New login blocked with 403
    r_blocked = post_with_csrf(rc_dis, "/login", {"card": "rider", "identifier": last_rider["username"], "password": pw_map[last_rider["username"]]}, page="/login")
    assert r_blocked.status_code == 403
    assert "deactivated" in r_blocked.data.decode("utf-8").lower()
    con.close()



