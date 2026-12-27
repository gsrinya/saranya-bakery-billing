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
from seed import seed_database, seed_demo_customers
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
    r = c.get("/")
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
    post_with_csrf(c, "/logout", {}, page="/")
    assert "/login" in c.get("/").headers["Location"]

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
    assert r.headers["Location"] == "/"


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
        "/",
        {
            f"q{pid}": "4",
            "discount_type": "percent",
            "discount_value": "10",
            "tax_percent": "5",
        },
        page="/",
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
    r = post_with_csrf(c, "/", {f"q{pid}": "5"}, page="/", follow_redirects=True)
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
        "/",
        {f"q{pid}": "2", "discount_type": "flat", "discount_value": "5", "tax_percent": "5"},
        page="/",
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
    assert b"whole number" in post_with_csrf(c, "/", {f"q{pid}": "-1"}, page="/", follow_redirects=True).data
    assert b"whole number" in post_with_csrf(c, "/", {f"q{pid}": "1.5"}, page="/", follow_redirects=True).data
    assert b"cannot sell 99" in post_with_csrf(c, "/", {f"q{pid}": "99"}, page="/", follow_redirects=True).data
    assert b"at least one item" in post_with_csrf(c, "/", {f"q{pid}": "0"}, page="/", follow_redirects=True).data

    # Invalid discount and tax
    r = post_with_csrf(
        c,
        "/",
        {f"q{pid}": "1", "discount_type": "percent", "discount_value": "120", "tax_percent": "0"},
        page="/",
        follow_redirects=True,
    )
    assert b"between 0% and 100%" in r.data

    r = post_with_csrf(
        c,
        "/",
        {f"q{pid}": "1", "discount_type": "flat", "discount_value": "50", "tax_percent": "0"},
        page="/",
        follow_redirects=True,
    )
    assert b"cannot exceed the subtotal" in r.data

    r = post_with_csrf(
        c,
        "/",
        {f"q{pid}": "1", "discount_type": "percent", "discount_value": "-5", "tax_percent": "0"},
        page="/",
        follow_redirects=True,
    )
    assert b"0 or more" in r.data

    r = post_with_csrf(
        c,
        "/",
        {f"q{pid}": "1", "discount_type": "percent", "discount_value": "0", "tax_percent": "105"},
        page="/",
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

    page = c.get("/")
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
    r1 = c.post("/", data=payload, follow_redirects=True)
    r2 = c.post("/", data=payload, follow_redirects=True)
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

    post_with_csrf(c, "/logout", {}, page="/")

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
        c, "/", {f"q{pid}": "4", "discount_type": "percent", "discount_value": "0", "tax_percent": "5"}, page="/"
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
    r = c.get("/")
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
    }
    # Normal boundaries (0 and 3 orders, under ₹5,000)
    n0 = classify_customer(0, Decimal("0.00"), s)
    assert n0["category"] == "Normal" and n0["badge"] == "Bronze"
    assert n0["orders_to_next"] == 4
    assert "4 more orders" in n0["progress_text"]

    n3 = classify_customer(3, Decimal("4999.99"), s)
    assert n3["category"] == "Normal" and n3["badge"] == "Bronze"
    assert n3["orders_to_next"] == 1
    assert "₹0.01" in n3["progress_text"]

    # Spend >= ₹5,000 jumps straight to Star even with 1 order
    st_spend = classify_customer(1, Decimal("5000.00"), s)
    assert st_spend["category"] == "Star" and st_spend["badge"] == "Gold"

    # Regular boundaries (4 to 9 orders, under ₹5,000)
    r4 = classify_customer(4, Decimal("1200.00"), s)
    assert r4["category"] == "Regular" and r4["badge"] == "Silver"
    assert r4["orders_to_next"] == 6
    assert r4["spend_to_next"] == Decimal("3800.00")

    r9 = classify_customer(9, Decimal("4999.99"), s)
    assert r9["category"] == "Regular" and r9["badge"] == "Silver"
    assert r9["orders_to_next"] == 1
    assert r9["spend_to_next"] == Decimal("0.01")

    # Star by orders (10+ orders)
    st_orders = classify_customer(10, Decimal("500.00"), s)
    assert st_orders["category"] == "Star" and st_orders["badge"] == "Gold"
    assert "Top level reached" in st_orders["progress_text"]


def test_customer_details_require_login(auth_client):
    c, app = auth_client
    post_with_csrf(
        c, "/customers", {"name": "Private Person", "phone": "9000001234"}, page="/customers"
    )
    post_with_csrf(c, "/logout", {}, page="/")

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

    # With defaults (Regular >= 4 orders, Star >= 10 or ₹5,000), Priya has 3 orders / ₹1,500 -> Bronze · Normal
    html = c.get(f"/customers/{cid}").data.decode("utf-8")
    assert "Bronze · Normal" in html
    assert "1 more order to reach Regular (Silver)" in html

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

    # Lower Regular limit to 3 and Star spend to ₹1,500 -> Priya becomes Gold · Star immediately!
    post_with_csrf(
        c,
        "/settings",
        {
            "category_window_days": "90",
            "star_min_orders": "8",
            "star_min_spend": "1500",
            "regular_min_orders": "3",
            "bulk_min_items": "25",
        },
        page="/settings",
        follow_redirects=True,
    )
    html_after = c.get(f"/customers/{cid}").data.decode("utf-8")
    assert "Gold · Star" in html_after


def test_customer_crud_snapshots_and_walkin_default(auth_client):
    c, app = auth_client
    post_with_csrf(c, "/products", {"name": "Puff", "cost": "10", "price": "20", "stock": "50"})
    post_with_csrf(c, "/customers", {"name": "Amit Demo", "phone": "+91 98765-43210"}, page="/customers")

    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Puff'").fetchone()[0]
    cid = con.execute("SELECT id FROM customers WHERE name='Amit Demo'").fetchone()[0]
    phone = con.execute("SELECT phone FROM customers WHERE id=?", (cid,)).fetchone()[0]
    con.close()
    assert phone == "9876543210"

    # Bill #1 with default (Walk-in customer)
    post_with_csrf(c, "/", {f"q{pid}": "2", "customer_id": ""}, page="/")
    assert "Walk-in customer" in c.get("/bills/1").data.decode("utf-8")

    # Bill #2 assigned to Amit Demo
    post_with_csrf(c, "/", {f"q{pid}": "3", "customer_id": str(cid)}, page="/")
    assert "Amit Demo" in c.get("/bills/2").data.decode("utf-8")

    # Rename & delete customer -> old Bill #2 receipt keeps snapshot name 'Amit Demo'
    post_with_csrf(
        c, f"/customers/{cid}/edit", {"name": "Amit Updated", "phone": "9876543210"}, page=f"/customers/{cid}/edit"
    )
    post_with_csrf(c, f"/customers/{cid}/delete", {}, page="/customers", follow_redirects=True)
    b2_html = c.get("/bills/2").data.decode("utf-8")
    receipt_part = b2_html.split('<article class="card receipt">', 1)[1].split("</article>", 1)[0]
    assert "Amit Demo" in receipt_part
    assert "Amit Updated" not in receipt_part


def test_bulk_orders_and_combined_filters(auth_client):
    c, app = auth_client
    post_with_csrf(c, "/products", {"name": "Bun", "cost": "5", "price": "10", "stock": "200"})
    post_with_csrf(c, "/customers", {"name": "Kiran Demo", "phone": "9000000022"}, page="/customers")

    con = sqlite3.connect(app.config["DB"])
    pid = con.execute("SELECT id FROM products WHERE name='Bun'").fetchone()[0]
    cid = con.execute("SELECT id FROM customers WHERE name='Kiran Demo'").fetchone()[0]
    con.close()

    # Bill #1: 24 items -> Regular (default bulk limit is 25)
    post_with_csrf(c, "/", {f"q{pid}": "24", "customer_id": str(cid)}, page="/")
    # Bill #2: 25 items -> Bulk
    post_with_csrf(c, "/", {f"q{pid}": "25", "customer_id": str(cid)}, page="/")
    # Bill #3: Walk-in 30 items -> Bulk
    post_with_csrf(c, "/", {f"q{pid}": "30", "customer_id": ""}, page="/")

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


def test_seed_demo_customers_creates_all_tiers_and_bulk(tmp_path):
    db_path = str(tmp_path / "full_demo.db")
    seed_database(db_path)
    res = seed_demo_customers(db_path)
    assert res["skipped"] is False
    assert res["customers"] == 5
    # Idempotent second call
    assert seed_demo_customers(db_path)["skipped"] is True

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
    assert "Ananya Demo" in cust_html
    assert "Karthik Demo" in cust_html
    assert "Meera Demo" in cust_html
    assert "Rohan Demo" in cust_html
    assert "Divya Demo" in cust_html


def test_sankranti_theme_auto_dates_preview_off_and_animations(auth_client):
    c, app = auth_client

    # Default on non-festival day (2026-12-27) -> normal design
    normal_html = c.get("/").data.decode("utf-8")
    assert "theme-sankranti" not in normal_html
    assert "fest-banner" not in normal_html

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
        "/",
        {f"q{pid}": "4", "discount_type": "percent", "discount_value": "10", "tax_percent": "5"},
        page="/",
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
    no_anim_html = c.get("/").data.decode("utf-8")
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
        c, "/", {f"q{prod['id']}": "2", "tax_percent": "5"}, page="/", follow_redirects=True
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
    # Give Star Cust ₹6,000 active bill today to qualify as Star
    with con:
        con.execute(
            """INSERT INTO bills(day, customer_id, customer_name, subtotal, discount_type,
               discount_value, discount_amount, taxable_amount, tax_percent, tax_amount,
               total, status, created_at)
               VALUES(?, ?, 'Star Cust', 6000, 'percent', 0, 0, 6000, 0, 0, 6000, 'active', ?)""",
            (today_iso, star_id, f"{today_iso}T09:00:00"),
        )
    con.close()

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
        "/",
        {f"q{pid}": "1", "customer_id": str(norm_id), "require_star_offer_id": str(oid)},
        page="/",
        follow_redirects=True,
    )
    assert b"only for Star (Gold) customers" in bad.data

    # Normal customer buying without flag does NOT get the Star offer (pays full ₹160.00)
    r_norm = post_with_csrf(
        c, "/", {f"q{pid}": "1", "customer_id": str(norm_id)}, page="/", follow_redirects=True
    )
    assert "₹160.00" in r_norm.data.decode("utf-8")
    assert "Star Eid Special" not in r_norm.data.decode("utf-8")

    # Star customer DOES get the Star offer automatically (pays ₹120.00)
    r_star = post_with_csrf(
        c, "/", {f"q{pid}": "1", "customer_id": str(star_id)}, page="/", follow_redirects=True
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
    assert guest.get("/").status_code == 302
    assert "/login" in guest.get("/").headers["Location"]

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
        "/",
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
    assert own_acc.headers["Location"] == "/"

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
    assert as_owner_via_cust_card.headers["Location"] == "/"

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
    post_with_csrf(owner_c, "/", {f"q{pid}": "1"}, page="/", follow_redirects=True)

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
    assert b"cannot move from New to Delivered" in bad_jump.data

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
    # Server total = 2 * ₹100 = ₹200 + 5% GST (₹10) = ₹210.00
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
    assert "₹210.00" in placed_html
    assert "Star Pista ₹20" not in placed_html
    assert "Cash on pickup" in placed_html
    assert "New" in placed_html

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
    assert "₹210.00" in dl_html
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
    assert ord_json["amount"] == 21000
    assert test_secret not in ord_resp.data.decode("utf-8")  # NEVER leak secret!
    assert seen_amounts == [21000]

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
    assert "₹210.00" in sent[0]["text"] and "₹210.00" in sent[0]["html"]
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
    assert 'data-brand-logo="version-c"' in owner_c.get("/").data.decode("utf-8")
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
    for protected in ("/", "/reports", "/products", "/customers", "/admin/orders", "/settings", "/my-orders", "/checkout"):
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
