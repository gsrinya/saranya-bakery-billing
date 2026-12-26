from datetime import date
from decimal import Decimal
import re
import sqlite3

import pytest

from app import calculate_bill, create_app, format_inr, parse_non_negative_decimal
from seed import seed_database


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
    assert b"Invalid username or password" in r.data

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
    assert "2026-12" in nov_html

    # Check December pure-waste day: Loss ₹30.00
    dec_html = c.get("/reports?day=2026-12-05").data.decode("utf-8")
    assert "Loss ₹30.00" in dec_html

    # Bills list filter works
    bills_html = c.get("/bills?day=2026-11-10").data.decode("utf-8")
    assert "#1" in bills_html
    assert "₹105.00" in bills_html
    empty_bills = c.get("/bills?day=2026-12-05").data.decode("utf-8")
    assert "No bills found" in empty_bills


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
    assert b"Signed in as owner" in r_ok.data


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
