from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
import hmac
import os
import secrets
import sqlite3
import time
from urllib.parse import urlsplit

from flask import (
    Flask,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

PENNY = Decimal("0.01")
ZERO = Decimal("0.00")
HUNDRED = Decimal("100")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE COLLATE NOCASE NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE COLLATE NOCASE NOT NULL,
    cost REAL NOT NULL CHECK (cost >= 0),
    price REAL NOT NULL CHECK (price >= 0),
    stock INTEGER NOT NULL CHECK (stock >= 0)
);

CREATE TABLE IF NOT EXISTS bills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    subtotal REAL NOT NULL CHECK (subtotal >= 0),
    discount_type TEXT NOT NULL CHECK (discount_type IN ('percent', 'flat')),
    discount_value REAL NOT NULL CHECK (discount_value >= 0),
    discount_amount REAL NOT NULL CHECK (discount_amount >= 0),
    taxable_amount REAL NOT NULL CHECK (taxable_amount >= 0),
    tax_percent REAL NOT NULL CHECK (tax_percent >= 0 AND tax_percent <= 100),
    tax_amount REAL NOT NULL CHECK (tax_amount >= 0),
    total REAL NOT NULL CHECK (total >= 0),
    idempotency_key TEXT UNIQUE,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'voided')),
    voided_at TEXT,
    void_reason TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bill_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bill_id INTEGER NOT NULL,
    product_id INTEGER,
    product_name TEXT NOT NULL,
    qty INTEGER NOT NULL CHECK (qty > 0),
    unit_cost REAL NOT NULL CHECK (unit_cost >= 0),
    unit_price REAL NOT NULL CHECK (unit_price >= 0),
    line_subtotal REAL NOT NULL CHECK (line_subtotal >= 0),
    line_discount REAL NOT NULL CHECK (line_discount >= 0),
    line_sales REAL NOT NULL CHECK (line_sales >= 0),
    line_tax REAL NOT NULL CHECK (line_tax >= 0),
    line_cost REAL NOT NULL CHECK (line_cost >= 0),
    FOREIGN KEY (bill_id) REFERENCES bills(id) ON DELETE CASCADE,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS waste (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    product_id INTEGER,
    product_name TEXT NOT NULL,
    qty INTEGER NOT NULL CHECK (qty > 0),
    unit_cost REAL NOT NULL CHECK (unit_cost >= 0),
    cost REAL NOT NULL CHECK (cost >= 0),
    created_at TEXT NOT NULL,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_bills_day ON bills(day);
CREATE INDEX IF NOT EXISTS idx_bill_items_bill_id ON bill_items(bill_id);
CREATE INDEX IF NOT EXISTS idx_waste_day ON waste(day);
"""


def to_money(value) -> Decimal:
    return Decimal(str(value)).quantize(PENNY, rounding=ROUND_HALF_UP)


def format_inr(value) -> str:
    """Format a number in Indian rupee notation, e.g. 123456.5 -> ₹1,23,456.50."""
    amount = to_money(value or 0)
    sign = "-" if amount < ZERO else ""
    whole, frac = f"{abs(amount):.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups) + "," + tail
    return f"{sign}₹{whole}.{frac}"


def parse_non_negative_decimal(raw: str | None) -> Decimal | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text or "e" in text.lower():
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    if not value.is_finite() or value < ZERO:
        return None
    # Reject silent rounding of extra decimal places (e.g. 10.555).
    if value.as_tuple().exponent < -2:
        return None
    return value


def parse_non_negative_int(raw: str | None) -> int | None:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        value = int(text)
    except ValueError:
        return None
    if value < 0:
        return None
    return value


def parse_iso_day(raw: str | None) -> tuple[str, bool]:
    if not raw:
        return date.today().isoformat(), True
    text = raw.strip()
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return date.today().isoformat(), False
    return parsed.isoformat(), True


def safe_next_url(target: str | None) -> str:
    if not target:
        return url_for("billing")
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or not target.startswith("/") or target.startswith("//"):
        return url_for("billing")
    return target


def calculate_bill(
    picked: list[tuple[sqlite3.Row, int]],
    discount_type: str,
    discount_value: Decimal,
    tax_percent: Decimal,
) -> dict:
    """Compute exact bill totals and per-item allocations in paise."""
    if discount_type not in ("percent", "flat"):
        raise ValueError("Discount type must be percentage or flat rupee amount.")
    if not picked:
        raise ValueError("Enter a quantity for at least one item.")
    if discount_value < ZERO:
        raise ValueError("Discount cannot be negative.")
    if tax_percent < ZERO or tax_percent > HUNDRED:
        raise ValueError("Tax must be between 0% and 100%.")

    raw_items = []
    subtotal = ZERO
    for product, qty in picked:
        if qty <= 0:
            raise ValueError("Item quantity must be greater than zero.")
        unit_price = to_money(product["price"])
        unit_cost = to_money(product["cost"])
        line_subtotal = to_money(unit_price * qty)
        line_cost = to_money(unit_cost * qty)
        subtotal += line_subtotal
        raw_items.append(
            {
                "product_id": product["id"],
                "product_name": product["name"],
                "qty": qty,
                "unit_cost": unit_cost,
                "unit_price": unit_price,
                "line_subtotal": line_subtotal,
                "line_cost": line_cost,
            }
        )

    subtotal = to_money(subtotal)
    if discount_type == "percent":
        if discount_value > HUNDRED:
            raise ValueError("Percentage discount must be between 0% and 100%.")
        discount_amount = to_money(subtotal * discount_value / HUNDRED)
    else:
        if discount_value > subtotal:
            raise ValueError(
                f"Flat discount cannot exceed the subtotal ({format_inr(subtotal)})."
            )
        discount_amount = to_money(discount_value)

    taxable_amount = to_money(subtotal - discount_amount)
    tax_amount = to_money(taxable_amount * tax_percent / HUNDRED)
    total = to_money(taxable_amount + tax_amount)

    # Share discount and tax using running totals, so rounding never goes negative.
    items = []
    cum_subtotal = cum_discount = cum_sales = cum_tax = ZERO

    for item in raw_items:
        cum_subtotal += item["line_subtotal"]
        new_discount = (
            to_money(discount_amount * cum_subtotal / subtotal) if subtotal > ZERO else ZERO
        )
        line_discount = new_discount - cum_discount
        cum_discount = new_discount
        line_sales = item["line_subtotal"] - line_discount
        cum_sales += line_sales
        new_tax = (
            to_money(tax_amount * cum_sales / taxable_amount) if taxable_amount > ZERO else ZERO
        )
        line_tax = new_tax - cum_tax
        cum_tax = new_tax

        items.append(
            {
                **item,
                "line_discount": line_discount,
                "line_sales": line_sales,
                "line_tax": line_tax,
            }
        )

    return {
        "subtotal": subtotal,
        "discount_type": discount_type,
        "discount_value": to_money(discount_value),
        "discount_amount": discount_amount,
        "taxable_amount": taxable_amount,
        "tax_percent": to_money(tax_percent),
        "tax_amount": tax_amount,
        "total": total,
        "items": items,
    }


def create_app() -> Flask:
    application = Flask(__name__)

    env_secret = os.environ.get("SECRET_KEY")
    if env_secret:
        application.secret_key = env_secret
    else:
        application.secret_key = secrets.token_hex(32)
        application.config["EPHEMERAL_SECRET"] = True

    application.config["DB"] = os.environ.get("BAKERY_DB", "bakery.db")
    application.config["BAKERY_NAME"] = os.environ.get("BAKERY_NAME", "SARANYA BAKERY")
    application.config["BAKERY_CAPTION"] = os.environ.get(
        "BAKERY_CAPTION", "AS PURE AS SWAMIJI BLESSINGS"
    )
    application.config["SESSION_COOKIE_HTTPONLY"] = True
    application.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    application.config["SESSION_COOKIE_SECURE"] = (
        os.environ.get("BAKERY_SECURE_COOKIE") == "1"
    )
    application.config["LOGIN_ATTEMPTS"] = {}
    application.config["LOGIN_MAX_ATTEMPTS"] = 5
    application.config["LOGIN_LOCKOUT_SECONDS"] = 300

    application.jinja_env.filters["inr"] = format_inr

    def ensure_schema_upgrades(con: sqlite3.Connection) -> None:
        bill_cols = {r[1] for r in con.execute("PRAGMA table_info(bills)").fetchall()}
        if "idempotency_key" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN idempotency_key TEXT")
            con.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_bills_idempotency_key ON bills(idempotency_key)"
            )
        if "status" not in bill_cols:
            con.execute(
                "ALTER TABLE bills ADD COLUMN status TEXT NOT NULL DEFAULT 'active' "
                "CHECK (status IN ('active', 'voided'))"
            )
        if "voided_at" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN voided_at TEXT")
        if "void_reason" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN void_reason TEXT")

    def get_db() -> sqlite3.Connection:
        con = getattr(g, "db", None)
        if con is None:
            con = sqlite3.connect(application.config["DB"], isolation_level=None, timeout=5.0)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA foreign_keys = ON")
            con.execute("PRAGMA busy_timeout = 5000")
            con.execute("PRAGMA journal_mode = WAL")
            con.executescript(SCHEMA)
            ensure_schema_upgrades(con)
            g.db = con
        return con

    @contextmanager
    def transaction(con: sqlite3.Connection):
        con.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            con.execute("ROLLBACK")
            raise
        else:
            con.execute("COMMIT")

    @application.teardown_appcontext
    def close_db(_exc):
        con = g.pop("db", None)
        if con is not None:
            con.close()

    def seed_env_user(con: sqlite3.Connection) -> None:
        env_user = (os.environ.get("BAKERY_USERNAME") or "").strip()
        env_pass = os.environ.get("BAKERY_PASSWORD") or ""
        if not env_user or not env_pass:
            return
        if con.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            return
        with transaction(con):
            con.execute(
                "INSERT OR IGNORE INTO users(username, password_hash, created_at) VALUES(?,?,?)",
                (
                    env_user,
                    generate_password_hash(env_pass),
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )

    def has_users(con: sqlite3.Connection) -> bool:
        seed_env_user(con)
        return con.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None

    def get_csrf_token() -> str:
        token = session.get("_csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["_csrf_token"] = token
        return token

    @application.context_processor
    def inject_template_helpers():
        return {
            "csrf_token": get_csrf_token(),
            "current_user": session.get("username"),
            "today_iso": date.today().isoformat(),
            "csp_nonce": getattr(g, "csp_nonce", ""),
            "bakery_name": application.config["BAKERY_NAME"],
            "bakery_caption": application.config["BAKERY_CAPTION"],
        }

    @application.before_request
    def check_csrf():
        g.csp_nonce = secrets.token_urlsafe(16)
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            expected = session.get("_csrf_token")
            submitted = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
            if not expected or not submitted or not hmac.compare_digest(expected, submitted):
                abort(400, description="Security check failed (invalid CSRF token). Please refresh and try again.")

    @application.after_request
    def add_security_headers(response):
        nonce = getattr(g, "csp_nonce", "")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
        )
        return response

    def login_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            con = get_db()
            if not has_users(con):
                return redirect(url_for("setup"))
            user_id = session.get("user_id")
            if not user_id:
                return redirect(url_for("login", next=request.full_path.rstrip("?")))
            user = con.execute(
                "SELECT id, username FROM users WHERE id=?", (user_id,)
            ).fetchone()
            if user is None:
                session.clear()
                return redirect(url_for("login"))
            return view(*args, **kwargs)

        return wrapped

    @application.route("/setup", methods=["GET", "POST"])
    def setup():
        con = get_db()
        if has_users(con):
            return redirect(url_for("billing") if session.get("user_id") else url_for("login"))

        username = ""
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            confirm = request.form.get("confirm_password", "")
            if not username or len(username) < 3:
                flash("Username must be at least 3 characters.", "error")
            elif len(password) < 6:
                flash("Password must be at least 6 characters.", "error")
            elif password != confirm:
                flash("Passwords do not match.", "error")
            else:
                try:
                    with transaction(con):
                        cur = con.execute(
                            "INSERT INTO users(username, password_hash, created_at) VALUES(?,?,?)",
                            (
                                username,
                                generate_password_hash(password),
                                datetime.now().isoformat(timespec="seconds"),
                            ),
                        )
                except sqlite3.IntegrityError:
                    flash("That username is already taken.", "error")
                else:
                    session.clear()
                    session["user_id"] = cur.lastrowid
                    session["username"] = username
                    get_csrf_token()
                    flash("Owner account created. Welcome!", "success")
                    return redirect(url_for("billing"))

        return render_template("setup.html", username=username)

    @application.route("/login", methods=["GET", "POST"])
    def login():
        con = get_db()
        if not has_users(con):
            return redirect(url_for("setup"))
        if session.get("user_id"):
            return redirect(url_for("billing"))

        next_url = request.values.get("next", "")
        username = ""
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            attempts_store = application.config["LOGIN_ATTEMPTS"]
            max_attempts = application.config["LOGIN_MAX_ATTEMPTS"]
            lockout = application.config["LOGIN_LOCKOUT_SECONDS"]
            key = (request.remote_addr or "local", username.lower())
            now_ts = time.monotonic()
            recent = [ts for ts in attempts_store.get(key, []) if now_ts - ts < lockout]

            if len(recent) >= max_attempts:
                attempts_store[key] = recent
                flash(
                    "Too many failed login attempts. Please wait a few minutes and try again.",
                    "error",
                )
                return render_template("login.html", next_url=next_url, username=username), 429

            user = con.execute(
                "SELECT id, username, password_hash FROM users WHERE username=?",
                (username,),
            ).fetchone()
            if user and check_password_hash(user["password_hash"], password):
                attempts_store.pop(key, None)
                session.clear()
                session["user_id"] = user["id"]
                session["username"] = user["username"]
                get_csrf_token()
                flash(f"Signed in as {user['username']}.", "success")
                return redirect(safe_next_url(next_url))

            recent.append(now_ts)
            attempts_store[key] = recent
            remaining = max_attempts - len(recent)
            if remaining > 0:
                flash(
                    f"Invalid username or password. ({remaining} attempt{'s' if remaining != 1 else ''} left.)",
                    "error",
                )
            else:
                flash(
                    "Too many failed login attempts. Please wait a few minutes and try again.",
                    "error",
                )

        return render_template("login.html", next_url=next_url, username=username)

    @application.route("/account/password", methods=["GET", "POST"])
    @login_required
    def change_password():
        con = get_db()
        if request.method == "POST":
            current_pw = request.form.get("current_password", "")
            new_pw = request.form.get("new_password", "")
            confirm_pw = request.form.get("confirm_password", "")
            user = con.execute(
                "SELECT id, username, password_hash FROM users WHERE id=?",
                (session["user_id"],),
            ).fetchone()
            if not user or not check_password_hash(user["password_hash"], current_pw):
                flash("Current password is incorrect.", "error")
            elif len(new_pw) < 6:
                flash("New password must be at least 6 characters.", "error")
            elif new_pw != confirm_pw:
                flash("New passwords do not match.", "error")
            else:
                with transaction(con):
                    con.execute(
                        "UPDATE users SET password_hash=? WHERE id=?",
                        (generate_password_hash(new_pw), user["id"]),
                    )
                uid, uname = user["id"], user["username"]
                session.clear()
                session["user_id"] = uid
                session["username"] = uname
                get_csrf_token()
                flash("Password updated successfully.", "success")
                return redirect(url_for("billing"))

        return render_template("password.html")

    @application.post("/logout")
    @login_required
    def logout():
        session.clear()
        get_csrf_token()
        flash("You have been signed out.", "info")
        return redirect(url_for("login"))

    @application.route("/", methods=["GET", "POST"])
    @login_required
    def billing():
        con = get_db()
        products_list = con.execute(
            "SELECT * FROM products ORDER BY name COLLATE NOCASE"
        ).fetchall()

        if request.method == "POST":
            idem_key = (request.form.get("idempotency_key") or "").strip() or None
            if idem_key:
                existing = con.execute(
                    "SELECT id FROM bills WHERE idempotency_key=?", (idem_key,)
                ).fetchone()
                if existing:
                    flash(f"Bill #{existing['id']} was already saved.", "info")
                    return redirect(url_for("view_bill", bill_id=existing["id"]))

            discount_type = request.form.get("discount_type", "percent").strip()
            discount_raw = request.form.get("discount_value", "0").strip() or "0"
            tax_raw = request.form.get("tax_percent", "0").strip() or "0"

            discount_value = parse_non_negative_decimal(discount_raw)
            tax_percent = parse_non_negative_decimal(tax_raw)

            if discount_type not in ("percent", "flat"):
                flash("Choose either % or ₹ for the discount.", "error")
                return redirect(url_for("billing"))
            if discount_value is None:
                flash("Discount must be a valid number (0 or more, up to 2 decimal places).", "error")
                return redirect(url_for("billing"))
            if tax_percent is None or tax_percent > HUNDRED:
                flash("Tax must be a valid percentage between 0 and 100.", "error")
                return redirect(url_for("billing"))

            picked = []
            for p in products_list:
                raw_qty = request.form.get(f"q{p['id']}", "0").strip()
                if raw_qty == "":
                    raw_qty = "0"
                qty = parse_non_negative_int(raw_qty)
                if qty is None:
                    flash(f"{p['name']}: enter a whole number of 0 or more.", "error")
                    return redirect(url_for("billing"))
                if qty > p["stock"]:
                    flash(
                        f"{p['name']}: cannot sell {qty} — only {p['stock']} in stock.",
                        "error",
                    )
                    return redirect(url_for("billing"))
                if qty > 0:
                    picked.append((p, qty))

            try:
                summary = calculate_bill(picked, discount_type, discount_value, tax_percent)
            except ValueError as err:
                flash(str(err), "error")
                return redirect(url_for("billing"))

            now = datetime.now()
            day_iso = now.date().isoformat()
            created_at = now.isoformat(timespec="seconds")

            try:
                with transaction(con):
                    if idem_key:
                        dup = con.execute(
                            "SELECT id FROM bills WHERE idempotency_key=?", (idem_key,)
                        ).fetchone()
                        if dup:
                            flash(f"Bill #{dup['id']} was already saved.", "info")
                            return redirect(url_for("view_bill", bill_id=dup["id"]))

                    for item in summary["items"]:
                        cur = con.execute(
                            "UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?",
                            (item["qty"], item["product_id"], item["qty"]),
                        )
                        if cur.rowcount != 1:
                            raise ValueError(
                                f"Insufficient stock for {item['product_name']}. Please try again."
                            )

                    bill_cur = con.execute(
                        """INSERT INTO bills(
                            day, subtotal, discount_type, discount_value, discount_amount,
                            taxable_amount, tax_percent, tax_amount, total, idempotency_key, created_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            day_iso,
                            float(summary["subtotal"]),
                            summary["discount_type"],
                            float(summary["discount_value"]),
                            float(summary["discount_amount"]),
                            float(summary["taxable_amount"]),
                            float(summary["tax_percent"]),
                            float(summary["tax_amount"]),
                            float(summary["total"]),
                            idem_key,
                            created_at,
                        ),
                    )
                    bill_id = bill_cur.lastrowid

                    for item in summary["items"]:
                        con.execute(
                            """INSERT INTO bill_items(
                                bill_id, product_id, product_name, qty, unit_cost, unit_price,
                                line_subtotal, line_discount, line_sales, line_tax, line_cost
                            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                bill_id,
                                item["product_id"],
                                item["product_name"],
                                item["qty"],
                                float(item["unit_cost"]),
                                float(item["unit_price"]),
                                float(item["line_subtotal"]),
                                float(item["line_discount"]),
                                float(item["line_sales"]),
                                float(item["line_tax"]),
                                float(item["line_cost"]),
                            ),
                        )
            except ValueError as err:
                flash(str(err), "error")
                return redirect(url_for("billing"))
            except sqlite3.IntegrityError:
                if idem_key:
                    existing = con.execute(
                        "SELECT id FROM bills WHERE idempotency_key=?", (idem_key,)
                    ).fetchone()
                    if existing:
                        flash(f"Bill #{existing['id']} was already saved.", "info")
                        return redirect(url_for("view_bill", bill_id=existing["id"]))
                flash("Could not save bill. Please try again.", "error")
                return redirect(url_for("billing"))
            except sqlite3.Error:
                flash("Could not save bill. Please try again.", "error")
                return redirect(url_for("billing"))

            flash(f"Bill #{bill_id} saved. Total {format_inr(summary['total'])}.", "success")
            return redirect(url_for("view_bill", bill_id=bill_id))

        return render_template(
            "billing.html",
            products=products_list,
            idempotency_key=secrets.token_urlsafe(16),
        )

    @application.route("/bills")
    @login_required
    def bills():
        con = get_db()
        per_page = 20
        page = parse_non_negative_int(request.args.get("page")) or 1
        if page < 1:
            page = 1
        day_param = request.args.get("day", "").strip()
        if day_param:
            day_filter, valid = parse_iso_day(day_param)
            if not valid:
                flash("Invalid date filter; showing all recent bills.", "error")
                day_filter = ""
        else:
            day_filter = ""

        where_sql = "WHERE b.day = ?" if day_filter else ""
        params: tuple = (day_filter,) if day_filter else ()
        total_count = con.execute(
            f"SELECT COUNT(*) FROM bills b {where_sql}", params
        ).fetchone()[0]
        total_pages = max(1, (total_count + per_page - 1) // per_page)
        if page > total_pages:
            page = total_pages
        offset = (page - 1) * per_page

        rows = con.execute(
            f"""SELECT b.*, COALESCE(SUM(bi.qty), 0) AS item_count
                FROM bills b
                LEFT JOIN bill_items bi ON bi.bill_id = b.id
                {where_sql}
                GROUP BY b.id
                ORDER BY b.id DESC
                LIMIT ? OFFSET ?""",
            (*params, per_page, offset),
        ).fetchall()
        return render_template(
            "bills.html",
            bills=rows,
            day=day_filter,
            page=page,
            total_pages=total_pages,
            total_count=total_count,
        )

    @application.route("/bills/<int:bill_id>")
    @login_required
    def view_bill(bill_id: int):
        con = get_db()
        bill = con.execute("SELECT * FROM bills WHERE id=?", (bill_id,)).fetchone()
        if bill is None:
            abort(404, description="Bill not found.")
        items = con.execute(
            "SELECT * FROM bill_items WHERE bill_id=? ORDER BY id ASC", (bill_id,)
        ).fetchall()
        return render_template("bill_print.html", bill=bill, items=items)

    @application.post("/bills/<int:bill_id>/void")
    @login_required
    def void_bill(bill_id: int):
        con = get_db()
        reason = request.form.get("reason", "").strip()[:200]
        bill = con.execute("SELECT id, status FROM bills WHERE id=?", (bill_id,)).fetchone()
        if bill is None:
            abort(404, description="Bill not found.")
        if bill["status"] == "voided":
            flash(f"Bill #{bill_id} is already voided.", "info")
            return redirect(url_for("view_bill", bill_id=bill_id))

        now_iso = datetime.now().isoformat(timespec="seconds")
        restored_items = 0
        with transaction(con):
            cur = con.execute(
                "UPDATE bills SET status='voided', voided_at=?, void_reason=? "
                "WHERE id=? AND status='active'",
                (now_iso, reason or None, bill_id),
            )
            if cur.rowcount != 1:
                flash(f"Bill #{bill_id} is already voided.", "info")
                return redirect(url_for("view_bill", bill_id=bill_id))

            items = con.execute(
                "SELECT product_id, qty FROM bill_items WHERE bill_id=?", (bill_id,)
            ).fetchall()
            for item in items:
                if item["product_id"] is not None:
                    upd = con.execute(
                        "UPDATE products SET stock = stock + ? WHERE id = ?",
                        (item["qty"], item["product_id"]),
                    )
                    if upd.rowcount == 1:
                        restored_items += item["qty"]

        flash(
            f"Bill #{bill_id} voided. Restored {restored_items} item"
            f"{'s' if restored_items != 1 else ''} to stock and removed from reports.",
            "success",
        )
        return redirect(url_for("view_bill", bill_id=bill_id))

    @application.route("/products", methods=["GET", "POST"])
    @login_required
    def products():
        con = get_db()
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            cost = parse_non_negative_decimal(request.form.get("cost"))
            price = parse_non_negative_decimal(request.form.get("price"))
            stock = parse_non_negative_int(request.form.get("stock"))

            if not name:
                flash("Enter a product name.", "error")
            elif cost is None or price is None or stock is None:
                flash("Cost, price, and stock must be valid numbers of 0 or more.", "error")
            else:
                try:
                    with transaction(con):
                        con.execute(
                            "INSERT INTO products(name, cost, price, stock) VALUES(?,?,?,?)",
                            (name, float(to_money(cost)), float(to_money(price)), stock),
                        )
                    flash(f"Added {name}.", "success")
                    if price < cost:
                        flash(
                            f"Heads up: {name}'s selling price ({format_inr(price)}) "
                            f"is below its cost ({format_inr(cost)}).",
                            "info",
                        )
                except sqlite3.IntegrityError:
                    flash(
                        f"'{name}' already exists. Use Edit to update it.",
                        "error",
                    )
            return redirect(url_for("products"))

        rows = con.execute("SELECT * FROM products ORDER BY name COLLATE NOCASE").fetchall()
        recent_waste = con.execute(
            "SELECT * FROM waste ORDER BY id DESC LIMIT 15"
        ).fetchall()
        return render_template("products.html", products=rows, recent_waste=recent_waste)

    @application.post("/products/<int:pid>/restock")
    @login_required
    def restock_product(pid: int):
        con = get_db()
        product = con.execute("SELECT id, name FROM products WHERE id=?", (pid,)).fetchone()
        if product is None:
            flash("Product not found.", "error")
            return redirect(url_for("products"))
        qty = parse_non_negative_int(request.form.get("qty"))
        if qty is None or qty <= 0:
            flash("Restock quantity must be a whole number of 1 or more.", "error")
            return redirect(url_for("products"))
        with transaction(con):
            con.execute(
                "UPDATE products SET stock = stock + ? WHERE id = ?", (qty, pid)
            )
        flash(f"Added {qty} to {product['name']} stock.", "success")
        return redirect(url_for("products"))

    @application.route("/products/<int:pid>/edit", methods=["GET", "POST"])
    @login_required
    def edit_product(pid: int):
        con = get_db()
        product = con.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        if product is None:
            abort(404, description="Product not found.")

        if request.method == "POST":
            name = request.form.get("name", "").strip()
            cost = parse_non_negative_decimal(request.form.get("cost"))
            price = parse_non_negative_decimal(request.form.get("price"))
            stock = parse_non_negative_int(request.form.get("stock"))

            if not name:
                flash("Enter a product name.", "error")
            elif cost is None or price is None or stock is None:
                flash("Cost, price, and stock must be valid numbers of 0 or more.", "error")
            else:
                seen_stock = parse_non_negative_int(request.form.get("seen_stock"))
                if seen_stock is None:
                    flash(
                        "Could not verify the current stock. Please refresh and try again.",
                        "error",
                    )
                    return redirect(url_for("edit_product", pid=pid))
                try:
                    with transaction(con):
                        changed = con.execute(
                            "UPDATE products SET name=?, cost=?, price=?, stock=? "
                            "WHERE id=? AND stock=?",
                            (name, float(to_money(cost)), float(to_money(price)), stock, pid,
                             seen_stock),
                        ).rowcount
                    if not changed:
                        flash(
                            "Stock changed while you were editing, so nothing was saved. "
                            "Check the new stock and try again.",
                            "error",
                        )
                        return redirect(url_for("edit_product", pid=pid))
                    flash(
                        f"Updated {name}. Past bills and reports stay unchanged.",
                        "success",
                    )
                    if price < cost:
                        flash(
                            f"Heads up: {name}'s selling price ({format_inr(price)}) "
                            f"is below its cost ({format_inr(cost)}).",
                            "info",
                        )
                    return redirect(url_for("products"))
                except sqlite3.IntegrityError:
                    flash(f"Another product named '{name}' already exists.", "error")

            return render_template(
                "product_edit.html",
                product={
                    "id": pid,
                    "name": name,
                    "cost": request.form.get("cost", ""),
                    "price": request.form.get("price", ""),
                    "stock": request.form.get("stock", ""),
                },
                seen_stock=request.form.get("seen_stock"),
            )

        return render_template("product_edit.html", product=product)

    @application.post("/products/<int:pid>/delete")
    @login_required
    def delete_product(pid: int):
        con = get_db()
        product = con.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        if product is None:
            abort(404, description="Product not found.")
        with transaction(con):
            con.execute("DELETE FROM products WHERE id=?", (pid,))
        flash(
            f"Deleted {product['name']}. Past bills and reports stay unchanged.",
            "success",
        )
        return redirect(url_for("products"))

    @application.post("/waste/<int:pid>")
    @login_required
    def waste(pid: int):
        con = get_db()
        product = con.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        if product is None:
            flash("Product not found.", "error")
            return redirect(url_for("products"))

        qty = parse_non_negative_int(request.form.get("qty"))
        if qty is None or qty <= 0 or qty > product["stock"]:
            flash(
                f"{product['name']}: wasted quantity must be between 1 and {product['stock']}.",
                "error",
            )
            return redirect(url_for("products"))

        unit_cost = to_money(product["cost"])
        waste_cost = to_money(unit_cost * qty)
        now = datetime.now()

        try:
            with transaction(con):
                cur = con.execute(
                    "UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?",
                    (qty, pid, qty),
                )
                if cur.rowcount != 1:
                    raise ValueError("Not enough stock left to record that waste.")
                con.execute(
                    """INSERT INTO waste(day, product_id, product_name, qty, unit_cost, cost, created_at)
                       VALUES(?,?,?,?,?,?,?)""",
                    (
                        now.date().isoformat(),
                        pid,
                        product["name"],
                        qty,
                        float(unit_cost),
                        float(waste_cost),
                        now.isoformat(timespec="seconds"),
                    ),
                )
        except ValueError as err:
            flash(str(err), "error")
        else:
            flash(
                f"Recorded {qty} wasted {product['name']} (cost {format_inr(waste_cost)}).",
                "success",
            )
        return redirect(url_for("products"))

    @application.post("/waste/<int:wid>/undo")
    @login_required
    def undo_waste(wid: int):
        con = get_db()
        entry = con.execute("SELECT * FROM waste WHERE id=?", (wid,)).fetchone()
        if entry is None:
            flash("Waste record not found (maybe already undone).", "info")
            return redirect(url_for("products"))
        restored = False
        with transaction(con):
            deleted = con.execute("DELETE FROM waste WHERE id=?", (wid,)).rowcount
            if deleted == 1 and entry["product_id"] is not None:
                upd = con.execute(
                    "UPDATE products SET stock = stock + ? WHERE id = ?",
                    (entry["qty"], entry["product_id"]),
                )
                restored = upd.rowcount == 1
        if deleted == 1:
            msg = f"Undid waste record for {entry['qty']} {entry['product_name']}"
            msg += " and restored stock." if restored else "."
            flash(msg, "success")
        return redirect(url_for("products"))

    @application.route("/reports")
    @login_required
    def reports():
        con = get_db()
        day, valid = parse_iso_day(request.args.get("day"))
        if not valid:
            flash("Invalid date selected; showing today's report.", "error")

        daily = con.execute(
            """SELECT
                   product_name AS product,
                   SUM(sold_qty) AS sold_qty,
                   SUM(wasted_qty) AS wasted_qty,
                   ROUND(SUM(sales), 2) AS sales,
                   ROUND(SUM(cost), 2) AS cost,
                   ROUND(SUM(sales) - SUM(cost), 2) AS profit,
                   ROUND(SUM(tax), 2) AS tax
               FROM (
                   SELECT bi.product_name, bi.qty AS sold_qty, 0 AS wasted_qty,
                          bi.line_sales AS sales, bi.line_cost AS cost, bi.line_tax AS tax
                   FROM bill_items bi
                   JOIN bills b ON b.id = bi.bill_id
                   WHERE b.day = ? AND b.status = 'active'
                   UNION ALL
                   SELECT w.product_name, 0 AS sold_qty, w.qty AS wasted_qty,
                          0 AS sales, w.cost AS cost, 0 AS tax
                   FROM waste w
                   WHERE w.day = ?
               )
               GROUP BY product_name
               ORDER BY profit DESC, product_name ASC""",
            (day, day),
        ).fetchall()

        day_totals = {
            "sold_qty": sum(r["sold_qty"] for r in daily),
            "wasted_qty": sum(r["wasted_qty"] for r in daily),
            "sales": to_money(sum((to_money(r["sales"]) for r in daily), ZERO)),
            "cost": to_money(sum((to_money(r["cost"]) for r in daily), ZERO)),
            "profit": to_money(sum((to_money(r["profit"]) for r in daily), ZERO)),
            "tax": to_money(sum((to_money(r["tax"]) for r in daily), ZERO)),
        }

        monthly = con.execute(
            """SELECT
                   month,
                   SUM(sold_qty) AS sold_qty,
                   SUM(wasted_qty) AS wasted_qty,
                   ROUND(SUM(sales), 2) AS sales,
                   ROUND(SUM(cost), 2) AS cost,
                   ROUND(SUM(sales) - SUM(cost), 2) AS profit,
                   ROUND(SUM(tax), 2) AS tax
               FROM (
                   SELECT substr(b.day, 1, 7) AS month,
                          bi.qty AS sold_qty, 0 AS wasted_qty,
                          bi.line_sales AS sales, bi.line_cost AS cost, bi.line_tax AS tax
                   FROM bill_items bi
                   JOIN bills b ON b.id = bi.bill_id
                   WHERE b.status = 'active'
                   UNION ALL
                   SELECT substr(w.day, 1, 7) AS month,
                          0 AS sold_qty, w.qty AS wasted_qty,
                          0 AS sales, w.cost AS cost, 0 AS tax
                   FROM waste w
               )
               GROUP BY month
               ORDER BY month DESC"""
        ).fetchall()

        return render_template(
            "reports.html",
            day=day,
            daily=daily,
            day_totals=day_totals,
            monthly=monthly,
        )

    @application.errorhandler(400)
    @application.errorhandler(404)
    def handle_http_error(err):
        return (
            render_template("error.html", code=err.code, message=err.description),
            err.code,
        )

    return application


app = create_app()

if __name__ == "__main__":
    if app.config.get("EPHEMERAL_SECRET"):
        print(
            "Warning: SECRET_KEY env var is not set. "
            "Using a temporary random key (sessions reset on restart)."
        )
    app.run(debug=False)
