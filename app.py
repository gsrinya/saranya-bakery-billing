from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import time
from urllib.parse import quote, urlsplit

from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from charts import (
    build_daily_line_chart,
    build_monthly_bar_chart,
    build_product_bar_chart,
)
from festivals import (
    DEFAULT_FESTIVAL_DATES,
    FESTIVAL_META,
    is_solemn_day,
    resolve_active_theme,
)
import mailer
from offers_engine import (
    check_offer_below_cost,
    compute_auto_offers,
    festival_status_for_offer,
    is_offer_festival_ended,
    is_offer_product_available,
)
import payments

ORDER_STATUS_TRANSITIONS = {
    "new": ("accepted", "preparing", "ready", "cancelled"),
    "accepted": ("preparing", "ready", "out_for_delivery", "cancelled"),
    "preparing": ("ready", "out_for_delivery", "delivered", "cancelled"),
    "ready": ("out_for_delivery", "delivered", "cancelled"),
    "out_for_delivery": ("delivered", "cancelled"),
    "delivered": (),
    "cancelled": (),
}
ORDER_STATUS_LABELS = {
    "new": "Placed",
    "accepted": "Accepted",
    "preparing": "Preparing",
    "ready": "Ready",
    "out_for_delivery": "Out for delivery",
    "delivered": "Delivered",
    "cancelled": "Cancelled",
}
DELIVERY_TIMELINE_STEPS = ("new", "accepted", "preparing", "out_for_delivery", "delivered")
PICKUP_TIMELINE_STEPS = ("new", "accepted", "preparing", "ready", "delivered")
FULFILLMENT_LABELS = {
    "in_store": "In-store",
    "pickup": "Pickup",
    "delivery": "Delivery",
}
PAYMENT_STATUS_LABELS = {
    "unpaid": "Unpaid",
    "paid": "Paid",
    "cash_on_pickup": "Cash on pickup",
    "refunded": "Refunded",
}
MENU_GROUPS = (
    ("for_1", "Combo for 1 Person"),
    ("for_2", "Combo for 2 People"),
    ("parties", "Parties"),
    ("house_parties", "House Parties"),
    ("other_events", "Other Events"),
)
MENU_GROUP_LABELS = dict(MENU_GROUPS)

BULK_CATEGORIES = (
    ("college_school", "College & School Functions"),
    ("office_meetings", "Office Meetings"),
    ("weddings_receptions", "Weddings & Receptions"),
    ("religious_community", "Religious & Community Gatherings"),
    ("birthday_anniversary", "Birthday & Anniversary Functions"),
)
BULK_CATEGORY_LABELS = dict(BULK_CATEGORIES)

PENNY = Decimal("0.01")
ZERO = Decimal("0.00")
HUNDRED = Decimal("100")


class OutOfStockError(Exception):
    """Raised inside a checkout transaction when atomic stock deduction fails."""

    def __init__(self, product_name: str, available: int):
        super().__init__(f"{product_name} has only {available} left in stock.")
        self.product_name = product_name
        self.available = available

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE COLLATE NOCASE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'owner' CHECK (role IN ('owner', 'customer', 'rider')),
    email TEXT COLLATE NOCASE,
    customer_id INTEGER,
    display_name TEXT,
    phone TEXT,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS password_resets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    token_hash TEXT UNIQUE NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS owner_invites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash TEXT UNIQUE NOT NULL,
    label TEXT,
    email TEXT COLLATE NOCASE,
    created_by INTEGER,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    used_by INTEGER,
    revoked_at TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL,
    FOREIGN KEY (used_by) REFERENCES users(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE COLLATE NOCASE NOT NULL,
    cost REAL NOT NULL CHECK (cost >= 0),
    price REAL NOT NULL CHECK (price >= 0),
    stock INTEGER NOT NULL CHECK (stock >= 0),
    dietary_type TEXT NOT NULL DEFAULT 'standard' CHECK (dietary_type IN ('standard', 'eggless', 'egg')),
    menu_group TEXT NOT NULL DEFAULT 'for_1' CHECK (menu_group IN ('for_1', 'for_2', 'parties', 'house_parties', 'other_events')),
    description TEXT,
    image_path TEXT,
    festival_key TEXT,
    available_from TEXT,
    available_to TEXT
);

CREATE TABLE IF NOT EXISTS wishlists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(customer_id, product_id),
    FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE CASCADE,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS stock_reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent')),
    created_at TEXT NOT NULL,
    sent_at TEXT,
    FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE CASCADE,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS customer_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER NOT NULL,
    product_id INTEGER,
    message TEXT NOT NULL,
    is_read INTEGER NOT NULL DEFAULT 0 CHECK (is_read IN (0, 1)),
    created_at TEXT NOT NULL,
    FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE CASCADE,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS combos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT,
    menu_scope TEXT NOT NULL DEFAULT 'regular' CHECK (menu_scope IN ('regular', 'bulk')),
    menu_group TEXT NOT NULL DEFAULT 'for_2' CHECK (menu_group IN ('for_1', 'for_2', 'parties', 'house_parties', 'other_events')),
    combo_price REAL NOT NULL CHECK (combo_price >= 0),
    min_qty INTEGER NOT NULL DEFAULT 1 CHECK (min_qty >= 1),
    notice_hours INTEGER NOT NULL DEFAULT 0 CHECK (notice_hours >= 0),
    bulk_category TEXT,
    allow_preorder INTEGER NOT NULL DEFAULT 1 CHECK (allow_preorder IN (0, 1)),
    image_path TEXT,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS combo_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    combo_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    qty INTEGER NOT NULL CHECK (qty >= 1),
    FOREIGN KEY (combo_id) REFERENCES combos(id) ON DELETE CASCADE,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
    UNIQUE(combo_id, product_id)
);

CREATE TABLE IF NOT EXISTS customers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    phone TEXT,
    email TEXT COLLATE NOCASE,
    birth_day INTEGER,
    birth_month INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS star_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER NOT NULL,
    plan_name TEXT NOT NULL DEFAULT 'Annual Star Membership',
    price REAL NOT NULL CHECK (price >= 0),
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'cancelled')),
    payment_method TEXT NOT NULL DEFAULT 'in_store',
    created_at TEXT NOT NULL,
    FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS customer_addresses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id INTEGER NOT NULL,
    label TEXT NOT NULL CHECK (label IN ('Home', 'College', 'Hostel', 'Office', 'Other')),
    address_text TEXT NOT NULL,
    landmark TEXT,
    phone TEXT,
    lat REAL,
    lng REAL,
    is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
    created_at TEXT NOT NULL,
    FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS order_ratings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bill_id INTEGER UNIQUE NOT NULL,
    customer_id INTEGER NOT NULL,
    stars INTEGER NOT NULL CHECK (stars >= 1 AND stars <= 5),
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (bill_id) REFERENCES bills(id) ON DELETE CASCADE,
    FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS offer_redemptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    offer_id INTEGER NOT NULL,
    customer_id INTEGER NOT NULL,
    bill_id INTEGER NOT NULL,
    year INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(offer_id, customer_id, year),
    FOREIGN KEY (offer_id) REFERENCES offers(id) ON DELETE CASCADE,
    FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE CASCADE,
    FOREIGN KEY (bill_id) REFERENCES bills(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    category_window_days INTEGER NOT NULL DEFAULT 90 CHECK (category_window_days >= 1 AND category_window_days <= 365),
    star_min_orders INTEGER NOT NULL DEFAULT 10 CHECK (star_min_orders >= 1),
    star_min_spend REAL NOT NULL DEFAULT 5000.0 CHECK (star_min_spend >= 0),
    regular_min_orders INTEGER NOT NULL DEFAULT 4 CHECK (regular_min_orders >= 1),
    bulk_min_items INTEGER NOT NULL DEFAULT 25 CHECK (bulk_min_items >= 1),
    theme_mode TEXT NOT NULL DEFAULT 'auto',
    animations_enabled INTEGER NOT NULL DEFAULT 1 CHECK (animations_enabled IN (0, 1)),
    allow_offer_stacking INTEGER NOT NULL DEFAULT 0 CHECK (allow_offer_stacking IN (0, 1)),
    star_plan_price REAL NOT NULL DEFAULT 499.0 CHECK (star_plan_price >= 0),
    star_plan_days INTEGER NOT NULL DEFAULT 365 CHECK (star_plan_days >= 1),
    preorder_notice_hours INTEGER NOT NULL DEFAULT 24 CHECK (preorder_notice_hours >= 0 AND preorder_notice_hours <= 720),
    platform_fee REAL NOT NULL DEFAULT 5.0 CHECK (platform_fee >= 0),
    delivery_fee REAL NOT NULL DEFAULT 30.0 CHECK (delivery_fee >= 0),
    free_delivery_min REAL NOT NULL DEFAULT 499.0 CHECK (free_delivery_min >= 0),
    bakery_lat REAL,
    bakery_lng REAL,
    bakery_address_label TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS festival_dates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    theme_key TEXT NOT NULL,
    year INTEGER NOT NULL,
    name TEXT NOT NULL,
    religion TEXT NOT NULL DEFAULT 'Hindu',
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    may_shift_lunar INTEGER NOT NULL DEFAULT 0 CHECK (may_shift_lunar IN (0, 1)),
    is_solemn INTEGER NOT NULL DEFAULT 0 CHECK (is_solemn IN (0, 1)),
    is_enabled INTEGER NOT NULL DEFAULT 1 CHECK (is_enabled IN (0, 1)),
    special_suggestion TEXT,
    special_dietary TEXT NOT NULL DEFAULT 'standard',
    UNIQUE(theme_key, year)
);

CREATE TABLE IF NOT EXISTS offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    offer_type TEXT NOT NULL CHECK (offer_type IN ('percent', 'flat', 'combo')),
    value REAL NOT NULL CHECK (value >= 0),
    product_id INTEGER,
    combo_product_id INTEGER,
    combo_qty_a INTEGER NOT NULL DEFAULT 1 CHECK (combo_qty_a >= 1),
    combo_qty_b INTEGER NOT NULL DEFAULT 1 CHECK (combo_qty_b >= 1),
    festival_key TEXT,
    event_label TEXT,
    is_birthday INTEGER NOT NULL DEFAULT 0 CHECK (is_birthday IN (0, 1)),
    star_only INTEGER NOT NULL DEFAULT 0 CHECK (star_only IN (0, 1)),
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
    FOREIGN KEY (combo_product_id) REFERENCES products(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    customer_id INTEGER,
    customer_name TEXT,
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
    order_source TEXT NOT NULL DEFAULT 'in_store' CHECK (order_source IN ('in_store', 'online')),
    fulfillment_type TEXT NOT NULL DEFAULT 'in_store' CHECK (fulfillment_type IN ('in_store', 'pickup', 'delivery')),
    order_status TEXT NOT NULL DEFAULT 'delivered' CHECK (order_status IN ('new', 'accepted', 'preparing', 'ready', 'out_for_delivery', 'delivered', 'cancelled')),
    payment_method TEXT NOT NULL DEFAULT 'cash' CHECK (payment_method IN ('cash', 'razorpay', 'cash_on_pickup')),
    payment_status TEXT NOT NULL DEFAULT 'paid' CHECK (payment_status IN ('unpaid', 'paid', 'cash_on_pickup', 'refunded')),
    delivery_address TEXT,
    delivery_phone TEXT,
    delivery_lat REAL,
    delivery_lng REAL,
    rider_id INTEGER,
    picked_up_at TEXT,
    delivery_started_at TEXT,
    delivered_at TEXT,
    delivered_anim_seen_at TEXT,
    tracking_active INTEGER NOT NULL DEFAULT 0 CHECK (tracking_active IN (0, 1)),
    rider_last_lat REAL,
    rider_last_lng REAL,
    rider_last_updated_at TEXT,
    order_notes TEXT,
    razorpay_order_id TEXT,
    razorpay_payment_id TEXT,
    paid_at TEXT,
    emailed_at TEXT,
    email_error TEXT,
    is_bulk_request INTEGER NOT NULL DEFAULT 0 CHECK (is_bulk_request IN (0, 1)),
    approval_status TEXT NOT NULL DEFAULT 'approved' CHECK (approval_status IN ('pending', 'approved', 'rejected')),
    preferred_date TEXT,
    stock_deducted INTEGER NOT NULL DEFAULT 1 CHECK (stock_deducted IN (0, 1)),
    approved_at TEXT,
    rejection_reason TEXT,
    is_preorder INTEGER NOT NULL DEFAULT 0 CHECK (is_preorder IN (0, 1)),
    scheduled_for TEXT,
    refund_due_amount REAL NOT NULL DEFAULT 0 CHECK (refund_due_amount >= 0),
    refund_status TEXT NOT NULL DEFAULT 'none' CHECK (refund_status IN ('none', 'pending', 'completed')),
    cancelled_by TEXT,
    refund_completed_at TEXT,
    platform_fee REAL NOT NULL DEFAULT 0 CHECK (platform_fee >= 0),
    delivery_fee REAL NOT NULL DEFAULT 0 CHECK (delivery_fee >= 0),
    created_at TEXT NOT NULL,
    FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE SET NULL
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
    combo_name TEXT,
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
CREATE INDEX IF NOT EXISTS idx_password_resets_user_id ON password_resets(user_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_customers_phone_unique
    ON customers(phone) WHERE phone IS NOT NULL AND phone <> '';
"""


def parse_phone(raw: str | None) -> tuple[str | None, bool]:
    """Normalize phone number digits; return (normalized_or_none, is_valid)."""
    if raw is None:
        return None, True
    text = raw.strip()
    if not text:
        return None, True
    if not re.fullmatch(r"[+\d\s\-()]+", text):
        return None, False
    digits = re.sub(r"\D", "", text)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    if not (7 <= len(digits) <= 15):
        return None, False
    return digits, True


def parse_lat_lng(lat_raw, lng_raw) -> tuple[float | None, float | None, bool]:
    """Parse an optional latitude/longitude pair. Returns (lat, lng, is_valid)."""
    lat_s = "" if lat_raw is None else str(lat_raw).strip()
    lng_s = "" if lng_raw is None else str(lng_raw).strip()
    if not lat_s and not lng_s:
        return None, None, True
    if not lat_s or not lng_s:
        return None, None, False
    try:
        lat_val = float(lat_s)
        lng_val = float(lng_s)
    except (TypeError, ValueError):
        return None, None, False
    if not (math.isfinite(lat_val) and math.isfinite(lng_val)):
        return None, None, False
    if not (-90.0 <= lat_val <= 90.0 and -180.0 <= lng_val <= 180.0):
        return None, None, False
    return round(lat_val, 6), round(lng_val, 6), True


MONTH_NAMES = (
    (1, "January"), (2, "February"), (3, "March"), (4, "April"),
    (5, "May"), (6, "June"), (7, "July"), (8, "August"),
    (9, "September"), (10, "October"), (11, "November"), (12, "December"),
)
MONTH_MAP = dict(MONTH_NAMES)


def parse_birth_day_month(day_raw: str | None, month_raw: str | None) -> tuple[int | None, int | None, bool]:
    """Validate optional birth day & month (NO year stored). Returns (day, month, is_valid)."""
    ds = (day_raw or "").strip()
    ms = (month_raw or "").strip()
    if not ds and not ms:
        return None, None, True
    if not ds or not ms:
        return None, None, False
    try:
        d = int(ds)
        m = int(ms)
    except ValueError:
        return None, None, False
    if not (1 <= m <= 12 and 1 <= d <= 31):
        return None, None, False
    # Use leap year 2024 so Feb 29 is allowed while Feb 30 / Apr 31 are rejected
    try:
        date(2024, m, d)
    except ValueError:
        return None, None, False
    return d, m, True


def format_birthday_label(birth_day: int | None, birth_month: int | None) -> str | None:
    if not birth_day or not birth_month:
        return None
    mname = MONTH_MAP.get(int(birth_month))
    return f"{int(birth_day)} {mname}" if mname else None


def classify_customer(
    orders: int,
    spent: Decimal,
    settings: dict,
    active_subscription: dict | None = None,
) -> dict:
    """Compute loyalty category (Gold Star = active Subscription!), badge, and progress."""
    window_days = int(settings["category_window_days"])
    reg_orders = int(settings["regular_min_orders"])
    plan_price = to_money(settings.get("star_plan_price", 499.0))
    plan_days = int(settings.get("star_plan_days", 365))

    if active_subscription:
        return {
            "category": "Star",
            "badge": "Gold",
            "badge_label": "Gold · Star",
            "badge_class": "badge-gold",
            "orders_pct": 100,
            "spend_pct": 100,
            "progress_text": f"Active Star Subscription until {active_subscription['end_date']}",
            "orders_to_next": 0,
            "spend_to_next": ZERO,
            "next_level": None,
        }

    orders_pct = min(100, int(round(orders * 100 / reg_orders))) if reg_orders > 0 else 100
    sub_hint = f"Subscribe to Star Membership ({format_inr(plan_price)} / {plan_days} days) for Gold perks & birthday offers."

    if orders >= reg_orders:
        return {
            "category": "Regular",
            "badge": "Silver",
            "badge_label": "Silver · Regular",
            "badge_class": "badge-silver",
            "orders_pct": 100,
            "spend_pct": 0,
            "progress_text": sub_hint,
            "orders_to_next": 0,
            "spend_to_next": plan_price,
            "next_level": "Star",
        }

    reg_left = max(0, reg_orders - orders)
    return {
        "category": "Normal",
        "badge": "Bronze",
        "badge_label": "Bronze · Normal",
        "badge_class": "badge-bronze",
        "orders_pct": orders_pct,
        "spend_pct": 0,
        "progress_text": (
            f"{reg_left} more order{'s' if reg_left != 1 else ''} in {window_days} days "
            f"to reach Regular (Silver), or {sub_hint[0].lower()}{sub_hint[1:]}"
        ),
        "orders_to_next": reg_left,
        "spend_to_next": plan_price,
        "next_level": "Regular",
    }


def to_money(value) -> Decimal:
    return Decimal(str(value)).quantize(PENNY, rounding=ROUND_HALF_UP)


IST = timezone(timedelta(hours=5, minutes=30))
MAX_ORDER_NOTES_LEN = 200


def now_ist() -> datetime:
    """Current Indian Standard Time (UTC+05:30) as naive datetime for SQLite comparisons."""
    return datetime.now(IST).replace(tzinfo=None)


def now_ist_iso() -> str:
    """Current Asia/Kolkata timestamp with explicit +05:30 offset (never ambiguous)."""
    return datetime.now(IST).isoformat(timespec="seconds")


def parse_to_ist_datetime(raw: str | None) -> datetime | None:
    """Parse an ISO timestamp into Asia/Kolkata wall clock without ever shifting twice.

    - Offset-aware values (ending in Z or +HH:MM/-HH:MM) are converted to Asia/Kolkata once.
    - Legacy naive values (no offset) keep their stored wall clock unchanged.
    """
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    norm = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(IST).replace(tzinfo=None)
    return dt


def format_ist_time(raw: str | None) -> str:
    """Format an ISO timestamp as HH:MM in Asia/Kolkata (without shifting twice)."""
    dt = parse_to_ist_datetime(raw)
    if dt is not None:
        return dt.strftime("%H:%M")
    return str(raw)[11:16] if raw and len(str(raw)) >= 16 else ""


def format_ist_datetime(raw: str | None) -> str:
    """Format an ISO timestamp as YYYY-MM-DD HH:MM in Asia/Kolkata (without shifting twice)."""
    dt = parse_to_ist_datetime(raw)
    if dt is not None:
        return dt.strftime("%Y-%m-%d %H:%M")
    return str(raw)[:16].replace("T", " ") if raw else ""


def today_ist() -> date:
    """Current calendar date in Indian Standard Time (UTC+05:30)."""
    return now_ist().date()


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
        return today_ist().isoformat(), True
    text = raw.strip()
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return today_ist().isoformat(), False
    return parsed.isoformat(), True


def parse_preorder_datetime(raw: str | None) -> tuple[str | None, datetime | None]:
    """Parse an HTML datetime-local value (YYYY-MM-DDTHH:MM) into (normalized_str, datetime)."""
    if not raw:
        return None, None
    text = raw.strip().replace(" ", "T")
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt = datetime.strptime(text, fmt)
            return dt.strftime("%Y-%m-%dT%H:%M"), dt
        except ValueError:
            continue
    return None, None


def compute_online_charges(
    post_offer_amount: Decimal,
    fulfillment_type: str,
    settings: dict,
) -> dict:
    """Compute server-side online platform & delivery fees (in-store always ₹0)."""
    base_platform = to_money(settings.get("platform_fee", 5.0))
    base_delivery = to_money(settings.get("delivery_fee", 30.0))
    free_min = to_money(settings.get("free_delivery_min", 499.0))
    amt = to_money(post_offer_amount)
    if fulfillment_type == "in_store" or amt <= ZERO:
        return {
            "platform_fee": ZERO,
            "delivery_fee": ZERO,
            "base_delivery_fee": base_delivery,
            "free_delivery_min": free_min,
            "amount_to_free_delivery": free_min if amt <= ZERO else ZERO,
            "free_delivery_unlocked": False,
        }
    unlocked = amt >= free_min
    to_free = ZERO if unlocked else to_money(free_min - amt)
    deliv_fee = ZERO
    if fulfillment_type == "delivery":
        deliv_fee = ZERO if unlocked else base_delivery
    return {
        "platform_fee": base_platform,
        "delivery_fee": deliv_fee,
        "base_delivery_fee": base_delivery,
        "free_delivery_min": free_min,
        "amount_to_free_delivery": to_free,
        "free_delivery_unlocked": unlocked,
    }


def build_plain_text_receipt(bill, items, bakery_name: str, bakery_caption: str) -> str:
    """Build a customer-safe plain-text receipt (never includes cost or profit)."""
    bill_keys = set(bill.keys()) if hasattr(bill, "keys") else set()
    lines = [
        bakery_name,
        bakery_caption,
        "-" * 36,
        f"Bill / Order #: {bill['id']}",
        f"Date: {bill['day']}  Time: {bill['created_at'][11:16]}",
        f"Customer: {bill['customer_name'] or 'Customer'}",
        f"Fulfillment: {FULFILLMENT_LABELS.get(bill['fulfillment_type'], bill['fulfillment_type'])}",
        f"Order Status: {ORDER_STATUS_LABELS.get(bill['order_status'], bill['order_status'])}",
        f"Payment: {PAYMENT_STATUS_LABELS.get(bill['payment_status'], bill['payment_status'])}",
    ]
    if "is_preorder" in bill_keys and bill["is_preorder"] and bill["scheduled_for"]:
        lines.append(f"Event Pre-Order For: {str(bill['scheduled_for']).replace('T', ' ')}")
    if "refund_status" in bill_keys and bill["refund_status"] in ("pending", "completed"):
        lines.append(
            f"Refund ({bill['refund_status'].title()}): {format_inr(bill['refund_due_amount'] or 0)}"
        )
    if bill["delivery_address"]:
        lines.append(f"Delivery Address: {bill['delivery_address']}")
    if bill["razorpay_payment_id"]:
        lines.append(f"Payment Ref: {bill['razorpay_payment_id']}")
    lines.append("-" * 36)
    for item in items:
        combo_name = item["combo_name"] if "combo_name" in item.keys() else None
        combo_tag = f" [Combo: {combo_name}]" if combo_name else ""
        lines.append(
            f"{item['product_name']}{combo_tag} x {item['qty']} @ {format_inr(item['unit_price'])} = {format_inr(item['line_subtotal'])}"
        )
        if item["offer_name"]:
            lines.append(
                f"  Offer: {item['offer_name']} (-{format_inr(item['offer_saving'])})"
            )
    lines.append("-" * 36)
    lines.append(f"Subtotal: {format_inr(bill['subtotal'])}")
    if bill["offer_saving"] and float(bill["offer_saving"]) > 0:
        lines.append(f"Offer Saving: -{format_inr(bill['offer_saving'])}")
    if float(bill["discount_amount"]) > 0:
        lines.append(f"Discount: -{format_inr(bill['discount_amount'])}")
    lines.append(f"Tax / GST ({float(bill['tax_percent']):.2f}%): {format_inr(bill['tax_amount'])}")
    if "platform_fee" in bill_keys and float(bill["platform_fee"] or 0) > 0:
        lines.append(f"Platform Fee: {format_inr(bill['platform_fee'])}")
    if "delivery_fee" in bill_keys and float(bill["delivery_fee"] or 0) > 0:
        lines.append(f"Delivery Fee: {format_inr(bill['delivery_fee'])}")
    elif bill["fulfillment_type"] == "delivery":
        lines.append("Delivery Fee: Free")
    lines.append(f"GRAND TOTAL: {format_inr(bill['total'])}")
    lines.append("")
    lines.append(f"Thank you for ordering from {bakery_name}!")
    return "\n".join(lines)


def build_whatsapp_share_url(bill, items, bakery_name: str, phone: str | None) -> str | None:
    """Return a pre-filled wa.me share URL with zero cost/profit details."""
    digits, ok = parse_phone(phone)
    if not digits or not ok:
        return None
    wa_digits = f"91{digits}" if len(digits) == 10 else digits
    item_lines = [
        f"• {i['product_name']} × {i['qty']} = {format_inr(i['line_subtotal'])}"
        for i in items
    ]
    summary = (
        f"*{bakery_name}* — Order #{bill['id']} ({bill['day']})\n"
        f"Status: {ORDER_STATUS_LABELS.get(bill['order_status'], bill['order_status'])}\n"
        f"Payment: {PAYMENT_STATUS_LABELS.get(bill['payment_status'], bill['payment_status'])}\n\n"
        + "\n".join(item_lines)
        + f"\n\nSubtotal: {format_inr(bill['subtotal'])}"
    )
    if bill["offer_saving"] and float(bill["offer_saving"]) > 0:
        summary += f"\nOffer Saving: −{format_inr(bill['offer_saving'])}"
    if float(bill["discount_amount"]) > 0:
        summary += f"\nDiscount: −{format_inr(bill['discount_amount'])}"
    bill_keys_wa = set(bill.keys()) if hasattr(bill, "keys") else set()
    summary += f"\nGST ({float(bill['tax_percent']):.2f}%): {format_inr(bill['tax_amount'])}"
    if "platform_fee" in bill_keys_wa and float(bill["platform_fee"] or 0) > 0:
        summary += f"\nPlatform Fee: {format_inr(bill['platform_fee'])}"
    if "delivery_fee" in bill_keys_wa and float(bill["delivery_fee"] or 0) > 0:
        summary += f"\nDelivery Fee: {format_inr(bill['delivery_fee'])}"
    elif bill["fulfillment_type"] == "delivery":
        summary += "\nDelivery Fee: Free"
    summary += (
        f"\n*Grand Total: {format_inr(bill['total'])}*"
        f"\n\nThank you for visiting {bakery_name}!"
    )
    return f"https://wa.me/{wa_digits}?text={quote(summary, safe='')}"


def parse_email(raw: str | None) -> tuple[str | None, bool]:
    """Normalize email address; return (lowercase_or_none, is_valid)."""
    if raw is None:
        return None, True
    text = raw.strip().lower()
    if not text:
        return None, True
    if len(text) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", text):
        return None, False
    return text, True


def hash_reset_token(token: str) -> str:
    """Return SHA-256 hex digest of a high-entropy password reset token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


AUTH_LOOP_PREFIXES = (
    "/login",
    "/customer/login",
    "/customer/register",
    "/logout",
    "/setup",
    "/owner/signup",
    "/owner/invite",
    "/forgot-password",
    "/customer/forgot-password",
    "/reset-password",
    "/customer/reset-password",
)

OWNER_ONLY_PREFIXES = (
    "/billing",
    "/bills",
    "/admin",
    "/customers",
    "/products",
    "/offers",
    "/star-events",
    "/festivals",
    "/reports",
    "/settings",
    "/waste",
)

ADDRESS_LABELS = ("Home", "College", "Hostel", "Office", "Other")

RIDER_ONLY_PREFIXES = (
    "/rider",
    "/api/rider",
)

CUSTOMER_ONLY_PREFIXES = (
    "/checkout",
    "/my-orders",
    "/customer/account",
    "/customer/profile",
    "/customer/addresses",
    "/customer/payments",
    "/customer/help",
    "/customer/reminders",
    "/wishlist",
    "/notifications",
    "/cart/add",
    "/cart/update",
    "/cart/remove",
    "/cart/clear",
    "/cart/combo",
    "/cart/api",
    "/bulk-orders/request",
)

MAX_IMAGE_BYTES = 2 * 1024 * 1024
ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
SAFE_IMAGE_NAME_RE = re.compile(r"^[a-f0-9]{32}\.(jpg|jpeg|png|webp)$")

DEFAULT_PRODUCT_IMAGES = {
    "veg puff": "veg-puff.jpg",
    "paneer roll": "paneer-roll.jpg",
    "masala bun": "masala-bun.jpg",
    "milk bread": "milk-bread.jpg",
    "chocolate pastry": "chocolate-pastry.jpg",
    "honey cake slice": "honey-cake.jpg",
    "butter croissant": "butter-croissant.jpg",
    "almond cookies (250g)": "almond-cookies.jpg",
    "coconut biscuit pack": "coconut-biscuit.jpg",
    "pineapple cake (500g)": "pineapple-cake.jpg",
    "sweet pongal cup": "sweet-pongal.jpg",
    "date & walnut cake (250g)": "date-walnut-cake.jpg",
    "rich plum cake (500g)": "rich-plum-cake.jpg",
}


DEFAULT_COMBO_IMAGES = {
    "quick puff & coffee": "quick-puff-coffee.jpg",
    "cupcake tea break": "cupcake-tea-break.jpg",
    "evening tea pair": "evening-tea-pair.jpg",
    "duo sandwich & coffee": "duo-sandwich-coffee.jpg",
    "duo pastry & tea": "duo-pastry-tea.jpg",
    "weekend house party pack": "weekend-house-party.jpg",
    "cozy house party box (6 people)": "cozy-house-party-box.jpg",
    "sandwich & brownie night (6 people)": "sandwich-brownie-night.jpg",
    "classic party feast (10 people)": "classic-party-feast.jpg",
    "cupcake & pizza party (10 people)": "cupcake-pizza-party.jpg",
    "house party savoury box": "house-party-savoury-box.jpg",
    "sweet bites return gift box": "sweet-bites-return-gift.jpg",
    "paneer roll box": "paneer-roll-box.jpg",
    "veg puff party tray": "veg-puff-party-tray.svg",
    "birthday celebration combo": "birthday-celebration-combo.svg",
    "celebration party pack": "celebration-party-pack.svg",
    "grand event all-in-one pack": "grand-event-pack.svg",
    "student snack box": "student-snack-box.svg",
    "office tea break combo": "office-tea-break.svg",
    "morning meeting croissant pack": "morning-meeting-croissant.svg",
    "executive meeting break": "executive-meeting-break.svg",
    "cold coffee meeting pack": "cold-coffee-meeting-pack.svg",
    "masala bun snack pack": "masala-bun-snack-pack.svg",
    "premium cookie gift hamper": "premium-cookie-hamper.svg",
    "prasadam & savoury pack": "prasadam-savoury-pack.svg",
    "wedding tiered cake & sweets": "wedding-tiered-cake.svg",
}


def resolve_combo_image_url(name: str | None, image_path: str | None) -> str | None:
    """Return owner-uploaded combo image URL first, else built-in combo image if present."""
    if image_path and SAFE_IMAGE_NAME_RE.match(image_path):
        return url_for("serve_product_image", filename=image_path)
    key = (name or "").strip().lower()
    fname = DEFAULT_COMBO_IMAGES.get(key)
    if fname:
        full_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "combo_images", fname)
        if os.path.isfile(full_path):
            return url_for("static", filename=f"combo_images/{fname}")
    return None


def resolve_product_image_url(name: str | None, image_path: str | None) -> str | None:
    """Return owner-uploaded image URL first, else matching built-in studio photo if present."""
    if image_path and SAFE_IMAGE_NAME_RE.match(image_path):
        return url_for("serve_product_image", filename=image_path)
    key = (name or "").strip().lower()
    fname = DEFAULT_PRODUCT_IMAGES.get(key)
    if fname:
        full_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "product_images", fname)
        if os.path.isfile(full_path):
            return url_for("static", filename=f"product_images/{fname}")
    return None


def product_upload_dir(db_path: str) -> str:
    parent = os.path.dirname(os.path.abspath(db_path))
    return os.path.join(parent, "uploads", "products")


def _detect_image_magic(head: bytes) -> str | None:
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return None


def validate_and_save_product_image(file_storage, db_path: str) -> tuple[str | None, str | None]:
    """Safely validate extension, magic bytes, and <=2MB size; save with random UUID filename."""
    if not file_storage or not getattr(file_storage, "filename", ""):
        return None, None
    orig_ext = os.path.splitext(file_storage.filename)[1].lower()
    if orig_ext not in ALLOWED_IMAGE_EXTS:
        return None, "Photo must be a JPG, PNG, or WebP image."
    data = file_storage.read(MAX_IMAGE_BYTES + 1)
    if not data:
        return None, "Uploaded image file is empty."
    if len(data) > MAX_IMAGE_BYTES:
        return None, "Photo must be 2 MB or smaller."
    real_ext = _detect_image_magic(data[:16])
    if not real_ext:
        return None, "File contents do not match a valid JPG, PNG, or WebP image."
    save_ext = ".jpg" if orig_ext == ".jpeg" and real_ext == ".jpg" else real_ext
    filename = f"{secrets.token_hex(16)}{save_ext}"
    folder = product_upload_dir(db_path)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, filename), "wb") as fh:
        fh.write(data)
    return filename, None


def remove_product_image_file(db_path: str, filename: str | None) -> None:
    if not filename or not SAFE_IMAGE_NAME_RE.match(filename):
        return
    path = os.path.join(product_upload_dir(db_path), filename)
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def notify_restocked_product(con: sqlite3.Connection, pid: int, product_name: str) -> int:
    """Trigger one-time in-app notifications for customers waiting on an out-of-stock item."""
    pending = con.execute(
        "SELECT id, customer_id FROM stock_reminders WHERE product_id=? AND status='pending'",
        (pid,),
    ).fetchall()
    if not pending:
        return 0
    now_iso = now_ist().isoformat(timespec="seconds")
    msg = f"'{product_name}' is back in stock! Order now while fresh."
    for rem in pending:
        con.execute(
            "UPDATE stock_reminders SET status='sent', sent_at=? WHERE id=? AND status='pending'",
            (now_iso, rem["id"]),
        )
        con.execute(
            "INSERT INTO customer_notifications(customer_id, product_id, message, is_read, created_at) "
            "VALUES(?, ?, ?, 0, ?)",
            (rem["customer_id"], pid, msg, now_iso),
        )
    return len(pending)


def is_safe_internal_path(target: str | None) -> bool:
    """Return True only for clean, relative internal app paths."""
    if not target or not isinstance(target, str):
        return False
    # Reject control chars, whitespace injection, and backslashes (/\evil.com)
    if "\\" in target or any(ord(ch) < 32 or ord(ch) == 127 for ch in target):
        return False
    if not target.startswith("/") or target.startswith("//"):
        return False
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        return False
    return True


def is_owner_only_path(target: str) -> bool:
    path = urlsplit(target).path
    return any(path == p or path.startswith(p + "/") for p in OWNER_ONLY_PREFIXES)


def is_customer_only_path(target: str) -> bool:
    path = urlsplit(target).path
    return any(path == p or path.startswith(p + "/") for p in CUSTOMER_ONLY_PREFIXES)


def is_rider_only_path(target: str) -> bool:
    path = urlsplit(target).path
    return any(path == p or path.startswith(p + "/") for p in RIDER_ONLY_PREFIXES)


def safe_next_url(target: str | None, fallback: str | None = None) -> str:
    default_url = fallback if fallback is not None else url_for("billing")
    if not is_safe_internal_path(target):
        return default_url
    path = urlsplit(target).path
    if any(path == p or path.startswith(p + "/") for p in AUTH_LOOP_PREFIXES):
        return default_url
    return target


def expand_combo_for_bill(combo_row, comp_rows: list, combo_qty: int) -> list[dict]:
    """Expand a multi-product combo into snapshot bill lines with exact proportional price allocation."""
    if combo_qty <= 0 or not comp_rows:
        return []
    regular_total = ZERO
    raw_comps = []
    for comp in comp_rows:
        total_item_qty = int(comp["qty"]) * combo_qty
        unit_price = to_money(comp["price"])
        unit_cost = to_money(comp["cost"])
        reg_line = to_money(unit_price * total_item_qty)
        cost_line = to_money(unit_cost * total_item_qty)
        regular_total += reg_line
        raw_comps.append((comp, total_item_qty, unit_price, unit_cost, reg_line, cost_line))

    regular_total = to_money(regular_total)
    combo_total = to_money(to_money(combo_row["combo_price"]) * combo_qty)
    cname = combo_row["name"]
    lines = []

    if combo_total <= regular_total and regular_total > ZERO:
        total_saving = to_money(regular_total - combo_total)
        cum_base = ZERO
        cum_sav = ZERO
        for comp, total_item_qty, unit_price, unit_cost, reg_line, cost_line in raw_comps:
            cum_base += reg_line
            new_sav = to_money(total_saving * cum_base / regular_total)
            share_sav = new_sav - cum_sav
            cum_sav = new_sav
            lines.append(
                {
                    "product_id": int(comp["product_id"]),
                    "product_name": comp["name"],
                    "qty": total_item_qty,
                    "unit_cost": unit_cost,
                    "unit_price": unit_price,
                    "line_subtotal": reg_line,
                    "line_offer_saving": share_sav,
                    "offer_name": f"Combo: {cname}" if share_sav > ZERO else None,
                    "combo_name": cname,
                    "line_after_offer": to_money(reg_line - share_sav),
                    "line_cost": cost_line,
                }
            )
    else:
        # Rare surcharge combo (combo_price > regular sum): allocate exact combo_total proportionally
        weight_sum = regular_total if regular_total > ZERO else Decimal(sum(x[1] for x in raw_comps))
        cum_w = ZERO
        cum_amt = ZERO
        for comp, total_item_qty, unit_price, unit_cost, reg_line, cost_line in raw_comps:
            cum_w += reg_line if regular_total > ZERO else Decimal(total_item_qty)
            new_amt = to_money(combo_total * cum_w / weight_sum) if weight_sum > ZERO else ZERO
            share_amt = new_amt - cum_amt
            cum_amt = new_amt
            eff_unit = to_money(share_amt / Decimal(total_item_qty)) if total_item_qty > 0 else ZERO
            lines.append(
                {
                    "product_id": int(comp["product_id"]),
                    "product_name": comp["name"],
                    "qty": total_item_qty,
                    "unit_cost": unit_cost,
                    "unit_price": eff_unit,
                    "line_subtotal": share_amt,
                    "line_offer_saving": ZERO,
                    "offer_name": None,
                    "combo_name": cname,
                    "line_after_offer": share_amt,
                    "line_cost": cost_line,
                }
            )
    return lines


def calculate_bill(
    picked: list[tuple[sqlite3.Row, int]],
    discount_type: str,
    discount_value: Decimal,
    tax_percent: Decimal,
    item_offer_savings: dict[int, Decimal] | None = None,
    item_offer_names: dict[int, list[str]] | None = None,
    combo_lines: list[dict] | None = None,
) -> dict:
    """Compute exact bill totals and per-item allocations in paise."""
    if discount_type not in ("percent", "flat"):
        raise ValueError("Discount type must be percentage or flat rupee amount.")
    if not picked and not combo_lines:
        raise ValueError("Enter a quantity for at least one item.")
    if discount_value < ZERO:
        raise ValueError("Discount cannot be negative.")
    if tax_percent < ZERO or tax_percent > HUNDRED:
        raise ValueError("Tax must be between 0% and 100%.")

    offer_savings_map = item_offer_savings or {}
    offer_names_map = item_offer_names or {}

    raw_items = []
    subtotal = ZERO
    total_offer_saving = ZERO
    for product, qty in picked:
        if qty <= 0:
            raise ValueError("Item quantity must be greater than zero.")
        pid = int(product["id"])
        unit_price = to_money(product["price"])
        unit_cost = to_money(product["cost"])
        line_subtotal = to_money(unit_price * qty)
        line_cost = to_money(unit_cost * qty)
        line_offer = min(line_subtotal, max(ZERO, to_money(offer_savings_map.get(pid, ZERO))))
        after_offer = to_money(line_subtotal - line_offer)
        subtotal += line_subtotal
        total_offer_saving += line_offer
        names = offer_names_map.get(pid, [])
        raw_items.append(
            {
                "product_id": pid,
                "product_name": product["name"],
                "qty": qty,
                "unit_cost": unit_cost,
                "unit_price": unit_price,
                "line_subtotal": line_subtotal,
                "line_offer_saving": line_offer,
                "offer_name": ", ".join(names) if names else None,
                "combo_name": None,
                "line_after_offer": after_offer,
                "line_cost": line_cost,
            }
        )

    for cline in combo_lines or []:
        subtotal += to_money(cline["line_subtotal"])
        total_offer_saving += to_money(cline["line_offer_saving"])
        raw_items.append(cline)

    subtotal = to_money(subtotal)
    total_offer_saving = to_money(total_offer_saving)
    after_offers_total = to_money(subtotal - total_offer_saving)

    if discount_type == "percent":
        if discount_value > HUNDRED:
            raise ValueError("Percentage discount must be between 0% and 100%.")
        discount_amount = to_money(after_offers_total * discount_value / HUNDRED)
    else:
        if discount_value > after_offers_total:
            raise ValueError(
                f"Flat discount cannot exceed the amount after offers ({format_inr(after_offers_total)})."
            )
        discount_amount = to_money(discount_value)

    taxable_amount = to_money(after_offers_total - discount_amount)
    tax_amount = to_money(taxable_amount * tax_percent / HUNDRED)
    total = to_money(taxable_amount + tax_amount)

    # Share manual discount and tax using running totals on post-offer amounts.
    items = []
    cum_base = cum_discount = cum_sales = cum_tax = ZERO

    for item in raw_items:
        cum_base += item["line_after_offer"]
        new_discount = (
            to_money(discount_amount * cum_base / after_offers_total)
            if after_offers_total > ZERO
            else ZERO
        )
        line_discount = new_discount - cum_discount
        cum_discount = new_discount
        line_sales = item["line_after_offer"] - line_discount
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
        "offer_saving": total_offer_saving,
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
    if os.environ.get("BAKERY_TRUST_PROXY") == "1":
        from werkzeug.middleware.proxy_fix import ProxyFix

        application.wsgi_app = ProxyFix(application.wsgi_app, x_for=1, x_proto=1, x_host=1)
    application.config["LOGIN_ATTEMPTS"] = {}
    application.config["LOGIN_MAX_ATTEMPTS"] = 5
    application.config["LOGIN_LOCKOUT_SECONDS"] = 300
    idle_raw = parse_non_negative_int(os.environ.get("SESSION_IDLE_MINUTES", "60"))
    application.config["SESSION_TIMEOUT_SECONDS"] = max(60, (idle_raw or 60) * 60)
    application.config["RESET_TOKEN_MINUTES"] = 30
    application.config["OWNER_SETUP_CODE"] = (os.environ.get("OWNER_SETUP_CODE") or "").strip()
    application.config["ALLOW_DEV_RESET_LOG"] = (
        os.environ.get("ALLOW_DEV_RESET_LOG") == "1"
    )
    tax_env = parse_non_negative_decimal(os.environ.get("ONLINE_TAX_PERCENT", "5"))
    if tax_env is None or tax_env > HUNDRED:
        tax_env = Decimal("5.00")
    application.config["ONLINE_TAX_PERCENT"] = tax_env

    application.jinja_env.filters["inr"] = format_inr
    application.jinja_env.filters["ist_time"] = format_ist_time
    application.jinja_env.filters["ist_datetime"] = format_ist_datetime
    application.jinja_env.globals["product_image_url"] = resolve_product_image_url
    application.jinja_env.globals["combo_image_url"] = resolve_combo_image_url

    def ensure_schema_upgrades(con: sqlite3.Connection) -> None:
        user_cols = {r[1] for r in con.execute("PRAGMA table_info(users)").fetchall()}
        if "role" not in user_cols:
            con.execute(
                "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'owner' "
                "CHECK (role IN ('owner', 'customer'))"
            )
        if "email" not in user_cols:
            con.execute("ALTER TABLE users ADD COLUMN email TEXT COLLATE NOCASE")
        if "customer_id" not in user_cols:
            con.execute(
                "ALTER TABLE users ADD COLUMN customer_id INTEGER "
                "REFERENCES customers(id) ON DELETE SET NULL"
            )
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_unique "
            "ON users(email) WHERE email IS NOT NULL AND email <> ''"
        )
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_customer_id_unique "
            "ON users(customer_id) WHERE customer_id IS NOT NULL"
        )
        # Widen users.role CHECK constraint to allow 'rider' on existing DBs
        users_sql_row = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='users'"
        ).fetchone()
        if users_sql_row and "'rider'" not in (users_sql_row[0] or ""):
            u_cols = [r[1] for r in con.execute("PRAGMA table_info(users)").fetchall()]
            con.commit()
            con.execute("PRAGMA foreign_keys = OFF")
            try:
                con.execute(
                    """CREATE TABLE users_new (
                           id INTEGER PRIMARY KEY AUTOINCREMENT,
                           username TEXT UNIQUE COLLATE NOCASE NOT NULL,
                           password_hash TEXT NOT NULL,
                           role TEXT NOT NULL DEFAULT 'owner' CHECK (role IN ('owner', 'customer', 'rider')),
                           email TEXT COLLATE NOCASE,
                           customer_id INTEGER,
                           display_name TEXT,
                           phone TEXT,
                           is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                           created_at TEXT NOT NULL,
                           FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE SET NULL
                       )"""
                )
                common = [c for c in ("id", "username", "password_hash", "role", "email", "customer_id", "display_name", "phone", "is_active", "created_at") if c in u_cols]
                col_list = ", ".join(common)
                con.execute(f"INSERT INTO users_new ({col_list}) SELECT {col_list} FROM users")
                con.execute("DROP TABLE users")
                con.execute("ALTER TABLE users_new RENAME TO users")
                con.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_unique "
                    "ON users(email) WHERE email IS NOT NULL AND email <> ''"
                )
                con.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_customer_id_unique "
                    "ON users(customer_id) WHERE customer_id IS NOT NULL"
                )
                con.commit()
            finally:
                con.execute("PRAGMA foreign_keys = ON")
        user_cols = {r[1] for r in con.execute("PRAGMA table_info(users)").fetchall()}
        if "display_name" not in user_cols:
            con.execute("ALTER TABLE users ADD COLUMN display_name TEXT")
        if "phone" not in user_cols:
            con.execute("ALTER TABLE users ADD COLUMN phone TEXT")
        if "is_active" not in user_cols:
            con.execute("ALTER TABLE users ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1))")

        cust_cols = {r[1] for r in con.execute("PRAGMA table_info(customers)").fetchall()}
        if "email" not in cust_cols:
            con.execute("ALTER TABLE customers ADD COLUMN email TEXT COLLATE NOCASE")
        if "birth_day" not in cust_cols:
            con.execute("ALTER TABLE customers ADD COLUMN birth_day INTEGER")
        if "birth_month" not in cust_cols:
            con.execute("ALTER TABLE customers ADD COLUMN birth_month INTEGER")

        offer_cols = {r[1] for r in con.execute("PRAGMA table_info(offers)").fetchall()}
        if "is_birthday" not in offer_cols:
            con.execute(
                "ALTER TABLE offers ADD COLUMN is_birthday INTEGER NOT NULL DEFAULT 0 "
                "CHECK (is_birthday IN (0, 1))"
            )
        if "event_label" not in offer_cols:
            con.execute("ALTER TABLE offers ADD COLUMN event_label TEXT")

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
        if "customer_id" not in bill_cols:
            con.execute(
                "ALTER TABLE bills ADD COLUMN customer_id INTEGER "
                "REFERENCES customers(id) ON DELETE SET NULL"
            )
        if "customer_name" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN customer_name TEXT")
        if "offer_saving" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN offer_saving REAL NOT NULL DEFAULT 0")
        if "applied_offers_json" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN applied_offers_json TEXT")
        if "order_source" not in bill_cols:
            con.execute(
                "ALTER TABLE bills ADD COLUMN order_source TEXT NOT NULL DEFAULT 'in_store' "
                "CHECK (order_source IN ('in_store', 'online'))"
            )
        if "fulfillment_type" not in bill_cols:
            con.execute(
                "ALTER TABLE bills ADD COLUMN fulfillment_type TEXT NOT NULL DEFAULT 'in_store' "
                "CHECK (fulfillment_type IN ('in_store', 'pickup', 'delivery'))"
            )
        if "order_status" not in bill_cols:
            con.execute(
                "ALTER TABLE bills ADD COLUMN order_status TEXT NOT NULL DEFAULT 'delivered' "
                "CHECK (order_status IN ('new', 'preparing', 'ready', 'delivered', 'cancelled'))"
            )
            con.execute(
                "UPDATE bills SET order_status = 'cancelled' WHERE status = 'voided'"
            )
        if "payment_method" not in bill_cols:
            con.execute(
                "ALTER TABLE bills ADD COLUMN payment_method TEXT NOT NULL DEFAULT 'cash' "
                "CHECK (payment_method IN ('cash', 'razorpay', 'cash_on_pickup'))"
            )
        if "payment_status" not in bill_cols:
            con.execute(
                "ALTER TABLE bills ADD COLUMN payment_status TEXT NOT NULL DEFAULT 'paid' "
                "CHECK (payment_status IN ('unpaid', 'paid', 'cash_on_pickup', 'refunded'))"
            )
        if "delivery_address" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN delivery_address TEXT")
        if "delivery_phone" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN delivery_phone TEXT")
        if "order_notes" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN order_notes TEXT")
        if "razorpay_order_id" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN razorpay_order_id TEXT")
        if "razorpay_payment_id" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN razorpay_payment_id TEXT")
        if "paid_at" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN paid_at TEXT")
        if "emailed_at" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN emailed_at TEXT")
        if "email_error" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN email_error TEXT")
        if "is_bulk_request" not in bill_cols:
            con.execute(
                "ALTER TABLE bills ADD COLUMN is_bulk_request INTEGER NOT NULL DEFAULT 0 "
                "CHECK (is_bulk_request IN (0, 1))"
            )
        if "approval_status" not in bill_cols:
            con.execute(
                "ALTER TABLE bills ADD COLUMN approval_status TEXT NOT NULL DEFAULT 'approved' "
                "CHECK (approval_status IN ('pending', 'approved', 'rejected'))"
            )
        if "preferred_date" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN preferred_date TEXT")
        if "stock_deducted" not in bill_cols:
            con.execute(
                "ALTER TABLE bills ADD COLUMN stock_deducted INTEGER NOT NULL DEFAULT 1 "
                "CHECK (stock_deducted IN (0, 1))"
            )
        if "approved_at" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN approved_at TEXT")
        if "rejection_reason" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN rejection_reason TEXT")
        if "is_preorder" not in bill_cols:
            con.execute(
                "ALTER TABLE bills ADD COLUMN is_preorder INTEGER NOT NULL DEFAULT 0 "
                "CHECK (is_preorder IN (0, 1))"
            )
        if "scheduled_for" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN scheduled_for TEXT")
        if "refund_due_amount" not in bill_cols:
            con.execute(
                "ALTER TABLE bills ADD COLUMN refund_due_amount REAL NOT NULL DEFAULT 0 "
                "CHECK (refund_due_amount >= 0)"
            )
        if "refund_status" not in bill_cols:
            con.execute(
                "ALTER TABLE bills ADD COLUMN refund_status TEXT NOT NULL DEFAULT 'none' "
                "CHECK (refund_status IN ('none', 'pending', 'completed'))"
            )
        if "cancelled_by" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN cancelled_by TEXT")
        if "refund_completed_at" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN refund_completed_at TEXT")
        if "platform_fee" not in bill_cols:
            con.execute(
                "ALTER TABLE bills ADD COLUMN platform_fee REAL NOT NULL DEFAULT 0 "
                "CHECK (platform_fee >= 0)"
            )
        if "delivery_fee" not in bill_cols:
            con.execute(
                "ALTER TABLE bills ADD COLUMN delivery_fee REAL NOT NULL DEFAULT 0 "
                "CHECK (delivery_fee >= 0)"
            )
        # Widen bills.order_status CHECK constraint to allow 'accepted' and 'out_for_delivery' on existing DBs
        bills_sql_row = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='bills'"
        ).fetchone()
        if bills_sql_row and "'out_for_delivery'" not in (bills_sql_row[0] or ""):
            b_old_sql = bills_sql_row[0]
            b_new_sql = re.sub(
                r"CHECK\s*\(\s*order_status\s+IN\s*\([^)]+\)\s*\)",
                "CHECK (order_status IN ('new', 'accepted', 'preparing', 'ready', 'out_for_delivery', 'delivered', 'cancelled'))",
                b_old_sql,
                count=1,
                flags=re.IGNORECASE,
            )
            if b_new_sql != b_old_sql:
                b_new_sql = re.sub(
                    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?['\"]?bills['\"]?",
                    "CREATE TABLE bills_new",
                    b_new_sql,
                    count=1,
                    flags=re.IGNORECASE,
                )
                b_cols_list = [r[1] for r in con.execute("PRAGMA table_info(bills)").fetchall()]
                b_csv = ", ".join(b_cols_list)
                con.commit()
                con.execute("PRAGMA foreign_keys = OFF")
                try:
                    con.execute(b_new_sql)
                    con.execute(f"INSERT INTO bills_new ({b_csv}) SELECT {b_csv} FROM bills")
                    con.execute("DROP TABLE bills")
                    con.execute("ALTER TABLE bills_new RENAME TO bills")
                    con.execute("CREATE INDEX IF NOT EXISTS idx_bills_day ON bills(day)")
                    con.execute("CREATE INDEX IF NOT EXISTS idx_bills_customer_id ON bills(customer_id)")
                    con.execute(
                        "CREATE INDEX IF NOT EXISTS idx_bills_order_source_status "
                        "ON bills(order_source, order_status)"
                    )
                    con.commit()
                finally:
                    con.execute("PRAGMA foreign_keys = ON")
        bill_cols = {r[1] for r in con.execute("PRAGMA table_info(bills)").fetchall()}
        for col_name, col_def in (
            ("delivery_lat", "REAL"),
            ("delivery_lng", "REAL"),
            ("rider_id", "INTEGER"),
            ("delivery_started_at", "TEXT"),
            ("delivered_at", "TEXT"),
            ("delivered_anim_seen_at", "TEXT"),
            ("tracking_active", "INTEGER NOT NULL DEFAULT 0 CHECK (tracking_active IN (0, 1))"),
            ("rider_last_lat", "REAL"),
            ("rider_last_lng", "REAL"),
            ("rider_last_updated_at", "TEXT"),
        ):
            if col_name not in bill_cols:
                con.execute(f"ALTER TABLE bills ADD COLUMN {col_name} {col_def}")
        addr_cols = {r[1] for r in con.execute("PRAGMA table_info(customer_addresses)").fetchall()}
        if addr_cols:
            if "lat" not in addr_cols:
                con.execute("ALTER TABLE customer_addresses ADD COLUMN lat REAL")
            if "lng" not in addr_cols:
                con.execute("ALTER TABLE customer_addresses ADD COLUMN lng REAL")
        set_cols = {r[1] for r in con.execute("PRAGMA table_info(settings)").fetchall()}
        if set_cols:
            if "bakery_lat" not in set_cols:
                con.execute("ALTER TABLE settings ADD COLUMN bakery_lat REAL")
            if "bakery_lng" not in set_cols:
                con.execute("ALTER TABLE settings ADD COLUMN bakery_lng REAL")
            if "bakery_address_label" not in set_cols:
                con.execute("ALTER TABLE settings ADD COLUMN bakery_address_label TEXT")
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_bills_customer_id ON bills(customer_id)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_bills_order_source_status "
            "ON bills(order_source, order_status)"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_bills_rider_status ON bills(rider_id, order_status)"
        )

        bi_cols = {r[1] for r in con.execute("PRAGMA table_info(bill_items)").fetchall()}
        if "offer_name" not in bi_cols:
            con.execute("ALTER TABLE bill_items ADD COLUMN offer_name TEXT")
        if "offer_saving" not in bi_cols:
            con.execute("ALTER TABLE bill_items ADD COLUMN offer_saving REAL NOT NULL DEFAULT 0")
        if "combo_name" not in bi_cols:
            con.execute("ALTER TABLE bill_items ADD COLUMN combo_name TEXT")

        prod_cols = {r[1] for r in con.execute("PRAGMA table_info(products)").fetchall()}
        if "dietary_type" not in prod_cols:
            con.execute(
                "ALTER TABLE products ADD COLUMN dietary_type TEXT NOT NULL DEFAULT 'standard' "
                "CHECK (dietary_type IN ('standard', 'eggless', 'egg'))"
            )
        if "menu_group" not in prod_cols:
            con.execute(
                "ALTER TABLE products ADD COLUMN menu_group TEXT NOT NULL DEFAULT 'for_1'"
            )
        if "description" not in prod_cols:
            con.execute("ALTER TABLE products ADD COLUMN description TEXT")
        if "image_path" not in prod_cols:
            con.execute("ALTER TABLE products ADD COLUMN image_path TEXT")
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_stock_reminders_pending_unique "
            "ON stock_reminders(customer_id, product_id) WHERE status = 'pending'"
        )
        if "festival_key" not in prod_cols:
            con.execute("ALTER TABLE products ADD COLUMN festival_key TEXT")
        if "available_from" not in prod_cols:
            con.execute("ALTER TABLE products ADD COLUMN available_from TEXT")
        if "available_to" not in prod_cols:
            con.execute("ALTER TABLE products ADD COLUMN available_to TEXT")

        combo_cols = {r[1] for r in con.execute("PRAGMA table_info(combos)").fetchall()}
        if "bulk_category" not in combo_cols:
            con.execute("ALTER TABLE combos ADD COLUMN bulk_category TEXT")
        if "allow_preorder" not in combo_cols:
            con.execute(
                "ALTER TABLE combos ADD COLUMN allow_preorder INTEGER NOT NULL DEFAULT 1 "
                "CHECK (allow_preorder IN (0, 1))"
            )
        if "image_path" not in combo_cols:
            con.execute("ALTER TABLE combos ADD COLUMN image_path TEXT")
        if "picked_up_at" not in bill_cols:
            con.execute("ALTER TABLE bills ADD COLUMN picked_up_at TEXT")
        # Assign sensible gathering categories to any existing bulk packs missing bulk_category
        bulk_unassigned = con.execute(
            "SELECT id, name FROM combos WHERE menu_scope='bulk' AND (bulk_category IS NULL OR bulk_category='')"
        ).fetchall()
        for br in bulk_unassigned:
            lname = (br["name"] or "").lower()
            if any(k in lname for k in ("office", "meeting", "croissant", "tea break")):
                bcat = "office_meetings"
            elif any(k in lname for k in ("wedding", "reception", "tiered")):
                bcat = "weddings_receptions"
            elif any(k in lname for k in ("masala", "community", "religious", "prasadam", "hamper")):
                bcat = "religious_community"
            elif any(k in lname for k in ("birthday", "anniversary", "celebration", "party", "return gift")):
                bcat = "birthday_anniversary"
            else:
                bcat = "college_school"
            con.execute("UPDATE combos SET bulk_category=? WHERE id=?", (bcat, br["id"]))

        con.execute(
            "INSERT OR IGNORE INTO settings(id, updated_at) VALUES(1, ?)",
            (now_ist().isoformat(timespec="seconds"),),
        )
        # Clean legacy "(Placeholder price)" notes from seeded descriptions safely.
        con.execute(
            "UPDATE products SET description = TRIM(REPLACE(description, '(Placeholder price)', '')) "
            "WHERE description LIKE '%(Placeholder price)%'"
        )
        con.execute(
            "UPDATE combos SET description = TRIM(REPLACE(description, '(Placeholder price)', '')) "
            "WHERE description LIKE '%(Placeholder price)%'"
        )
        # Keep Rich Plum Cake (500g) year-round and remove the ended 2026 Christmas sample offer.
        con.execute(
            "UPDATE products SET available_from = NULL, available_to = NULL "
            "WHERE name = 'Rich Plum Cake (500g)' AND available_to = '2027-01-07'"
        )
        con.execute(
            "DELETE FROM offers WHERE name = 'Christmas Plum Cake ₹40 Off' "
            "AND festival_key = 'christmas' AND end_date = '2027-01-07'"
        )
        setting_cols = {r[1] for r in con.execute("PRAGMA table_info(settings)").fetchall()}
        if "theme_mode" not in setting_cols:
            con.execute("ALTER TABLE settings ADD COLUMN theme_mode TEXT NOT NULL DEFAULT 'auto'")
        if "animations_enabled" not in setting_cols:
            con.execute(
                "ALTER TABLE settings ADD COLUMN animations_enabled INTEGER NOT NULL DEFAULT 1 "
                "CHECK (animations_enabled IN (0, 1))"
            )
        if "allow_offer_stacking" not in setting_cols:
            con.execute(
                "ALTER TABLE settings ADD COLUMN allow_offer_stacking INTEGER NOT NULL DEFAULT 0 "
                "CHECK (allow_offer_stacking IN (0, 1))"
            )
        if "star_plan_price" not in setting_cols:
            con.execute(
                "ALTER TABLE settings ADD COLUMN star_plan_price REAL NOT NULL DEFAULT 499.0"
            )
        if "star_plan_days" not in setting_cols:
            con.execute(
                "ALTER TABLE settings ADD COLUMN star_plan_days INTEGER NOT NULL DEFAULT 365"
            )
        if "preorder_notice_hours" not in setting_cols:
            con.execute(
                "ALTER TABLE settings ADD COLUMN preorder_notice_hours INTEGER NOT NULL DEFAULT 24 "
                "CHECK (preorder_notice_hours >= 0 AND preorder_notice_hours <= 720)"
            )
        if "platform_fee" not in setting_cols:
            con.execute(
                "ALTER TABLE settings ADD COLUMN platform_fee REAL NOT NULL DEFAULT 5.0 "
                "CHECK (platform_fee >= 0)"
            )
        if "delivery_fee" not in setting_cols:
            con.execute(
                "ALTER TABLE settings ADD COLUMN delivery_fee REAL NOT NULL DEFAULT 30.0 "
                "CHECK (delivery_fee >= 0)"
            )
        if "free_delivery_min" not in setting_cols:
            con.execute(
                "ALTER TABLE settings ADD COLUMN free_delivery_min REAL NOT NULL DEFAULT 499.0 "
                "CHECK (free_delivery_min >= 0)"
            )

        con.execute(
            """CREATE TABLE IF NOT EXISTS customer_addresses (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   customer_id INTEGER NOT NULL,
                   label TEXT NOT NULL CHECK (label IN ('Home', 'College', 'Hostel', 'Office', 'Other')),
                   address_text TEXT NOT NULL,
                   landmark TEXT,
                   phone TEXT,
                   is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
                   created_at TEXT NOT NULL,
                   FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE CASCADE
               )"""
        )
        con.execute(
            """CREATE TABLE IF NOT EXISTS order_ratings (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   bill_id INTEGER UNIQUE NOT NULL,
                   customer_id INTEGER NOT NULL,
                   stars INTEGER NOT NULL CHECK (stars >= 1 AND stars <= 5),
                   note TEXT,
                   created_at TEXT NOT NULL,
                   updated_at TEXT NOT NULL,
                   FOREIGN KEY (bill_id) REFERENCES bills(id) ON DELETE CASCADE,
                   FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE CASCADE
               )"""
        )

        fest_cols = {r[1] for r in con.execute("PRAGMA table_info(festival_dates)").fetchall()}
        if "religion" not in fest_cols:
            con.execute("ALTER TABLE festival_dates ADD COLUMN religion TEXT NOT NULL DEFAULT 'Hindu'")
        if "may_shift_lunar" not in fest_cols:
            con.execute("ALTER TABLE festival_dates ADD COLUMN may_shift_lunar INTEGER NOT NULL DEFAULT 0")
        if "is_solemn" not in fest_cols:
            con.execute("ALTER TABLE festival_dates ADD COLUMN is_solemn INTEGER NOT NULL DEFAULT 0")
        if "is_enabled" not in fest_cols:
            con.execute("ALTER TABLE festival_dates ADD COLUMN is_enabled INTEGER NOT NULL DEFAULT 1")
        if "special_suggestion" not in fest_cols:
            con.execute("ALTER TABLE festival_dates ADD COLUMN special_suggestion TEXT")
        if "special_dietary" not in fest_cols:
            con.execute("ALTER TABLE festival_dates ADD COLUMN special_dietary TEXT NOT NULL DEFAULT 'standard'")

        for row in DEFAULT_FESTIVAL_DATES:
            tkey, year, fname, rel, sdate, edate, lunar, solemn, enabled, sugg, diet = row
            con.execute(
                """INSERT INTO festival_dates(
                       theme_key, year, name, religion, start_date, end_date,
                       may_shift_lunar, is_solemn, is_enabled, special_suggestion, special_dietary
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(theme_key, year) DO UPDATE SET
                       religion = excluded.religion,
                       may_shift_lunar = excluded.may_shift_lunar,
                       is_solemn = excluded.is_solemn,
                       special_suggestion = COALESCE(NULLIF(festival_dates.special_suggestion, ''), excluded.special_suggestion),
                       special_dietary = CASE
                           WHEN festival_dates.special_dietary IS NULL OR festival_dates.special_dietary = 'standard'
                           THEN excluded.special_dietary ELSE festival_dates.special_dietary END""",
                (tkey, year, fname, rel, sdate, edate, lunar, solemn, enabled, sugg, diet),
            )

    def get_settings(con: sqlite3.Connection) -> dict:
        row = con.execute("SELECT * FROM settings WHERE id=1").fetchone()
        return dict(row)

    def get_window_bounds(settings: dict) -> tuple[str, str]:
        window_days = int(settings["category_window_days"])
        today = today_ist()
        start = today - timedelta(days=window_days - 1)
        return start.isoformat(), today.isoformat()

    def get_active_star_subscription(con: sqlite3.Connection, cid: int, on_day: str | None = None) -> dict | None:
        day_str = on_day or today_ist().isoformat()
        row = con.execute(
            """SELECT * FROM star_subscriptions
               WHERE customer_id = ? AND status = 'active'
                 AND start_date <= ? AND end_date >= ?
               ORDER BY end_date DESC, id DESC LIMIT 1""",
            (cid, day_str, day_str),
        ).fetchone()
        return dict(row) if row else None

    def get_redeemed_birthday_offer_ids(con: sqlite3.Connection, cid: int | None, year: int) -> set[int]:
        if not cid:
            return set()
        rows = con.execute(
            "SELECT offer_id FROM offer_redemptions WHERE customer_id = ? AND year = ?",
            (cid, year),
        ).fetchall()
        return {int(r["offer_id"]) for r in rows}

    def get_customer_summary(con: sqlite3.Connection, cid: int, settings: dict) -> dict | None:
        cust = con.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
        if cust is None:
            return None
        start_day, end_day = get_window_bounds(settings)
        stats = con.execute(
            """SELECT COUNT(*) AS orders, COALESCE(SUM(total), 0) AS spent
               FROM bills
               WHERE customer_id = ? AND status = 'active' AND approval_status = 'approved'
                 AND day >= ? AND day <= ?""",
            (cid, start_day, end_day),
        ).fetchone()
        orders = int(stats["orders"])
        spent = to_money(stats["spent"])
        all_time = con.execute(
            """SELECT COUNT(*) AS orders, COALESCE(SUM(total), 0) AS spent
               FROM bills WHERE customer_id = ? AND status = 'active' AND approval_status = 'approved'""",
            (cid,),
        ).fetchone()
        active_sub = get_active_star_subscription(con, cid)
        info = classify_customer(orders, spent, settings, active_subscription=active_sub)
        return {
            **dict(cust),
            "window_orders": orders,
            "window_spent": spent,
            "total_orders": int(all_time["orders"]),
            "total_spent": to_money(all_time["spent"]),
            "window_start": start_day,
            "window_end": end_day,
            "star_subscription": active_sub,
            "is_star": bool(active_sub),
            "birthday_label": format_birthday_label(cust["birth_day"], cust["birth_month"]),
            **info,
        }

    def get_db() -> sqlite3.Connection:
        con = getattr(g, "db", None)
        if con is None:
            db_path = application.config["DB"]
            parent = os.path.dirname(db_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            con = sqlite3.connect(db_path, isolation_level=None, timeout=5.0)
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
        env_email, email_ok = parse_email(os.environ.get("BAKERY_OWNER_EMAIL"))
        if not email_ok:
            env_email = None
        if not env_user or not env_pass:
            return
        if con.execute("SELECT 1 FROM users WHERE role = 'owner' LIMIT 1").fetchone():
            return
        with transaction(con):
            con.execute(
                "INSERT OR IGNORE INTO users(username, password_hash, role, email, created_at) "
                "VALUES(?, ?, 'owner', ?, ?)",
                (
                    env_user,
                    generate_password_hash(env_pass),
                    env_email,
                    now_ist().isoformat(timespec="seconds"),
                ),
            )

    def has_owner(con: sqlite3.Connection) -> bool:
        seed_env_user(con)
        return con.execute("SELECT 1 FROM users WHERE role = 'owner' LIMIT 1").fetchone() is not None

    def has_users(con: sqlite3.Connection) -> bool:
        return has_owner(con)

    def clear_auth_session() -> None:
        """Remove login keys while keeping guest cart and CSRF token intact."""
        for key in ("user_id", "username", "role", "last_active_ts"):
            session.pop(key, None)

    def get_current_user_row(con: sqlite3.Connection):
        user_id = session.get("user_id")
        if not user_id:
            return None
        now_ts = time.time()
        timeout = int(application.config["SESSION_TIMEOUT_SECONDS"])
        last_active = session.get("last_active_ts")
        if last_active is not None:
            try:
                if now_ts - float(last_active) > timeout:
                    clear_auth_session()
                    g.session_expired = True
                    return None
            except (TypeError, ValueError):
                clear_auth_session()
                g.session_expired = True
                return None
        row = con.execute(
            "SELECT id, username, role, email, customer_id, display_name, phone, is_active FROM users WHERE id=?",
            (user_id,),
        ).fetchone()
        if row is None or (row["role"] == "rider" and not row["is_active"]):
            clear_auth_session()
            g.session_expired = True
            return None
        if last_active is None or now_ts - float(last_active) >= 30:
            session["last_active_ts"] = now_ts
        return row

    def get_cart_dict() -> dict[str, int]:
        raw = session.get("cart")
        if not isinstance(raw, dict):
            return {}
        clean: dict[str, int] = {}
        for k, v in raw.items():
            try:
                pid = int(k)
                qty = int(v)
            except (TypeError, ValueError):
                continue
            if pid > 0 and 0 < qty <= 500:
                clean[str(pid)] = qty
        return clean

    def set_cart_dict(cart: dict[str, int]) -> None:
        session["cart"] = {str(k): int(v) for k, v in cart.items() if int(v) > 0}
        session.modified = True

    def get_combo_cart_dict() -> dict[str, int]:
        raw = session.get("combo_cart")
        if not isinstance(raw, dict):
            return {}
        clean: dict[str, int] = {}
        for k, v in raw.items():
            try:
                cid = int(k)
                qty = int(v)
            except (TypeError, ValueError):
                continue
            if cid > 0 and 0 < qty <= 200:
                clean[str(cid)] = qty
        return clean

    def set_combo_cart_dict(ccart: dict[str, int]) -> None:
        session["combo_cart"] = {str(k): int(v) for k, v in ccart.items() if int(v) > 0}
        session.modified = True

    def cart_item_count() -> int:
        return sum(get_cart_dict().values()) + sum(get_combo_cart_dict().values())

    def fetch_combos_enriched(
        con: sqlite3.Connection,
        menu_scope: str = "regular",
        only_active: bool = False,
        menu_group: str | None = None,
        bulk_category: str | None = None,
        include_cost: bool = False,
    ) -> list[dict]:
        """Load combos with live component pricing, availability, dietary label, and savings."""
        where = ["c.menu_scope = ?"]
        params: list = [menu_scope]
        if only_active:
            where.append("c.is_active = 1")
        if menu_group and menu_group in MENU_GROUP_LABELS:
            where.append("c.menu_group = ?")
            params.append(menu_group)
        if bulk_category and bulk_category in BULK_CATEGORY_LABELS:
            where.append("c.bulk_category = ?")
            params.append(bulk_category)
        combo_rows = con.execute(
            f"SELECT * FROM combos c WHERE {' AND '.join(where)} ORDER BY c.id DESC",
            tuple(params),
        ).fetchall()
        if not combo_rows:
            return []
        cids = [int(r["id"]) for r in combo_rows]
        ph = ",".join("?" for _ in cids)
        comp_rows = con.execute(
            f"""SELECT ci.combo_id, ci.product_id, ci.qty,
                       p.name, p.price, p.cost, p.stock, p.dietary_type
                FROM combo_items ci
                JOIN products p ON p.id = ci.product_id
                WHERE ci.combo_id IN ({ph})
                ORDER BY p.name COLLATE NOCASE""",
            tuple(cids),
        ).fetchall()
        by_combo: dict[int, list[sqlite3.Row]] = {cid: [] for cid in cids}
        for cr in comp_rows:
            by_combo[int(cr["combo_id"])].append(cr)

        result = []
        for row in combo_rows:
            comps = by_combo[int(row["id"])]
            reg_total = to_money(sum((to_money(x["price"]) * int(x["qty"]) for x in comps), ZERO))
            cost_total = to_money(sum((to_money(x["cost"]) * int(x["qty"]) for x in comps), ZERO))
            cprice = to_money(row["combo_price"])
            saving = max(ZERO, to_money(reg_total - cprice))
            available = min((int(x["stock"]) // int(x["qty"]) for x in comps), default=0) if comps else 0
            diets = {x["dietary_type"] for x in comps}
            if "egg" in diets:
                diet_summary = "egg"
            elif comps and diets == {"eggless"}:
                diet_summary = "eggless"
            else:
                diet_summary = "standard"

            row_keys = set(row.keys())
            bcat = row["bulk_category"] if "bulk_category" in row_keys else None
            allow_pre = int(row["allow_preorder"]) if "allow_preorder" in row_keys and row["allow_preorder"] is not None else 1
            c_img = row["image_path"] if "image_path" in row_keys else None
            notice_h = int(row["notice_hours"])
            preorder_only = available <= 0 and bool(allow_pre)
            unavailable = available <= 0 and not bool(allow_pre)

            entry = {
                "id": int(row["id"]),
                "name": row["name"],
                "description": row["description"] or "",
                "menu_scope": row["menu_scope"],
                "menu_group": row["menu_group"],
                "menu_group_label": MENU_GROUP_LABELS.get(row["menu_group"], row["menu_group"]),
                "bulk_category": bcat,
                "bulk_category_label": BULK_CATEGORY_LABELS.get(bcat, "General Gatherings") if bcat else "General Gatherings",
                "combo_price": cprice,
                "min_qty": int(row["min_qty"]),
                "notice_hours": notice_h,
                "allow_preorder": allow_pre,
                "image_path": c_img,
                "preorder_only": preorder_only,
                "unavailable": unavailable,
                "is_active": int(row["is_active"]),
                "regular_total": reg_total,
                "saving": saving,
                "available_combos": available,
                "dietary_type": diet_summary,
                "items_summary": " + ".join(f"{x['qty']}× {x['name']}" for x in comps),
                "components": [
                    {
                        "product_id": int(x["product_id"]),
                        "name": x["name"],
                        "qty": int(x["qty"]),
                        "price": to_money(x["price"]),
                        "stock": int(x["stock"]),
                        "dietary_type": x["dietary_type"],
                        **({"cost": to_money(x["cost"])} if include_cost else {}),
                    }
                    for x in comps
                ],
            }
            if include_cost:
                entry["total_cost"] = cost_total
                entry["below_cost_warning"] = (
                    f"Combo price ({format_inr(cprice)}) is below component cost ({format_inr(cost_total)})."
                    if cprice < cost_total
                    else None
                )
            result.append(entry)
        return result

    def build_cart_preview(
        con: sqlite3.Connection,
        is_star: bool,
        customer_summary: dict | None = None,
    ) -> dict:
        """Compute live server-side cart totals and active offers (never trusts client prices)."""
        cart = get_cart_dict()
        combo_cart = get_combo_cart_dict()
        today_iso = today_ist().isoformat()
        settings = get_settings(con)
        solemn = is_solemn_day(con, today_iso)
        online_tax = application.config["ONLINE_TAX_PERCENT"]

        if not cart and not combo_cart:
            return {
                "lines": [],
                "combo_entries": [],
                "picked": [],
                "item_count": 0,
                "subtotal": ZERO,
                "offer_saving": ZERO,
                "taxable_amount": ZERO,
                "tax_percent": online_tax,
                "tax_amount": ZERO,
                "items_total": ZERO,
                "platform_fee": ZERO,
                "delivery_fee": ZERO,
                "base_delivery_fee": to_money(settings.get("delivery_fee", 30.0)),
                "free_delivery_min": to_money(settings.get("free_delivery_min", 499.0)),
                "amount_to_free_delivery": to_money(settings.get("free_delivery_min", 499.0)),
                "free_delivery_unlocked": False,
                "pickup_total": ZERO,
                "delivery_total": ZERO,
                "total": ZERO,
                "applied_offers": [],
                "solemn": solemn,
                "has_stock_issue": False,
                "stock_issues": [],
            }

        picked: list[tuple[sqlite3.Row, int]] = []
        lines: list[dict] = []
        stock_issues: list[str] = []
        demand_by_pid: dict[int, int] = {}
        stock_by_pid: dict[int, tuple[str, int]] = {}

        if cart:
            pids = [int(k) for k in cart.keys()]
            placeholders = ",".join("?" for _ in pids)
            rows = con.execute(
                f"SELECT id, name, cost, price, stock, dietary_type, festival_key, available_from, available_to "
                f"FROM products WHERE id IN ({placeholders})",
                pids,
            ).fetchall()
            by_id = {int(r["id"]): r for r in rows}

            for pid_str, qty in cart.items():
                pid = int(pid_str)
                prod = by_id.get(pid)
                if prod is None:
                    stock_issues.append("An item in your cart is no longer available. Please remove it.")
                    continue
                avail = (not prod["available_from"] or prod["available_from"] <= today_iso) and (
                    not prod["available_to"] or prod["available_to"] >= today_iso
                )
                if not avail:
                    stock_issues.append(f"'{prod['name']}' is not currently available.")
                    continue
                demand_by_pid[pid] = demand_by_pid.get(pid, 0) + qty
                stock_by_pid[pid] = (prod["name"], int(prod["stock"]))
                picked.append((prod, qty))
                line_sub = to_money(Decimal(str(prod["price"])) * qty)
                # NEVER include cost in lines passed to customer templates
                lines.append(
                    {
                        "product_id": pid,
                        "name": prod["name"],
                        "price": to_money(prod["price"]),
                        "stock": int(prod["stock"]),
                        "qty": qty,
                        "dietary_type": prod["dietary_type"],
                        "line_subtotal": line_sub,
                        "over_stock": int(prod["stock"]) < qty,
                        "offer_names": [],
                        "offer_saving": ZERO,
                    }
                )

        combo_entries: list[dict] = []
        combo_lines: list[dict] = []
        requires_preorder = False
        required_notice_hours = int(settings.get("preorder_notice_hours", 24))
        preorder_combo_pids: set[int] = set()
        if combo_cart:
            all_combos = {
                c["id"]: c
                for c in fetch_combos_enriched(con, menu_scope="regular", only_active=False, include_cost=True)
            }
            for cid_str, cqty in combo_cart.items():
                combo = all_combos.get(int(cid_str))
                if not combo or not combo["is_active"] or len(combo["components"]) < 2:
                    stock_issues.append("A combo in your cart is no longer available. Please remove it.")
                    continue
                is_short = combo["available_combos"] < cqty
                combo_pre_only = is_short and bool(combo.get("allow_preorder", 1))
                combo_blocked = is_short and not bool(combo.get("allow_preorder", 1))
                if combo_pre_only:
                    requires_preorder = True
                    required_notice_hours = max(required_notice_hours, int(combo.get("notice_hours", 24) or 24))
                    for comp in combo["components"]:
                        preorder_combo_pids.add(int(comp["product_id"]))
                comp_rows_for_bill = []
                for comp in combo["components"]:
                    pid = int(comp["product_id"])
                    need = int(comp["qty"]) * cqty
                    if not combo_pre_only:
                        demand_by_pid[pid] = demand_by_pid.get(pid, 0) + need
                        stock_by_pid[pid] = (comp["name"], int(comp["stock"]))
                    comp_rows_for_bill.append(
                        {
                            "product_id": pid,
                            "name": comp["name"],
                            "qty": int(comp["qty"]),
                            "price": comp["price"],
                            "cost": comp["cost"],
                        }
                    )
                expanded = expand_combo_for_bill(combo, comp_rows_for_bill, cqty)
                combo_lines.extend(expanded)
                # Customer-safe combo entry (ZERO cost!)
                combo_entries.append(
                    {
                        "combo_id": combo["id"],
                        "name": combo["name"],
                        "items_summary": combo["items_summary"],
                        "dietary_type": combo["dietary_type"],
                        "menu_group_label": combo["menu_group_label"],
                        "qty": cqty,
                        "combo_price": combo["combo_price"],
                        "regular_total": combo["regular_total"],
                        "line_total": to_money(combo["combo_price"] * cqty),
                        "line_saving": to_money(combo["saving"] * cqty),
                        "available_combos": combo["available_combos"],
                        "allow_preorder": bool(combo.get("allow_preorder", 1)),
                        "notice_hours": int(combo.get("notice_hours", 0) or 0),
                        "preorder_only": combo_pre_only,
                        "over_stock": combo_blocked,
                    }
                )
                if combo_blocked:
                    stock_issues.append(
                        f"'{combo['name']}' is currently out of stock and not available for pre-order."
                    )

        # Verify COMBINED stock demand across standalone items + combo components
        for pid, total_needed in demand_by_pid.items():
            pname, avail = stock_by_pid[pid]
            if avail < total_needed:
                stock_issues.append(
                    f"'{pname}' only has {avail} left in stock (your cart needs {total_needed} total)."
                )
                for line in lines:
                    if line["product_id"] == pid:
                        line["over_stock"] = True

        if not picked and not combo_lines:
            return {
                "lines": lines,
                "combo_entries": combo_entries,
                "picked": [],
                "item_count": sum(l["qty"] for l in lines) + sum(c["qty"] for c in combo_entries),
                "subtotal": ZERO,
                "offer_saving": ZERO,
                "taxable_amount": ZERO,
                "tax_percent": online_tax,
                "tax_amount": ZERO,
                "items_total": ZERO,
                "platform_fee": ZERO,
                "delivery_fee": ZERO,
                "base_delivery_fee": to_money(settings.get("delivery_fee", 30.0)),
                "free_delivery_min": to_money(settings.get("free_delivery_min", 499.0)),
                "amount_to_free_delivery": to_money(settings.get("free_delivery_min", 499.0)),
                "free_delivery_unlocked": False,
                "pickup_total": ZERO,
                "delivery_total": ZERO,
                "total": ZERO,
                "applied_offers": [],
                "solemn": solemn,
                "has_stock_issue": True,
                "stock_issues": stock_issues,
            }

        item_savings: dict[int, Decimal] = {}
        item_names: dict[int, list[str]] = {}
        applied_offers: list[dict] = []
        if picked:
            cid = int(customer_summary["id"]) if customer_summary and customer_summary.get("id") else None
            redeemed_bday = get_redeemed_birthday_offer_ids(con, cid, today_ist().year)
            offer_res = compute_auto_offers(
                con,
                picked,
                is_star,
                today_iso,
                bool(settings["allow_offer_stacking"]),
                customer_birth_day=customer_summary.get("birth_day") if customer_summary else None,
                customer_birth_month=customer_summary.get("birth_month") if customer_summary else None,
                redeemed_offer_ids_this_year=redeemed_bday,
            )
            item_savings = offer_res["item_savings"]
            item_names = offer_res["item_offer_names"]
            applied_offers = offer_res["applied"]

        calc = calculate_bill(
            picked,
            "percent",
            ZERO,
            online_tax,
            item_offer_savings=item_savings,
            item_offer_names=item_names,
            combo_lines=combo_lines,
        )
        for line in lines:
            pid = line["product_id"]
            if pid in item_savings:
                line["offer_saving"] = to_money(item_savings[pid])
            if pid in item_names:
                line["offer_names"] = list(item_names[pid])

        charges_deliv = compute_online_charges(calc["taxable_amount"], "delivery", settings)
        pickup_total = to_money(calc["total"] + charges_deliv["platform_fee"])
        delivery_total = to_money(
            calc["total"] + charges_deliv["platform_fee"] + charges_deliv["delivery_fee"]
        )

        return {
            "lines": lines,
            "combo_entries": combo_entries,
            "picked": picked,
            "item_count": sum(l["qty"] for l in lines) + sum(c["qty"] for c in combo_entries),
            "subtotal": calc["subtotal"],
            "offer_saving": calc["offer_saving"],
            "taxable_amount": calc["taxable_amount"],
            "tax_percent": online_tax,
            "tax_amount": calc["tax_amount"],
            "items_total": calc["total"],
            "platform_fee": charges_deliv["platform_fee"],
            "delivery_fee": charges_deliv["delivery_fee"],
            "base_delivery_fee": charges_deliv["base_delivery_fee"],
            "free_delivery_min": charges_deliv["free_delivery_min"],
            "amount_to_free_delivery": charges_deliv["amount_to_free_delivery"],
            "free_delivery_unlocked": charges_deliv["free_delivery_unlocked"],
            "pickup_total": pickup_total,
            "delivery_total": delivery_total,
            "total": delivery_total,
            "applied_offers": applied_offers,
            "solemn": solemn,
            "requires_preorder": requires_preorder,
            "required_notice_hours": required_notice_hours if requires_preorder else int(settings.get("preorder_notice_hours", 24)),
            "has_stock_issue": bool(stock_issues),
            "stock_issues": stock_issues,
        }

    def set_user_session(user_row) -> None:
        guest_cart = get_cart_dict() if user_row["role"] == "customer" else {}
        guest_combo_cart = get_combo_cart_dict() if user_row["role"] == "customer" else {}
        session.clear()
        session["user_id"] = user_row["id"]
        session["username"] = user_row["username"]
        session["role"] = user_row["role"]
        session["last_active_ts"] = time.time()
        if guest_cart:
            session["cart"] = guest_cart
        if guest_combo_cart:
            session["combo_cart"] = guest_combo_cart
        get_csrf_token()

    def resolve_post_login_url(user_row, raw_next: str | None) -> tuple[str, bool]:
        """Return (destination_url, redirected_away_from_disallowed_role_path)."""
        clean = safe_next_url(raw_next, fallback="")
        if user_row["role"] == "owner":
            if clean and not is_customer_only_path(clean) and not is_rider_only_path(clean):
                return clean, False
            return url_for("billing"), bool(clean and (is_customer_only_path(clean) or is_rider_only_path(clean)))
        if user_row["role"] == "rider":
            if clean and is_rider_only_path(clean):
                return clean, False
            return url_for("rider_dashboard"), bool(clean and (is_owner_only_path(clean) or is_customer_only_path(clean)))
        if clean and not is_owner_only_path(clean) and not is_rider_only_path(clean):
            return clean, False
        return url_for("shop"), bool(clean and (is_owner_only_path(clean) or is_rider_only_path(clean)))

    def redirect_to_login(next_path: str):
        if getattr(g, "session_expired", False):
            flash("Your session expired. Please sign in again.", "info")
        clean_next = safe_next_url(next_path, fallback="")
        if clean_next:
            return redirect(url_for("login", next=clean_next))
        return redirect(url_for("login"))

    def check_rate_limit(scope: str, identifier: str) -> tuple[bool, list[float], tuple[str, str, str]]:
        attempts_store = application.config["LOGIN_ATTEMPTS"]
        max_attempts = application.config["LOGIN_MAX_ATTEMPTS"]
        lockout = application.config["LOGIN_LOCKOUT_SECONDS"]
        key = (scope, request.remote_addr or "local", identifier.lower())
        now_ts = time.monotonic()
        recent = [ts for ts in attempts_store.get(key, []) if now_ts - ts < lockout]
        if len(recent) >= max_attempts:
            attempts_store[key] = recent
            return False, recent, key
        return True, recent, key

    def record_failed_attempt(key: tuple[str, str, str], recent: list[float]) -> int:
        attempts_store = application.config["LOGIN_ATTEMPTS"]
        max_attempts = application.config["LOGIN_MAX_ATTEMPTS"]
        recent.append(time.monotonic())
        attempts_store[key] = recent
        return max(0, max_attempts - len(recent))

    def issue_password_reset(con: sqlite3.Connection, user_row, reset_endpoint: str) -> None:
        if not user_row or not user_row["email"]:
            return
        raw_token = secrets.token_urlsafe(32)
        token_hash = hash_reset_token(raw_token)
        now = now_ist()
        ttl = int(application.config["RESET_TOKEN_MINUTES"])
        expires_at = (now + timedelta(minutes=ttl)).isoformat(timespec="seconds")
        with transaction(con):
            # Invalidate earlier unused reset tokens for this user
            con.execute(
                "UPDATE password_resets SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
                (now.isoformat(timespec="seconds"), user_row["id"]),
            )
            con.execute(
                "INSERT INTO password_resets(user_id, token_hash, expires_at, created_at) "
                "VALUES(?, ?, ?, ?)",
                (
                    user_row["id"],
                    token_hash,
                    expires_at,
                    now.isoformat(timespec="seconds"),
                ),
            )
        reset_url = url_for(reset_endpoint, token=raw_token, _external=True)
        bakery = application.config["BAKERY_NAME"]
        subject = f"{bakery} — Password Reset Link"
        text_body = (
            f"Hello {user_row['username']},\n\n"
            f"We received a request to reset your password for {bakery}.\n"
            f"Use the link below within {ttl} minutes:\n{reset_url}\n\n"
            "If you did not request this, you can safely ignore this email."
        )
        ok, info = mailer.send_email(user_row["email"], subject, text_body)
        if not ok:
            logging.warning("Password reset email not sent (%s).", info)
            if application.config.get("ALLOW_DEV_RESET_LOG"):
                logging.warning("DEV ONLY reset URL for %s: %s", user_row["username"], reset_url)

    def get_valid_reset_row(con: sqlite3.Connection, raw_token: str, role: str):
        if not raw_token or len(raw_token) < 16:
            return None
        row = con.execute(
            """SELECT pr.id AS reset_id, pr.user_id, pr.expires_at, pr.used_at,
                      u.username, u.role, u.email
               FROM password_resets pr
               JOIN users u ON u.id = pr.user_id
               WHERE pr.token_hash = ? AND u.role = ?""",
            (hash_reset_token(raw_token), role),
        ).fetchone()
        if row is None or row["used_at"] is not None:
            return None
        try:
            expires_at = datetime.fromisoformat(row["expires_at"])
        except ValueError:
            return None
        if now_ist() > expires_at:
            return None
        return row

    def get_csrf_token() -> str:
        token = session.get("_csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["_csrf_token"] = token
        return token

    @application.context_processor
    def inject_template_helpers():
        today_iso = today_ist().isoformat()
        active_theme = None
        user_row = None
        try:
            con = get_db()
            active_theme = resolve_active_theme(con, get_settings(con), today_iso)
            user_row = get_current_user_row(con)
        except sqlite3.Error:
            active_theme = None
            user_row = None
        role = user_row["role"] if user_row else None
        new_online_count = 0
        pending_bulk_count = 0
        unread_notif_count = 0
        nav_default_address = None
        nav_customer_card = None
        if role == "owner":
            try:
                con = get_db()
                new_online_count = int(
                    con.execute(
                        "SELECT COUNT(*) FROM bills "
                        "WHERE order_source = 'online' AND order_status = 'new' "
                        "AND status = 'active' AND approval_status = 'approved'"
                    ).fetchone()[0]
                )
                pending_bulk_count = int(
                    con.execute(
                        "SELECT COUNT(*) FROM bills "
                        "WHERE is_bulk_request = 1 AND approval_status = 'pending' AND status = 'active'"
                    ).fetchone()[0]
                )
            except sqlite3.Error:
                new_online_count = 0
                pending_bulk_count = 0
        elif role == "customer" and user_row and user_row["customer_id"]:
            try:
                con = get_db()
                cid_nav = user_row["customer_id"]
                unread_notif_count = int(
                    con.execute(
                        "SELECT COUNT(*) FROM customer_notifications "
                        "WHERE customer_id = ? AND is_read = 0",
                        (cid_nav,),
                    ).fetchone()[0]
                )
                addr_row = con.execute(
                    "SELECT label, address_text FROM customer_addresses "
                    "WHERE customer_id = ? ORDER BY is_default DESC, id DESC LIMIT 1",
                    (cid_nav,),
                ).fetchone()
                if addr_row:
                    nav_default_address = dict(addr_row)
                csum_nav = get_customer_summary(con, cid_nav, get_settings(con))
                if csum_nav:
                    nav_customer_card = {
                        "name": csum_nav["name"],
                        "phone": csum_nav.get("phone") or "",
                        "email": user_row["email"] or "",
                        "badge_label": csum_nav["badge_label"],
                        "badge_class": csum_nav["badge_class"],
                    }
            except sqlite3.Error:
                unread_notif_count = 0
                nav_default_address = None
                nav_customer_card = None
        return {
            "csrf_token": get_csrf_token(),
            "current_user": user_row["username"] if user_row else None,
            "current_user_role": role,
            "current_user_email": user_row["email"] if user_row else None,
            "current_customer_id": user_row["customer_id"] if user_row else None,
            "is_owner": role == "owner",
            "is_customer": role == "customer",
            "is_rider": role == "rider",
            "current_display_name": (user_row["display_name"] or user_row["username"]) if user_row else None,
            "cart_count": cart_item_count() if role not in ("owner", "rider") else 0,
            "new_online_order_count": new_online_count,
            "pending_bulk_count": pending_bulk_count,
            "unread_notif_count": unread_notif_count,
            "nav_default_address": nav_default_address,
            "nav_customer_card": nav_customer_card,
            "nav_search_q": request.args.get("q", "").strip()[:80] if request.endpoint == "shop" else "",
            "order_status_labels": ORDER_STATUS_LABELS,
            "delivery_timeline_steps": DELIVERY_TIMELINE_STEPS,
            "pickup_timeline_steps": PICKUP_TIMELINE_STEPS,
            "fulfillment_labels": FULFILLMENT_LABELS,
            "payment_status_labels": PAYMENT_STATUS_LABELS,
            "menu_groups": MENU_GROUPS,
            "menu_group_labels": MENU_GROUP_LABELS,
            "bulk_categories": BULK_CATEGORIES,
            "bulk_category_labels": BULK_CATEGORY_LABELS,
            "month_names": MONTH_NAMES,
            "today_iso": today_iso,
            "csp_nonce": getattr(g, "csp_nonce", ""),
            "bakery_name": application.config["BAKERY_NAME"],
            "bakery_caption": application.config["BAKERY_CAPTION"],
            "active_theme": active_theme,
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
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        allow_rzp = getattr(g, "allow_razorpay_csp", False)
        allow_map = getattr(g, "allow_map_csp", False)
        if allow_rzp or allow_map:
            script_src = f"script-src 'self' 'nonce-{nonce}'" + (" https://checkout.razorpay.com" if allow_rzp else "")
            img_parts = ["'self'", "data:"]
            if allow_rzp:
                img_parts.append("https://*.razorpay.com")
            if allow_map:
                img_parts.extend(["https://tile.openstreetmap.org", "https://*.tile.openstreetmap.org"])
            connect_parts = ["'self'"]
            if allow_rzp:
                connect_parts.extend(["https://api.razorpay.com", "https://lumberjack.razorpay.com"])
            frame_part = (
                "frame-src https://api.razorpay.com https://checkout.razorpay.com; "
                if allow_rzp
                else ""
            )
            csp = (
                f"default-src 'self'; "
                f"{script_src}; "
                "style-src 'self' 'unsafe-inline'; "
                f"img-src {' '.join(img_parts)}; "
                f"{frame_part}"
                f"connect-src {' '.join(connect_parts)}; "
                "object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
            )
        else:
            csp = (
                f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                "object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
            )
        response.headers.setdefault("Content-Security-Policy", csp)
        return response

    def login_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            con = get_db()
            user = get_current_user_row(con)
            if user is None:
                if not has_owner(con):
                    return redirect(url_for("setup"))
                if request.is_json:
                    return jsonify({"ok": False, "error": "Your session expired. Please sign in again."}), 401
                return redirect_to_login(request.full_path.rstrip("?"))
            g.user = user
            return view(*args, **kwargs)

        return wrapped

    def owner_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            con = get_db()
            if not has_owner(con):
                return redirect(url_for("setup"))
            user = get_current_user_row(con)
            if user is None:
                if request.is_json:
                    return jsonify({"ok": False, "error": "Your session expired. Please sign in again."}), 401
                return redirect_to_login(request.full_path.rstrip("?"))
            if user["role"] != "owner":
                if request.method in ("GET", "HEAD"):
                    if user["role"] == "rider":
                        flash(
                            "That page is only for the bakery owner. We've brought you back to your delivery dashboard.",
                            "info",
                        )
                        return redirect(url_for("rider_dashboard"))
                    flash(
                        "That page is only for the bakery owner. We've brought you back to the shop.",
                        "info",
                    )
                    return redirect(url_for("shop"))
                abort(403, description="Owner access required.")
            g.user = user
            return view(*args, **kwargs)

        return wrapped

    def rider_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            con = get_db()
            user = get_current_user_row(con)
            if user is None:
                if request.is_json or request.path.startswith("/api/"):
                    return jsonify({"ok": False, "error": "Your session expired. Please sign in again."}), 401
                return redirect_to_login(request.full_path.rstrip("?"))
            if user["role"] != "rider":
                if request.is_json or request.path.startswith("/api/"):
                    return jsonify({"ok": False, "error": "Delivery rider access required."}), 403
                if request.method in ("GET", "HEAD"):
                    dest = url_for("billing") if user["role"] == "owner" else url_for("shop")
                    flash("That page is only for delivery riders.", "info")
                    return redirect(dest)
                abort(403, description="Delivery rider access required.")
            g.user = user
            return view(*args, **kwargs)

        return wrapped

    def customer_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            con = get_db()
            user = get_current_user_row(con)
            if user is None:
                if request.path.startswith("/my-orders/") and request.method == "POST":
                    return jsonify({"ok": False, "error": "Your session expired. Please sign in again."}), 401
                return redirect_to_login(request.full_path.rstrip("?"))
            if user["role"] != "customer" or not user["customer_id"]:
                if request.method in ("GET", "HEAD"):
                    if user["role"] == "rider":
                        flash(
                            "That page is for customer accounts. We've brought you back to your delivery dashboard.",
                            "info",
                        )
                        return redirect(url_for("rider_dashboard"))
                    flash(
                        "That page is for customer accounts. We've brought you back to the owner panel.",
                        "info",
                    )
                    return redirect(url_for("billing"))
                abort(403, description="This action is only available to customer accounts.")
            g.user = user
            return view(*args, **kwargs)

        return wrapped

    def get_valid_invite_row(con: sqlite3.Connection, raw_token: str):
        if not raw_token or len(raw_token) < 16:
            return None
        row = con.execute(
            "SELECT * FROM owner_invites WHERE token_hash=?",
            (hash_reset_token(raw_token),),
        ).fetchone()
        if row is None or row["used_at"] is not None or row["revoked_at"] is not None:
            return None
        try:
            expires_at = datetime.fromisoformat(row["expires_at"])
        except ValueError:
            return None
        if now_ist() > expires_at:
            return None
        return row

    @application.route("/setup", methods=["GET", "POST"])
    def setup():
        con = get_db()
        if has_owner(con):
            if request.method == "POST":
                abort(403, description="Owner setup is closed because an owner account already exists.")
            user = get_current_user_row(con)
            if user and user["role"] == "owner":
                return redirect(url_for("billing"))
            if user and user["role"] == "customer":
                return redirect(url_for("shop"))
            flash("Owner setup is already complete. Please sign in or use an owner invite link.", "info")
            return redirect(url_for("login"))

        expected_code = (application.config.get("OWNER_SETUP_CODE") or "").strip()
        require_code = bool(expected_code) or not application.config.get("TESTING")
        setup_locked = (not expected_code) and (not application.config.get("TESTING"))

        username = ""
        email_raw = ""
        if request.method == "POST":
            if setup_locked:
                flash(
                    "First-time owner sign-up is locked until OWNER_SETUP_CODE is configured on the server.",
                    "error",
                )
                return render_template(
                    "setup.html",
                    username=username,
                    email=email_raw,
                    require_code=require_code,
                    setup_locked=setup_locked,
                ), 403

            submitted_code = (request.form.get("setup_code") or "").strip()
            username = request.form.get("username", "").strip()
            email_raw = request.form.get("email", "").strip()
            email_val, email_ok = parse_email(email_raw)
            password = request.form.get("password", "")
            confirm = request.form.get("confirm_password", "")

            if expected_code and (
                not submitted_code or not hmac.compare_digest(expected_code, submitted_code)
            ):
                flash("Invalid secret setup code.", "error")
                return render_template(
                    "setup.html",
                    username=username,
                    email=email_raw,
                    require_code=require_code,
                    setup_locked=setup_locked,
                ), 403
            elif not username or len(username) < 3:
                flash("Username must be at least 3 characters.", "error")
            elif not email_ok:
                flash("Please enter a valid email address (or leave it blank).", "error")
            elif len(password) < 6:
                flash("Password must be at least 6 characters.", "error")
            elif password != confirm:
                flash("Passwords do not match.", "error")
            else:
                try:
                    with transaction(con):
                        cur = con.execute(
                            "INSERT INTO users(username, password_hash, role, email, created_at) "
                            "VALUES(?, ?, 'owner', ?, ?)",
                            (
                                username,
                                generate_password_hash(password),
                                email_val,
                                now_ist().isoformat(timespec="seconds"),
                            ),
                        )
                except sqlite3.IntegrityError:
                    flash("That username or email is already taken.", "error")
                else:
                    row = con.execute(
                        "SELECT id, username, role, email, customer_id FROM users WHERE id=?",
                        (cur.lastrowid,),
                    ).fetchone()
                    set_user_session(row)
                    flash("Owner account created. Welcome!", "success")
                    return redirect(url_for("billing"))

        return render_template(
            "setup.html",
            username=username,
            email=email_raw,
            require_code=require_code,
            setup_locked=setup_locked,
        )

    @application.route("/owner/signup", methods=["GET", "POST"])
    def owner_signup():
        """Create an additional owner account strictly protected by OWNER_SETUP_CODE."""
        con = get_db()
        expected_code = (application.config.get("OWNER_SETUP_CODE") or "").strip()
        setup_locked = not expected_code
        username = ""
        email_raw = ""

        if request.method == "POST":
            username = request.form.get("username", "").strip()
            email_raw = request.form.get("email", "").strip()
            if setup_locked:
                flash(
                    "Owner sign-up is locked until OWNER_SETUP_CODE is configured on the server.",
                    "error",
                )
                return render_template(
                    "owner_signup.html",
                    username=username,
                    email=email_raw,
                    setup_locked=True,
                ), 403

            allowed, recent, key = check_rate_limit("owner_signup", "code")
            if not allowed:
                flash(
                    "Too many failed setup-code attempts. Please wait a few minutes and try again.",
                    "error",
                )
                return render_template(
                    "owner_signup.html",
                    username=username,
                    email=email_raw,
                    setup_locked=False,
                ), 429

            submitted_code = (request.form.get("setup_code") or "").strip()
            if not submitted_code or not hmac.compare_digest(expected_code, submitted_code):
                remaining = record_failed_attempt(key, recent)
                if remaining > 0:
                    flash(
                        f"Invalid secret setup code. ({remaining} attempt{'s' if remaining != 1 else ''} left.)",
                        "error",
                    )
                else:
                    flash(
                        "Too many failed setup-code attempts. Please wait a few minutes and try again.",
                        "error",
                    )
                return render_template(
                    "owner_signup.html",
                    username=username,
                    email=email_raw,
                    setup_locked=False,
                ), 403

            email_val, email_ok = parse_email(email_raw)
            password = request.form.get("password", "")
            confirm = request.form.get("confirm_password", "")

            if not username or len(username) < 3:
                flash("Username must be at least 3 characters.", "error")
            elif not email_ok:
                flash("Please enter a valid email address (or leave it blank).", "error")
            elif len(password) < 6:
                flash("Password must be at least 6 characters.", "error")
            elif password != confirm:
                flash("Passwords do not match.", "error")
            else:
                try:
                    with transaction(con):
                        cur = con.execute(
                            "INSERT INTO users(username, password_hash, role, email, created_at) "
                            "VALUES(?, ?, 'owner', ?, ?)",
                            (
                                username,
                                generate_password_hash(password),
                                email_val,
                                now_ist().isoformat(timespec="seconds"),
                            ),
                        )
                except sqlite3.IntegrityError:
                    flash("That username or email is already taken.", "error")
                else:
                    application.config["LOGIN_ATTEMPTS"].pop(key, None)
                    row = con.execute(
                        "SELECT id, username, role, email, customer_id FROM users WHERE id=?",
                        (cur.lastrowid,),
                    ).fetchone()
                    set_user_session(row)
                    flash(f"Owner account created for {username}. Welcome!", "success")
                    return redirect(url_for("billing"))

        return render_template(
            "owner_signup.html",
            username=username,
            email=email_raw,
            setup_locked=setup_locked,
        )

    @application.route("/admin/invites", methods=["GET", "POST"])
    @owner_required
    def admin_invites():
        con = get_db()
        new_invite_url = None
        new_invite_expires = None
        if request.method == "POST":
            label = request.form.get("label", "").strip()[:80]
            email_raw = request.form.get("email", "").strip()
            email_val, email_ok = parse_email(email_raw)
            hours = parse_non_negative_int(request.form.get("expires_hours", "24"))
            if not email_ok:
                flash("Enter a valid email address or leave it blank.", "error")
            elif hours is None or hours < 1 or hours > 72:
                flash("Invite expiry must be between 1 and 72 hours.", "error")
            else:
                raw_token = secrets.token_urlsafe(32)
                now = now_ist()
                expires_at = (now + timedelta(hours=hours)).isoformat(timespec="seconds")
                with transaction(con):
                    con.execute(
                        """INSERT INTO owner_invites(
                               token_hash, label, email, created_by, expires_at, created_at
                           ) VALUES(?, ?, ?, ?, ?, ?)""",
                        (
                            hash_reset_token(raw_token),
                            label or None,
                            email_val,
                            g.user["id"],
                            expires_at,
                            now.isoformat(timespec="seconds"),
                        ),
                    )
                new_invite_url = url_for("accept_owner_invite", token=raw_token, _external=True)
                new_invite_expires = expires_at.replace("T", " ")[:16]
                flash("One-time owner invite created. Copy it now — it will not be shown again.", "success")

        now_iso = now_ist().isoformat(timespec="seconds")
        rows = con.execute(
            """SELECT oi.*, creator.username AS created_by_name, used.username AS used_by_name
               FROM owner_invites oi
               LEFT JOIN users creator ON creator.id = oi.created_by
               LEFT JOIN users used ON used.id = oi.used_by
               ORDER BY oi.id DESC
               LIMIT 100"""
        ).fetchall()
        invites = []
        for r in rows:
            d = dict(r)
            if d["used_at"]:
                d["status"] = "Used"
            elif d["revoked_at"]:
                d["status"] = "Revoked"
            elif d["expires_at"] < now_iso:
                d["status"] = "Expired"
            else:
                d["status"] = "Active"
            invites.append(d)

        return render_template(
            "admin_invites.html",
            invites=invites,
            new_invite_url=new_invite_url,
            new_invite_expires=new_invite_expires,
        )

    @application.post("/admin/invites/<int:invite_id>/revoke")
    @owner_required
    def revoke_owner_invite(invite_id: int):
        con = get_db()
        now_iso = now_ist().isoformat(timespec="seconds")
        with transaction(con):
            cur = con.execute(
                "UPDATE owner_invites SET revoked_at=? "
                "WHERE id=? AND used_at IS NULL AND revoked_at IS NULL",
                (now_iso, invite_id),
            )
        if cur.rowcount == 1:
            flash("Owner invite revoked.", "success")
        else:
            flash("Invite was already used or revoked.", "info")
        return redirect(url_for("admin_invites"))

    @application.route("/owner/invite/<token>", methods=["GET", "POST"])
    def accept_owner_invite(token: str):
        con = get_db()
        inv = get_valid_invite_row(con, token)
        if inv is None:
            flash("This owner invite link is invalid, expired, revoked, or already used.", "error")
            return redirect(url_for("login"))

        username = ""
        email_raw = inv["email"] or ""
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            email_raw = request.form.get("email", "").strip()
            email_val, email_ok = parse_email(email_raw)
            password = request.form.get("password", "")
            confirm = request.form.get("confirm_password", "")
            if not username or len(username) < 3:
                flash("Username must be at least 3 characters.", "error")
            elif not email_ok:
                flash("Please enter a valid email address (or leave it blank).", "error")
            elif len(password) < 6:
                flash("Password must be at least 6 characters.", "error")
            elif password != confirm:
                flash("Passwords do not match.", "error")
            else:
                now_iso = now_ist().isoformat(timespec="seconds")
                try:
                    with transaction(con):
                        # Atomically claim the invite FIRST so two people cannot reuse it
                        claim = con.execute(
                            "UPDATE owner_invites SET used_at=? "
                            "WHERE id=? AND used_at IS NULL AND revoked_at IS NULL AND expires_at >= ?",
                            (now_iso, inv["id"], now_iso),
                        )
                        if claim.rowcount != 1:
                            raise ValueError("This invite link is no longer valid.")
                        cur = con.execute(
                            "INSERT INTO users(username, password_hash, role, email, created_at) "
                            "VALUES(?, ?, 'owner', ?, ?)",
                            (
                                username,
                                generate_password_hash(password),
                                email_val,
                                now_iso,
                            ),
                        )
                        con.execute(
                            "UPDATE owner_invites SET used_by=? WHERE id=?",
                            (cur.lastrowid, inv["id"]),
                        )
                except ValueError as exc:
                    flash(str(exc), "error")
                    return redirect(url_for("login"))
                except sqlite3.IntegrityError:
                    flash("That username or email is already taken.", "error")
                else:
                    row = con.execute(
                        "SELECT id, username, role, email, customer_id FROM users WHERE id=?",
                        (cur.lastrowid,),
                    ).fetchone()
                    set_user_session(row)
                    flash(f"Owner account created for {username}. Welcome!", "success")
                    return redirect(url_for("billing"))

        return render_template(
            "owner_invite_accept.html",
            invite=inv,
            username=username,
            email=email_raw,
        )

    def handle_unified_login(default_card: str = "owner"):
        """Single server-side login flow shared by both cards.

        Role is ALWAYS determined from users.role in the database, never from which card was clicked.
        """
        con = get_db()
        owner_exists = has_owner(con)
        existing = get_current_user_row(con)
        if existing:
            if existing["role"] == "owner":
                return redirect(url_for("billing"))
            if existing["role"] == "rider":
                return redirect(url_for("rider_dashboard"))
            return redirect(url_for("shop"))

        settings = get_settings(con)
        raw_next = request.values.get("next", "")
        next_url = safe_next_url(raw_next, fallback="")
        active_card = request.values.get("card", default_card).strip().lower()
        if active_card not in ("owner", "customer", "rider"):
            active_card = default_card
        # Auto-focus matching card when redirected from a role-specific page
        if request.method == "GET" and next_url:
            if is_customer_only_path(next_url):
                active_card = "customer"
            elif is_rider_only_path(next_url):
                active_card = "rider"

        owner_username = ""
        customer_email = ""
        if request.method == "POST":
            identifier = (
                request.form.get("identifier")
                or request.form.get("username")
                or request.form.get("email")
                or ""
            ).strip()
            password = request.form.get("password", "")
            if active_card == "customer":
                customer_email = identifier
            else:
                owner_username = identifier

            allowed, recent, key = check_rate_limit("login", identifier)
            if not allowed:
                flash(
                    "Too many failed login attempts. Please wait a few minutes and try again.",
                    "error",
                )
                return render_template(
                    "login.html",
                    next_url=next_url,
                    owner_username=owner_username,
                    customer_email=customer_email,
                    active_card=active_card,
                    settings=settings,
                    owner_exists=owner_exists,
                ), 429

            # Look up across ALL accounts — role comes strictly from DB, NEVER from the submitted card!
            user = con.execute(
                "SELECT id, username, password_hash, role, email, customer_id, display_name, is_active "
                "FROM users WHERE username=? OR email=?",
                (identifier, identifier.lower()),
            ).fetchone()
            if user and check_password_hash(user["password_hash"], password):
                if user["role"] == "rider" and not user["is_active"]:
                    flash("This delivery rider account is currently deactivated. Please contact the bakery owner.", "error")
                    return render_template(
                        "login.html",
                        next_url=next_url,
                        owner_username=owner_username,
                        customer_email=customer_email,
                        active_card=active_card,
                        settings=settings,
                        owner_exists=owner_exists,
                    ), 403
                application.config["LOGIN_ATTEMPTS"].pop(key, None)
                set_user_session(user)
                dest, was_blocked_next = resolve_post_login_url(user, raw_next)
                if user["role"] == "owner":
                    flash(f"Welcome back, {user['username']}.", "success")
                    if active_card == "customer":
                        flash("You signed in with an owner account, so we opened the Owner Panel.", "info")
                elif user["role"] == "rider":
                    flash(f"Welcome, {user['display_name'] or user['username']}! Ready for deliveries.", "success")
                    if was_blocked_next:
                        flash("That page isn't available for delivery riders. Showing your assigned deliveries.", "info")
                else:
                    csum = (
                        get_customer_summary(con, user["customer_id"], settings)
                        if user["customer_id"]
                        else None
                    )
                    if csum:
                        flash(
                            f"Welcome back, {csum['name']}! Your loyalty status: {csum['badge_label']}.",
                            "success",
                        )
                    else:
                        flash("Signed in successfully.", "success")
                    if was_blocked_next:
                        flash(
                            "That page is only for the bakery owner. We've brought you back to the shop.",
                            "info",
                        )
                    elif active_card == "owner":
                        flash(
                            "You signed in with a customer account, so we opened the Customer Panel. Use an owner account to open the Owner Panel.",
                            "info",
                        )
                return redirect(dest)

            remaining = record_failed_attempt(key, recent)
            if remaining > 0:
                flash(
                    f"That username/email or password didn't match. Please try again. ({remaining} attempt{'s' if remaining != 1 else ''} left.)",
                    "error",
                )
            else:
                flash(
                    "Too many failed login attempts. Please wait a few minutes and try again.",
                    "error",
                )

        return render_template(
            "login.html",
            next_url=next_url,
            owner_username=owner_username,
            customer_email=customer_email,
            active_card=active_card,
            settings=settings,
            owner_exists=owner_exists,
        )

    @application.route("/login", methods=["GET", "POST"])
    def login():
        return handle_unified_login(default_card="customer")

    @application.route("/forgot-password", methods=["GET", "POST"])
    def forgot_password():
        con = get_db()
        if request.method == "POST":
            identifier = request.form.get("identifier", "").strip()
            allowed, recent, key = check_rate_limit("reset_owner", identifier or "anon")
            if not allowed:
                flash("Too many password reset requests. Please wait a few minutes.", "error")
                return render_template(
                    "forgot_password.html",
                    portal="owner",
                    identifier=identifier,
                    smtp_ready=mailer.is_smtp_configured(),
                ), 429
            record_failed_attempt(key, recent)
            if identifier:
                user = con.execute(
                    "SELECT id, username, role, email FROM users "
                    "WHERE (username=? OR email=?) AND role='owner'",
                    (identifier, identifier.lower()),
                ).fetchone()
                issue_password_reset(con, user, "reset_password")
            flash(
                "If a matching owner account has a recovery email on file, a password reset link has been sent.",
                "info",
            )
            return redirect(url_for("login"))

        return render_template(
            "forgot_password.html",
            portal="owner",
            identifier="",
            smtp_ready=mailer.is_smtp_configured(),
        )

    @application.route("/reset-password/<token>", methods=["GET", "POST"])
    def reset_password(token: str):
        con = get_db()
        row = get_valid_reset_row(con, token, "owner")
        if row is None:
            flash("This password reset link is invalid or has expired.", "error")
            return redirect(url_for("forgot_password"))
        if request.method == "POST":
            new_pw = request.form.get("new_password", "")
            confirm_pw = request.form.get("confirm_password", "")
            if len(new_pw) < 6:
                flash("New password must be at least 6 characters.", "error")
            elif new_pw != confirm_pw:
                flash("Passwords do not match.", "error")
            else:
                now_iso = now_ist().isoformat(timespec="seconds")
                with transaction(con):
                    con.execute(
                        "UPDATE users SET password_hash=? WHERE id=?",
                        (generate_password_hash(new_pw), row["user_id"]),
                    )
                    con.execute(
                        "UPDATE password_resets SET used_at=? WHERE user_id=? AND used_at IS NULL",
                        (now_iso, row["user_id"]),
                    )
                session.clear()
                get_csrf_token()
                flash("Password reset successfully. Please sign in.", "success")
                return redirect(url_for("login"))
        return render_template("reset_password.html", portal="owner", username=row["username"])

    @application.route("/customer/register", methods=["GET", "POST"])
    def customer_register():
        con = get_db()
        existing = get_current_user_row(con)
        if existing:
            return redirect(url_for("shop") if existing["role"] == "customer" else url_for("billing"))

        form = {"name": "", "email": "", "phone": "", "birth_day": "", "birth_month": ""}
        next_url = request.values.get("next", "")
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            email_raw = request.form.get("email", "").strip()
            phone_raw = request.form.get("phone", "").strip()
            bday_raw = request.form.get("birth_day", "").strip()
            bmonth_raw = request.form.get("birth_month", "").strip()
            password = request.form.get("password", "")
            confirm = request.form.get("confirm_password", "")
            form = {
                "name": name,
                "email": email_raw,
                "phone": phone_raw,
                "birth_day": bday_raw,
                "birth_month": bmonth_raw,
            }

            email_val, email_ok = parse_email(email_raw)
            phone_val, phone_ok = parse_phone(phone_raw)
            b_day, b_month, bday_ok = parse_birth_day_month(bday_raw, bmonth_raw)
            if not name or len(name) < 2:
                flash("Please enter your full name (at least 2 characters).", "error")
            elif not email_val or not email_ok:
                flash("Please enter a valid email address.", "error")
            elif not phone_ok:
                flash("Please enter a valid phone number (7–15 digits) or leave it blank.", "error")
            elif not bday_ok:
                flash("Choose both a valid birth day and month, or leave both blank (we never ask for birth year).", "error")
            elif len(password) < 6:
                flash("Password must be at least 6 characters.", "error")
            elif password != confirm:
                flash("Passwords do not match.", "error")
            elif con.execute(
                "SELECT 1 FROM users WHERE email=? OR username=?",
                (email_val, email_val),
            ).fetchone():
                flash("An account with this email already exists. Please sign in instead.", "error")
            elif phone_val and con.execute(
                "SELECT 1 FROM customers WHERE phone=?",
                (phone_val,),
            ).fetchone():
                flash(
                    "That phone number is already registered at the bakery. "
                    "Please leave phone blank or ask the bakery to link your account.",
                    "error",
                )
            else:
                now_iso = now_ist().isoformat(timespec="seconds")
                try:
                    with transaction(con):
                        cust_cur = con.execute(
                            "INSERT INTO customers(name, phone, email, birth_day, birth_month, created_at) "
                            "VALUES(?,?,?,?,?,?)",
                            (name, phone_val, email_val, b_day, b_month, now_iso),
                        )
                        user_cur = con.execute(
                            "INSERT INTO users(username, password_hash, role, email, customer_id, created_at) "
                            "VALUES(?, ?, 'customer', ?, ?, ?)",
                            (
                                email_val,
                                generate_password_hash(password),
                                email_val,
                                cust_cur.lastrowid,
                                now_iso,
                            ),
                        )
                except sqlite3.IntegrityError:
                    flash("Could not create account — email or phone is already in use.", "error")
                else:
                    row = con.execute(
                        "SELECT id, username, role, email, customer_id FROM users WHERE id=?",
                        (user_cur.lastrowid,),
                    ).fetchone()
                    set_user_session(row)
                    dest, _ = resolve_post_login_url(row, next_url)
                    flash(
                        f"Welcome to {application.config['BAKERY_NAME']}, {name}! "
                        "Your loyalty status: Bronze · Normal.",
                        "success",
                    )
                    return redirect(dest)

        return render_template("customer_register.html", form=form, next_url=next_url)

    @application.route("/customer/login", methods=["GET", "POST"])
    def customer_login():
        return handle_unified_login(default_card="customer")

    @application.route("/customer/forgot-password", methods=["GET", "POST"])
    def customer_forgot_password():
        con = get_db()
        if request.method == "POST":
            identifier = request.form.get("identifier", "").strip().lower()
            allowed, recent, key = check_rate_limit("reset_customer", identifier or "anon")
            if not allowed:
                flash("Too many password reset requests. Please wait a few minutes.", "error")
                return render_template(
                    "forgot_password.html",
                    portal="customer",
                    identifier=identifier,
                    smtp_ready=mailer.is_smtp_configured(),
                ), 429
            record_failed_attempt(key, recent)
            if identifier:
                user = con.execute(
                    "SELECT id, username, role, email FROM users "
                    "WHERE (email=? OR username=?) AND role='customer'",
                    (identifier, identifier),
                ).fetchone()
                issue_password_reset(con, user, "customer_reset_password")
            flash(
                "If a customer account matches that email, a password reset link has been sent.",
                "info",
            )
            return redirect(url_for("customer_login"))

        return render_template(
            "forgot_password.html",
            portal="customer",
            identifier="",
            smtp_ready=mailer.is_smtp_configured(),
        )

    @application.route("/customer/reset-password/<token>", methods=["GET", "POST"])
    def customer_reset_password(token: str):
        con = get_db()
        row = get_valid_reset_row(con, token, "customer")
        if row is None:
            flash("This password reset link is invalid or has expired.", "error")
            return redirect(url_for("customer_forgot_password"))
        if request.method == "POST":
            new_pw = request.form.get("new_password", "")
            confirm_pw = request.form.get("confirm_password", "")
            if len(new_pw) < 6:
                flash("New password must be at least 6 characters.", "error")
            elif new_pw != confirm_pw:
                flash("Passwords do not match.", "error")
            else:
                now_iso = now_ist().isoformat(timespec="seconds")
                with transaction(con):
                    con.execute(
                        "UPDATE users SET password_hash=? WHERE id=?",
                        (generate_password_hash(new_pw), row["user_id"]),
                    )
                    con.execute(
                        "UPDATE password_resets SET used_at=? WHERE user_id=? AND used_at IS NULL",
                        (now_iso, row["user_id"]),
                    )
                session.clear()
                get_csrf_token()
                flash("Password reset successfully. Please sign in.", "success")
                return redirect(url_for("customer_login"))
        return render_template("reset_password.html", portal="customer", username=row["username"])

    @application.route("/health")
    def health():
        return jsonify({"ok": True}), 200

    @application.route("/shop")
    def shop():
        """Publicly visible storefront — guests can browse and add to cart; login required at checkout."""
        con = get_db()
        settings = get_settings(con)
        today_iso = today_ist().isoformat()
        active_group = request.args.get("group", "all").strip().lower()
        if active_group != "all" and active_group not in MENU_GROUP_LABELS:
            active_group = "all"
        filter_group = None if active_group == "all" else active_group
        search_q = request.args.get("q", "").strip()[:80]
        search_low = search_q.lower()

        rows = con.execute(
            "SELECT id, name, price, stock, dietary_type, menu_group, description, image_path, "
            "festival_key, available_from, available_to "
            "FROM products ORDER BY name COLLATE NOCASE"
        ).fetchall()
        products_public = [
            dict(p)
            for p in rows
            if (not p["available_from"] or p["available_from"] <= today_iso)
            and (not p["available_to"] or p["available_to"] >= today_iso)
            and (not filter_group or (p["menu_group"] or "for_1") == filter_group)
            and (
                not search_low
                or search_low in (p["name"] or "").lower()
                or search_low in (p["description"] or "").lower()
            )
        ]
        combos_public = [
            c
            for c in fetch_combos_enriched(
                con,
                menu_scope="regular",
                only_active=True,
                menu_group=filter_group,
                include_cost=False,
            )
            if (
                not search_low
                or search_low in (c.get("name") or "").lower()
                or search_low in (c.get("description") or "").lower()
                or search_low in (c.get("items_summary") or "").lower()
            )
        ]
        user = get_current_user_row(con)
        customer_summary = None
        is_star = False
        wishlist_ids: set[int] = set()
        reminded_ids: set[int] = set()
        unread_notifications: list[dict] = []
        if user and user["role"] == "customer" and user["customer_id"]:
            cid = user["customer_id"]
            customer_summary = get_customer_summary(con, cid, settings)
            is_star = bool(customer_summary and customer_summary["category"] == "Star")
            wishlist_ids = {
                int(r[0])
                for r in con.execute("SELECT product_id FROM wishlists WHERE customer_id=?", (cid,)).fetchall()
            }
            reminded_ids = {
                int(r[0])
                for r in con.execute(
                    "SELECT product_id FROM stock_reminders WHERE customer_id=? AND status='pending'",
                    (cid,),
                ).fetchall()
            }
            unread_notifications = [
                dict(r)
                for r in con.execute(
                    "SELECT id, message, product_id, created_at FROM customer_notifications "
                    "WHERE customer_id=? AND is_read=0 ORDER BY id DESC LIMIT 5",
                    (cid,),
                ).fetchall()
            ]

        solemn = is_solemn_day(con, today_iso)
        active_offers = (
            []
            if solemn
            else [
                dict(o)
                for o in con.execute(
                    """SELECT o.id, o.name, o.offer_type, o.value, o.star_only,
                              o.is_birthday, o.event_label, o.festival_key, o.product_id,
                              o.combo_qty_a, o.combo_qty_b, o.start_date, o.end_date,
                              p.name AS product_name, pb.name AS combo_product_name
                       FROM offers o
                       LEFT JOIN products p ON p.id = o.product_id
                       LEFT JOIN products pb ON pb.id = o.combo_product_id
                       WHERE o.is_active = 1 AND o.start_date <= ? AND o.end_date >= ?
                       ORDER BY o.star_only ASC, o.is_birthday DESC, o.id DESC""",
                    (today_iso, today_iso),
                ).fetchall()
                if not is_offer_festival_ended(con, dict(o), today_iso)
                and is_offer_product_available(con, dict(o), today_iso)
            ]
        )
        cart_thumbs = []
        cart_now = get_cart_dict()
        if cart_now:
            t_pids = [int(k) for k in list(cart_now.keys())[:3]]
            t_ph = ",".join("?" for _ in t_pids)
            t_rows = {
                int(r["id"]): r
                for r in con.execute(
                    f"SELECT id, name, image_path FROM products WHERE id IN ({t_ph})",
                    tuple(t_pids),
                ).fetchall()
            }
            for tpid in t_pids:
                tr = t_rows.get(tpid)
                if tr:
                    cart_thumbs.append(
                        {
                            "name": tr["name"],
                            "image_url": resolve_product_image_url(tr["name"], tr["image_path"]),
                        }
                    )

        # Build simple per-product public discount hints for reference-style price display
        offer_hints = {}
        for o in active_offers:
            if o.get("star_only") or o.get("is_birthday") or o.get("offer_type") == "combo":
                continue
            p_name = o.get("product_name")
            if p_name and p_name not in offer_hints:
                offer_hints[p_name] = o

        active_event = request.args.get("event", "all").strip().lower()
        if active_event != "all" and active_event not in BULK_CATEGORY_LABELS:
            active_event = "all"

        event_sections = []
        event_summary_cards = []
        if active_group == "other_events":
            all_bulk_events = [
                item
                for item in fetch_combos_enriched(
                    con, menu_scope="bulk", only_active=True, include_cost=False
                )
                if (
                    not search_low
                    or search_low in (item.get("name") or "").lower()
                    or search_low in (item.get("description") or "").lower()
                    or search_low in (item.get("items_summary") or "").lower()
                )
            ]
            by_cat: dict[str, list[dict]] = {ckey: [] for ckey, _ in BULK_CATEGORIES}
            for item in all_bulk_events:
                ck = item.get("bulk_category")
                if ck in by_cat:
                    by_cat[ck].append(item)
            for ckey, clabel in BULK_CATEGORIES:
                items_for_cat = by_cat[ckey]
                event_summary_cards.append(
                    {"key": ckey, "label": clabel, "count": len(items_for_cat)}
                )
                if active_event == "all" or active_event == ckey:
                    event_sections.append(
                        {"key": ckey, "label": clabel, "combos": items_for_cat}
                    )

        shop_cart_preview = (
            build_cart_preview(con, is_star, customer_summary=customer_summary)
            if (cart_now or get_combo_cart_dict())
            else None
        )
        return render_template(
            "shop.html",
            products=products_public,
            combos=combos_public,
            active_group=active_group,
            active_event=active_event,
            search_q=search_q,
            event_summary_cards=event_summary_cards,
            event_sections=event_sections,
            customer=customer_summary,
            is_star=is_star,
            active_offers=active_offers,
            offer_hints=offer_hints,
            solemn=solemn,
            settings=settings,
            cart=cart_now,
            cart_thumbs=cart_thumbs,
            shop_cart_preview=shop_cart_preview,
            combo_cart=get_combo_cart_dict(),
            wishlist_ids=wishlist_ids,
            reminded_ids=reminded_ids,
            unread_notifications=unread_notifications,
        )

    @application.route("/uploads/products/<filename>")
    def serve_product_image(filename: str):
        if not SAFE_IMAGE_NAME_RE.match(filename):
            abort(404)
        folder = product_upload_dir(application.config["DB"])
        resp = send_from_directory(folder, filename)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    @application.route("/wishlist")
    @customer_required
    def wishlist_view():
        con = get_db()
        cid = g.user["customer_id"]
        rows = con.execute(
            """SELECT p.id, p.name, p.price, p.stock, p.dietary_type, p.menu_group,
                      p.description, p.image_path
               FROM wishlists w
               JOIN products p ON p.id = w.product_id
               WHERE w.customer_id = ?
               ORDER BY w.id DESC""",
            (cid,),
        ).fetchall()
        reminded_ids = {
            int(r[0])
            for r in con.execute(
                "SELECT product_id FROM stock_reminders WHERE customer_id=? AND status='pending'",
                (cid,),
            ).fetchall()
        }
        return render_template(
            "wishlist.html",
            items=[dict(r) for r in rows],
            cart=get_cart_dict(),
            reminded_ids=reminded_ids,
        )

    @application.post("/wishlist/toggle/<int:pid>")
    @customer_required
    def wishlist_toggle(pid: int):
        con = get_db()
        cid = g.user["customer_id"]
        prod = con.execute("SELECT id, name FROM products WHERE id=?", (pid,)).fetchone()
        if prod is None:
            if request.headers.get("X-Requested-With") == "fetch":
                return jsonify({"ok": False, "error": "Product not found."}), 404
            flash("Product not found.", "error")
            return redirect(url_for("shop"))

        existing = con.execute(
            "SELECT id FROM wishlists WHERE customer_id=? AND product_id=?",
            (cid, pid),
        ).fetchone()
        with transaction(con):
            if existing:
                con.execute("DELETE FROM wishlists WHERE id=?", (existing["id"],))
                saved = False
                msg = f"Removed '{prod['name']}' from your wishlist."
            else:
                con.execute(
                    "INSERT OR IGNORE INTO wishlists(customer_id, product_id, created_at) VALUES(?,?,?)",
                    (cid, pid, now_ist().isoformat(timespec="seconds")),
                )
                saved = True
                msg = f"Saved '{prod['name']}' to your wishlist."

        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"ok": True, "saved": saved, "message": msg})
        flash(msg, "info" if not saved else "success")
        return redirect(safe_next_url(request.form.get("next"), url_for("shop")))

    @application.post("/products/<int:pid>/remind")
    @customer_required
    def product_remind_me(pid: int):
        con = get_db()
        cid = g.user["customer_id"]
        next_url = safe_next_url(request.form.get("next"), url_for("shop"))
        prod = con.execute("SELECT id, name, stock FROM products WHERE id=?", (pid,)).fetchone()
        if prod is None:
            flash("Product not found.", "error")
            return redirect(next_url)
        if int(prod["stock"]) > 0:
            flash(f"'{prod['name']}' is already in stock! You can add it to your cart.", "info")
            return redirect(next_url)
        try:
            with transaction(con):
                con.execute(
                    "INSERT INTO stock_reminders(customer_id, product_id, status, created_at) "
                    "VALUES(?, ?, 'pending', ?)",
                    (cid, pid, now_ist().isoformat(timespec="seconds")),
                )
        except sqlite3.IntegrityError:
            flash(f"You already have a restock reminder set for '{prod['name']}'.", "info")
        else:
            flash(f"We'll notify you in the app once when '{prod['name']}' is back in stock.", "success")
        return redirect(next_url)

    @application.post("/notifications/read")
    @customer_required
    def mark_notifications_read():
        con = get_db()
        cid = g.user["customer_id"]
        nid = parse_non_negative_int(request.form.get("nid"))
        next_url = safe_next_url(request.form.get("next"), url_for("customer_account"))
        with transaction(con):
            if nid:
                con.execute(
                    "UPDATE customer_notifications SET is_read=1 WHERE id=? AND customer_id=?",
                    (nid, cid),
                )
            else:
                con.execute(
                    "UPDATE customer_notifications SET is_read=1 WHERE customer_id=?",
                    (cid,),
                )
        return redirect(next_url)

    @application.route("/cart")
    def cart_view():
        con = get_db()
        user = get_current_user_row(con)
        if user and user["role"] == "owner":
            flash("Use Billing to create in-store bills for customers.", "info")
            return redirect(url_for("billing"))
        settings = get_settings(con)
        customer_summary = None
        is_star = False
        if user and user["role"] == "customer" and user["customer_id"]:
            customer_summary = get_customer_summary(con, user["customer_id"], settings)
            is_star = bool(customer_summary and customer_summary["category"] == "Star")
        summary = build_cart_preview(con, is_star, customer_summary=customer_summary)
        return render_template(
            "cart.html",
            cart_summary=summary,
            customer=customer_summary,
            is_star=is_star,
        )

    @application.post("/cart/add")
    def cart_add():
        con = get_db()
        user = get_current_user_row(con)
        if user and user["role"] == "owner":
            abort(403, description="Owners use the Billing screen to record orders.")
        pid = parse_non_negative_int(request.form.get("product_id"))
        qty = parse_non_negative_int(request.form.get("qty", "1"))
        next_url = safe_next_url(request.form.get("next"), url_for("shop"))
        if not pid or not qty or qty <= 0:
            flash("Please choose a valid quantity.", "error")
            return redirect(next_url)

        today_iso = today_ist().isoformat()
        prod = con.execute(
            "SELECT id, name, stock, available_from, available_to FROM products WHERE id=?",
            (pid,),
        ).fetchone()
        if prod is None:
            flash("That item is no longer available.", "error")
            return redirect(next_url)
        if (prod["available_from"] and prod["available_from"] > today_iso) or (
            prod["available_to"] and prod["available_to"] < today_iso
        ):
            flash(f"'{prod['name']}' is not currently available.", "error")
            return redirect(next_url)
        if int(prod["stock"]) <= 0:
            flash(f"Sorry, '{prod['name']}' is out of stock.", "error")
            return redirect(next_url)

        cart = get_cart_dict()
        new_qty = cart.get(str(pid), 0) + qty
        if new_qty > int(prod["stock"]):
            flash(
                f"Only {prod['stock']} of '{prod['name']}' available right now.",
                "error",
            )
            new_qty = int(prod["stock"])
        else:
            flash(f"Added {qty} × {prod['name']} to your cart.", "success")
        cart[str(pid)] = new_qty
        set_cart_dict(cart)
        return redirect(next_url)

    @application.post("/cart/update")
    def cart_update():
        con = get_db()
        user = get_current_user_row(con)
        if user and user["role"] == "owner":
            abort(403, description="Owners use the Billing screen.")
        pid = parse_non_negative_int(request.form.get("product_id"))
        qty = parse_non_negative_int(request.form.get("qty"))
        if not pid or qty is None:
            flash("Please enter a valid quantity.", "error")
            return redirect(url_for("cart_view"))
        cart = get_cart_dict()
        if qty == 0:
            cart.pop(str(pid), None)
            set_cart_dict(cart)
            flash("Item removed from cart.", "info")
            return redirect(url_for("cart_view"))
        prod = con.execute("SELECT id, name, stock FROM products WHERE id=?", (pid,)).fetchone()
        if prod is None:
            cart.pop(str(pid), None)
            set_cart_dict(cart)
            flash("Item is no longer available and was removed.", "error")
            return redirect(url_for("cart_view"))
        if qty > int(prod["stock"]):
            flash(f"Only {prod['stock']} of '{prod['name']}' left in stock.", "error")
            qty = max(0, int(prod["stock"]))
        if qty == 0:
            cart.pop(str(pid), None)
        else:
            cart[str(pid)] = qty
        set_cart_dict(cart)
        return redirect(url_for("cart_view"))

    @application.post("/cart/remove")
    def cart_remove():
        pid = parse_non_negative_int(request.form.get("product_id"))
        if pid:
            cart = get_cart_dict()
            cart.pop(str(pid), None)
            set_cart_dict(cart)
            flash("Item removed from cart.", "info")
        return redirect(url_for("cart_view"))

    @application.post("/cart/clear")
    def cart_clear():
        session.pop("cart", None)
        session.pop("combo_cart", None)
        flash("Cart cleared.", "info")
        return redirect(url_for("shop"))

    @application.post("/cart/api/set")
    def cart_api_set():
        """AJAX endpoint to smoothly toggle '+' -> '− qty +' and update floating cart bar."""
        con = get_db()
        user = get_current_user_row(con)
        if user and user["role"] == "owner":
            return jsonify({"ok": False, "error": "Owners use Billing to create orders."}), 403
        payload = request.get_json(silent=True) or request.form
        pid = parse_non_negative_int(str(payload.get("product_id", "")))
        qty = parse_non_negative_int(str(payload.get("qty", "")))
        if not pid or qty is None or qty > 500:
            return jsonify({"ok": False, "error": "Invalid item or quantity."}), 400

        today_iso = today_ist().isoformat()
        cart = get_cart_dict()
        warning = None
        if qty == 0:
            cart.pop(str(pid), None)
            set_cart_dict(cart)
            applied_qty = 0
            stock_val = 0
        else:
            prod = con.execute(
                "SELECT id, name, stock, available_from, available_to FROM products WHERE id=?",
                (pid,),
            ).fetchone()
            if prod is None:
                cart.pop(str(pid), None)
                set_cart_dict(cart)
                return jsonify({"ok": False, "error": "Item is no longer available."}), 404
            if (prod["available_from"] and prod["available_from"] > today_iso) or (
                prod["available_to"] and prod["available_to"] < today_iso
            ):
                return jsonify({"ok": False, "error": f"'{prod['name']}' is not currently available."}), 400
            stock_val = int(prod["stock"])
            if stock_val <= 0:
                cart.pop(str(pid), None)
                set_cart_dict(cart)
                return jsonify({"ok": False, "error": f"'{prod['name']}' is out of stock.", "qty": 0, "stock": 0}), 400
            if qty > stock_val:
                warning = f"Only {stock_val} left in stock."
                qty = stock_val
            cart[str(pid)] = qty
            set_cart_dict(cart)
            applied_qty = qty

        thumbs = []
        if cart:
            t_pids = [int(k) for k in list(cart.keys())[:3]]
            t_ph = ",".join("?" for _ in t_pids)
            t_rows = {
                int(r["id"]): r
                for r in con.execute(
                    f"SELECT id, name, image_path FROM products WHERE id IN ({t_ph})",
                    tuple(t_pids),
                ).fetchall()
            }
            for tpid in t_pids:
                tr = t_rows.get(tpid)
                if tr:
                    thumbs.append(
                        {
                            "name": tr["name"],
                            "image_url": resolve_product_image_url(tr["name"], tr["image_path"]),
                        }
                    )

        settings = get_settings(con)
        c_summary = None
        is_star_c = False
        if user and user["role"] == "customer" and user["customer_id"]:
            c_summary = get_customer_summary(con, user["customer_id"], settings)
            is_star_c = bool(c_summary and c_summary["category"] == "Star")
        c_prev = build_cart_preview(con, is_star_c, customer_summary=c_summary) if (cart or get_combo_cart_dict()) else None

        return jsonify(
            {
                "ok": True,
                "product_id": pid,
                "qty": applied_qty,
                "stock": stock_val,
                "cart_count": cart_item_count(),
                "warning": warning,
                "thumbs": thumbs,
                "amount_to_free_delivery": float(c_prev["amount_to_free_delivery"]) if c_prev else float(settings.get("free_delivery_min", 499.0)),
                "free_delivery_unlocked": bool(c_prev["free_delivery_unlocked"]) if c_prev else False,
                "free_delivery_min": float(settings.get("free_delivery_min", 499.0)),
            }
        )

    @application.post("/cart/combo/add")
    def cart_combo_add():
        con = get_db()
        user = get_current_user_row(con)
        if user and user["role"] == "owner":
            abort(403, description="Owners use the Billing screen to record orders.")
        combo_id = parse_non_negative_int(request.form.get("combo_id"))
        qty = parse_non_negative_int(request.form.get("qty", "1"))
        next_url = safe_next_url(request.form.get("next"), url_for("shop"))
        if not combo_id or not qty or qty <= 0:
            flash("Please choose a valid combo quantity.", "error")
            return redirect(next_url)

        matches = [
            c
            for c in fetch_combos_enriched(con, menu_scope="regular", only_active=True, include_cost=False)
            if c["id"] == combo_id
        ]
        if not matches or len(matches[0]["components"]) < 2:
            flash("That combo is no longer available.", "error")
            return redirect(next_url)
        combo = matches[0]
        if combo["available_combos"] <= 0:
            if not combo.get("allow_preorder", 1):
                flash(f"Sorry, '{combo['name']}' is out of stock and unavailable right now.", "error")
                return redirect(next_url)
            need_h = max(int(get_settings(con).get("preorder_notice_hours", 24)), int(combo.get("notice_hours", 24) or 24))
            ccart = get_combo_cart_dict()
            new_qty = min(20, ccart.get(str(combo_id), 0) + qty)
            ccart[str(combo_id)] = new_qty
            set_combo_cart_dict(ccart)
            flash(
                f"'{combo['name']}' is out of stock right now — added for Event Pre-Order only "
                f"(requires at least {need_h} hours' advance notice at checkout).",
                "info",
            )
            return redirect(next_url)

        ccart = get_combo_cart_dict()
        new_qty = ccart.get(str(combo_id), 0) + qty
        if new_qty > combo["available_combos"]:
            if combo.get("allow_preorder", 1):
                need_h = max(int(get_settings(con).get("preorder_notice_hours", 24)), int(combo.get("notice_hours", 24) or 24))
                new_qty = min(20, new_qty)
                flash(
                    f"Added {qty} × '{combo['name']}'. Current stock covers {combo['available_combos']}; "
                    f"choose Event Pre-Order ({need_h}h+ notice) at checkout so we can prepare the rest fresh.",
                    "info",
                )
            else:
                flash(f"Only {combo['available_combos']} of '{combo['name']}' can be made from current stock.", "error")
                new_qty = combo["available_combos"]
        else:
            flash(f"Added {qty} × {combo['name']} to your cart.", "success")
        ccart[str(combo_id)] = new_qty
        set_combo_cart_dict(ccart)
        return redirect(next_url)

    @application.post("/cart/combo/update")
    def cart_combo_update():
        con = get_db()
        user = get_current_user_row(con)
        if user and user["role"] == "owner":
            abort(403, description="Owners use the Billing screen.")
        combo_id = parse_non_negative_int(request.form.get("combo_id"))
        qty = parse_non_negative_int(request.form.get("qty"))
        if not combo_id or qty is None:
            flash("Please enter a valid quantity.", "error")
            return redirect(url_for("cart_view"))
        ccart = get_combo_cart_dict()
        if qty == 0:
            ccart.pop(str(combo_id), None)
            set_combo_cart_dict(ccart)
            flash("Combo removed from cart.", "info")
            return redirect(url_for("cart_view"))
        matches = [
            c
            for c in fetch_combos_enriched(con, menu_scope="regular", only_active=True, include_cost=False)
            if c["id"] == combo_id
        ]
        if not matches:
            ccart.pop(str(combo_id), None)
            set_combo_cart_dict(ccart)
            flash("Combo is no longer available and was removed.", "error")
            return redirect(url_for("cart_view"))
        combo = matches[0]
        if qty > combo["available_combos"]:
            if combo.get("allow_preorder", 1):
                qty = min(20, qty)
                flash(f"Updated '{combo['name']}' to {qty} (Event Pre-Order required at checkout).", "info")
            else:
                flash(f"Only {combo['available_combos']} of '{combo['name']}' available from current stock.", "error")
                qty = max(0, combo["available_combos"])
        if qty == 0:
            ccart.pop(str(combo_id), None)
        else:
            ccart[str(combo_id)] = qty
        set_combo_cart_dict(ccart)
        return redirect(url_for("cart_view"))

    @application.post("/cart/combo/remove")
    def cart_combo_remove():
        combo_id = parse_non_negative_int(request.form.get("combo_id"))
        if combo_id:
            ccart = get_combo_cart_dict()
            ccart.pop(str(combo_id), None)
            set_combo_cart_dict(ccart)
            flash("Combo removed from cart.", "info")
        return redirect(url_for("cart_view"))

    @application.route("/checkout", methods=["GET", "POST"])
    @customer_required
    def checkout():
        con = get_db()
        settings = get_settings(con)
        cid = g.user["customer_id"]
        cust = get_customer_summary(con, cid, settings)
        if cust is None:
            abort(404, description="Customer profile not found.")
        is_star = cust["category"] == "Star"
        cart = get_cart_dict()
        combo_cart = get_combo_cart_dict()
        if not cart and not combo_cart:
            flash("Your cart is empty. Add items from the shop first.", "info")
            return redirect(url_for("shop"))

        summary = build_cart_preview(con, is_star, customer_summary=cust)
        notice_hours = max(
            int(settings.get("preorder_notice_hours", 24)),
            int(summary.get("required_notice_hours", 0) or 0) if summary.get("requires_preorder") else 0,
        )
        min_preorder_dt = (now_ist() + timedelta(hours=notice_hours)).replace(second=0, microsecond=0)
        form = {
            "fulfillment_type": "pickup",
            "payment_method": "cash_on_pickup",
            "delivery_phone": cust.get("phone") or "",
            "delivery_address": "",
            "order_notes": "",
            "is_preorder": "1" if summary.get("requires_preorder") else "0",
            "scheduled_for": min_preorder_dt.strftime("%Y-%m-%dT%H:%M") if summary.get("requires_preorder") else "",
        }
        if request.method == "POST":
            idem_key = (request.form.get("idempotency_key") or "").strip()[:80]
            if idem_key:
                existing = con.execute(
                    "SELECT id, customer_id FROM bills WHERE idempotency_key=?",
                    (idem_key,),
                ).fetchone()
                if existing and existing["customer_id"] == cid:
                    flash(f"Order #{existing['id']} was already placed.", "info")
                    return redirect(url_for("my_order_detail", bill_id=existing["id"]))

            fulfillment = request.form.get("fulfillment_type", "pickup").strip().lower()
            payment_method = request.form.get("payment_method", "cash_on_pickup").strip().lower()
            phone_raw = request.form.get("delivery_phone", "").strip()
            address = request.form.get("delivery_address", "").strip()[:400]
            deliv_lat, deliv_lng, deliv_coords_ok = parse_lat_lng(
                request.form.get("delivery_lat"), request.form.get("delivery_lng")
            )
            raw_notes = request.form.get("order_notes", "").strip()
            notes = raw_notes[:MAX_ORDER_NOTES_LEN]
            is_preorder = request.form.get("is_preorder", "0") == "1"
            scheduled_raw = request.form.get("scheduled_for", "").strip()
            scheduled_norm, scheduled_dt = parse_preorder_datetime(scheduled_raw) if is_preorder else (None, None)
            form = {
                "fulfillment_type": fulfillment,
                "payment_method": payment_method,
                "delivery_phone": phone_raw,
                "delivery_address": address,
                "order_notes": notes,
                "is_preorder": "1" if is_preorder else "0",
                "scheduled_for": scheduled_raw,
            }

            now_dt = now_ist()
            min_allowed_dt = (now_dt + timedelta(hours=notice_hours)).replace(second=0, microsecond=0)
            max_allowed_dt = now_dt + timedelta(days=365)

            phone_val, phone_ok = parse_phone(phone_raw)
            if fulfillment not in ("pickup", "delivery"):
                flash("Choose either Pickup or Delivery.", "error")
            elif payment_method not in ("cash_on_pickup", "razorpay"):
                flash("Choose a valid payment method.", "error")
            elif fulfillment == "delivery" and payment_method == "cash_on_pickup":
                flash("Cash on pickup is only available for pickup orders. Choose Razorpay for delivery.", "error")
            elif fulfillment == "delivery" and len(address) < 8:
                flash("Please enter your full delivery address (at least 8 characters).", "error")
            elif fulfillment == "delivery" and not phone_val:
                flash("Please enter a valid contact phone number for delivery.", "error")
            elif len(raw_notes) > MAX_ORDER_NOTES_LEN:
                flash(f"Order notes must be {MAX_ORDER_NOTES_LEN} characters or fewer.", "error")
            elif phone_raw and not phone_ok:
                flash("Please enter a valid phone number (7–15 digits).", "error")
            elif summary.get("requires_preorder") and not is_preorder:
                flash(
                    f"One or more combos in your cart are out of stock for immediate pickup. "
                    f"Please tick 'Schedule as an Event Pre-Order' with at least {notice_hours} hours' notice.",
                    "error",
                )
            elif is_preorder and scheduled_dt is None:
                flash("Please choose a valid event pre-order date and time.", "error")
            elif is_preorder and scheduled_dt < min_allowed_dt:
                flash(
                    f"Event pre-orders need at least {notice_hours} hours' notice. "
                    f"Please choose a time on or after {min_allowed_dt.strftime('%Y-%m-%d %H:%M')}.",
                    "error",
                )
            elif is_preorder and scheduled_dt > max_allowed_dt:
                flash("Event pre-order date must be within the next 12 months.", "error")
            else:
                today_iso = today_ist().isoformat()
                now_iso = now_ist_iso()
                online_tax = application.config["ONLINE_TAX_PERCENT"]
                try:
                    with transaction(con):
                        # Re-fetch ALL prices, combos, stock, availability, and loyalty inside the transaction
                        picked: list[tuple[sqlite3.Row, int]] = []
                        if cart:
                            pids = [int(k) for k in cart.keys()]
                            placeholders = ",".join("?" for _ in pids)
                            prod_rows = con.execute(
                                f"SELECT * FROM products WHERE id IN ({placeholders})", pids
                            ).fetchall()
                            by_id = {int(r["id"]): r for r in prod_rows}
                            for pid_str, qty in cart.items():
                                pid = int(pid_str)
                                prod = by_id.get(pid)
                                if prod is None:
                                    raise OutOfStockError("An item in your cart", 0)
                                if (prod["available_from"] and prod["available_from"] > today_iso) or (
                                    prod["available_to"] and prod["available_to"] < today_iso
                                ):
                                    raise OutOfStockError(prod["name"], 0)
                                picked.append((prod, qty))

                        combo_lines: list[dict] = []
                        if combo_cart:
                            all_combos = {
                                c["id"]: c
                                for c in fetch_combos_enriched(
                                    con, menu_scope="regular", only_active=True, include_cost=True
                                )
                            }
                            for cid_str, cqty in combo_cart.items():
                                combo = all_combos.get(int(cid_str))
                                if not combo or len(combo["components"]) < 2:
                                    raise OutOfStockError("A combo in your cart", 0)
                                comp_rows_for_bill = [
                                    {
                                        "product_id": int(comp["product_id"]),
                                        "name": comp["name"],
                                        "qty": int(comp["qty"]),
                                        "price": comp["price"],
                                        "cost": comp["cost"],
                                    }
                                    for comp in combo["components"]
                                ]
                                combo_lines.extend(expand_combo_for_bill(combo, comp_rows_for_bill, cqty))

                        if not picked and not combo_lines:
                            raise OutOfStockError("Your cart", 0)

                        # Recalculate customer Star subscription & birthday eligibility server-side inside txn
                        item_savings: dict[int, Decimal] = {}
                        item_names: dict[int, list[str]] = {}
                        applied_offers_list: list[dict] = []
                        if picked:
                            fresh_cust = con.execute(
                                "SELECT birth_day, birth_month FROM customers WHERE id=?", (cid,)
                            ).fetchone()
                            fresh_sub = get_active_star_subscription(con, cid, today_iso)
                            fresh_is_star = bool(fresh_sub)
                            redeemed_bday = get_redeemed_birthday_offer_ids(con, cid, today_ist().year)
                            offer_res = compute_auto_offers(
                                con,
                                picked,
                                fresh_is_star,
                                today_iso,
                                bool(settings["allow_offer_stacking"]),
                                customer_birth_day=fresh_cust["birth_day"] if fresh_cust else None,
                                customer_birth_month=fresh_cust["birth_month"] if fresh_cust else None,
                                redeemed_offer_ids_this_year=redeemed_bday,
                            )
                            item_savings = offer_res["item_savings"]
                            item_names = offer_res["item_offer_names"]
                            applied_offers_list = offer_res["applied"]

                        calc = calculate_bill(
                            picked,
                            "percent",
                            ZERO,
                            online_tax,
                            item_offer_savings=item_savings,
                            item_offer_names=item_names,
                            combo_lines=combo_lines,
                        )
                        fresh_settings = get_settings(con)
                        charges = compute_online_charges(
                            calc["taxable_amount"], fulfillment, fresh_settings
                        )
                        final_total = to_money(
                            calc["total"] + charges["platform_fee"] + charges["delivery_fee"]
                        )

                        # Atomic COMBINED stock deduction (single items + combo components!)
                        # For made-to-order pre-order combos where stock is currently short, skip deduction
                        # and record stock_deducted=0 so stock never goes negative & cancel won't invent stock.
                        demand_by_pid: dict[int, tuple[str, int]] = {}
                        for line in calc["items"]:
                            lpid = int(line["product_id"])
                            pname, prev_q = demand_by_pid.get(lpid, (line["product_name"], 0))
                            demand_by_pid[lpid] = (pname, prev_q + int(line["qty"]))
                        made_to_order_preorder = False
                        if summary.get("requires_preorder") and is_preorder:
                            for lpid, (pname, total_qty) in demand_by_pid.items():
                                st_row = con.execute("SELECT stock FROM products WHERE id=?", (lpid,)).fetchone()
                                if (int(st_row["stock"]) if st_row else 0) < total_qty:
                                    made_to_order_preorder = True
                                    break
                        if not made_to_order_preorder:
                            for lpid, (pname, total_qty) in demand_by_pid.items():
                                upd = con.execute(
                                    "UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?",
                                    (total_qty, lpid, total_qty),
                                )
                                if upd.rowcount != 1:
                                    cur_stock = con.execute(
                                        "SELECT stock FROM products WHERE id=?", (lpid,)
                                    ).fetchone()
                                    avail = int(cur_stock["stock"]) if cur_stock else 0
                                    raise OutOfStockError(pname, avail)
                        bill_stock_deducted = 0 if made_to_order_preorder else 1

                        pay_status = "cash_on_pickup" if payment_method == "cash_on_pickup" else "unpaid"
                        applied_json = (
                            json.dumps(
                                [
                                    {"name": o["name"], "saving": str(o["saving"])}
                                    for o in applied_offers_list
                                ]
                            )
                            if applied_offers_list
                            else None
                        )
                        cur = con.execute(
                            """INSERT INTO bills(
                                   day, customer_id, customer_name, subtotal,
                                   discount_type, discount_value, discount_amount,
                                   taxable_amount, tax_percent, tax_amount, total,
                                   idempotency_key, status,
                                   order_source, fulfillment_type, order_status,
                                   payment_method, payment_status,
                                   delivery_address, delivery_phone, delivery_lat, delivery_lng, order_notes,
                                   offer_saving, applied_offers_json,
                                   is_preorder, scheduled_for,
                                   platform_fee, delivery_fee, stock_deducted, created_at
                               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                today_iso,
                                cid,
                                cust["name"],
                                float(calc["subtotal"]),
                                "percent",
                                0.0,
                                float(calc["discount_amount"]),
                                float(calc["taxable_amount"]),
                                float(online_tax),
                                float(calc["tax_amount"]),
                                float(final_total),
                                idem_key or None,
                                "active",
                                "online",
                                fulfillment,
                                "new",
                                payment_method,
                                pay_status,
                                address if fulfillment == "delivery" else None,
                                phone_val or cust.get("phone"),
                                deliv_lat if (fulfillment == "delivery" and deliv_coords_ok) else None,
                                deliv_lng if (fulfillment == "delivery" and deliv_coords_ok) else None,
                                notes or None,
                                float(calc["offer_saving"]),
                                applied_json,
                                1 if is_preorder else 0,
                                scheduled_norm if is_preorder else None,
                                float(charges["platform_fee"]),
                                float(charges["delivery_fee"]),
                                bill_stock_deducted,
                                now_iso,
                            ),
                        )
                        bill_id = cur.lastrowid
                        for line in calc["items"]:
                            con.execute(
                                """INSERT INTO bill_items(
                                       bill_id, product_id, product_name, qty,
                                       unit_cost, unit_price, line_subtotal,
                                       line_discount, line_sales, line_tax, line_cost,
                                       offer_name, offer_saving, combo_name
                                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                (
                                    bill_id,
                                    line["product_id"],
                                    line["product_name"],
                                    line["qty"],
                                    float(line["unit_cost"]),
                                    float(line["unit_price"]),
                                    float(line["line_subtotal"]),
                                    float(line["line_discount"]),
                                    float(line["line_sales"]),
                                    float(line["line_tax"]),
                                    float(line["line_cost"]),
                                    line.get("offer_name"),
                                    float(line.get("line_offer_saving", ZERO)),
                                    line.get("combo_name"),
                                ),
                            )
                        cur_year = today_ist().year
                        for applied_off in applied_offers_list:
                            if applied_off.get("is_birthday"):
                                con.execute(
                                    "INSERT INTO offer_redemptions(offer_id, customer_id, bill_id, year, created_at) "
                                    "VALUES(?,?,?,?,?)",
                                    (int(applied_off["id"]), cid, bill_id, cur_year, now_iso),
                                )
                except OutOfStockError as exc:
                    flash(
                        f"Sorry, '{exc.product_name}' only has {exc.available} left in stock. "
                        "Please update your cart and try again.",
                        "error",
                    )
                    return redirect(url_for("cart_view"))
                except sqlite3.IntegrityError:
                    flash("This order appears to have been submitted already. Check My Orders.", "info")
                    return redirect(url_for("my_orders"))

                session.pop("cart", None)
                session.pop("combo_cart", None)
                # One-time animation flag set ONLY after SQLite transaction commits cleanly
                session["order_placed_anim_bill_id"] = bill_id
                if payment_method == "cash_on_pickup":
                    flash(f"Order #{bill_id} placed! Please pay cash on pickup.", "success")
                else:
                    flash(
                        f"Order #{bill_id} created! Complete payment via Razorpay (Test Mode) below.",
                        "info",
                    )
                return redirect(url_for("my_order_detail", bill_id=bill_id))

        saved_addresses = [
            dict(r)
            for r in con.execute(
                "SELECT id, label, address_text, landmark, phone, lat, lng, is_default "
                "FROM customer_addresses WHERE customer_id=? "
                "ORDER BY is_default DESC, id DESC",
                (cid,),
            ).fetchall()
        ]
        default_addr = saved_addresses[0] if saved_addresses else None
        return render_template(
            "checkout.html",
            cart_summary=summary,
            customer=cust,
            is_star=is_star,
            form=form,
            saved_addresses=saved_addresses,
            default_addr_id=default_addr["id"] if default_addr else None,
            preorder_notice_hours=notice_hours,
            min_preorder_str=min_preorder_dt.strftime("%Y-%m-%dT%H:%M"),
            idempotency_key=secrets.token_urlsafe(24),
        )

    @application.route("/my-orders")
    @customer_required
    def my_orders():
        con = get_db()
        settings = get_settings(con)
        cid = g.user["customer_id"]
        summary = get_customer_summary(con, cid, settings)
        if summary is None:
            abort(404, description="Customer profile not found.")
        bulk_min = int(settings.get("bulk_min_items", 25))
        tab = request.args.get("tab", "regular").strip().lower()
        if tab not in ("regular", "bulk"):
            tab = "regular"
        order_filter = request.args.get("filter", "all").strip().lower()
        if order_filter not in ("all", "refunds"):
            order_filter = "all"
        raw_limit = parse_non_negative_int(request.args.get("limit", "5"))
        limit = max(5, min(100, raw_limit or 5))

        rows = con.execute(
            """SELECT b.id, b.day, b.total, b.status, b.order_source,
                      b.fulfillment_type, b.order_status, b.payment_method,
                      b.payment_status, b.offer_saving, b.is_bulk_request,
                      b.approval_status, b.preferred_date,
                      b.is_preorder, b.scheduled_for,
                      b.refund_due_amount, b.refund_status, b.cancelled_by,
                      b.created_at,
                      COALESCE(SUM(bi.qty), 0) AS item_count
               FROM bills b
               LEFT JOIN bill_items bi ON bi.bill_id = b.id
               WHERE b.customer_id = ?
               GROUP BY b.id
               ORDER BY b.id DESC
               LIMIT 200""",
            (cid,),
        ).fetchall()

        bill_ids = [int(r["id"]) for r in rows]
        items_by_bill: dict[int, list[dict]] = {bid: [] for bid in bill_ids}
        ratings_by_bill: dict[int, dict] = {}
        if bill_ids:
            ph = ",".join("?" for _ in bill_ids)
            for ir in con.execute(
                f"SELECT bill_id, product_name, qty, combo_name FROM bill_items "
                f"WHERE bill_id IN ({ph}) ORDER BY id ASC",
                tuple(bill_ids),
            ).fetchall():
                items_by_bill[int(ir["bill_id"])].append(dict(ir))
            for rr in con.execute(
                f"SELECT bill_id, stars, note FROM order_ratings WHERE bill_id IN ({ph}) AND customer_id=?",
                (*bill_ids, cid),
            ).fetchall():
                ratings_by_bill[int(rr["bill_id"])] = {"stars": int(rr["stars"]), "note": rr["note"] or ""}

        regular_orders = []
        bulk_orders = []
        refund_orders = []
        for r in rows:
            d = dict(r)
            bid = int(d["id"])
            line_list = items_by_bill.get(bid, [])
            d["preview_items"] = line_list[:2]
            d["more_items_count"] = max(0, len(line_list) - 2)
            d["rating"] = ratings_by_bill.get(bid)
            d["can_rate"] = d["status"] == "active" and d["order_status"] == "delivered"
            is_bulk = bool(d["is_bulk_request"]) or int(d["item_count"]) >= bulk_min
            d["is_bulk_order"] = is_bulk
            if d["refund_status"] in ("pending", "completed"):
                refund_orders.append(d)
            if is_bulk:
                bulk_orders.append(d)
            else:
                regular_orders.append(d)

        if order_filter == "refunds":
            filtered = refund_orders
        elif tab == "bulk":
            filtered = bulk_orders
        else:
            filtered = regular_orders

        visible = filtered[:limit]
        has_more = len(filtered) > limit
        return render_template(
            "my_orders.html",
            customer=summary,
            orders=visible,
            tab=tab,
            order_filter=order_filter,
            regular_count=len(regular_orders),
            bulk_count=len(bulk_orders),
            refund_count=len(refund_orders),
            total_count=len(filtered),
            has_more=has_more,
            next_limit=limit + 5,
            limit=limit,
            settings=settings,
        )

    @application.route("/my-orders/<int:bill_id>")
    @customer_required
    def my_order_detail(bill_id: int):
        con = get_db()
        cid = g.user["customer_id"]
        bill = con.execute(
            """SELECT b.id, b.day, b.customer_id, b.customer_name, b.subtotal,
                      b.discount_type, b.discount_value, b.discount_amount,
                      b.taxable_amount, b.tax_percent, b.tax_amount, b.total,
                      b.status, b.void_reason, b.order_source, b.fulfillment_type,
                      b.order_status, b.payment_method, b.payment_status,
                      b.delivery_address, b.delivery_phone, b.delivery_lat, b.delivery_lng,
                      b.rider_id, b.delivery_started_at, b.delivered_at,
                      b.delivered_anim_seen_at, b.tracking_active,
                      b.rider_last_lat, b.rider_last_lng, b.rider_last_updated_at,
                      b.order_notes, b.razorpay_payment_id, b.paid_at, b.offer_saving,
                      b.is_bulk_request, b.approval_status, b.preferred_date,
                      b.rejection_reason, b.is_preorder, b.scheduled_for,
                      b.refund_due_amount, b.refund_status, b.cancelled_by, b.refund_completed_at,
                      b.platform_fee, b.delivery_fee, b.created_at,
                      COALESCE(u.display_name, u.username) AS rider_name,
                      u.phone AS rider_phone
               FROM bills b
               LEFT JOIN users u ON u.id = b.rider_id
               WHERE b.id = ? AND b.customer_id = ?""",
            (bill_id, cid),
        ).fetchone()
        if bill is None:
            abort(404, description="Order not found.")
        # Explicitly exclude unit_cost / line_cost from customer query
        items = con.execute(
            """SELECT product_name, qty, unit_price, line_subtotal,
                      offer_name, offer_saving, combo_name
               FROM bill_items
               WHERE bill_id = ?
               ORDER BY id ASC""",
            (bill_id,),
        ).fetchall()
        settings = get_settings(con)
        rzp_cfg = payments.get_razorpay_config()
        can_pay_razorpay = (
            bill["status"] == "active"
            and bill["order_status"] != "cancelled"
            and bill["approval_status"] == "approved"
            and bill["payment_method"] == "razorpay"
            and bill["payment_status"] == "unpaid"
        )
        if can_pay_razorpay and rzp_cfg["configured"]:
            g.allow_razorpay_csp = True
        show_tracking_map = (
            bill["order_source"] == "online"
            and bill["fulfillment_type"] == "delivery"
            and bill["status"] == "active"
            and bill["order_status"] != "cancelled"
            and (
                (settings.get("bakery_lat") is not None and settings.get("bakery_lng") is not None)
                or (bill["delivery_lat"] is not None and bill["delivery_lng"] is not None)
                or (bill["rider_last_lat"] is not None and bill["rider_last_lng"] is not None)
            )
        )
        if show_tracking_map:
            g.allow_map_csp = True

        # One-time "Order placed" animation (cleared immediately from session)
        placed_anim_bid = session.get("order_placed_anim_bill_id")
        show_placed_anim = False
        if placed_anim_bid is not None and int(placed_anim_bid) == int(bill_id):
            session.pop("order_placed_anim_bill_id", None)
            show_placed_anim = bill["status"] == "active"

        # One-time "Order delivered" celebration (persisted on bill so it plays once ever)
        show_delivered_anim = False
        if (
            bill["order_source"] == "online"
            and bill["status"] == "active"
            and bill["order_status"] == "delivered"
            and not bill["delivered_anim_seen_at"]
        ):
            now_iso = now_ist().isoformat(timespec="seconds")
            with transaction(con):
                upd = con.execute(
                    "UPDATE bills SET delivered_anim_seen_at=? "
                    "WHERE id=? AND customer_id=? AND delivered_anim_seen_at IS NULL",
                    (now_iso, bill_id, cid),
                )
            show_delivered_anim = upd.rowcount == 1

        can_cancel_order = (
            bill["order_source"] == "online"
            and bill["status"] == "active"
            and bill["order_status"] == "new"
        )
        rating_row = con.execute(
            "SELECT stars, note, updated_at FROM order_ratings WHERE bill_id=? AND customer_id=?",
            (bill_id, cid),
        ).fetchone()
        can_rate = bill["status"] == "active" and bill["order_status"] == "delivered"
        tracking_steps = DELIVERY_TIMELINE_STEPS if bill["fulfillment_type"] == "delivery" else PICKUP_TIMELINE_STEPS
        return render_template(
            "my_order_detail.html",
            bill=bill,
            items=items,
            item_count=sum(i["qty"] for i in items),
            can_pay_razorpay=can_pay_razorpay,
            can_cancel_order=can_cancel_order,
            can_rate=can_rate,
            rating=dict(rating_row) if rating_row else None,
            razorpay_ready=rzp_cfg["configured"],
            razorpay_error=rzp_cfg["error"],
            customer_email=g.user["email"] or "",
            tracking_steps=tracking_steps,
            show_tracking_map=show_tracking_map,
            bakery_location={
                "lat": settings.get("bakery_lat"),
                "lng": settings.get("bakery_lng"),
                "label": settings.get("bakery_address_label") or application.config["BAKERY_NAME"],
            },
            show_placed_anim=show_placed_anim,
            show_delivered_anim=show_delivered_anim,
            animations_enabled=bool(settings.get("animations_enabled", 1)),
        )

    @application.post("/my-orders/<int:bill_id>/reorder")
    @customer_required
    def customer_reorder(bill_id: int):
        con = get_db()
        cid = g.user["customer_id"]
        bill = con.execute(
            "SELECT id FROM bills WHERE id=? AND customer_id=?", (bill_id, cid)
        ).fetchone()
        if bill is None:
            abort(404, description="Order not found.")
        rows = con.execute(
            "SELECT product_id, product_name, qty FROM bill_items WHERE bill_id=? ORDER BY id ASC",
            (bill_id,),
        ).fetchall()
        today_iso = today_ist().isoformat()
        cart = get_cart_dict()
        added_count = 0
        skipped: list[str] = []
        clamped: list[str] = []
        for r in rows:
            pid = r["product_id"]
            if pid is None:
                skipped.append(r["product_name"])
                continue
            prod = con.execute(
                "SELECT id, name, stock, available_from, available_to FROM products WHERE id=?",
                (pid,),
            ).fetchone()
            if prod is None:
                skipped.append(r["product_name"])
                continue
            if (prod["available_from"] and prod["available_from"] > today_iso) or (
                prod["available_to"] and prod["available_to"] < today_iso
            ):
                skipped.append(prod["name"])
                continue
            stock = int(prod["stock"])
            if stock <= 0:
                skipped.append(prod["name"])
                continue
            want = cart.get(str(pid), 0) + int(r["qty"])
            if want > stock:
                want = stock
                clamped.append(f"{prod['name']} (capped at {stock})")
            cart[str(pid)] = want
            added_count += 1
        set_cart_dict(cart)
        if added_count > 0:
            msg = f"Added {added_count} item{'s' if added_count != 1 else ''} from Order #{bill_id} to your cart at current prices."
            if clamped:
                msg += " Adjusted stock: " + ", ".join(clamped) + "."
            if skipped:
                msg += " Unavailable/skipped: " + ", ".join(skipped) + "."
            flash(msg, "success")
            return redirect(url_for("cart_view"))
        flash("None of the items from that order are currently available in stock.", "error")
        return redirect(url_for("my_orders"))

    @application.post("/my-orders/<int:bill_id>/rate")
    @customer_required
    def rate_customer_order(bill_id: int):
        con = get_db()
        cid = g.user["customer_id"]
        return_to = safe_next_url(request.form.get("next"), url_for("my_order_detail", bill_id=bill_id))
        bill = con.execute(
            "SELECT id, status, order_status FROM bills WHERE id=? AND customer_id=?",
            (bill_id, cid),
        ).fetchone()
        if bill is None:
            abort(404, description="Order not found.")
        if bill["status"] != "active" or bill["order_status"] != "delivered":
            flash("You can rate an order only after it has been delivered.", "error")
            return redirect(return_to)
        stars = parse_non_negative_int(request.form.get("stars"))
        note = request.form.get("note", "").strip()[:240]
        if stars is None or not (1 <= stars <= 5):
            flash("Please choose a rating between 1 and 5 stars.", "error")
            return redirect(return_to)
        now_iso = now_ist().isoformat(timespec="seconds")
        with transaction(con):
            con.execute(
                """INSERT INTO order_ratings(bill_id, customer_id, stars, note, created_at, updated_at)
                   VALUES(?, ?, ?, ?, ?, ?)
                   ON CONFLICT(bill_id) DO UPDATE SET
                       stars=excluded.stars,
                       note=excluded.note,
                       updated_at=excluded.updated_at""",
                (bill_id, cid, stars, note or None, now_iso, now_iso),
            )
        flash(f"Thank you! Your {stars}-star rating for Order #{bill_id} was saved.", "success")
        return redirect(return_to)

    @application.post("/my-orders/<int:bill_id>/cancel")
    @customer_required
    def customer_cancel_order(bill_id: int):
        con = get_db()
        cid = g.user["customer_id"]
        reason = request.form.get("reason", "").strip()[:200]
        now_iso = now_ist().isoformat(timespec="seconds")
        refund_due = 0.0
        restored_items = 0
        was_paid = False

        with transaction(con):
            bill = con.execute(
                """SELECT id, customer_id, order_source, status, order_status,
                          payment_status, total, stock_deducted
                   FROM bills
                   WHERE id = ? AND customer_id = ?""",
                (bill_id, cid),
            ).fetchone()
            if bill is None:
                abort(404, description="Order not found.")
            if bill["order_source"] != "online":
                flash("Only online orders can be cancelled here.", "error")
                return redirect(url_for("my_order_detail", bill_id=bill_id))
            if bill["status"] != "active" or bill["order_status"] == "cancelled":
                flash(f"Order #{bill_id} is already cancelled.", "info")
                return redirect(url_for("my_order_detail", bill_id=bill_id))
            if bill["order_status"] != "new":
                flash(
                    "Preparation has already started, so this order can no longer be cancelled online. "
                    "Please contact the bakery if you need help.",
                    "error",
                )
                return redirect(url_for("my_order_detail", bill_id=bill_id))

            was_paid = bill["payment_status"] == "paid"
            refund_due = float(bill["total"]) if was_paid else 0.0
            refund_status = "pending" if was_paid else "none"
            will_restore_stock = bool(bill["stock_deducted"])

            cur = con.execute(
                """UPDATE bills
                   SET status='voided', order_status='cancelled',
                       voided_at=?, void_reason=?, cancelled_by='customer',
                       refund_due_amount=?, refund_status=?,
                       tracking_active=0, stock_deducted=0
                   WHERE id=? AND customer_id=? AND status='active' AND order_status='new'""",
                (
                    now_iso,
                    reason or "Cancelled by customer",
                    refund_due,
                    refund_status,
                    bill_id,
                    cid,
                ),
            )
            if cur.rowcount != 1:
                flash(
                    "This order could not be cancelled because its status just changed. Please refresh.",
                    "error",
                )
                return redirect(url_for("my_order_detail", bill_id=bill_id))

            if will_restore_stock:
                items = con.execute(
                    "SELECT product_id, qty FROM bill_items WHERE bill_id=?", (bill_id,)
                ).fetchall()
                for item in items:
                    if item["product_id"] is not None:
                        prev = con.execute(
                            "SELECT name, stock FROM products WHERE id=?", (item["product_id"],)
                        ).fetchone()
                        if prev is not None:
                            con.execute(
                                "UPDATE products SET stock = stock + ? WHERE id = ?",
                                (item["qty"], item["product_id"]),
                            )
                            restored_items += int(item["qty"])
                            if int(prev["stock"]) == 0 and int(item["qty"]) > 0:
                                notify_restocked_product(con, int(item["product_id"]), prev["name"])
            con.execute("DELETE FROM offer_redemptions WHERE bill_id=?", (bill_id,))

        if was_paid:
            flash(
                f"Order #{bill_id} cancelled. Stock has been restored. "
                f"A refund of {format_inr(refund_due)} is marked pending — our bakery team will process it manually.",
                "success",
            )
        else:
            flash(
                f"Order #{bill_id} cancelled. Stock has been restored ({restored_items} item"
                f"{'s' if restored_items != 1 else ''}).",
                "success",
            )
        return redirect(url_for("my_order_detail", bill_id=bill_id))

    @application.post("/my-orders/<int:bill_id>/razorpay/order")
    @customer_required
    def create_razorpay_order_route(bill_id: int):
        con = get_db()
        cid = g.user["customer_id"]
        bill = con.execute(
            """SELECT id, total, status, order_status, payment_method, payment_status,
                      razorpay_order_id, delivery_phone, customer_name,
                      is_bulk_request, approval_status
               FROM bills
               WHERE id = ? AND customer_id = ?""",
            (bill_id, cid),
        ).fetchone()
        if bill is None:
            return jsonify({"ok": False, "error": "Order not found."}), 404
        if bill["status"] != "active" or bill["order_status"] == "cancelled":
            return jsonify({"ok": False, "error": "This order is cancelled."}), 400
        if bill["is_bulk_request"] and bill["approval_status"] != "approved":
            return jsonify({"ok": False, "error": "Owner must accept this bulk order before payment."}), 400
        if bill["payment_method"] != "razorpay":
            return jsonify({"ok": False, "error": "This order does not use Razorpay."}), 400
        if bill["payment_status"] == "paid":
            return jsonify({"ok": False, "error": "This order is already paid."}), 400

        cfg = payments.get_razorpay_config()
        if not cfg["configured"]:
            return jsonify({"ok": False, "error": cfg["error"]}), 400

        amount_paise = int((to_money(bill["total"]) * HUNDRED).to_integral_value())
        rz_order_id = bill["razorpay_order_id"]
        if not rz_order_id:
            ok, res = payments.create_razorpay_order(
                amount_paise=amount_paise,
                receipt=f"bakery-bill-{bill_id}",
                notes={"bill_id": str(bill_id), "mode": "test"},
            )
            if not ok:
                return jsonify({"ok": False, "error": str(res)}), 502
            rz_order_id = res["id"]
            with transaction(con):
                con.execute(
                    "UPDATE bills SET razorpay_order_id=? WHERE id=? AND customer_id=?",
                    (rz_order_id, bill_id, cid),
                )

        # NEVER return key_secret to the browser!
        return jsonify(
            {
                "ok": True,
                "key_id": cfg["key_id"],
                "order_id": rz_order_id,
                "amount": amount_paise,
                "currency": "INR",
                "name": application.config["BAKERY_NAME"],
                "description": f"Order #{bill_id}",
                "prefill": {
                    "name": bill["customer_name"] or "",
                    "email": g.user["email"] or "",
                    "contact": bill["delivery_phone"] or "",
                },
            }
        )

    @application.post("/my-orders/<int:bill_id>/razorpay/verify")
    @customer_required
    def verify_razorpay_payment_route(bill_id: int):
        con = get_db()
        cid = g.user["customer_id"]
        bill = con.execute(
            """SELECT id, status, order_status, payment_method, payment_status,
                      razorpay_order_id, is_bulk_request, approval_status
               FROM bills
               WHERE id = ? AND customer_id = ?""",
            (bill_id, cid),
        ).fetchone()
        if bill is None:
            return jsonify({"ok": False, "error": "Order not found."}), 404
        if bill["status"] != "active" or bill["order_status"] == "cancelled":
            return jsonify({"ok": False, "error": "Order is cancelled."}), 400
        if bill["is_bulk_request"] and bill["approval_status"] != "approved":
            return jsonify({"ok": False, "error": "Owner must accept this bulk order before payment."}), 400
        if bill["payment_method"] != "razorpay":
            return jsonify({"ok": False, "error": "Order does not use Razorpay."}), 400
        if bill["payment_status"] == "paid":
            return jsonify({"ok": True, "already_paid": True})

        cfg = payments.get_razorpay_config()
        if not cfg["configured"]:
            return jsonify({"ok": False, "error": cfg["error"]}), 400

        payload = request.get_json(silent=True) or request.form
        submitted_order_id = (payload.get("razorpay_order_id") or "").strip()
        payment_id = (payload.get("razorpay_payment_id") or "").strip()
        signature = (payload.get("razorpay_signature") or "").strip()

        saved_order_id = bill["razorpay_order_id"] or ""
        if not saved_order_id or submitted_order_id != saved_order_id:
            return jsonify(
                {"ok": False, "error": "Order ID mismatch. Payment was NOT marked paid."}
            ), 400

        if not payments.verify_razorpay_signature(
            saved_order_id, payment_id, signature, cfg["key_secret"]
        ):
            return jsonify(
                {"ok": False, "error": "Payment signature verification failed. Order remains unpaid."}
            ), 400

        now_iso = now_ist().isoformat(timespec="seconds")
        with transaction(con):
            con.execute(
                """UPDATE bills
                   SET payment_status='paid', razorpay_payment_id=?, paid_at=?
                   WHERE id=? AND customer_id=? AND payment_status!='paid'""",
                (payment_id, now_iso, bill_id, cid),
            )
        return jsonify({"ok": True, "payment_status": "paid", "payment_id": payment_id})

    @application.route("/my-orders/<int:bill_id>/download")
    @customer_required
    def download_customer_bill(bill_id: int):
        con = get_db()
        cid = g.user["customer_id"]
        bill = con.execute(
            """SELECT id, day, customer_id, customer_name, subtotal,
                      discount_type, discount_value, discount_amount,
                      taxable_amount, tax_percent, tax_amount, total,
                      status, order_source, fulfillment_type,
                      order_status, payment_method, payment_status,
                      delivery_address, delivery_phone, order_notes,
                      razorpay_payment_id, paid_at, offer_saving,
                      is_preorder, scheduled_for,
                      refund_due_amount, refund_status, cancelled_by, refund_completed_at,
                      platform_fee, delivery_fee,
                      created_at
               FROM bills
               WHERE id = ? AND customer_id = ?""",
            (bill_id, cid),
        ).fetchone()
        if bill is None:
            abort(404, description="Order not found.")
        items = con.execute(
            """SELECT product_name, qty, unit_price, line_subtotal,
                      offer_name, offer_saving, combo_name
               FROM bill_items
               WHERE bill_id = ?
               ORDER BY id ASC""",
            (bill_id,),
        ).fetchall()
        html = render_template(
            "customer_bill_download.html",
            bill=bill,
            items=items,
            item_count=sum(i["qty"] for i in items),
        )
        return Response(
            html,
            mimetype="text/html; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="saranya-bakery-bill-{bill_id}.html"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @application.route("/customer/account")
    @customer_required
    def customer_account():
        con = get_db()
        settings = get_settings(con)
        cid = g.user["customer_id"]
        summary = get_customer_summary(con, cid, settings)
        if summary is None:
            abort(404, description="Customer profile not found.")
        my_bills = con.execute(
            """SELECT id, day, total, status, order_source, fulfillment_type,
                      order_status, payment_status, offer_saving, created_at
               FROM bills
               WHERE customer_id = ?
               ORDER BY id DESC
               LIMIT 50""",
            (cid,),
        ).fetchall()
        unread_notifications = [
            dict(r)
            for r in con.execute(
                "SELECT id, message, product_id, created_at FROM customer_notifications "
                "WHERE customer_id=? AND is_read=0 ORDER BY id DESC LIMIT 10",
                (cid,),
            ).fetchall()
        ]
        saved_address_count = int(
            con.execute("SELECT COUNT(*) FROM customer_addresses WHERE customer_id=?", (cid,)).fetchone()[0]
        )
        wishlist_count = int(
            con.execute("SELECT COUNT(*) FROM wishlists WHERE customer_id=?", (cid,)).fetchone()[0]
        )
        reminder_count = int(
            con.execute("SELECT COUNT(*) FROM stock_reminders WHERE customer_id=? AND status='pending'", (cid,)).fetchone()[0]
        )
        refund_pending_count = int(
            con.execute("SELECT COUNT(*) FROM bills WHERE customer_id=? AND refund_status='pending'", (cid,)).fetchone()[0]
        )
        today_iso = today_ist().isoformat()
        solemn = is_solemn_day(con, today_iso)
        active_offer_count = (
            0
            if solemn
            else sum(
                1
                for o in con.execute(
                    "SELECT festival_key, product_id, start_date, end_date FROM offers "
                    "WHERE is_active=1 AND start_date<=? AND end_date>=?",
                    (today_iso, today_iso),
                ).fetchall()
                if not is_offer_festival_ended(con, dict(o), today_iso)
                and is_offer_product_available(con, dict(o), today_iso)
            )
        )
        return render_template(
            "customer_account.html",
            customer=summary,
            my_bills=my_bills,
            settings=settings,
            unread_notifications=unread_notifications,
            saved_address_count=saved_address_count,
            wishlist_count=wishlist_count,
            reminder_count=reminder_count,
            refund_pending_count=refund_pending_count,
            active_offer_count=active_offer_count,
        )

    @application.post("/customer/profile")
    @customer_required
    def update_customer_profile():
        con = get_db()
        cid = g.user["customer_id"]
        name = request.form.get("name", "").strip()[:80]
        phone_raw = request.form.get("phone", "").strip()
        phone_val, phone_ok = parse_phone(phone_raw)
        if not name:
            flash("Please enter your name.", "error")
        elif phone_raw and not phone_ok:
            flash("Please enter a valid phone number (7–15 digits).", "error")
        else:
            with transaction(con):
                con.execute(
                    "UPDATE customers SET name=?, phone=? WHERE id=?",
                    (name, phone_val, cid),
                )
            flash("Profile details updated.", "success")
        return redirect(url_for("customer_account"))

    @application.route("/customer/addresses", methods=["GET", "POST"])
    @customer_required
    def customer_addresses():
        con = get_db()
        settings = get_settings(con)
        g.allow_map_csp = True
        cid = g.user["customer_id"]
        cust = con.execute("SELECT name, phone FROM customers WHERE id=?", (cid,)).fetchone()
        if request.method == "POST":
            label = request.form.get("label", "Home").strip()
            address_text = request.form.get("address_text", "").strip()[:400]
            landmark = request.form.get("landmark", "").strip()[:120]
            phone_raw = request.form.get("phone", "").strip()
            lat_val, lng_val, coords_ok = parse_lat_lng(
                request.form.get("lat"), request.form.get("lng")
            )
            make_default = request.form.get("is_default") == "1"
            phone_val, phone_ok = parse_phone(phone_raw)
            if label not in ADDRESS_LABELS:
                flash("Choose a valid address label (Home, College, Hostel, Office, or Other).", "error")
            elif len(address_text) < 8:
                flash("Please enter the full address (at least 8 characters).", "error")
            elif phone_raw and not phone_ok:
                flash("Please enter a valid phone number (7–15 digits).", "error")
            elif not coords_ok:
                flash("Enter both valid latitude and longitude (or leave both blank).", "error")
            else:
                now_iso = now_ist().isoformat(timespec="seconds")
                with transaction(con):
                    existing_cnt = int(
                        con.execute("SELECT COUNT(*) FROM customer_addresses WHERE customer_id=?", (cid,)).fetchone()[0]
                    )
                    is_def = 1 if (make_default or existing_cnt == 0) else 0
                    if is_def:
                        con.execute("UPDATE customer_addresses SET is_default=0 WHERE customer_id=?", (cid,))
                    con.execute(
                        """INSERT INTO customer_addresses(
                               customer_id, label, address_text, landmark, phone, lat, lng, is_default, created_at
                           ) VALUES(?,?,?,?,?,?,?,?,?)""",
                        (cid, label, address_text, landmark or None, phone_val, lat_val, lng_val, is_def, now_iso),
                    )
                flash(f"Saved '{label}' address.", "success")
                return redirect(url_for("customer_addresses"))
        addresses = [
            dict(r)
            for r in con.execute(
                "SELECT * FROM customer_addresses WHERE customer_id=? ORDER BY is_default DESC, id DESC",
                (cid,),
            ).fetchall()
        ]
        return render_template(
            "customer_addresses.html",
            addresses=addresses,
            address_labels=ADDRESS_LABELS,
            default_phone=(cust["phone"] if cust and cust["phone"] else ""),
            default_map_lat=settings.get("bakery_lat") if settings.get("bakery_lat") is not None else 16.9891,
            default_map_lng=settings.get("bakery_lng") if settings.get("bakery_lng") is not None else 82.2475,
        )

    @application.route("/customer/addresses/<int:addr_id>/edit", methods=["GET", "POST"])
    @customer_required
    def edit_customer_address(addr_id: int):
        con = get_db()
        settings = get_settings(con)
        g.allow_map_csp = True
        cid = g.user["customer_id"]
        addr = con.execute(
            "SELECT * FROM customer_addresses WHERE id=? AND customer_id=?", (addr_id, cid)
        ).fetchone()
        if addr is None:
            abort(404, description="Address not found.")
        if request.method == "POST":
            label = request.form.get("label", "Home").strip()
            address_text = request.form.get("address_text", "").strip()[:400]
            landmark = request.form.get("landmark", "").strip()[:120]
            phone_raw = request.form.get("phone", "").strip()
            lat_val, lng_val, coords_ok = parse_lat_lng(
                request.form.get("lat"), request.form.get("lng")
            )
            make_default = request.form.get("is_default") == "1"
            phone_val, phone_ok = parse_phone(phone_raw)
            if label not in ADDRESS_LABELS:
                flash("Choose a valid address label.", "error")
            elif len(address_text) < 8:
                flash("Please enter the full address (at least 8 characters).", "error")
            elif phone_raw and not phone_ok:
                flash("Please enter a valid phone number (7–15 digits).", "error")
            elif not coords_ok:
                flash("Enter both valid latitude and longitude (or leave both blank).", "error")
            else:
                with transaction(con):
                    if make_default:
                        con.execute("UPDATE customer_addresses SET is_default=0 WHERE customer_id=?", (cid,))
                    con.execute(
                        """UPDATE customer_addresses
                           SET label=?, address_text=?, landmark=?, phone=?, lat=?, lng=?,
                               is_default=CASE WHEN ?=1 THEN 1 ELSE is_default END
                           WHERE id=? AND customer_id=?""",
                        (label, address_text, landmark or None, phone_val, lat_val, lng_val, 1 if make_default else 0, addr_id, cid),
                    )
                flash(f"Updated '{label}' address.", "success")
                return redirect(url_for("customer_addresses"))
        return render_template(
            "customer_address_edit.html",
            addr=dict(addr),
            address_labels=ADDRESS_LABELS,
            default_map_lat=settings.get("bakery_lat") if settings.get("bakery_lat") is not None else 16.9891,
            default_map_lng=settings.get("bakery_lng") if settings.get("bakery_lng") is not None else 82.2475,
        )

    @application.post("/customer/addresses/<int:addr_id>/default")
    @customer_required
    def set_default_customer_address(addr_id: int):
        con = get_db()
        cid = g.user["customer_id"]
        with transaction(con):
            row = con.execute(
                "SELECT id, label FROM customer_addresses WHERE id=? AND customer_id=?", (addr_id, cid)
            ).fetchone()
            if row is None:
                abort(404, description="Address not found.")
            con.execute("UPDATE customer_addresses SET is_default=0 WHERE customer_id=?", (cid,))
            con.execute("UPDATE customer_addresses SET is_default=1 WHERE id=? AND customer_id=?", (addr_id, cid))
        flash(f"'{row['label']}' set as your active delivery address.", "success")
        return redirect(safe_next_url(request.form.get("next"), url_for("customer_addresses")))

    @application.post("/customer/addresses/<int:addr_id>/delete")
    @customer_required
    def delete_customer_address(addr_id: int):
        con = get_db()
        cid = g.user["customer_id"]
        with transaction(con):
            row = con.execute(
                "SELECT id, label, is_default FROM customer_addresses WHERE id=? AND customer_id=?",
                (addr_id, cid),
            ).fetchone()
            if row is None:
                abort(404, description="Address not found.")
            con.execute("DELETE FROM customer_addresses WHERE id=? AND customer_id=?", (addr_id, cid))
            if row["is_default"]:
                nxt = con.execute(
                    "SELECT id FROM customer_addresses WHERE customer_id=? ORDER BY id DESC LIMIT 1",
                    (cid,),
                ).fetchone()
                if nxt:
                    con.execute("UPDATE customer_addresses SET is_default=1 WHERE id=?", (nxt["id"],))
        flash(f"Deleted '{row['label']}' address.", "info")
        return redirect(url_for("customer_addresses"))

    @application.route("/customer/payments")
    @customer_required
    def customer_payments():
        rzp_cfg = payments.get_razorpay_config()
        return render_template("customer_payments.html", razorpay_ready=rzp_cfg["configured"])

    @application.route("/customer/help")
    @customer_required
    def customer_help():
        con = get_db()
        settings = get_settings(con)
        owner_row = con.execute("SELECT email FROM users WHERE role='owner' AND email IS NOT NULL LIMIT 1").fetchone()
        return render_template(
            "customer_help.html",
            settings=settings,
            support_email=owner_row["email"] if owner_row else None,
        )

    @application.route("/customer/reminders")
    @customer_required
    def customer_reminders():
        con = get_db()
        cid = g.user["customer_id"]
        pending = [
            dict(r)
            for r in con.execute(
                """SELECT sr.id, sr.product_id, sr.created_at, p.name, p.price, p.stock, p.image_path
                   FROM stock_reminders sr
                   JOIN products p ON p.id = sr.product_id
                   WHERE sr.customer_id=? AND sr.status='pending'
                   ORDER BY sr.id DESC""",
                (cid,),
            ).fetchall()
        ]
        alerts = [
            dict(r)
            for r in con.execute(
                """SELECT id, message, is_read, created_at
                   FROM customer_notifications
                   WHERE customer_id=?
                   ORDER BY id DESC LIMIT 30""",
                (cid,),
            ).fetchall()
        ]
        return render_template("customer_reminders.html", pending=pending, alerts=alerts)

    @application.post("/customer/reminders/<int:rem_id>/delete")
    @customer_required
    def delete_customer_reminder(rem_id: int):
        con = get_db()
        cid = g.user["customer_id"]
        with transaction(con):
            con.execute("DELETE FROM stock_reminders WHERE id=? AND customer_id=?", (rem_id, cid))
        flash("Reminder removed.", "info")
        return redirect(url_for("customer_reminders"))

    @application.post("/customer/birthday")
    @customer_required
    def update_customer_birthday():
        con = get_db()
        cid = g.user["customer_id"]
        b_day, b_month, bday_ok = parse_birth_day_month(
            request.form.get("birth_day"), request.form.get("birth_month")
        )
        if not bday_ok:
            flash("Choose both a valid day and month, or leave both blank (no year is stored).", "error")
            return redirect(url_for("customer_account"))
        with transaction(con):
            con.execute(
                "UPDATE customers SET birth_day=?, birth_month=? WHERE id=?",
                (b_day, b_month, cid),
            )
        if b_day and b_month:
            flash(f"Birthday saved as {format_birthday_label(b_day, b_month)} (no year stored).", "success")
        else:
            flash("Birthday cleared from your profile.", "info")
        return redirect(url_for("customer_account"))

    @application.route("/account/password", methods=["GET", "POST"])
    @login_required
    def change_password():
        con = get_db()
        user_row = get_current_user_row(con)
        back_url = url_for("billing") if user_row["role"] == "owner" else url_for("customer_account")
        if request.method == "POST":
            action = request.form.get("action", "password")
            if action == "email":
                email_val, email_ok = parse_email(request.form.get("email", ""))
                if not email_ok:
                    flash("Please enter a valid email address.", "error")
                elif user_row["role"] == "customer" and not email_val:
                    flash("Customer accounts require a valid email address.", "error")
                else:
                    try:
                        with transaction(con):
                            con.execute(
                                "UPDATE users SET email=? WHERE id=?",
                                (email_val, user_row["id"]),
                            )
                            if user_row["customer_id"]:
                                con.execute(
                                    "UPDATE customers SET email=? WHERE id=?",
                                    (email_val, user_row["customer_id"]),
                                )
                    except sqlite3.IntegrityError:
                        flash("That email address is already used by another account.", "error")
                    else:
                        flash("Recovery email updated.", "success")
                        return redirect(url_for("change_password"))
            else:
                current_pw = request.form.get("current_password", "")
                new_pw = request.form.get("new_password", "")
                confirm_pw = request.form.get("confirm_password", "")
                user = con.execute(
                    "SELECT id, username, role, email, customer_id, password_hash FROM users WHERE id=?",
                    (user_row["id"],),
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
                    set_user_session(user)
                    flash("Password updated successfully.", "success")
                    return redirect(back_url)

        return render_template(
            "password.html",
            back_url=back_url,
            user_email=user_row["email"] or "",
        )

    @application.post("/logout")
    @login_required
    def logout():
        role = g.user["role"] if getattr(g, "user", None) else session.get("role")
        session.clear()
        get_csrf_token()
        flash("You have been signed out.", "info")
        return redirect(url_for("customer_login") if role == "customer" else url_for("login"))

    @application.route("/")
    def home():
        """Public single-link landing page linking to Menu, Bulk Orders, Events & Offers, and Login."""
        con = get_db()
        settings = get_settings(con)
        today_iso = today_ist().isoformat()
        solemn = is_solemn_day(con, today_iso)
        offer_count = 0
        featured_offer = None
        if not solemn:
            valid_home_offers = [
                dict(o)
                for o in con.execute(
                    """SELECT o.name, o.offer_type, o.value, o.star_only, o.is_birthday,
                              o.festival_key, o.product_id, o.start_date, o.end_date,
                              p.name AS product_name
                       FROM offers o
                       LEFT JOIN products p ON p.id = o.product_id
                       WHERE o.is_active = 1 AND o.start_date <= ? AND o.end_date >= ?
                       ORDER BY o.star_only ASC, o.id DESC""",
                    (today_iso, today_iso),
                ).fetchall()
                if not is_offer_festival_ended(con, dict(o), today_iso)
                and is_offer_product_available(con, dict(o), today_iso)
            ]
            offer_count = len(valid_home_offers)
            featured_offer = valid_home_offers[0] if valid_home_offers else None
        combo_count = int(
            con.execute(
                "SELECT COUNT(*) FROM combos WHERE menu_scope = 'regular' AND is_active = 1"
            ).fetchone()[0]
        )
        bulk_count = int(
            con.execute(
                "SELECT COUNT(*) FROM combos WHERE menu_scope = 'bulk' AND is_active = 1"
            ).fetchone()[0]
        )
        user = get_current_user_row(con)
        customer_summary = None
        default_address = None
        wishlist_ids: set[int] = set()
        if user and user["role"] == "customer" and user["customer_id"]:
            cid = user["customer_id"]
            customer_summary = get_customer_summary(con, cid, settings)
            addr_row = con.execute(
                "SELECT id, label, address_text, landmark, phone FROM customer_addresses "
                "WHERE customer_id=? ORDER BY is_default DESC, id DESC LIMIT 1",
                (cid,),
            ).fetchone()
            default_address = dict(addr_row) if addr_row else None
            wishlist_ids = {
                int(r[0])
                for r in con.execute("SELECT product_id FROM wishlists WHERE customer_id=?", (cid,)).fetchall()
            }
        featured_products = [
            dict(p)
            for p in con.execute(
                "SELECT id, name, price, stock, dietary_type, menu_group, description, image_path, "
                "available_from, available_to FROM products ORDER BY id ASC LIMIT 24"
            ).fetchall()
            if (not p["available_from"] or p["available_from"] <= today_iso)
            and (not p["available_to"] or p["available_to"] >= today_iso)
        ][:8]
        return render_template(
            "home.html",
            offer_count=offer_count,
            combo_count=combo_count,
            bulk_count=bulk_count,
            solemn=solemn,
            settings=settings,
            customer=customer_summary,
            default_address=default_address,
            featured_offer=featured_offer,
            featured_products=featured_products,
            wishlist_ids=wishlist_ids,
            cart=get_cart_dict(),
        )

    @application.route("/events")
    def events_page():
        """Public, customer-safe Events & Offers page (zero cost, profit, or customer PII)."""
        con = get_db()
        settings = get_settings(con)
        today_iso = today_ist().isoformat()
        solemn = is_solemn_day(con, today_iso)
        active_offers = (
            []
            if solemn
            else [
                dict(o)
                for o in con.execute(
                    """SELECT o.id, o.name, o.offer_type, o.value, o.star_only,
                              o.is_birthday, o.event_label, o.festival_key, o.product_id,
                              o.combo_qty_a, o.combo_qty_b,
                              o.start_date, o.end_date,
                              p.name AS product_name, pb.name AS combo_product_name
                       FROM offers o
                       LEFT JOIN products p ON p.id = o.product_id
                       LEFT JOIN products pb ON pb.id = o.combo_product_id
                       WHERE o.is_active = 1 AND o.start_date <= ? AND o.end_date >= ?
                       ORDER BY o.star_only ASC, o.is_birthday DESC, o.id DESC""",
                    (today_iso, today_iso),
                ).fetchall()
                if not is_offer_festival_ended(con, dict(o), today_iso)
                and is_offer_product_available(con, dict(o), today_iso)
            ]
        )
        upcoming_offers = (
            []
            if solemn
            else [
                dict(o)
                for o in con.execute(
                    """SELECT o.id, o.name, o.offer_type, o.value, o.star_only,
                              o.is_birthday, o.event_label, o.festival_key,
                              o.start_date, o.end_date,
                              p.name AS product_name
                       FROM offers o
                       LEFT JOIN products p ON p.id = o.product_id
                       WHERE o.is_active = 1 AND o.start_date > ?
                       ORDER BY o.start_date ASC, o.id DESC
                       LIMIT 12""",
                    (today_iso,),
                ).fetchall()
                if not is_offer_festival_ended(con, dict(o), today_iso)
            ]
        )
        upcoming_festivals = [
            dict(f)
            for f in con.execute(
                """SELECT name, religion, start_date, end_date, may_shift_lunar,
                          is_solemn, special_suggestion, special_dietary
                   FROM festival_dates
                   WHERE is_enabled = 1 AND end_date >= ?
                   ORDER BY start_date ASC
                   LIMIT 12""",
                (today_iso,),
            ).fetchall()
        ]
        user = get_current_user_row(con)
        customer_summary = None
        if user and user["role"] == "customer" and user["customer_id"]:
            customer_summary = get_customer_summary(con, user["customer_id"], settings)
        return render_template(
            "events.html",
            active_offers=active_offers,
            upcoming_offers=upcoming_offers,
            upcoming_festivals=upcoming_festivals,
            solemn=solemn,
            settings=settings,
            customer=customer_summary,
        )

    @application.route("/billing", methods=["GET", "POST"])
    @owner_required
    def billing():
        con = get_db()
        settings = get_settings(con)
        today_iso = today_ist().isoformat()
        all_products = con.execute(
            "SELECT * FROM products ORDER BY name COLLATE NOCASE"
        ).fetchall()
        products_list = [
            p
            for p in all_products
            if (not p["available_from"] or p["available_from"] <= today_iso)
            and (not p["available_to"] or p["available_to"] >= today_iso)
        ]
        active_combos = fetch_combos_enriched(
            con, menu_scope="regular", only_active=True, include_cost=True
        )
        customers_list = con.execute(
            "SELECT id, name, phone FROM customers ORDER BY name COLLATE NOCASE"
        ).fetchall()
        cust_tiers = {}
        for c_row in customers_list:
            csum = get_customer_summary(con, c_row["id"], settings)
            if csum:
                cust_tiers[c_row["id"]] = csum["category"]
        solemn = is_solemn_day(con, today_iso)
        active_offers = (
            []
            if solemn
            else [
                o
                for o in con.execute(
                    """SELECT o.*, p.name AS product_name, pb.name AS combo_product_name
                       FROM offers o
                       LEFT JOIN products p ON p.id = o.product_id
                       LEFT JOIN products pb ON pb.id = o.combo_product_id
                       WHERE o.is_active = 1 AND o.start_date <= ? AND o.end_date >= ?
                       ORDER BY o.star_only DESC, o.id DESC""",
                    (today_iso, today_iso),
                ).fetchall()
                if not is_offer_festival_ended(con, dict(o), today_iso)
            ]
        )

        if request.method == "POST":
            idem_key = (request.form.get("idempotency_key") or "").strip() or None
            if idem_key:
                existing = con.execute(
                    "SELECT id FROM bills WHERE idempotency_key=?", (idem_key,)
                ).fetchone()
                if existing:
                    flash(f"Bill #{existing['id']} was already saved.", "info")
                    return redirect(url_for("view_bill", bill_id=existing["id"]))

            raw_customer_id = (request.form.get("customer_id") or "").strip()
            selected_customer_id = None
            selected_customer_name = None
            if raw_customer_id:
                parsed_cid = parse_non_negative_int(raw_customer_id)
                if parsed_cid is None or parsed_cid <= 0:
                    flash("Please choose a valid customer or Walk-in customer.", "error")
                    return redirect(url_for("billing"))
                cust_row = con.execute(
                    "SELECT id, name FROM customers WHERE id=?", (parsed_cid,)
                ).fetchone()
                if cust_row is None:
                    flash("Selected customer was not found.", "error")
                    return redirect(url_for("billing"))
                selected_customer_id = cust_row["id"]
                selected_customer_name = cust_row["name"]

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

            selected_customer_is_star = False
            selected_birth_day = None
            selected_birth_month = None
            if selected_customer_id is not None:
                csum = get_customer_summary(con, selected_customer_id, settings)
                if csum:
                    selected_customer_is_star = csum["category"] == "Star"
                    selected_birth_day = csum.get("birth_day")
                    selected_birth_month = csum.get("birth_month")

            # Server-side Star-only check: reject any forged star-only offer request.
            requested_star_offer = (request.form.get("require_star_offer_id") or "").strip()
            if requested_star_offer:
                req_oid = parse_non_negative_int(requested_star_offer)
                req_offer = (
                    con.execute("SELECT name, star_only FROM offers WHERE id=?", (req_oid,)).fetchone()
                    if req_oid
                    else None
                )
                if req_offer and req_offer["star_only"] and not selected_customer_is_star:
                    flash(
                        f"Offer '{req_offer['name']}' is only for Star (Gold) subscribers.",
                        "error",
                    )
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

            picked_combo_lines: list[dict] = []
            for combo in active_combos:
                raw_cq = request.form.get(f"c{combo['id']}", "0").strip() or "0"
                cqty = parse_non_negative_int(raw_cq)
                if cqty is None:
                    flash(f"{combo['name']}: enter a whole number of 0 or more.", "error")
                    return redirect(url_for("billing"))
                if cqty > 0:
                    if cqty > combo["available_combos"]:
                        flash(
                            f"{combo['name']}: cannot sell {cqty} — only {combo['available_combos']} available from stock.",
                            "error",
                        )
                        return redirect(url_for("billing"))
                    comp_rows = [
                        {
                            "product_id": int(cp["product_id"]),
                            "name": cp["name"],
                            "qty": int(cp["qty"]),
                            "price": cp["price"],
                            "cost": cp["cost"],
                        }
                        for cp in combo["components"]
                    ]
                    picked_combo_lines.extend(expand_combo_for_bill(combo, comp_rows, cqty))

            now = now_ist()
            day_iso = now.date().isoformat()
            created_at = now_ist_iso()

            if picked:
                redeemed_bday = get_redeemed_birthday_offer_ids(con, selected_customer_id, now.year)
                offer_res = compute_auto_offers(
                    con,
                    [(dict(p), q) for p, q in picked],
                    customer_is_star=selected_customer_is_star,
                    day_iso=day_iso,
                    allow_stacking=bool(settings.get("allow_offer_stacking", 0)),
                    customer_birth_day=selected_birth_day,
                    customer_birth_month=selected_birth_month,
                    redeemed_offer_ids_this_year=redeemed_bday,
                )
            else:
                offer_res = {
                    "applied": [],
                    "item_savings": {},
                    "item_offer_names": {},
                    "below_cost_warnings": [],
                }

            try:
                summary = calculate_bill(
                    picked,
                    discount_type,
                    discount_value,
                    tax_percent,
                    item_offer_savings=offer_res["item_savings"],
                    item_offer_names=offer_res["item_offer_names"],
                    combo_lines=picked_combo_lines,
                )
            except ValueError as err:
                flash(str(err), "error")
                return redirect(url_for("billing"))

            try:
                with transaction(con):
                    if idem_key:
                        dup = con.execute(
                            "SELECT id FROM bills WHERE idempotency_key=?", (idem_key,)
                        ).fetchone()
                        if dup:
                            flash(f"Bill #{dup['id']} was already saved.", "info")
                            return redirect(url_for("view_bill", bill_id=dup["id"]))

                    # Combined stock deduction across single items + combo components
                    demand_by_pid: dict[int, tuple[str, int]] = {}
                    for item in summary["items"]:
                        ipid = int(item["product_id"])
                        pname, prev_q = demand_by_pid.get(ipid, (item["product_name"], 0))
                        demand_by_pid[ipid] = (pname, prev_q + int(item["qty"]))
                    for ipid, (pname, total_qty) in demand_by_pid.items():
                        cur = con.execute(
                            "UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?",
                            (total_qty, ipid, total_qty),
                        )
                        if cur.rowcount != 1:
                            raise ValueError(
                                f"Insufficient stock for {pname}. Please check stock and try again."
                            )

                    bill_cur = con.execute(
                        """INSERT INTO bills(
                            day, customer_id, customer_name, subtotal, offer_saving,
                            applied_offers_json, discount_type, discount_value,
                            discount_amount, taxable_amount, tax_percent, tax_amount,
                            total, idempotency_key, created_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            day_iso,
                            selected_customer_id,
                            selected_customer_name,
                            float(summary["subtotal"]),
                            float(summary["offer_saving"]),
                            json.dumps(offer_res["applied"]) if offer_res["applied"] else None,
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
                                line_subtotal, offer_name, offer_saving, line_discount,
                                line_sales, line_tax, line_cost, combo_name
                            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                bill_id,
                                item["product_id"],
                                item["product_name"],
                                item["qty"],
                                float(item["unit_cost"]),
                                float(item["unit_price"]),
                                float(item["line_subtotal"]),
                                item["offer_name"],
                                float(item["line_offer_saving"]),
                                float(item["line_discount"]),
                                float(item["line_sales"]),
                                float(item["line_tax"]),
                                float(item["line_cost"]),
                                item.get("combo_name"),
                            ),
                        )
                    if selected_customer_id is not None:
                        for applied_off in offer_res["applied"]:
                            if applied_off.get("is_birthday"):
                                con.execute(
                                    "INSERT INTO offer_redemptions(offer_id, customer_id, bill_id, year, created_at) "
                                    "VALUES(?,?,?,?,?)",
                                    (int(applied_off["id"]), selected_customer_id, bill_id, now.year, created_at),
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

            session["celebrate_bill_id"] = bill_id
            msg = f"Bill #{bill_id} saved. Total {format_inr(summary['total'])}."
            if summary["offer_saving"] > ZERO:
                msg += f" (Offers saved {format_inr(summary['offer_saving'])}.)"
            flash(msg, "success")
            for warn in offer_res["below_cost_warnings"]:
                flash(f"Below-cost warning: {warn}", "error")
            return redirect(url_for("view_bill", bill_id=bill_id))

        return render_template(
            "billing.html",
            products=products_list,
            combos=active_combos,
            customers=customers_list,
            cust_tiers=cust_tiers,
            active_offers=active_offers,
            solemn=solemn,
            idempotency_key=secrets.token_urlsafe(16),
        )

    @application.route("/bills")
    @owner_required
    def bills():
        con = get_db()
        settings = get_settings(con)
        bulk_min = int(settings["bulk_min_items"])
        per_page = 20
        page = parse_non_negative_int(request.args.get("page")) or 1
        if page < 1:
            page = 1

        # Support legacy single ?day= plus new ?from= and ?to=
        day_param = request.args.get("day", "").strip()
        from_param = request.args.get("from", "").strip()
        to_param = request.args.get("to", "").strip()
        if day_param and not from_param and not to_param:
            day_clean, valid = parse_iso_day(day_param)
            if valid:
                from_param = to_param = day_clean
            else:
                flash("Invalid date filter; showing all recent orders.", "error")

        from_day = ""
        to_day = ""
        if from_param:
            from_clean, valid = parse_iso_day(from_param)
            if valid:
                from_day = from_clean
            else:
                flash("Invalid 'From' date ignored.", "error")
        if to_param:
            to_clean, valid = parse_iso_day(to_param)
            if valid:
                to_day = to_clean
            else:
                flash("Invalid 'To' date ignored.", "error")
        if from_day and to_day and from_day > to_day:
            from_day, to_day = to_day, from_day

        customer_filter = request.args.get("customer", "all").strip() or "all"
        order_type = request.args.get("type", "all").strip().lower() or "all"
        if order_type not in ("all", "bulk", "regular"):
            order_type = "all"

        where_clauses = []
        where_params: list = []
        if from_day:
            where_clauses.append("b.day >= ?")
            where_params.append(from_day)
        if to_day:
            where_clauses.append("b.day <= ?")
            where_params.append(to_day)
        if customer_filter == "walkin":
            where_clauses.append("b.customer_id IS NULL")
        elif customer_filter != "all":
            cid = parse_non_negative_int(customer_filter)
            if cid and cid > 0:
                where_clauses.append("b.customer_id = ?")
                where_params.append(cid)
            else:
                customer_filter = "all"

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
        having_sql = ""
        having_params: list = []
        if order_type == "bulk":
            having_sql = "HAVING COALESCE(SUM(bi.qty), 0) >= ?"
            having_params.append(bulk_min)
        elif order_type == "regular":
            having_sql = "HAVING COALESCE(SUM(bi.qty), 0) < ?"
            having_params.append(bulk_min)

        inner_sql = (
            f"SELECT b.*, COALESCE(SUM(bi.qty), 0) AS item_count "
            f"FROM bills b LEFT JOIN bill_items bi ON bi.bill_id = b.id "
            f"{where_sql} GROUP BY b.id {having_sql}"
        )
        all_params = (*where_params, *having_params)
        total_count = con.execute(
            f"SELECT COUNT(*) FROM ({inner_sql})", all_params
        ).fetchone()[0]
        total_pages = max(1, (total_count + per_page - 1) // per_page)
        if page > total_pages:
            page = total_pages
        offset = (page - 1) * per_page

        rows = con.execute(
            f"{inner_sql} ORDER BY b.id DESC LIMIT ? OFFSET ?",
            (*all_params, per_page, offset),
        ).fetchall()

        customers_list = con.execute(
            "SELECT id, name, phone FROM customers ORDER BY name COLLATE NOCASE"
        ).fetchall()

        return render_template(
            "bills.html",
            bills=rows,
            customers=customers_list,
            customer_filter=customer_filter,
            from_day=from_day,
            to_day=to_day,
            order_type=order_type,
            bulk_min_items=bulk_min,
            page=page,
            total_pages=total_pages,
            total_count=total_count,
        )

    @application.route("/admin/orders")
    @owner_required
    def admin_orders():
        con = get_db()
        settings = get_settings(con)
        bulk_min = int(settings["bulk_min_items"])

        status_filter = request.args.get("status", "all").strip().lower()
        if status_filter not in ("all", "new", "accepted", "preparing", "ready", "out_for_delivery", "delivered", "cancelled"):
            status_filter = "all"
        fulfill_filter = request.args.get("fulfillment", "all").strip().lower()
        if fulfill_filter not in ("all", "pickup", "delivery"):
            fulfill_filter = "all"
        pay_filter = request.args.get("payment_status", "all").strip().lower()
        if pay_filter not in ("all", "unpaid", "paid", "cash_on_pickup", "refunded"):
            pay_filter = "all"
        from_raw = request.args.get("from", "").strip()
        to_raw = request.args.get("to", "").strip()
        from_day = ""
        to_day = ""
        if from_raw:
            parsed, ok = parse_iso_day(from_raw)
            if ok:
                from_day = parsed
        if to_raw:
            parsed, ok = parse_iso_day(to_raw)
            if ok:
                to_day = parsed

        # Summary counts across all online orders (ignores active filters)
        count_rows = con.execute(
            "SELECT order_status, COUNT(*) AS cnt FROM bills "
            "WHERE order_source = 'online' GROUP BY order_status"
        ).fetchall()
        status_counts = {k: 0 for k in ("new", "accepted", "preparing", "ready", "out_for_delivery", "delivered", "cancelled")}
        for cr in count_rows:
            if cr["order_status"] in status_counts:
                status_counts[cr["order_status"]] = int(cr["cnt"])

        where = ["b.order_source = 'online'"]
        params: list = []
        if status_filter != "all":
            where.append("b.order_status = ?")
            params.append(status_filter)
        if fulfill_filter != "all":
            where.append("b.fulfillment_type = ?")
            params.append(fulfill_filter)
        if pay_filter != "all":
            where.append("b.payment_status = ?")
            params.append(pay_filter)
        if from_day:
            where.append("b.day >= ?")
            params.append(from_day)
        if to_day:
            where.append("b.day <= ?")
            params.append(to_day)

        where_sql = " AND ".join(where)
        rows = con.execute(
            f"""SELECT b.*, c.phone AS customer_phone, c.email AS customer_email,
                       COALESCE(r.display_name, r.username) AS rider_name,
                       COALESCE(SUM(bi.qty), 0) AS item_count
                FROM bills b
                LEFT JOIN customers c ON c.id = b.customer_id
                LEFT JOIN users r ON r.id = b.rider_id
                LEFT JOIN bill_items bi ON bi.bill_id = b.id
                WHERE {where_sql}
                GROUP BY b.id
                ORDER BY
                    CASE b.order_status
                        WHEN 'new' THEN 1
                        WHEN 'accepted' THEN 2
                        WHEN 'preparing' THEN 3
                        WHEN 'ready' THEN 4
                        WHEN 'out_for_delivery' THEN 5
                        WHEN 'delivered' THEN 6
                        ELSE 7
                    END ASC,
                    b.id DESC
                LIMIT 200""",
            params,
        ).fetchall()

        riders = [
            dict(rr)
            for rr in con.execute(
                "SELECT id, username, COALESCE(display_name, username) AS display_name, phone "
                "FROM users WHERE role='rider' AND is_active=1 ORDER BY display_name ASC"
            ).fetchall()
        ]
        orders = []
        has_any_delivery_coords = False
        for r in rows:
            d = dict(r)
            if d.get("fulfillment_type") == "pickup":
                d["allowed_next"] = tuple(
                    s for s in ORDER_STATUS_TRANSITIONS.get(d["order_status"], ()) if s != "out_for_delivery"
                )
            else:
                d["allowed_next"] = ORDER_STATUS_TRANSITIONS.get(d["order_status"], ())
            if d.get("delivery_lat") is not None or d.get("rider_last_lat") is not None:
                has_any_delivery_coords = True
            d["is_bulk"] = int(d["item_count"]) >= bulk_min
            row_items = con.execute(
                "SELECT product_name, qty, line_subtotal FROM bill_items WHERE bill_id=? ORDER BY id ASC",
                (d["id"],),
            ).fetchall()
            d["whatsapp_url"] = build_whatsapp_share_url(
                d, row_items, application.config["BAKERY_NAME"], d.get("delivery_phone") or d.get("customer_phone")
            )
            orders.append(d)

        if has_any_delivery_coords or (settings.get("bakery_lat") is not None and settings.get("bakery_lng") is not None):
            g.allow_map_csp = True

        return render_template(
            "admin_orders.html",
            orders=orders,
            riders=riders,
            status_counts=status_counts,
            status_filter=status_filter,
            fulfill_filter=fulfill_filter,
            pay_filter=pay_filter,
            from_day=from_day,
            to_day=to_day,
            bulk_min_items=bulk_min,
            transitions=ORDER_STATUS_TRANSITIONS,
            bakery_location={
                "lat": settings.get("bakery_lat"),
                "lng": settings.get("bakery_lng"),
                "label": settings.get("bakery_address_label") or application.config["BAKERY_NAME"],
            },
        )

    @application.post("/admin/orders/<int:bill_id>/assign-rider")
    @owner_required
    def assign_order_rider(bill_id: int):
        con = get_db()
        return_to = safe_next_url(request.form.get("next"), url_for("admin_orders"))
        raw_rider = request.form.get("rider_id", "").strip()
        with transaction(con):
            bill = con.execute(
                "SELECT id, order_source, fulfillment_type, status, order_status FROM bills WHERE id=?",
                (bill_id,),
            ).fetchone()
            if bill is None:
                abort(404, description="Order not found.")
            if bill["order_source"] != "online" or bill["fulfillment_type"] != "delivery":
                flash("Only online delivery orders can be assigned to a rider.", "error")
                return redirect(return_to)
            if bill["status"] != "active" or bill["order_status"] in ("delivered", "cancelled"):
                flash("Cannot change rider on a completed or cancelled order.", "error")
                return redirect(return_to)
            if not raw_rider:
                con.execute("UPDATE bills SET rider_id=NULL, tracking_active=0 WHERE id=?", (bill_id,))
                flash(f"Rider unassigned from Order #{bill_id}.", "info")
                return redirect(return_to)
            try:
                rider_id = int(raw_rider)
            except ValueError:
                flash("Invalid rider selected.", "error")
                return redirect(return_to)
            rider = con.execute(
                "SELECT id, COALESCE(display_name, username) AS display_name FROM users "
                "WHERE id=? AND role='rider' AND is_active=1",
                (rider_id,),
            ).fetchone()
            if rider is None:
                flash("Selected delivery rider was not found or is inactive.", "error")
                return redirect(return_to)
            con.execute("UPDATE bills SET rider_id=? WHERE id=?", (rider_id, bill_id))
            flash(f"Assigned {rider['display_name']} to Order #{bill_id}.", "success")
        return redirect(return_to)

    @application.post("/admin/orders/<int:bill_id>/status")
    @owner_required
    def update_online_order_status(bill_id: int):
        con = get_db()
        new_status = request.form.get("new_status", "").strip().lower()
        reason = request.form.get("reason", "").strip()[:200]
        return_to = safe_next_url(request.form.get("next"), url_for("admin_orders"))

        if new_status not in ORDER_STATUS_TRANSITIONS:
            flash("Invalid order status selected.", "error")
            return redirect(return_to)

        now_iso = now_ist().isoformat(timespec="seconds")
        restored_items = 0
        was_paid_on_cancel = False

        with transaction(con):
            bill = con.execute(
                "SELECT id, order_source, order_status, status, payment_status, total, "
                "is_bulk_request, approval_status, stock_deducted "
                "FROM bills WHERE id=?",
                (bill_id,),
            ).fetchone()
            if bill is None:
                abort(404, description="Order not found.")
            if bill["order_source"] != "online":
                flash(f"Bill #{bill_id} is an in-store bill, not an online order.", "error")
                return redirect(return_to)
            if bill["is_bulk_request"] and bill["approval_status"] != "approved" and new_status != "cancelled":
                flash(f"Accept bulk order #{bill_id} first before changing its preparation status.", "error")
                return redirect(return_to)

            current_status = bill["order_status"]
            allowed = ORDER_STATUS_TRANSITIONS.get(current_status, ())
            if new_status not in allowed:
                flash(
                    f"Order #{bill_id} cannot move from "
                    f"{ORDER_STATUS_LABELS.get(current_status, current_status)} to "
                    f"{ORDER_STATUS_LABELS.get(new_status, new_status)}.",
                    "error",
                )
                return redirect(return_to)

            if new_status == "cancelled":
                was_paid_on_cancel = bill["payment_status"] == "paid"
                refund_due = float(bill["total"]) if was_paid_on_cancel else 0.0
                refund_st = "pending" if was_paid_on_cancel else "none"
                will_restore = bool(bill["stock_deducted"])
                cur = con.execute(
                    """UPDATE bills
                       SET status='voided', order_status='cancelled',
                           voided_at=?, void_reason=?, cancelled_by='owner',
                           refund_due_amount=?, refund_status=?,
                           tracking_active=0, stock_deducted=0
                       WHERE id=? AND status='active' AND order_status != 'cancelled'""",
                    (now_iso, reason or "Cancelled by owner", refund_due, refund_st, bill_id),
                )
                if cur.rowcount != 1:
                    flash(f"Order #{bill_id} is already cancelled.", "info")
                    return redirect(return_to)
                if will_restore:
                    items = con.execute(
                        "SELECT product_id, qty FROM bill_items WHERE bill_id=?", (bill_id,)
                    ).fetchall()
                    for item in items:
                        if item["product_id"] is not None:
                            prev = con.execute(
                                "SELECT name, stock FROM products WHERE id=?", (item["product_id"],)
                            ).fetchone()
                            if prev is not None:
                                con.execute(
                                    "UPDATE products SET stock = stock + ? WHERE id = ?",
                                    (item["qty"], item["product_id"]),
                                )
                                restored_items += int(item["qty"])
                                if int(prev["stock"]) == 0 and int(item["qty"]) > 0:
                                    notify_restocked_product(con, int(item["product_id"]), prev["name"])
                con.execute("DELETE FROM offer_redemptions WHERE bill_id=?", (bill_id,))
            else:
                if new_status == "out_for_delivery":
                    cur = con.execute(
                        "UPDATE bills SET order_status=?, tracking_active=1, "
                        "delivery_started_at=COALESCE(delivery_started_at, ?) "
                        "WHERE id=? AND order_status=? AND status='active'",
                        (new_status, now_iso, bill_id, current_status),
                    )
                elif new_status == "delivered":
                    cur = con.execute(
                        "UPDATE bills SET order_status=?, tracking_active=0, delivered_at=? "
                        "WHERE id=? AND order_status=? AND status='active'",
                        (new_status, now_iso, bill_id, current_status),
                    )
                else:
                    cur = con.execute(
                        "UPDATE bills SET order_status=? "
                        "WHERE id=? AND order_status=? AND status='active'",
                        (new_status, bill_id, current_status),
                    )
                if cur.rowcount != 1:
                    flash(f"Order #{bill_id} status changed already — please refresh.", "info")
                    return redirect(return_to)

        if new_status == "cancelled":
            msg = (
                f"Order #{bill_id} cancelled. Restored {restored_items} item"
                f"{'s' if restored_items != 1 else ''} to stock and excluded from reports."
            )
            if was_paid_on_cancel:
                msg += " Payment was received earlier — handle refund manually if needed."
            flash(msg, "success")
        else:
            flash(
                f"Order #{bill_id} marked as {ORDER_STATUS_LABELS[new_status]}.",
                "success",
            )
        return redirect(return_to)

    @application.post("/admin/orders/<int:bill_id>/refund-done")
    @owner_required
    def mark_order_refund_done(bill_id: int):
        con = get_db()
        return_to = safe_next_url(request.form.get("next"), url_for("admin_orders"))
        now_iso = now_ist().isoformat(timespec="seconds")
        with transaction(con):
            bill = con.execute(
                "SELECT id, order_source, refund_status, refund_due_amount FROM bills WHERE id=?",
                (bill_id,),
            ).fetchone()
            if bill is None:
                abort(404, description="Order not found.")
            if bill["order_source"] != "online":
                flash("Only online orders have online refund tracking.", "error")
                return redirect(return_to)
            cur = con.execute(
                """UPDATE bills
                   SET refund_status='completed', payment_status='refunded', refund_completed_at=?
                   WHERE id=? AND order_source='online' AND refund_status='pending'""",
                (now_iso, bill_id),
            )
        if cur.rowcount == 1:
            flash(
                f"Refund of {format_inr(bill['refund_due_amount'])} marked completed for Order #{bill_id}.",
                "success",
            )
        else:
            flash(f"Order #{bill_id} does not have a pending refund.", "info")
        return redirect(return_to)

    @application.post("/admin/orders/<int:bill_id>/mark-paid")
    @owner_required
    def mark_cash_order_paid(bill_id: int):
        con = get_db()
        return_to = safe_next_url(request.form.get("next"), url_for("admin_orders"))
        now_iso = now_ist().isoformat(timespec="seconds")

        with transaction(con):
            bill = con.execute(
                "SELECT id, order_source, status, order_status, payment_method, payment_status, "
                "is_bulk_request, approval_status "
                "FROM bills WHERE id=?",
                (bill_id,),
            ).fetchone()
            if bill is None:
                abort(404, description="Order not found.")
            if bill["status"] != "active" or bill["order_status"] == "cancelled":
                flash(f"Order #{bill_id} is cancelled and cannot be marked paid.", "error")
                return redirect(return_to)
            if bill["is_bulk_request"] and bill["approval_status"] != "approved":
                flash(f"Bulk order #{bill_id} must be accepted before payment.", "error")
                return redirect(return_to)
            if bill["payment_method"] != "cash_on_pickup":
                flash(
                    "Only cash-on-pickup orders can be marked paid manually. "
                    "Razorpay payments are marked paid only after server signature verification.",
                    "error",
                )
                return redirect(return_to)
            if bill["payment_status"] == "paid":
                flash(f"Order #{bill_id} is already marked paid.", "info")
                return redirect(return_to)
            con.execute(
                "UPDATE bills SET payment_status='paid', paid_at=? "
                "WHERE id=? AND payment_method='cash_on_pickup' AND payment_status!='paid'",
                (now_iso, bill_id),
            )

        flash(f"Order #{bill_id} marked as paid (cash received).", "success")
        return redirect(return_to)

    @application.post("/admin/orders/<int:bill_id>/email")
    @owner_required
    def email_customer_bill(bill_id: int):
        con = get_db()
        return_to = safe_next_url(request.form.get("next"), url_for("view_bill", bill_id=bill_id))
        bill = con.execute(
            """SELECT b.id, b.day, b.customer_id, b.customer_name, b.subtotal,
                      b.discount_type, b.discount_value, b.discount_amount,
                      b.taxable_amount, b.tax_percent, b.tax_amount, b.total,
                      b.status, b.order_source, b.fulfillment_type,
                      b.order_status, b.payment_method, b.payment_status,
                      b.delivery_address, b.delivery_phone, b.order_notes,
                      b.razorpay_payment_id, b.paid_at, b.offer_saving,
                      b.is_preorder, b.scheduled_for,
                      b.refund_due_amount, b.refund_status,
                      b.platform_fee, b.delivery_fee,
                      b.created_at,
                      c.email AS customer_email
               FROM bills b
               LEFT JOIN customers c ON c.id = b.customer_id
               WHERE b.id = ?""",
            (bill_id,),
        ).fetchone()
        if bill is None:
            abort(404, description="Bill not found.")

        raw_email = (request.form.get("recipient_email") or bill["customer_email"] or "").strip()
        recipient, email_ok = parse_email(raw_email)
        if not recipient or not email_ok:
            flash("Enter a valid customer email address before sending.", "error")
            return redirect(return_to)

        # Explicitly omit unit_cost / line_cost from emailed receipt!
        items = con.execute(
            """SELECT product_name, qty, unit_price, line_subtotal,
                      offer_name, offer_saving, combo_name
               FROM bill_items
               WHERE bill_id = ?
               ORDER BY id ASC""",
            (bill_id,),
        ).fetchall()

        bakery_name = application.config["BAKERY_NAME"]
        bakery_caption = application.config["BAKERY_CAPTION"]
        subject = f"{bakery_name} — Your Bill #{bill_id} ({format_inr(bill['total'])})"
        text_body = build_plain_text_receipt(bill, items, bakery_name, bakery_caption)
        html_body = render_template(
            "customer_bill_download.html",
            bill=bill,
            items=items,
            item_count=sum(i["qty"] for i in items),
        )

        ok, info = mailer.send_email(recipient, subject, text_body, html_body=html_body)
        now_iso = now_ist().isoformat(timespec="seconds")
        with transaction(con):
            if ok:
                con.execute(
                    "UPDATE bills SET emailed_at=?, email_error=NULL WHERE id=?",
                    (now_iso, bill_id),
                )
            else:
                con.execute(
                    "UPDATE bills SET email_error=? WHERE id=?",
                    (str(info)[:250], bill_id),
                )

        if ok:
            flash(f"Bill #{bill_id} emailed to {recipient}.", "success")
        else:
            flash(f"Could not send email: {info}", "error")
        return redirect(return_to)

    @application.route("/bills/<int:bill_id>")
    @owner_required
    def view_bill(bill_id: int):
        con = get_db()
        settings = get_settings(con)
        bill = con.execute(
            """SELECT b.*, c.phone AS customer_phone, c.email AS customer_email
               FROM bills b
               LEFT JOIN customers c ON c.id = b.customer_id
               WHERE b.id=?""",
            (bill_id,),
        ).fetchone()
        if bill is None:
            abort(404, description="Bill not found.")
        items = con.execute(
            "SELECT * FROM bill_items WHERE bill_id=? ORDER BY id ASC", (bill_id,)
        ).fetchall()
        item_count = sum(i["qty"] for i in items)
        is_bulk = item_count >= int(settings["bulk_min_items"])
        celebrate = session.pop("celebrate_bill_id", None) == bill_id
        allowed_next = (
            ORDER_STATUS_TRANSITIONS.get(bill["order_status"], ())
            if bill["order_source"] == "online"
            else ()
        )
        share_phone = bill["delivery_phone"] or bill["customer_phone"]
        whatsapp_url = build_whatsapp_share_url(
            bill, items, application.config["BAKERY_NAME"], share_phone
        )
        return render_template(
            "bill_print.html",
            bill=bill,
            items=items,
            item_count=item_count,
            is_bulk=is_bulk,
            celebrate=celebrate,
            allowed_next=allowed_next,
            whatsapp_url=whatsapp_url,
            smtp_ready=mailer.is_smtp_configured(),
        )

    @application.route("/customers", methods=["GET", "POST"])
    @owner_required
    def customers():
        con = get_db()
        settings = get_settings(con)
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            phone, phone_ok = parse_phone(request.form.get("phone"))
            if not name:
                flash("Enter a customer name.", "error")
            elif not phone_ok:
                flash("Enter a valid phone number (7–15 digits) or leave it blank.", "error")
            else:
                try:
                    with transaction(con):
                        con.execute(
                            "INSERT INTO customers(name, phone, created_at) VALUES(?,?,?)",
                            (name, phone, now_ist().isoformat(timespec="seconds")),
                        )
                    flash(f"Added customer {name}.", "success")
                except sqlite3.IntegrityError:
                    flash(f"Phone number {phone} is already registered to another customer.", "error")
            return redirect(url_for("customers"))

        q = request.args.get("q", "").strip().lower()
        cat_filter = request.args.get("category", "all").strip() or "all"
        raw_customers = con.execute(
            "SELECT id FROM customers ORDER BY name COLLATE NOCASE"
        ).fetchall()

        enriched = []
        counts = {"Star": 0, "Regular": 0, "Normal": 0}
        for row in raw_customers:
            summary = get_customer_summary(con, row["id"], settings)
            if not summary:
                continue
            counts[summary["category"]] += 1
            if q and q not in summary["name"].lower() and q not in (summary["phone"] or "").lower():
                continue
            if cat_filter in ("Star", "Regular", "Normal") and summary["category"] != cat_filter:
                continue
            enriched.append(summary)

        # Sort Star first, then Regular, then Normal, then by name
        tier_rank = {"Star": 0, "Regular": 1, "Normal": 2}
        enriched.sort(key=lambda c: (tier_rank.get(c["category"], 9), -c["window_spent"], c["name"].lower()))

        return render_template(
            "customers.html",
            customers=enriched,
            counts=counts,
            settings=settings,
            q=request.args.get("q", "").strip(),
            cat_filter=cat_filter,
        )

    @application.route("/customers/<int:cid>")
    @owner_required
    def customer_detail(cid: int):
        con = get_db()
        settings = get_settings(con)
        customer = get_customer_summary(con, cid, settings)
        if customer is None:
            abort(404, description="Customer not found.")

        bulk_min = int(settings["bulk_min_items"])
        from_day = ""
        to_day = ""
        if request.args.get("from", "").strip():
            d, ok = parse_iso_day(request.args.get("from"))
            if ok:
                from_day = d
        if request.args.get("to", "").strip():
            d, ok = parse_iso_day(request.args.get("to"))
            if ok:
                to_day = d
        if from_day and to_day and from_day > to_day:
            from_day, to_day = to_day, from_day

        order_type = request.args.get("type", "all").strip().lower() or "all"
        if order_type not in ("all", "bulk", "regular"):
            order_type = "all"

        where_clauses = ["b.customer_id = ?"]
        where_params: list = [cid]
        if from_day:
            where_clauses.append("b.day >= ?")
            where_params.append(from_day)
        if to_day:
            where_clauses.append("b.day <= ?")
            where_params.append(to_day)

        having_sql = ""
        having_params: list = []
        if order_type == "bulk":
            having_sql = "HAVING COALESCE(SUM(bi.qty), 0) >= ?"
            having_params.append(bulk_min)
        elif order_type == "regular":
            having_sql = "HAVING COALESCE(SUM(bi.qty), 0) < ?"
            having_params.append(bulk_min)

        orders = con.execute(
            f"""SELECT b.*, COALESCE(SUM(bi.qty), 0) AS item_count
                FROM bills b
                LEFT JOIN bill_items bi ON bi.bill_id = b.id
                WHERE {' AND '.join(where_clauses)}
                GROUP BY b.id
                {having_sql}
                ORDER BY b.day DESC, b.id DESC""",
            (*where_params, *having_params),
        ).fetchall()

        return render_template(
            "customer_detail.html",
            customer=customer,
            orders=orders,
            settings=settings,
            bulk_min_items=bulk_min,
            from_day=from_day,
            to_day=to_day,
            order_type=order_type,
        )

    @application.route("/customers/<int:cid>/edit", methods=["GET", "POST"])
    @owner_required
    def edit_customer(cid: int):
        con = get_db()
        customer = con.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
        if customer is None:
            abort(404, description="Customer not found.")

        if request.method == "POST":
            name = request.form.get("name", "").strip()
            phone, phone_ok = parse_phone(request.form.get("phone"))
            b_day, b_month, bday_ok = parse_birth_day_month(
                request.form.get("birth_day"), request.form.get("birth_month")
            )
            if not name:
                flash("Enter a customer name.", "error")
            elif not phone_ok:
                flash("Enter a valid phone number (7–15 digits) or leave it blank.", "error")
            elif not bday_ok:
                flash("Choose both a valid birth day and month, or leave both blank (no year stored).", "error")
            else:
                try:
                    with transaction(con):
                        con.execute(
                            "UPDATE customers SET name=?, phone=?, birth_day=?, birth_month=? WHERE id=?",
                            (name, phone, b_day, b_month, cid),
                        )
                    flash(f"Updated customer {name}. Past bills keep their original name snapshot.", "success")
                    return redirect(url_for("customer_detail", cid=cid))
                except sqlite3.IntegrityError:
                    flash(f"Phone number {phone} is already registered to another customer.", "error")
            return render_template(
                "customer_edit.html",
                customer={
                    "id": cid,
                    "name": name,
                    "phone": request.form.get("phone", ""),
                    "birth_day": request.form.get("birth_day", ""),
                    "birth_month": request.form.get("birth_month", ""),
                },
            )

        return render_template("customer_edit.html", customer=customer)

    @application.post("/customers/<int:cid>/subscription")
    @owner_required
    def manage_star_subscription(cid: int):
        con = get_db()
        settings = get_settings(con)
        customer = con.execute("SELECT id, name FROM customers WHERE id=?", (cid,)).fetchone()
        if customer is None:
            abort(404, description="Customer not found.")
        action = request.form.get("action", "activate").strip().lower()
        today = today_ist()
        now_iso = now_ist().isoformat(timespec="seconds")
        if action == "cancel":
            with transaction(con):
                con.execute(
                    "UPDATE star_subscriptions SET status='cancelled' "
                    "WHERE customer_id=? AND status='active'",
                    (cid,),
                )
            flash(f"Star Membership cancelled for {customer['name']}.", "info")
            return redirect(url_for("customer_detail", cid=cid))

        days_raw = request.form.get("days", "").strip()
        price_raw = request.form.get("price", "").strip()
        plan_days = parse_non_negative_int(days_raw) if days_raw else int(settings.get("star_plan_days", 365))
        plan_price = parse_non_negative_decimal(price_raw) if price_raw else to_money(settings.get("star_plan_price", 499.0))
        if plan_days is None or plan_days < 1 or plan_days > 1825:
            flash("Subscription duration must be between 1 and 1825 days.", "error")
            return redirect(url_for("customer_detail", cid=cid))
        if plan_price is None or plan_price < ZERO:
            flash("Subscription price must be 0 or more.", "error")
            return redirect(url_for("customer_detail", cid=cid))

        with transaction(con):
            existing = get_active_star_subscription(con, cid, today.isoformat())
            if existing:
                try:
                    start_dt = date.fromisoformat(existing["end_date"]) + timedelta(days=1)
                except ValueError:
                    start_dt = today
                end_dt = start_dt + timedelta(days=plan_days - 1)
                con.execute(
                    "UPDATE star_subscriptions SET end_date=?, price=price+? WHERE id=?",
                    (end_dt.isoformat(), float(to_money(plan_price)), existing["id"]),
                )
                msg = f"Extended Star Membership for {customer['name']} until {end_dt.isoformat()}."
            else:
                end_dt = today + timedelta(days=plan_days - 1)
                con.execute(
                    """INSERT INTO star_subscriptions(
                           customer_id, plan_name, price, start_date, end_date,
                           status, payment_method, created_at
                       ) VALUES(?, 'Annual Star Membership', ?, ?, ?, 'active', 'in_store', ?)""",
                    (cid, float(to_money(plan_price)), today.isoformat(), end_dt.isoformat(), now_iso),
                )
                msg = f"Activated Star Membership for {customer['name']} until {end_dt.isoformat()}."
        flash(msg, "success")
        return redirect(url_for("customer_detail", cid=cid))

    @application.post("/customers/<int:cid>/delete")
    @owner_required
    def delete_customer(cid: int):
        con = get_db()
        customer = con.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
        if customer is None:
            abort(404, description="Customer not found.")
        with transaction(con):
            con.execute("DELETE FROM customers WHERE id=?", (cid,))
        flash(
            f"Deleted customer {customer['name']}. Past bills stay unchanged.",
            "success",
        )
        return redirect(url_for("customers"))

    @application.route("/settings", methods=["GET", "POST"])
    @owner_required
    def settings_page():
        con = get_db()
        g.allow_map_csp = True
        current = get_settings(con)
        if request.method == "POST":
            form_kind = request.form.get("form_kind", "loyalty").strip()

            if form_kind == "bakery_location":
                blat, blng, b_ok = parse_lat_lng(
                    request.form.get("bakery_lat"), request.form.get("bakery_lng")
                )
                blabel = request.form.get("bakery_address_label", "").strip()[:240]
                if not b_ok:
                    flash("Enter both a valid latitude (-90 to 90) and longitude (-180 to 180).", "error")
                    return redirect(url_for("settings_page"))
                with transaction(con):
                    con.execute(
                        "UPDATE settings SET bakery_lat=?, bakery_lng=?, bakery_address_label=?, updated_at=? WHERE id=1",
                        (blat, blng, blabel or None, now_ist().isoformat(timespec="seconds")),
                    )
                flash(
                    "Bakery location saved for delivery maps." if blat is not None else "Bakery map pin cleared.",
                    "success",
                )
                return redirect(url_for("settings_page"))

            if form_kind == "theme":
                theme_mode = request.form.get("theme_mode", "auto").strip().lower()
                allowed_modes = {"auto", "off"} | {
                    k for k, m in FESTIVAL_META.items() if m["built"]
                }
                if theme_mode not in allowed_modes:
                    flash("Please choose Auto, Off, or an available festival theme.", "error")
                    return redirect(url_for("settings_page"))
                anim_on = 1 if request.form.get("animations_enabled") == "1" else 0
                with transaction(con):
                    con.execute(
                        "UPDATE settings SET theme_mode=?, animations_enabled=?, updated_at=? WHERE id=1",
                        (theme_mode, anim_on, now_ist().isoformat(timespec="seconds")),
                    )
                flash("Festive theme settings updated.", "success")
                return redirect(url_for("settings_page"))

            if form_kind == "dates":
                rows = con.execute("SELECT id, name, year FROM festival_dates").fetchall()
                updates = []
                for row in rows:
                    s_raw = request.form.get(f"start_{row['id']}", "").strip()
                    e_raw = request.form.get(f"end_{row['id']}", "").strip()
                    s_iso, s_ok = parse_iso_day(s_raw)
                    e_iso, e_ok = parse_iso_day(e_raw)
                    if not s_raw or not e_raw or not s_ok or not e_ok:
                        flash(f"{row['name']} ({row['year']}): enter valid start and end dates.", "error")
                        return redirect(url_for("settings_page"))
                    if s_iso > e_iso:
                        flash(f"{row['name']} ({row['year']}): start date cannot be after end date.", "error")
                        return redirect(url_for("settings_page"))
                    updates.append((s_iso, e_iso, row["id"]))
                with transaction(con):
                    for s_iso, e_iso, fid in updates:
                        con.execute(
                            "UPDATE festival_dates SET start_date=?, end_date=? WHERE id=?",
                            (s_iso, e_iso, fid),
                        )
                flash("Festival dates saved.", "success")
                return redirect(url_for("settings_page"))

            window_days = parse_non_negative_int(request.form.get("category_window_days"))
            star_orders = parse_non_negative_int(request.form.get("star_min_orders"))
            star_spend = parse_non_negative_decimal(request.form.get("star_min_spend"))
            reg_orders = parse_non_negative_int(request.form.get("regular_min_orders"))
            bulk_items = parse_non_negative_int(request.form.get("bulk_min_items"))
            allow_stack = 1 if request.form.get("allow_offer_stacking") == "1" else 0
            star_plan_price_raw = request.form.get("star_plan_price", "").strip()
            star_plan_days_raw = request.form.get("star_plan_days", "").strip()
            star_plan_price = (
                parse_non_negative_decimal(star_plan_price_raw)
                if star_plan_price_raw
                else to_money(current.get("star_plan_price", 499.0))
            )
            star_plan_days = (
                parse_non_negative_int(star_plan_days_raw)
                if star_plan_days_raw
                else int(current.get("star_plan_days", 365))
            )
            preorder_notice_raw = request.form.get("preorder_notice_hours", "").strip()
            preorder_notice_hours = (
                parse_non_negative_int(preorder_notice_raw)
                if preorder_notice_raw
                else int(current.get("preorder_notice_hours", 24))
            )
            platform_fee_raw = request.form.get("platform_fee", "").strip()
            delivery_fee_raw = request.form.get("delivery_fee", "").strip()
            free_deliv_raw = request.form.get("free_delivery_min", "").strip()
            platform_fee_val = (
                parse_non_negative_decimal(platform_fee_raw)
                if platform_fee_raw
                else to_money(current.get("platform_fee", 5.0))
            )
            delivery_fee_val = (
                parse_non_negative_decimal(delivery_fee_raw)
                if delivery_fee_raw
                else to_money(current.get("delivery_fee", 30.0))
            )
            free_deliv_val = (
                parse_non_negative_decimal(free_deliv_raw)
                if free_deliv_raw
                else to_money(current.get("free_delivery_min", 499.0))
            )

            if window_days is None or not (1 <= window_days <= 365):
                flash("Category window must be between 1 and 365 days.", "error")
            elif star_orders is None or star_orders < 1:
                flash("Star minimum orders must be a whole number of 1 or more.", "error")
            elif star_spend is None or star_spend < ZERO:
                flash("Star minimum spend must be a valid amount of 0 or more.", "error")
            elif reg_orders is None or reg_orders < 1:
                flash("Regular minimum orders must be a whole number of 1 or more.", "error")
            elif reg_orders >= star_orders:
                flash("Regular minimum orders must be less than Star minimum orders.", "error")
            elif bulk_items is None or bulk_items < 1:
                flash("Bulk order minimum items must be a whole number of 1 or more.", "error")
            elif star_plan_price is None or star_plan_price < ZERO:
                flash("Star subscription price must be 0 or more.", "error")
            elif star_plan_days is None or not (1 <= star_plan_days <= 1825):
                flash("Star subscription duration must be between 1 and 1825 days.", "error")
            elif preorder_notice_hours is None or not (0 <= preorder_notice_hours <= 720):
                flash("Pre-order minimum notice must be between 0 and 720 hours.", "error")
            elif platform_fee_val is None or platform_fee_val < ZERO:
                flash("Platform fee must be 0 or more.", "error")
            elif delivery_fee_val is None or delivery_fee_val < ZERO:
                flash("Delivery fee must be 0 or more.", "error")
            elif free_deliv_val is None or free_deliv_val < ZERO:
                flash("Free delivery minimum amount must be 0 or more.", "error")
            else:
                with transaction(con):
                    con.execute(
                        """UPDATE settings
                           SET category_window_days=?, star_min_orders=?, star_min_spend=?,
                               regular_min_orders=?, bulk_min_items=?, allow_offer_stacking=?,
                               star_plan_price=?, star_plan_days=?, preorder_notice_hours=?,
                               platform_fee=?, delivery_fee=?, free_delivery_min=?,
                               updated_at=?
                           WHERE id=1""",
                        (
                            window_days,
                            star_orders,
                            float(to_money(star_spend)),
                            reg_orders,
                            bulk_items,
                            allow_stack,
                            float(to_money(star_plan_price)),
                            star_plan_days,
                            preorder_notice_hours,
                            float(to_money(platform_fee_val)),
                            float(to_money(delivery_fee_val)),
                            float(to_money(free_deliv_val)),
                            now_ist().isoformat(timespec="seconds"),
                        ),
                    )
                flash(
                    "Settings saved. Customer categories, badges, bulk/regular labels, and offer stacking updated.",
                    "success",
                )
                return redirect(url_for("settings_page"))

        festival_rows = con.execute(
            "SELECT * FROM festival_dates ORDER BY year ASC, start_date ASC"
        ).fetchall()
        return render_template(
            "settings.html",
            settings=current,
            festival_dates=festival_rows,
            festival_meta=FESTIVAL_META,
        )

    # ── Delivery Riders (Owner-managed accounts) ─────────────────────────
    @application.route("/admin/riders", methods=["GET", "POST"])
    @owner_required
    def admin_riders():
        con = get_db()
        if request.method == "POST":
            display_name = request.form.get("display_name", "").strip()[:80]
            username = request.form.get("username", "").strip().lower()[:60]
            phone_raw = request.form.get("phone", "").strip()
            password = request.form.get("password", "")
            phone_val, phone_ok = parse_phone(phone_raw)
            if not display_name or len(display_name) < 2:
                flash("Enter the rider's name (at least 2 characters).", "error")
            elif not re.fullmatch(r"[a-z0-9._-]{3,40}", username):
                flash("Username must be 3–40 characters (letters, numbers, dot, dash, or underscore).", "error")
            elif phone_raw and not phone_ok:
                flash("Enter a valid phone number (7–15 digits) or leave blank.", "error")
            elif len(password) < 6:
                flash("Temporary password must be at least 6 characters.", "error")
            elif con.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                flash(f"Username '{username}' is already taken.", "error")
            else:
                now_iso = now_ist().isoformat(timespec="seconds")
                with transaction(con):
                    con.execute(
                        """INSERT INTO users(username, password_hash, role, display_name, phone, is_active, created_at)
                           VALUES(?, ?, 'rider', ?, ?, 1, ?)""",
                        (username, generate_password_hash(password), display_name, phone_val, now_iso),
                    )
                flash(f"Delivery rider '{display_name}' ({username}) created.", "success")
                return redirect(url_for("admin_riders"))

        riders = [
            dict(r)
            for r in con.execute(
                """SELECT u.id, u.username, u.display_name, u.phone, u.is_active, u.created_at,
                          SUM(CASE WHEN b.order_status = 'out_for_delivery' AND b.status = 'active' THEN 1 ELSE 0 END) AS active_deliveries,
                          SUM(CASE WHEN b.order_status = 'delivered' AND b.status = 'active' THEN 1 ELSE 0 END) AS completed_deliveries
                   FROM users u
                   LEFT JOIN bills b ON b.rider_id = u.id
                   WHERE u.role = 'rider'
                   GROUP BY u.id
                   ORDER BY u.is_active DESC, u.id DESC"""
            ).fetchall()
        ]
        return render_template("admin_riders.html", riders=riders)

    @application.post("/admin/riders/<int:rider_id>/toggle")
    @owner_required
    def toggle_rider_active(rider_id: int):
        con = get_db()
        with transaction(con):
            row = con.execute(
                "SELECT id, display_name, username, is_active FROM users WHERE id=? AND role='rider'",
                (rider_id,),
            ).fetchone()
            if row is None:
                abort(404, description="Rider not found.")
            new_state = 0 if row["is_active"] else 1
            con.execute("UPDATE users SET is_active=? WHERE id=?", (new_state, rider_id))
            if new_state == 0:
                con.execute(
                    "UPDATE bills SET tracking_active=0 WHERE rider_id=? AND order_status != 'delivered'",
                    (rider_id,),
                )
        flash(
            f"Rider '{row['display_name'] or row['username']}' {'activated' if new_state else 'deactivated'}.",
            "success",
        )
        return redirect(url_for("admin_riders"))

    @application.post("/admin/riders/<int:rider_id>/reset-password")
    @owner_required
    def reset_rider_password(rider_id: int):
        con = get_db()
        new_pw = request.form.get("new_password", "")
        if len(new_pw) < 6:
            flash("New password must be at least 6 characters.", "error")
            return redirect(url_for("admin_riders"))
        with transaction(con):
            row = con.execute(
                "SELECT id, display_name, username FROM users WHERE id=? AND role='rider'",
                (rider_id,),
            ).fetchone()
            if row is None:
                abort(404, description="Rider not found.")
            con.execute(
                "UPDATE users SET password_hash=? WHERE id=?",
                (generate_password_hash(new_pw), rider_id),
            )
        flash(f"Password updated for rider '{row['display_name'] or row['username']}'.", "success")
        return redirect(url_for("admin_riders"))

    # ── Delivery Rider Dashboard & Live Location APIs ────────────────────
    @application.route("/rider")
    @rider_required
    def rider_dashboard():
        con = get_db()
        g.allow_map_csp = True
        rid = g.user["id"]
        settings = get_settings(con)
        rows = con.execute(
            """SELECT b.id, b.day, b.created_at, b.customer_name, b.delivery_phone,
                      b.delivery_address, b.delivery_lat, b.delivery_lng, b.order_notes,
                      b.order_status, b.tracking_active, b.total, b.payment_status,
                      b.picked_up_at, b.delivery_started_at, b.delivered_at,
                      b.rider_last_lat, b.rider_last_lng, b.rider_last_updated_at,
                      COALESCE(SUM(bi.qty), 0) AS item_count
               FROM bills b
               LEFT JOIN bill_items bi ON bi.bill_id = b.id
               WHERE b.rider_id = ? AND b.order_source = 'online'
                 AND b.fulfillment_type = 'delivery' AND b.status = 'active'
                 AND b.order_status IN ('accepted', 'preparing', 'ready', 'out_for_delivery', 'delivered')
               GROUP BY b.id
               ORDER BY
                 CASE b.order_status
                   WHEN 'out_for_delivery' THEN 1
                   WHEN 'ready' THEN 2
                   WHEN 'preparing' THEN 3
                   WHEN 'accepted' THEN 4
                   ELSE 5
                 END ASC,
                 b.id DESC
               LIMIT 40""",
            (rid,),
        ).fetchall()
        active_orders = [dict(r) for r in rows if r["order_status"] != "delivered"]
        completed_orders = [dict(r) for r in rows if r["order_status"] == "delivered"][:10]
        return render_template(
            "rider_dashboard.html",
            active_orders=active_orders,
            completed_orders=completed_orders,
            rider_name=g.user["display_name"] or g.user["username"],
            bakery_location={
                "lat": settings.get("bakery_lat"),
                "lng": settings.get("bakery_lng"),
                "label": settings.get("bakery_address_label") or application.config["BAKERY_NAME"],
            },
        )

    @application.post("/rider/orders/<int:bill_id>/pickup")
    @rider_required
    def rider_mark_picked_up(bill_id: int):
        con = get_db()
        rid = g.user["id"]
        now_iso = now_ist_iso()
        with transaction(con):
            bill = con.execute(
                "SELECT id, rider_id, status, order_status, fulfillment_type, picked_up_at FROM bills WHERE id=?",
                (bill_id,),
            ).fetchone()
            if bill is None or bill["rider_id"] != rid:
                abort(403, description="This delivery order is not assigned to you.")
            if bill["status"] != "active" or bill["fulfillment_type"] != "delivery":
                flash("This order is no longer active for delivery.", "error")
                return redirect(url_for("rider_dashboard"))
            if bill["order_status"] not in ("accepted", "preparing", "ready"):
                flash(f"Order #{bill_id} cannot be marked picked up from its current status.", "error")
                return redirect(url_for("rider_dashboard"))
            con.execute(
                """UPDATE bills
                   SET picked_up_at=COALESCE(picked_up_at, ?), tracking_active=0
                   WHERE id=? AND rider_id=? AND status='active'""",
                (now_iso, bill_id, rid),
            )
        flash(f"Order #{bill_id} marked Picked up! Tap 'Out for delivery' when you begin the trip.", "success")
        return redirect(url_for("rider_dashboard"))

    @application.post("/rider/orders/<int:bill_id>/start")
    @rider_required
    def rider_start_delivery(bill_id: int):
        con = get_db()
        rid = g.user["id"]
        now_iso = now_ist_iso()
        with transaction(con):
            bill = con.execute(
                "SELECT id, rider_id, status, order_status, fulfillment_type FROM bills WHERE id=?",
                (bill_id,),
            ).fetchone()
            if bill is None or bill["rider_id"] != rid:
                abort(403, description="This delivery order is not assigned to you.")
            if bill["status"] != "active" or bill["fulfillment_type"] != "delivery":
                flash("This order is no longer active for delivery.", "error")
                return redirect(url_for("rider_dashboard"))
            if bill["order_status"] == "out_for_delivery":
                flash(f"Order #{bill_id} is already out for delivery.", "info")
                return redirect(url_for("rider_dashboard"))
            if bill["order_status"] not in ("accepted", "preparing", "ready"):
                flash(f"Order #{bill_id} cannot start delivery from its current status.", "error")
                return redirect(url_for("rider_dashboard"))
            con.execute(
                """UPDATE bills
                   SET order_status='out_for_delivery', tracking_active=1,
                       picked_up_at=COALESCE(picked_up_at, ?),
                       delivery_started_at=COALESCE(delivery_started_at, ?)
                   WHERE id=? AND rider_id=? AND status='active'""",
                (now_iso, now_iso, bill_id, rid),
            )
        flash(f"Order #{bill_id} is now Out for delivery! Tap 'Share live location' to allow GPS updates.", "success")
        return redirect(url_for("rider_dashboard"))

    @application.post("/rider/orders/<int:bill_id>/deliver")
    @rider_required
    def rider_mark_delivered(bill_id: int):
        con = get_db()
        rid = g.user["id"]
        now_iso = now_ist_iso()
        with transaction(con):
            bill = con.execute(
                "SELECT id, rider_id, status, order_status FROM bills WHERE id=?",
                (bill_id,),
            ).fetchone()
            if bill is None or bill["rider_id"] != rid:
                abort(403, description="This delivery order is not assigned to you.")
            if bill["status"] != "active" or bill["order_status"] != "out_for_delivery":
                flash(f"Order #{bill_id} must be Out for delivery before marking Delivered.", "error")
                return redirect(url_for("rider_dashboard"))
            con.execute(
                """UPDATE bills
                   SET order_status='delivered', tracking_active=0, delivered_at=?
                   WHERE id=? AND rider_id=? AND order_status='out_for_delivery'""",
                (now_iso, bill_id, rid),
            )
        flash(f"Order #{bill_id} marked Delivered! Live location sharing stopped.", "success")
        return redirect(url_for("rider_dashboard"))

    @application.post("/api/rider/orders/<int:bill_id>/location")
    @rider_required
    def rider_update_location(bill_id: int):
        con = get_db()
        rid = g.user["id"]
        payload = request.get_json(silent=True) or {}
        lat_val, lng_val, coords_ok = parse_lat_lng(payload.get("lat"), payload.get("lng"))
        if not coords_ok or lat_val is None or lng_val is None:
            return jsonify({"ok": False, "error": "Invalid latitude or longitude."}), 400
        now_iso = now_ist_iso()
        with transaction(con):
            bill = con.execute(
                "SELECT id, rider_id, status, order_status, tracking_active FROM bills WHERE id=?",
                (bill_id,),
            ).fetchone()
            if bill is None:
                return jsonify({"ok": False, "error": "Order not found."}), 404
            if bill["rider_id"] != rid:
                return jsonify({"ok": False, "error": "Not assigned to this delivery."}), 403
            if bill["status"] != "active" or bill["order_status"] != "out_for_delivery" or not bill["tracking_active"]:
                return jsonify({"ok": False, "error": "Tracking is inactive — delivery not in progress."}), 409
            con.execute(
                """UPDATE bills
                   SET rider_last_lat=?, rider_last_lng=?, rider_last_updated_at=?
                   WHERE id=? AND rider_id=? AND order_status='out_for_delivery' AND status='active'""",
                (lat_val, lng_val, now_iso, bill_id, rid),
            )
        return jsonify({
            "ok": True,
            "bill_id": bill_id,
            "lat": lat_val,
            "lng": lng_val,
            "updated_at": now_iso,
        })

    @application.get("/api/orders/<int:bill_id>/tracking")
    def order_tracking_status(bill_id: int):
        con = get_db()
        user = get_current_user_row(con)
        if user is None:
            return jsonify({"ok": False, "error": "Authentication required."}), 401
        bill = con.execute(
            """SELECT b.id, b.customer_id, b.rider_id, b.status, b.order_source,
                      b.fulfillment_type, b.order_status, b.tracking_active,
                      b.delivery_lat, b.delivery_lng,
                      b.delivery_started_at, b.delivered_at,
                      b.rider_last_lat, b.rider_last_lng, b.rider_last_updated_at,
                      COALESCE(u.display_name, u.username) AS rider_name
               FROM bills b
               LEFT JOIN users u ON u.id = b.rider_id
               WHERE b.id = ?""",
            (bill_id,),
        ).fetchone()
        if bill is None:
            return jsonify({"ok": False, "error": "Order not found."}), 404
        is_allowed = (
            user["role"] == "owner"
            or (user["role"] == "customer" and user["customer_id"] and bill["customer_id"] == user["customer_id"])
            or (user["role"] == "rider" and bill["rider_id"] == user["id"])
        )
        if not is_allowed:
            return jsonify({"ok": False, "error": "Access denied."}), 403
        settings = get_settings(con)
        is_live_active = bool(
            bill["status"] == "active"
            and bill["order_status"] == "out_for_delivery"
            and bill["tracking_active"]
        )
        stale_seconds = None
        location_available = False
        if is_live_active and bill["rider_last_lat"] is not None and bill["rider_last_lng"] is not None and bill["rider_last_updated_at"]:
            try:
                upd_dt = parse_to_ist_datetime(bill["rider_last_updated_at"])
                if upd_dt is not None:
                    stale_seconds = max(0, int((now_ist() - upd_dt).total_seconds()))
                    location_available = stale_seconds <= 45
                else:
                    location_available = False
            except ValueError:
                location_available = False
        return jsonify({
            "ok": True,
            "bill_id": bill["id"],
            "order_status": bill["order_status"],
            "status_label": ORDER_STATUS_LABELS.get(bill["order_status"], bill["order_status"]),
            "tracking_active": is_live_active,
            "location_available": location_available,
            "stale_seconds": stale_seconds,
            "rider_name": bill["rider_name"],
            "rider": {
                "lat": bill["rider_last_lat"] if is_live_active else None,
                "lng": bill["rider_last_lng"] if is_live_active else None,
                "updated_at": bill["rider_last_updated_at"],
            },
            "bakery": {
                "lat": settings.get("bakery_lat"),
                "lng": settings.get("bakery_lng"),
                "label": settings.get("bakery_address_label") or application.config["BAKERY_NAME"],
            },
            "doorstep": {
                "lat": bill["delivery_lat"],
                "lng": bill["delivery_lng"],
            },
            "delivery_started_at": bill["delivery_started_at"],
            "delivered_at": bill["delivered_at"],
        })

    # ── Public Portfolio Demo Mode (Clearly Labelled Simulated Rider) ────
    @application.get("/demo-tracking")
    def demo_tracking():
        con = get_db()
        settings = get_settings(con)
        g.allow_map_csp = True
        b_lat = settings.get("bakery_lat") if settings.get("bakery_lat") is not None else 16.9891
        b_lng = settings.get("bakery_lng") if settings.get("bakery_lng") is not None else 82.2475
        return render_template(
            "demo_tracking.html",
            bakery_lat=b_lat,
            bakery_lng=b_lng,
            animations_enabled=bool(settings.get("animations_enabled", 1)),
        )

    @application.route("/festivals", methods=["GET", "POST"])
    @owner_required
    def festivals_page():
        con = get_db()
        if request.method == "POST":
            action = request.form.get("action", "add").strip()
            if action == "add":
                name = request.form.get("name", "").strip()
                religion = request.form.get("religion", "Other").strip() or "Other"
                s_raw = request.form.get("start_date", "").strip()
                e_raw = request.form.get("end_date", "").strip()
                sugg = request.form.get("special_suggestion", "").strip()
                diet = request.form.get("special_dietary", "standard").strip()
                if diet not in ("standard", "eggless", "egg"):
                    diet = "standard"
                lunar = 1 if request.form.get("may_shift_lunar") == "1" else 0
                solemn = 1 if request.form.get("is_solemn") == "1" else 0
                s_iso, s_ok = parse_iso_day(s_raw)
                e_iso, e_ok = parse_iso_day(e_raw)
                if not name or not s_raw or not e_raw or not s_ok or not e_ok:
                    flash("Enter a festival name and valid start/end dates.", "error")
                elif s_iso > e_iso:
                    flash("Start date cannot be after end date.", "error")
                else:
                    year = int(s_iso[:4])
                    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "custom"
                    try:
                        with transaction(con):
                            con.execute(
                                """INSERT INTO festival_dates(
                                       theme_key, year, name, religion, start_date, end_date,
                                       may_shift_lunar, is_solemn, is_enabled,
                                       special_suggestion, special_dietary
                                   ) VALUES(?,?,?,?,?,?,?,?,1,?,?)""",
                                (slug, year, name, religion, s_iso, e_iso, lunar, solemn, sugg, diet),
                            )
                        flash(f"Added festival '{name}' ({year}).", "success")
                    except sqlite3.IntegrityError:
                        flash(f"A festival entry for '{name}' in {year} already exists.", "error")
            elif action == "toggle":
                fid = parse_non_negative_int(request.form.get("fid"))
                if fid:
                    with transaction(con):
                        con.execute(
                            "UPDATE festival_dates SET is_enabled = CASE WHEN is_enabled=1 THEN 0 ELSE 1 END WHERE id=?",
                            (fid,),
                        )
                    flash("Festival visibility updated.", "success")
            return redirect(url_for("festivals_page"))

        year_filter = request.args.get("year", "all").strip()
        religion_filter = request.args.get("religion", "all").strip()
        clauses = []
        params: list = []
        if year_filter in ("2026", "2027"):
            clauses.append("year = ?")
            params.append(int(year_filter))
        if religion_filter and religion_filter != "all":
            clauses.append("religion = ?")
            params.append(religion_filter)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = con.execute(
            f"SELECT * FROM festival_dates {where_sql} ORDER BY start_date ASC",
            tuple(params),
        ).fetchall()
        religions = [
            r[0] for r in con.execute("SELECT DISTINCT religion FROM festival_dates ORDER BY religion").fetchall()
        ]
        return render_template(
            "festivals.html",
            festivals=rows,
            religions=religions,
            year_filter=year_filter,
            religion_filter=religion_filter,
            festival_meta=FESTIVAL_META,
        )

    @application.route("/offers", methods=["GET", "POST"])
    @owner_required
    def offers_page():
        con = get_db()
        settings = get_settings(con)
        if request.method == "POST":
            action = request.form.get("action", "add").strip()
            if action == "toggle":
                oid = parse_non_negative_int(request.form.get("oid"))
                if oid:
                    with transaction(con):
                        con.execute(
                            "UPDATE offers SET is_active = CASE WHEN is_active=1 THEN 0 ELSE 1 END WHERE id=?",
                            (oid,),
                        )
                    flash("Offer status updated.", "success")
                return redirect(url_for("offers_page"))
            if action == "delete":
                oid = parse_non_negative_int(request.form.get("oid"))
                if oid:
                    with transaction(con):
                        con.execute("DELETE FROM offers WHERE id=?", (oid,))
                    flash("Offer deleted. Old bills remain unchanged.", "success")
                return redirect(url_for("offers_page"))
            if action == "delete_ended":
                today_iso_del = today_ist().isoformat()
                all_rows = con.execute(
                    "SELECT id, festival_key, start_date, end_date FROM offers"
                ).fetchall()
                ended_ids = [
                    r["id"]
                    for r in all_rows
                    if r["end_date"] < today_iso_del
                    or is_offer_festival_ended(con, dict(r), today_iso_del)
                ]
                if ended_ids:
                    ph = ",".join("?" for _ in ended_ids)
                    with transaction(con):
                        con.execute(f"DELETE FROM offers WHERE id IN ({ph})", tuple(ended_ids))
                    flash(
                        f"Removed {len(ended_ids)} ended offer(s). Old bills remain unchanged.",
                        "success",
                    )
                else:
                    flash("No ended offers to remove.", "info")
                return redirect(url_for("offers_page"))

            name = request.form.get("name", "").strip()
            otype = request.form.get("offer_type", "percent").strip()
            val = parse_non_negative_decimal(request.form.get("value"))
            s_raw = request.form.get("start_date", "").strip()
            e_raw = request.form.get("end_date", "").strip()
            s_iso, s_ok = parse_iso_day(s_raw)
            e_iso, e_ok = parse_iso_day(e_raw)
            pid = parse_non_negative_int(request.form.get("product_id")) or None
            cpid = parse_non_negative_int(request.form.get("combo_product_id")) or None
            qa = parse_non_negative_int(request.form.get("combo_qty_a")) or 1
            qb = parse_non_negative_int(request.form.get("combo_qty_b")) or 1
            fkey = request.form.get("festival_key", "").strip() or None
            event_label = request.form.get("event_label", "").strip()[:80] or None
            is_birthday = 1 if request.form.get("is_birthday") == "1" else 0
            star_only = 1 if (is_birthday or request.form.get("star_only") == "1") else 0

            if not name:
                flash("Enter an offer name.", "error")
            elif otype not in ("percent", "flat", "combo"):
                flash("Choose percent, flat, or combo offer type.", "error")
            elif is_birthday and otype == "combo":
                flash("Birthday offers must use Percentage or Flat discount (not combo).", "error")
            elif val is None or val <= ZERO:
                flash("Offer value must be greater than 0.", "error")
            elif otype == "percent" and val > HUNDRED:
                flash("Percentage offer must be between 0 and 100.", "error")
            elif otype == "combo" and not pid:
                flash("Combo offers need a primary product.", "error")
            elif not s_raw or not e_raw or not s_ok or not e_ok or s_iso > e_iso:
                flash("Enter valid start and end dates (start <= end).", "error")
            else:
                new_offer = {
                    "name": name,
                    "offer_type": otype,
                    "value": float(to_money(val)),
                    "product_id": pid,
                    "combo_product_id": cpid if otype == "combo" else None,
                    "combo_qty_a": max(1, qa),
                    "combo_qty_b": max(1, qb),
                }
                with transaction(con):
                    con.execute(
                        """INSERT INTO offers(
                               name, offer_type, value, product_id, combo_product_id,
                               combo_qty_a, combo_qty_b, festival_key, event_label,
                               is_birthday, star_only, start_date, end_date, is_active, created_at
                           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)""",
                        (
                            name,
                            otype,
                            float(to_money(val)),
                            pid,
                            cpid if otype == "combo" else None,
                            max(1, qa),
                            max(1, qb),
                            fkey,
                            event_label,
                            is_birthday,
                            star_only,
                            s_iso,
                            e_iso,
                            now_ist().isoformat(timespec="seconds"),
                        ),
                    )
                flash(f"Created offer '{name}'.", "success")
                fest_ended_new, fest_end_dt = festival_status_for_offer(
                    con,
                    {"festival_key": fkey, "start_date": s_iso, "end_date": e_iso},
                    today_ist().isoformat(),
                )
                if fest_ended_new and fest_end_dt:
                    flash(
                        f"Note: That festival already ended on {fest_end_dt}, "
                        "so this offer is hidden and will not apply to orders.",
                        "info",
                    )
                warn = check_offer_below_cost(con, new_offer)
                if warn:
                    flash(f"Below-cost warning: {warn}", "error")
            return redirect(url_for("offers_page"))

        today_iso = today_ist().isoformat()
        offer_rows = con.execute(
            """SELECT o.*, p.name AS product_name, pb.name AS combo_product_name
               FROM offers o
               LEFT JOIN products p ON p.id = o.product_id
               LEFT JOIN products pb ON pb.id = o.combo_product_id
               ORDER BY o.start_date DESC, o.id DESC"""
        ).fetchall()
        enriched = []
        ended_count = 0
        for r in offer_rows:
            d = dict(r)
            d["below_cost_warning"] = check_offer_below_cost(con, d)
            fest_ended, fest_end_dt = festival_status_for_offer(con, d, today_iso)
            d["festival_ended"] = fest_ended
            d["festival_end_date"] = fest_end_dt
            d["is_ended"] = (d["end_date"] < today_iso) or fest_ended
            if d["is_ended"]:
                ended_count += 1
            enriched.append(d)
        prods = con.execute("SELECT id, name, cost, price FROM products ORDER BY name COLLATE NOCASE").fetchall()
        fest_keys = con.execute(
            "SELECT DISTINCT theme_key, name FROM festival_dates ORDER BY name"
        ).fetchall()
        return render_template(
            "offers.html",
            offers=enriched,
            ended_count=ended_count,
            products=prods,
            fest_keys=fest_keys,
            today_iso=today_iso,
            solemn=is_solemn_day(con, today_iso),
            settings=settings,
        )

    @application.route("/offers/<int:oid>/edit", methods=["GET", "POST"])
    @owner_required
    def edit_offer(oid: int):
        con = get_db()
        offer = con.execute("SELECT * FROM offers WHERE id=?", (oid,)).fetchone()
        if offer is None:
            abort(404, description="Offer not found.")
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            otype = request.form.get("offer_type", "percent").strip()
            val = parse_non_negative_decimal(request.form.get("value"))
            s_raw = request.form.get("start_date", "").strip()
            e_raw = request.form.get("end_date", "").strip()
            s_iso, s_ok = parse_iso_day(s_raw)
            e_iso, e_ok = parse_iso_day(e_raw)
            pid = parse_non_negative_int(request.form.get("product_id")) or None
            cpid = parse_non_negative_int(request.form.get("combo_product_id")) or None
            qa = parse_non_negative_int(request.form.get("combo_qty_a")) or 1
            qb = parse_non_negative_int(request.form.get("combo_qty_b")) or 1
            fkey = request.form.get("festival_key", "").strip() or None
            event_label = request.form.get("event_label", "").strip()[:80] or None
            is_birthday = 1 if request.form.get("is_birthday") == "1" else 0
            star_only = 1 if (is_birthday or request.form.get("star_only") == "1") else 0
            is_active = 1 if request.form.get("is_active") == "1" else 0

            if not name:
                flash("Enter an offer name.", "error")
            elif otype not in ("percent", "flat", "combo"):
                flash("Choose percent, flat, or combo offer type.", "error")
            elif is_birthday and otype == "combo":
                flash("Birthday offers must use Percentage or Flat discount (not combo).", "error")
            elif val is None or val <= ZERO:
                flash("Offer value must be greater than 0.", "error")
            elif otype == "percent" and val > HUNDRED:
                flash("Percentage offer must be between 0 and 100.", "error")
            elif otype == "combo" and not pid:
                flash("Combo offers need a primary product.", "error")
            elif not s_raw or not e_raw or not s_ok or not e_ok or s_iso > e_iso:
                flash("Enter valid start and end dates (start <= end).", "error")
            else:
                updated = {
                    "name": name,
                    "offer_type": otype,
                    "value": float(to_money(val)),
                    "product_id": pid,
                    "combo_product_id": cpid if otype == "combo" else None,
                    "combo_qty_a": max(1, qa),
                    "combo_qty_b": max(1, qb),
                }
                with transaction(con):
                    con.execute(
                        """UPDATE offers SET
                               name=?, offer_type=?, value=?, product_id=?, combo_product_id=?,
                               combo_qty_a=?, combo_qty_b=?, festival_key=?, event_label=?,
                               is_birthday=?, star_only=?, start_date=?, end_date=?, is_active=?
                           WHERE id=?""",
                        (
                            name,
                            otype,
                            float(to_money(val)),
                            pid,
                            cpid if otype == "combo" else None,
                            max(1, qa),
                            max(1, qb),
                            fkey,
                            event_label,
                            is_birthday,
                            star_only,
                            s_iso,
                            e_iso,
                            is_active,
                            oid,
                        ),
                    )
                flash(f"Updated offer '{name}'. Past bills remain unchanged.", "success")
                fest_ended_upd, fest_end_dt = festival_status_for_offer(
                    con,
                    {"festival_key": fkey, "start_date": s_iso, "end_date": e_iso},
                    today_ist().isoformat(),
                )
                if fest_ended_upd and fest_end_dt:
                    flash(
                        f"Note: That festival already ended on {fest_end_dt}, "
                        "so this offer is hidden and will not apply to orders.",
                        "info",
                    )
                warn = check_offer_below_cost(con, updated)
                if warn:
                    flash(f"Below-cost warning: {warn}", "error")
                return redirect(url_for("offers_page"))

        prods = con.execute("SELECT id, name, cost, price FROM products ORDER BY name COLLATE NOCASE").fetchall()
        fest_keys = con.execute(
            "SELECT DISTINCT theme_key, name FROM festival_dates ORDER BY name"
        ).fetchall()
        offer_dict = dict(offer)
        offer_dict["below_cost_warning"] = check_offer_below_cost(con, offer_dict)
        offer_dict["festival_ended"], offer_dict["festival_end_date"] = festival_status_for_offer(
            con, offer_dict, today_ist().isoformat()
        )
        return render_template(
            "offer_edit.html",
            offer=offer_dict,
            products=prods,
            fest_keys=fest_keys,
        )

    @application.route("/star-events")
    @owner_required
    def star_events():
        con = get_db()
        settings = get_settings(con)
        today_iso = today_ist().isoformat()
        solemn = is_solemn_day(con, today_iso)
        star_offers = (
            []
            if solemn
            else [
                o
                for o in con.execute(
                    """SELECT o.*, p.name AS product_name, pb.name AS combo_product_name
                       FROM offers o
                       LEFT JOIN products p ON p.id = o.product_id
                       LEFT JOIN products pb ON pb.id = o.combo_product_id
                       WHERE o.star_only = 1 AND o.is_active = 1 AND o.end_date >= ?
                       ORDER BY o.start_date ASC, o.id DESC""",
                    (today_iso,),
                ).fetchall()
                if not is_offer_festival_ended(con, dict(o), today_iso)
                and is_offer_product_available(con, dict(o), today_iso)
            ]
        )
        raw_customers = con.execute("SELECT id FROM customers ORDER BY name COLLATE NOCASE").fetchall()
        star_members = []
        non_star_members = []
        for r in raw_customers:
            csum = get_customer_summary(con, r["id"], settings)
            if not csum:
                continue
            if csum["category"] == "Star":
                star_members.append(csum)
            else:
                non_star_members.append(csum)
        return render_template(
            "star_events.html",
            star_offers=star_offers,
            star_members=star_members,
            non_star_members=non_star_members,
            settings=settings,
            solemn=solemn,
            today_iso=today_iso,
        )

    @application.post("/bills/<int:bill_id>/void")
    @owner_required
    def void_bill(bill_id: int):
        con = get_db()
        reason = request.form.get("reason", "").strip()[:200]
        bill = con.execute("SELECT id, status, stock_deducted FROM bills WHERE id=?", (bill_id,)).fetchone()
        if bill is None:
            abort(404, description="Bill not found.")
        if bill["status"] == "voided":
            flash(f"Bill #{bill_id} is already voided.", "info")
            return redirect(url_for("view_bill", bill_id=bill_id))

        now_iso = now_ist().isoformat(timespec="seconds")
        restored_items = 0
        with transaction(con):
            cur = con.execute(
                "UPDATE bills SET status='voided', order_status='cancelled', voided_at=?, void_reason=? "
                "WHERE id=? AND status='active'",
                (now_iso, reason or None, bill_id),
            )
            if cur.rowcount != 1:
                flash(f"Bill #{bill_id} is already voided.", "info")
                return redirect(url_for("view_bill", bill_id=bill_id))

            if bill["stock_deducted"]:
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
            con.execute("DELETE FROM offer_redemptions WHERE bill_id=?", (bill_id,))

        flash(
            f"Bill #{bill_id} voided. Restored {restored_items} item"
            f"{'s' if restored_items != 1 else ''} to stock and removed from reports.",
            "success",
        )
        return redirect(url_for("view_bill", bill_id=bill_id))

    @application.route("/products", methods=["GET", "POST"])
    @owner_required
    def products():
        con = get_db()
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            cost = parse_non_negative_decimal(request.form.get("cost"))
            price = parse_non_negative_decimal(request.form.get("price"))
            stock = parse_non_negative_int(request.form.get("stock"))
            diet = request.form.get("dietary_type", "standard").strip()
            if diet not in ("standard", "eggless", "egg"):
                diet = "standard"
            menu_group = request.form.get("menu_group", "for_1").strip().lower()
            if menu_group not in MENU_GROUP_LABELS:
                menu_group = "for_1"
            fkey = request.form.get("festival_key", "").strip() or None
            avail_from = request.form.get("available_from", "").strip() or None
            avail_to = request.form.get("available_to", "").strip() or None
            description = request.form.get("description", "").strip()[:240] or None

            img_name = None
            img_file = request.files.get("image")
            if img_file and img_file.filename:
                img_name, img_err = validate_and_save_product_image(img_file, application.config["DB"])
                if img_err:
                    flash(img_err, "error")
                    return redirect(url_for("products"))

            if not name:
                remove_product_image_file(application.config["DB"], img_name)
                flash("Enter a product name.", "error")
            elif cost is None or price is None or stock is None:
                remove_product_image_file(application.config["DB"], img_name)
                flash("Cost, price, and stock must be valid numbers of 0 or more.", "error")
            elif avail_from and avail_to and avail_from > avail_to:
                remove_product_image_file(application.config["DB"], img_name)
                flash("Available-from date cannot be after available-to date.", "error")
            else:
                try:
                    with transaction(con):
                        con.execute(
                            """INSERT INTO products(
                                   name, cost, price, stock, dietary_type, menu_group,
                                   description, image_path, festival_key, available_from, available_to
                               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                name,
                                float(to_money(cost)),
                                float(to_money(price)),
                                stock,
                                diet,
                                menu_group,
                                description,
                                img_name,
                                fkey,
                                avail_from,
                                avail_to,
                            ),
                        )
                    flash(f"Added {name}.", "success")
                    if price < cost:
                        flash(
                            f"Heads up: {name}'s selling price ({format_inr(price)}) "
                            f"is below its cost ({format_inr(cost)}).",
                            "info",
                        )
                except sqlite3.IntegrityError:
                    remove_product_image_file(application.config["DB"], img_name)
                    flash(
                        f"'{name}' already exists. Use Edit to update it.",
                        "error",
                    )
            return redirect(url_for("products"))

        rows = con.execute("SELECT * FROM products ORDER BY name COLLATE NOCASE").fetchall()
        recent_waste = con.execute(
            "SELECT * FROM waste ORDER BY id DESC LIMIT 15"
        ).fetchall()
        fest_keys = con.execute(
            "SELECT DISTINCT theme_key, name FROM festival_dates ORDER BY name"
        ).fetchall()
        return render_template(
            "products.html", products=rows, recent_waste=recent_waste, fest_keys=fest_keys
        )

    @application.post("/products/<int:pid>/restock")
    @owner_required
    def restock_product(pid: int):
        con = get_db()
        product = con.execute("SELECT id, name, stock FROM products WHERE id=?", (pid,)).fetchone()
        if product is None:
            flash("Product not found.", "error")
            return redirect(url_for("products"))
        qty = parse_non_negative_int(request.form.get("qty"))
        if qty is None or qty <= 0:
            flash("Restock quantity must be a whole number of 1 or more.", "error")
            return redirect(url_for("products"))
        notified = 0
        with transaction(con):
            prev_row = con.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()
            prev_stock = int(prev_row["stock"]) if prev_row else 0
            con.execute(
                "UPDATE products SET stock = stock + ? WHERE id = ?", (qty, pid)
            )
            if prev_stock == 0 and qty > 0:
                notified = notify_restocked_product(con, pid, product["name"])
        msg = f"Added {qty} to {product['name']} stock."
        if notified:
            msg += f" Sent {notified} one-time restock alert{'s' if notified != 1 else ''}."
        flash(msg, "success")
        return redirect(url_for("products"))

    @application.route("/products/<int:pid>/edit", methods=["GET", "POST"])
    @owner_required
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
            diet = request.form.get("dietary_type", "standard").strip()
            if diet not in ("standard", "eggless", "egg"):
                diet = "standard"
            menu_group = request.form.get("menu_group", "for_1").strip().lower()
            if menu_group not in MENU_GROUP_LABELS:
                menu_group = "for_1"
            fkey = request.form.get("festival_key", "").strip() or None
            avail_from = request.form.get("available_from", "").strip() or None
            avail_to = request.form.get("available_to", "").strip() or None
            description = request.form.get("description", "").strip()[:240] or None
            remove_image = request.form.get("remove_image") == "1"

            new_img_name = None
            img_file = request.files.get("image")
            if img_file and img_file.filename:
                new_img_name, img_err = validate_and_save_product_image(img_file, application.config["DB"])
                if img_err:
                    flash(img_err, "error")
                    return redirect(url_for("edit_product", pid=pid))

            if not name:
                remove_product_image_file(application.config["DB"], new_img_name)
                flash("Enter a product name.", "error")
            elif cost is None or price is None or stock is None:
                remove_product_image_file(application.config["DB"], new_img_name)
                flash("Cost, price, and stock must be valid numbers of 0 or more.", "error")
            elif avail_from and avail_to and avail_from > avail_to:
                remove_product_image_file(application.config["DB"], new_img_name)
                flash("Available-from date cannot be after available-to date.", "error")
            else:
                seen_stock = parse_non_negative_int(request.form.get("seen_stock"))
                if seen_stock is None:
                    remove_product_image_file(application.config["DB"], new_img_name)
                    flash(
                        "Could not verify the current stock. Please refresh and try again.",
                        "error",
                    )
                    return redirect(url_for("edit_product", pid=pid))
                old_img = product["image_path"]
                final_img = new_img_name if new_img_name else (None if remove_image else old_img)
                notified = 0
                try:
                    with transaction(con):
                        changed = con.execute(
                            """UPDATE products
                               SET name=?, cost=?, price=?, stock=?, dietary_type=?, menu_group=?,
                                   description=?, image_path=?, festival_key=?, available_from=?, available_to=?
                               WHERE id=? AND stock=?""",
                            (
                                name,
                                float(to_money(cost)),
                                float(to_money(price)),
                                stock,
                                diet,
                                menu_group,
                                description,
                                final_img,
                                fkey,
                                avail_from,
                                avail_to,
                                pid,
                                seen_stock,
                            ),
                        ).rowcount
                        if changed and seen_stock == 0 and stock > 0:
                            notified = notify_restocked_product(con, pid, name)
                    if not changed:
                        remove_product_image_file(application.config["DB"], new_img_name)
                        flash(
                            "Stock changed while you were editing, so nothing was saved. "
                            "Check the new stock and try again.",
                            "error",
                        )
                        return redirect(url_for("edit_product", pid=pid))
                    if (new_img_name or remove_image) and old_img and old_img != final_img:
                        remove_product_image_file(application.config["DB"], old_img)
                    msg = f"Updated {name}. Past bills and reports stay unchanged."
                    if notified:
                        msg += f" Sent {notified} one-time restock alert{'s' if notified != 1 else ''}."
                    flash(msg, "success")
                    if price < cost:
                        flash(
                            f"Heads up: {name}'s selling price ({format_inr(price)}) "
                            f"is below its cost ({format_inr(cost)}).",
                            "info",
                        )
                    return redirect(url_for("products"))
                except sqlite3.IntegrityError:
                    remove_product_image_file(application.config["DB"], new_img_name)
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

        fest_keys = con.execute(
            "SELECT DISTINCT theme_key, name FROM festival_dates ORDER BY name"
        ).fetchall()
        return render_template("product_edit.html", product=product, fest_keys=fest_keys)

    def parse_combo_components(con: sqlite3.Connection, form) -> tuple[list[tuple[int, int]], str | None]:
        """Parse dynamic item_pid[] / item_qty[] rows; require 2+ distinct existing products."""
        pids_raw = form.getlist("item_pid")
        qtys_raw = form.getlist("item_qty")
        merged: dict[int, int] = {}
        for pr, qr in zip(pids_raw, qtys_raw):
            pr_s = (pr or "").strip()
            qr_s = (qr or "").strip()
            if not pr_s:
                continue
            pid = parse_non_negative_int(pr_s)
            qty = parse_non_negative_int(qr_s or "1")
            if not pid or not qty or qty < 1:
                return [], "Each selected item must have a whole quantity of 1 or more."
            merged[pid] = merged.get(pid, 0) + qty
        if len(merged) < 2:
            return [], "A combo must include at least 2 different products."
        ph = ",".join("?" for _ in merged)
        found = {
            r[0]
            for r in con.execute(f"SELECT id FROM products WHERE id IN ({ph})", tuple(merged.keys())).fetchall()
        }
        if len(found) != len(merged):
            return [], "One or more selected products no longer exist."
        return list(merged.items()), None

    @application.route("/admin/combos", methods=["GET", "POST"])
    @owner_required
    def admin_combos():
        con = get_db()
        if request.method == "POST":
            name = request.form.get("name", "").strip()[:100]
            description = request.form.get("description", "").strip()[:300]
            menu_group = request.form.get("menu_group", "for_2").strip().lower()
            combo_price = parse_non_negative_decimal(request.form.get("combo_price"))
            allow_preorder = 1 if request.form.get("allow_preorder", "1") == "1" else 0
            c_notice_raw = request.form.get("notice_hours", "").strip()
            c_notice = parse_non_negative_int(c_notice_raw) if c_notice_raw else 0
            items, item_err = parse_combo_components(con, request.form)

            if not name:
                flash("Enter a combo name.", "error")
            elif menu_group not in MENU_GROUP_LABELS:
                flash("Choose a valid occasion group.", "error")
            elif combo_price is None or combo_price <= ZERO:
                flash("Combo price must be greater than ₹0.", "error")
            elif c_notice is None or c_notice > 720:
                flash("Notice period must be between 0 and 720 hours.", "error")
            elif item_err:
                flash(item_err, "error")
            else:
                now_iso = now_ist().isoformat(timespec="seconds")
                with transaction(con):
                    cur = con.execute(
                        """INSERT INTO combos(
                               name, description, menu_scope, menu_group,
                               combo_price, min_qty, notice_hours, allow_preorder,
                               is_active, created_at
                           ) VALUES(?, ?, 'regular', ?, ?, 1, ?, ?, 1, ?)""",
                        (name, description or None, menu_group, float(to_money(combo_price)), c_notice, allow_preorder, now_iso),
                    )
                    cid = cur.lastrowid
                    for pid, qty in items:
                        con.execute(
                            "INSERT INTO combo_items(combo_id, product_id, qty) VALUES(?,?,?)",
                            (cid, pid, qty),
                        )
                enriched = [
                    c
                    for c in fetch_combos_enriched(con, menu_scope="regular", only_active=False, include_cost=True)
                    if c["id"] == cid
                ]
                flash(f"Created combo '{name}'.", "success")
                if enriched and enriched[0].get("below_cost_warning"):
                    flash(f"Below-cost warning: {enriched[0]['below_cost_warning']}", "error")
                return redirect(url_for("admin_combos"))

        combos = fetch_combos_enriched(con, menu_scope="regular", only_active=False, include_cost=True)
        prods = con.execute("SELECT id, name, cost, price, stock FROM products ORDER BY name COLLATE NOCASE").fetchall()
        return render_template("admin_combos.html", combos=combos, products=prods)

    @application.route("/admin/combos/<int:combo_id>/edit", methods=["GET", "POST"])
    @owner_required
    def edit_combo(combo_id: int):
        con = get_db()
        existing_list = [
            c
            for c in fetch_combos_enriched(con, menu_scope="regular", only_active=False, include_cost=True)
            if c["id"] == combo_id
        ]
        if not existing_list:
            abort(404, description="Combo not found.")
        combo = existing_list[0]

        if request.method == "POST":
            name = request.form.get("name", "").strip()[:100]
            description = request.form.get("description", "").strip()[:300]
            menu_group = request.form.get("menu_group", "for_2").strip().lower()
            combo_price = parse_non_negative_decimal(request.form.get("combo_price"))
            is_active = 1 if request.form.get("is_active") == "1" else 0
            allow_preorder = 1 if request.form.get("allow_preorder") == "1" else 0
            c_notice_raw = request.form.get("notice_hours", "").strip()
            c_notice = parse_non_negative_int(c_notice_raw) if c_notice_raw else 0
            items, item_err = parse_combo_components(con, request.form)

            if not name:
                flash("Enter a combo name.", "error")
            elif menu_group not in MENU_GROUP_LABELS:
                flash("Choose a valid occasion group.", "error")
            elif combo_price is None or combo_price <= ZERO:
                flash("Combo price must be greater than ₹0.", "error")
            elif c_notice is None or c_notice > 720:
                flash("Notice period must be between 0 and 720 hours.", "error")
            elif item_err:
                flash(item_err, "error")
            else:
                new_img = combo.get("image_path")
                old_img = combo.get("image_path")
                remove_img = request.form.get("remove_image") == "1"
                file_obj = request.files.get("image")
                img_err = None
                if file_obj and (file_obj.filename or "").strip():
                    saved_name, img_err = validate_and_save_product_image(file_obj, application.config["DB"])
                    if not img_err:
                        new_img = saved_name
                elif remove_img:
                    new_img = None
                if img_err:
                    flash(img_err, "error")
                    prods = con.execute("SELECT id, name, cost, price, stock FROM products ORDER BY name COLLATE NOCASE").fetchall()
                    return render_template("combo_edit.html", combo=combo, products=prods)
                with transaction(con):
                    con.execute(
                        """UPDATE combos
                           SET name=?, description=?, menu_group=?, combo_price=?,
                               notice_hours=?, allow_preorder=?, image_path=?, is_active=?
                           WHERE id=? AND menu_scope='regular'""",
                        (name, description or None, menu_group, float(to_money(combo_price)), c_notice, allow_preorder, new_img, is_active, combo_id),
                    )
                    con.execute("DELETE FROM combo_items WHERE combo_id=?", (combo_id,))
                    for pid, qty in items:
                        con.execute(
                            "INSERT INTO combo_items(combo_id, product_id, qty) VALUES(?,?,?)",
                            (combo_id, pid, qty),
                        )
                if old_img and old_img != new_img:
                    remove_product_image_file(application.config["DB"], old_img)
                updated = [
                    c
                    for c in fetch_combos_enriched(con, menu_scope="regular", only_active=False, include_cost=True)
                    if c["id"] == combo_id
                ]
                flash(f"Updated combo '{name}'. Past bills remain unchanged.", "success")
                if updated and updated[0].get("below_cost_warning"):
                    flash(f"Below-cost warning: {updated[0]['below_cost_warning']}", "error")
                return redirect(url_for("admin_combos"))

        prods = con.execute("SELECT id, name, cost, price, stock FROM products ORDER BY name COLLATE NOCASE").fetchall()
        return render_template("combo_edit.html", combo=combo, products=prods)

    @application.post("/admin/combos/<int:combo_id>/toggle")
    @owner_required
    def toggle_combo(combo_id: int):
        con = get_db()
        with transaction(con):
            con.execute(
                "UPDATE combos SET is_active = CASE WHEN is_active=1 THEN 0 ELSE 1 END "
                "WHERE id=? AND menu_scope='regular'",
                (combo_id,),
            )
        flash("Combo visibility updated.", "success")
        return redirect(url_for("admin_combos"))

    @application.post("/admin/combos/<int:combo_id>/delete")
    @owner_required
    def delete_combo(combo_id: int):
        con = get_db()
        with transaction(con):
            con.execute("DELETE FROM combos WHERE id=? AND menu_scope='regular'", (combo_id,))
        flash("Combo deleted. Past bills and reports stay unchanged.", "success")
        return redirect(url_for("admin_combos"))

    @application.post("/products/<int:pid>/delete")
    @owner_required
    def delete_product(pid: int):
        con = get_db()
        product = con.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        if product is None:
            abort(404, description="Product not found.")
        old_img = product["image_path"]
        with transaction(con):
            con.execute("DELETE FROM products WHERE id=?", (pid,))
        remove_product_image_file(application.config["DB"], old_img)
        flash(
            f"Deleted {product['name']}. Past bills and reports stay unchanged.",
            "success",
        )
        return redirect(url_for("products"))

    @application.post("/waste/<int:pid>")
    @owner_required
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
        now = now_ist()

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
    @owner_required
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
    @owner_required
    def reports():
        con = get_db()
        today = today_ist()
        preset = request.args.get("preset", "").strip().lower()
        legacy_day = request.args.get("day", "").strip()
        from_param = request.args.get("from", "").strip()
        to_param = request.args.get("to", "").strip()

        if preset == "all":
            bounds = con.execute(
                """SELECT MIN(day) AS min_day, MAX(day) AS max_day FROM (
                       SELECT day FROM bills WHERE status = 'active' AND approval_status = 'approved'
                       UNION ALL
                       SELECT day FROM waste
                   )"""
            ).fetchone()
            from_day = bounds["min_day"] or (today - timedelta(days=59)).isoformat()
            to_day = bounds["max_day"] or today.isoformat()
            single_day = today.isoformat()
        elif preset in ("7", "30", "90"):
            days_back = int(preset)
            from_day = (today - timedelta(days=days_back - 1)).isoformat()
            to_day = today.isoformat()
            single_day = today.isoformat()
        elif legacy_day and not from_param and not to_param:
            parsed, valid = parse_iso_day(legacy_day)
            if not valid:
                flash("Invalid date selected; showing today's report.", "error")
            from_day = to_day = single_day = parsed
        else:
            if from_param:
                from_day, ok = parse_iso_day(from_param)
                if not ok:
                    flash("Invalid 'From' date; showing default range.", "error")
                    from_day = (today - timedelta(days=59)).isoformat()
            else:
                from_day = (today - timedelta(days=59)).isoformat()
            if to_param:
                to_day, ok = parse_iso_day(to_param)
                if not ok:
                    flash("Invalid 'To' date; showing today.", "error")
                    to_day = today.isoformat()
            else:
                to_day = today.isoformat()
            if from_day > to_day:
                from_day, to_day = to_day, from_day
            single_day = to_day

        # Range P&L by product (feeds chart + range summary)
        by_product = con.execute(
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
                   WHERE b.day >= ? AND b.day <= ? AND b.status = 'active' AND b.approval_status = 'approved'
                   UNION ALL
                   SELECT w.product_name, 0 AS sold_qty, w.qty AS wasted_qty,
                          0 AS sales, w.cost AS cost, 0 AS tax
                   FROM waste w
                   WHERE w.day >= ? AND w.day <= ?
               )
               GROUP BY product_name
               ORDER BY profit DESC, product_name ASC""",
            (from_day, to_day, from_day, to_day),
        ).fetchall()

        range_totals = {
            "sold_qty": sum(r["sold_qty"] for r in by_product),
            "wasted_qty": sum(r["wasted_qty"] for r in by_product),
            "sales": to_money(sum((to_money(r["sales"]) for r in by_product), ZERO)),
            "cost": to_money(sum((to_money(r["cost"]) for r in by_product), ZERO)),
            "profit": to_money(sum((to_money(r["profit"]) for r in by_product), ZERO)),
            "tax": to_money(sum((to_money(r["tax"]) for r in by_product), ZERO)),
        }

        # Daily series inside selected date range (for line chart)
        daily_series = con.execute(
            """SELECT
                   day,
                   SUM(sold_qty) AS sold_qty,
                   SUM(wasted_qty) AS wasted_qty,
                   ROUND(SUM(sales), 2) AS sales,
                   ROUND(SUM(cost), 2) AS cost,
                   ROUND(SUM(sales) - SUM(cost), 2) AS profit,
                   ROUND(SUM(tax), 2) AS tax
               FROM (
                   SELECT b.day AS day, bi.qty AS sold_qty, 0 AS wasted_qty,
                          bi.line_sales AS sales, bi.line_cost AS cost, bi.line_tax AS tax
                   FROM bill_items bi
                   JOIN bills b ON b.id = bi.bill_id
                   WHERE b.day >= ? AND b.day <= ? AND b.status = 'active' AND b.approval_status = 'approved'
                   UNION ALL
                   SELECT w.day AS day, 0 AS sold_qty, w.qty AS wasted_qty,
                          0 AS sales, w.cost AS cost, 0 AS tax
                   FROM waste w
                   WHERE w.day >= ? AND w.day <= ?
               )
               GROUP BY day
               ORDER BY day ASC""",
            (from_day, to_day, from_day, to_day),
        ).fetchall()

        # Monthly summary inside selected date range (for bar chart & table)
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
                   WHERE b.day >= ? AND b.day <= ? AND b.status = 'active' AND b.approval_status = 'approved'
                   UNION ALL
                   SELECT substr(w.day, 1, 7) AS month,
                          0 AS sold_qty, w.qty AS wasted_qty,
                          0 AS sales, w.cost AS cost, 0 AS tax
                   FROM waste w
                   WHERE w.day >= ? AND w.day <= ?
               )
               GROUP BY month
               ORDER BY month DESC""",
            (from_day, to_day, from_day, to_day),
        ).fetchall()

        fee_row = con.execute(
            """SELECT
                   COALESCE(ROUND(SUM(platform_fee), 2), 0) AS platform_fees,
                   COALESCE(ROUND(SUM(delivery_fee), 2), 0) AS delivery_fees,
                   COALESCE(ROUND(SUM(total), 2), 0) AS grand_total_collected
               FROM bills
               WHERE day >= ? AND day <= ? AND status = 'active' AND approval_status = 'approved'""",
            (from_day, to_day),
        ).fetchone()
        fee_totals = {
            "platform_fees": to_money(fee_row["platform_fees"]),
            "delivery_fees": to_money(fee_row["delivery_fees"]),
            "grand_total_collected": to_money(fee_row["grand_total_collected"]),
        }

        daily_chart = build_daily_line_chart(daily_series, format_inr)
        monthly_chart = build_monthly_bar_chart(monthly, format_inr)
        product_chart = build_product_bar_chart(by_product, format_inr)

        return render_template(
            "reports.html",
            day=single_day,
            from_day=from_day,
            to_day=to_day,
            preset=preset,
            daily=by_product,
            daily_series=daily_series,
            day_totals=range_totals,
            fee_totals=fee_totals,
            monthly=monthly,
            daily_chart=daily_chart,
            monthly_chart=monthly_chart,
            product_chart=product_chart,
        )

    def parse_bulk_components(con: sqlite3.Connection, form) -> tuple[list[tuple[int, int]], str | None]:
        """Parse bulk item/combo components (allows 1 or more distinct products)."""
        pids_raw = form.getlist("item_pid")
        qtys_raw = form.getlist("item_qty")
        merged: dict[int, int] = {}
        for pr, qr in zip(pids_raw, qtys_raw):
            pr_s = (pr or "").strip()
            qr_s = (qr or "").strip()
            if not pr_s:
                continue
            pid = parse_non_negative_int(pr_s)
            qty = parse_non_negative_int(qr_s or "1")
            if not pid or not qty or qty < 1:
                return [], "Each selected item must have a whole quantity of 1 or more."
            merged[pid] = merged.get(pid, 0) + qty
        if len(merged) < 1:
            return [], "Select at least 1 product for a bulk order option."
        ph = ",".join("?" for _ in merged)
        found = {
            r[0]
            for r in con.execute(f"SELECT id FROM products WHERE id IN ({ph})", tuple(merged.keys())).fetchall()
        }
        if len(found) != len(merged):
            return [], "One or more selected products no longer exist."
        return list(merged.items()), None

    @application.route("/bulk-orders")
    def bulk_orders():
        """Completely separate Bulk Orders menu — publicly visible to browse; login required to submit."""
        con = get_db()
        settings = get_settings(con)
        active_cat = request.args.get("category", "all").strip().lower()
        if active_cat not in BULK_CATEGORY_LABELS:
            active_cat = "all"
        items = fetch_combos_enriched(
            con,
            menu_scope="bulk",
            only_active=True,
            bulk_category=active_cat if active_cat != "all" else None,
            include_cost=False,
        )
        today = today_ist()
        for it in items:
            notice_days = max(0, (int(it["notice_hours"]) + 23) // 24)
            it["notice_days"] = notice_days
            it["earliest_date"] = (today + timedelta(days=notice_days)).isoformat()
            it["is_combo"] = len(it["components"]) >= 2
        user = get_current_user_row(con)
        customer_summary = None
        if user and user["role"] == "customer" and user["customer_id"]:
            customer_summary = get_customer_summary(con, user["customer_id"], settings)
        return render_template(
            "bulk_orders.html",
            bulk_items=items,
            active_category=active_cat,
            customer=customer_summary,
            today_iso=today.isoformat(),
        )

    @application.post("/bulk-orders/request")
    @customer_required
    def submit_bulk_request():
        con = get_db()
        cid = g.user["customer_id"]
        cust = con.execute("SELECT id, name, phone FROM customers WHERE id=?", (cid,)).fetchone()
        if cust is None:
            abort(404, description="Customer profile not found.")

        combo_id = parse_non_negative_int(request.form.get("combo_id"))
        qty = parse_non_negative_int(request.form.get("qty"))
        pref_raw = request.form.get("preferred_date", "").strip()
        fulfillment = request.form.get("fulfillment_type", "pickup").strip().lower()
        payment_method = request.form.get("payment_method", "cash_on_pickup").strip().lower()
        phone_raw = request.form.get("delivery_phone", "").strip()
        address = request.form.get("delivery_address", "").strip()[:400]
        raw_notes = request.form.get("order_notes", "").strip()
        notes = raw_notes[:MAX_ORDER_NOTES_LEN]
        idem_key = (request.form.get("idempotency_key") or "").strip()[:80]

        if idem_key:
            existing = con.execute(
                "SELECT id, customer_id FROM bills WHERE idempotency_key=?", (idem_key,)
            ).fetchone()
            if existing and existing["customer_id"] == cid:
                flash(f"Bulk request #{existing['id']} was already submitted.", "info")
                return redirect(url_for("my_order_detail", bill_id=existing["id"]))

        matches = [
            c
            for c in fetch_combos_enriched(con, menu_scope="bulk", only_active=True, include_cost=True)
            if c["id"] == combo_id
        ]
        if not matches:
            flash("Selected bulk option is no longer available.", "error")
            return redirect(url_for("bulk_orders"))
        item = matches[0]

        if not qty or qty < item["min_qty"]:
            flash(
                f"Minimum order quantity for '{item['name']}' is {item['min_qty']}.",
                "error",
            )
            return redirect(url_for("bulk_orders"))

        pref_iso, pref_ok = parse_iso_day(pref_raw)
        if not pref_raw or not pref_ok:
            flash("Please choose a valid preferred date.", "error")
            return redirect(url_for("bulk_orders"))
        notice_days = max(0, (int(item["notice_hours"]) + 23) // 24)
        earliest = today_ist() + timedelta(days=notice_days)
        if date.fromisoformat(pref_iso) < earliest:
            flash(
                f"'{item['name']}' requires at least {item['notice_hours']} hours notice. "
                f"Earliest date: {earliest.isoformat()}.",
                "error",
            )
            return redirect(url_for("bulk_orders"))

        if fulfillment not in ("pickup", "delivery"):
            flash("Choose Pickup or Delivery.", "error")
            return redirect(url_for("bulk_orders"))
        if payment_method not in ("cash_on_pickup", "razorpay"):
            flash("Choose a valid payment method.", "error")
            return redirect(url_for("bulk_orders"))
        if len(raw_notes) > MAX_ORDER_NOTES_LEN:
            flash(f"Special instructions must be {MAX_ORDER_NOTES_LEN} characters or fewer.", "error")
            return redirect(url_for("bulk_orders"))
        if fulfillment == "delivery" and payment_method == "cash_on_pickup":
            flash("Cash on pickup is only available for pickup orders. Choose Razorpay for delivery.", "error")
            return redirect(url_for("bulk_orders"))
        phone_val, phone_ok = parse_phone(phone_raw or cust["phone"])
        if not phone_ok:
            flash("Please enter a valid contact phone number (7–15 digits).", "error")
            return redirect(url_for("bulk_orders"))
        if fulfillment == "delivery" and len(address) < 8:
            flash("Please enter your full delivery address (at least 8 characters).", "error")
            return redirect(url_for("bulk_orders"))
        if fulfillment == "delivery" and not phone_val:
            flash("Please enter a contact phone number for delivery.", "error")
            return redirect(url_for("bulk_orders"))

        online_tax = application.config["ONLINE_TAX_PERCENT"]
        comp_rows = [
            {
                "product_id": int(cp["product_id"]),
                "name": cp["name"],
                "qty": int(cp["qty"]),
                "price": cp["price"],
                "cost": cp["cost"],
            }
            for cp in item["components"]
        ]
        combo_lines = expand_combo_for_bill(item, comp_rows, qty)
        calc = calculate_bill([], "percent", ZERO, online_tax, combo_lines=combo_lines)
        now_iso = now_ist_iso()

        with transaction(con):
            cur = con.execute(
                """INSERT INTO bills(
                       day, customer_id, customer_name, subtotal,
                       discount_type, discount_value, discount_amount,
                       taxable_amount, tax_percent, tax_amount, total,
                       idempotency_key, status,
                       order_source, fulfillment_type, order_status,
                       payment_method, payment_status,
                       delivery_address, delivery_phone, order_notes,
                       offer_saving, is_bulk_request, approval_status,
                       preferred_date, stock_deducted, created_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,'pending',?,0,?)""",
                (
                    today_ist().isoformat(),
                    cid,
                    cust["name"],
                    float(calc["subtotal"]),
                    "percent",
                    0.0,
                    float(calc["discount_amount"]),
                    float(calc["taxable_amount"]),
                    float(online_tax),
                    float(calc["tax_amount"]),
                    float(calc["total"]),
                    idem_key or None,
                    "active",
                    "online",
                    fulfillment,
                    "new",
                    payment_method,
                    "unpaid",  # Payment strictly blocked until owner accepts!
                    address if fulfillment == "delivery" else None,
                    phone_val,
                    notes or None,
                    float(calc["offer_saving"]),
                    pref_iso,
                    now_iso,
                ),
            )
            bill_id = cur.lastrowid
            for line in calc["items"]:
                con.execute(
                    """INSERT INTO bill_items(
                           bill_id, product_id, product_name, qty,
                           unit_cost, unit_price, line_subtotal,
                           line_discount, line_sales, line_tax, line_cost,
                           offer_name, offer_saving, combo_name
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        bill_id,
                        line["product_id"],
                        line["product_name"],
                        line["qty"],
                        float(line["unit_cost"]),
                        float(line["unit_price"]),
                        float(line["line_subtotal"]),
                        float(line["line_discount"]),
                        float(line["line_sales"]),
                        float(line["line_tax"]),
                        float(line["line_cost"]),
                        line.get("offer_name"),
                        float(line.get("line_offer_saving", ZERO)),
                        line.get("combo_name"),
                    ),
                )

        flash(
            f"Bulk order request #{bill_id} submitted for {pref_iso}! "
            "Payment will unlock as soon as the bakery owner accepts your request.",
            "success",
        )
        return redirect(url_for("my_order_detail", bill_id=bill_id))

    @application.route("/admin/bulk")
    @owner_required
    def admin_bulk():
        con = get_db()
        bulk_items = fetch_combos_enriched(
            con, menu_scope="bulk", only_active=False, include_cost=True
        )
        prods = con.execute("SELECT id, name, cost, price, stock FROM products ORDER BY name COLLATE NOCASE").fetchall()
        raw_reqs = con.execute(
            """SELECT b.*, c.phone AS customer_phone, c.email AS customer_email,
                      COALESCE(SUM(bi.qty), 0) AS item_count
               FROM bills b
               LEFT JOIN customers c ON c.id = b.customer_id
               LEFT JOIN bill_items bi ON bi.bill_id = b.id
               WHERE b.is_bulk_request = 1
               GROUP BY b.id
               ORDER BY
                   CASE b.approval_status WHEN 'pending' THEN 1 WHEN 'approved' THEN 2 ELSE 3 END ASC,
                   b.id DESC
               LIMIT 100"""
        ).fetchall()
        bulk_requests = []
        for r in raw_reqs:
            d = dict(r)
            d["line_items"] = con.execute(
                "SELECT product_name, qty, combo_name, line_subtotal FROM bill_items WHERE bill_id=? ORDER BY id ASC",
                (d["id"],),
            ).fetchall()
            bulk_requests.append(d)
        return render_template(
            "admin_bulk.html",
            bulk_items=bulk_items,
            products=prods,
            bulk_requests=bulk_requests,
        )

    @application.post("/admin/bulk/items")
    @owner_required
    def admin_bulk_add_item():
        con = get_db()
        name = request.form.get("name", "").strip()[:100]
        description = request.form.get("description", "").strip()[:300]
        menu_group = request.form.get("menu_group", "parties").strip().lower()
        bulk_category = request.form.get("bulk_category", "college_school").strip().lower()
        combo_price = parse_non_negative_decimal(request.form.get("combo_price"))
        min_qty = parse_non_negative_int(request.form.get("min_qty"))
        notice_hours = parse_non_negative_int(request.form.get("notice_hours"))
        items, item_err = parse_bulk_components(con, request.form)

        if menu_group not in MENU_GROUP_LABELS:
            menu_group = "parties"
        if bulk_category not in BULK_CATEGORY_LABELS:
            bulk_category = "college_school"

        if not name:
            flash("Enter a bulk item or combo name.", "error")
        elif combo_price is None or combo_price <= ZERO:
            flash("Bulk unit price must be greater than ₹0.", "error")
        elif min_qty is None or min_qty < 1:
            flash("Minimum order quantity must be 1 or more.", "error")
        elif notice_hours is None or notice_hours > 720:
            flash("Required notice period must be between 0 and 720 hours.", "error")
        elif item_err:
            flash(item_err, "error")
        else:
            now_iso = now_ist().isoformat(timespec="seconds")
            with transaction(con):
                cur = con.execute(
                    """INSERT INTO combos(
                           name, description, menu_scope, menu_group, bulk_category,
                           combo_price, min_qty, notice_hours, allow_preorder, is_active, created_at
                       ) VALUES(?, ?, 'bulk', ?, ?, ?, ?, ?, 1, 1, ?)""",
                    (name, description or None, menu_group, bulk_category, float(to_money(combo_price)), min_qty, notice_hours, now_iso),
                )
                cid = cur.lastrowid
                for pid, qty in items:
                    con.execute(
                        "INSERT INTO combo_items(combo_id, product_id, qty) VALUES(?,?,?)",
                        (cid, pid, qty),
                    )
            enriched = [
                c
                for c in fetch_combos_enriched(con, menu_scope="bulk", only_active=False, include_cost=True)
                if c["id"] == cid
            ]
            flash(f"Added bulk option '{name}'.", "success")
            if enriched and enriched[0].get("below_cost_warning"):
                flash(f"Below-cost warning: {enriched[0]['below_cost_warning']}", "error")
        return redirect(url_for("admin_bulk"))

    @application.route("/admin/bulk/items/<int:combo_id>/edit", methods=["GET", "POST"])
    @owner_required
    def edit_bulk_item(combo_id: int):
        con = get_db()
        existing_list = [
            c
            for c in fetch_combos_enriched(con, menu_scope="bulk", only_active=False, include_cost=True)
            if c["id"] == combo_id
        ]
        if not existing_list:
            abort(404, description="Bulk menu option not found.")
        item = existing_list[0]

        if request.method == "POST":
            name = request.form.get("name", "").strip()[:100]
            description = request.form.get("description", "").strip()[:300]
            bulk_category = request.form.get("bulk_category", "college_school").strip().lower()
            combo_price = parse_non_negative_decimal(request.form.get("combo_price"))
            min_qty = parse_non_negative_int(request.form.get("min_qty"))
            notice_hours = parse_non_negative_int(request.form.get("notice_hours"))
            is_active = 1 if request.form.get("is_active") == "1" else 0
            items, item_err = parse_bulk_components(con, request.form)

            if bulk_category not in BULK_CATEGORY_LABELS:
                bulk_category = "college_school"

            if not name:
                flash("Enter a bulk option name.", "error")
            elif combo_price is None or combo_price <= ZERO:
                flash("Bulk pack price must be greater than ₹0.", "error")
            elif min_qty is None or min_qty < 1:
                flash("Minimum order quantity must be 1 or more.", "error")
            elif notice_hours is None or notice_hours > 720:
                flash("Notice period must be between 0 and 720 hours.", "error")
            elif item_err:
                flash(item_err, "error")
            else:
                new_img = item.get("image_path")
                old_img = item.get("image_path")
                remove_img = request.form.get("remove_image") == "1"
                file_obj = request.files.get("image")
                img_err = None
                if file_obj and (file_obj.filename or "").strip():
                    saved_name, img_err = validate_and_save_product_image(file_obj, application.config["DB"])
                    if not img_err:
                        new_img = saved_name
                elif remove_img:
                    new_img = None
                if img_err:
                    flash(img_err, "error")
                    prods = con.execute("SELECT id, name, cost, price, stock FROM products ORDER BY name COLLATE NOCASE").fetchall()
                    return render_template("bulk_item_edit.html", item=item, products=prods)
                with transaction(con):
                    con.execute(
                        """UPDATE combos
                           SET name=?, description=?, bulk_category=?, combo_price=?,
                               min_qty=?, notice_hours=?, image_path=?, is_active=?
                           WHERE id=? AND menu_scope='bulk'""",
                        (name, description or None, bulk_category, float(to_money(combo_price)), min_qty, notice_hours, new_img, is_active, combo_id),
                    )
                    con.execute("DELETE FROM combo_items WHERE combo_id=?", (combo_id,))
                    for pid, qty in items:
                        con.execute(
                            "INSERT INTO combo_items(combo_id, product_id, qty) VALUES(?,?,?)",
                            (combo_id, pid, qty),
                        )
                if old_img and old_img != new_img:
                    remove_product_image_file(application.config["DB"], old_img)
                updated = [
                    c
                    for c in fetch_combos_enriched(con, menu_scope="bulk", only_active=False, include_cost=True)
                    if c["id"] == combo_id
                ]
                flash(f"Updated bulk option '{name}'. Existing orders remain unchanged.", "success")
                if updated and updated[0].get("below_cost_warning"):
                    flash(f"Below-cost warning: {updated[0]['below_cost_warning']}", "error")
                return redirect(url_for("admin_bulk"))

        prods = con.execute("SELECT id, name, cost, price, stock FROM products ORDER BY name COLLATE NOCASE").fetchall()
        return render_template("bulk_item_edit.html", item=item, products=prods)

    @application.post("/admin/bulk/items/<int:combo_id>/toggle")
    @owner_required
    def admin_bulk_toggle_item(combo_id: int):
        con = get_db()
        with transaction(con):
            con.execute(
                "UPDATE combos SET is_active = CASE WHEN is_active=1 THEN 0 ELSE 1 END "
                "WHERE id=? AND menu_scope='bulk'",
                (combo_id,),
            )
        flash("Bulk item visibility updated.", "success")
        return redirect(url_for("admin_bulk"))

    @application.post("/admin/bulk/items/<int:combo_id>/delete")
    @owner_required
    def admin_bulk_delete_item(combo_id: int):
        con = get_db()
        with transaction(con):
            con.execute("DELETE FROM combos WHERE id=? AND menu_scope='bulk'", (combo_id,))
        flash("Bulk option deleted. Existing orders remain unchanged.", "success")
        return redirect(url_for("admin_bulk"))

    @application.post("/admin/bulk/orders/<int:bill_id>/accept")
    @owner_required
    def accept_bulk_order(bill_id: int):
        con = get_db()
        now_iso = now_ist().isoformat(timespec="seconds")
        try:
            with transaction(con):
                bill = con.execute(
                    "SELECT id, is_bulk_request, approval_status, status, stock_deducted, payment_method "
                    "FROM bills WHERE id=?",
                    (bill_id,),
                ).fetchone()
                if bill is None:
                    abort(404, description="Bulk order not found.")
                if not bill["is_bulk_request"]:
                    flash(f"Order #{bill_id} is not a bulk request.", "error")
                    return redirect(url_for("admin_bulk"))
                if bill["approval_status"] != "pending" or bill["status"] != "active":
                    flash(f"Bulk order #{bill_id} is already {bill['approval_status']}.", "info")
                    return redirect(url_for("admin_bulk"))

                items = con.execute(
                    "SELECT product_id, product_name, qty FROM bill_items WHERE bill_id=?",
                    (bill_id,),
                ).fetchall()
                demand: dict[int, tuple[str, int]] = {}
                for it in items:
                    if it["product_id"] is None:
                        continue
                    pid = int(it["product_id"])
                    pname, prev = demand.get(pid, (it["product_name"], 0))
                    demand[pid] = (pname, prev + int(it["qty"]))

                for pid, (pname, total_qty) in demand.items():
                    upd = con.execute(
                        "UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?",
                        (total_qty, pid, total_qty),
                    )
                    if upd.rowcount != 1:
                        cur_stock = con.execute("SELECT stock FROM products WHERE id=?", (pid,)).fetchone()
                        avail = int(cur_stock["stock"]) if cur_stock else 0
                        raise OutOfStockError(f"{pname} (need {total_qty})", avail)

                new_pay_status = "cash_on_pickup" if bill["payment_method"] == "cash_on_pickup" else "unpaid"
                con.execute(
                    """UPDATE bills
                       SET approval_status='approved', stock_deducted=1,
                           approved_at=?, payment_status=?
                       WHERE id=? AND approval_status='pending' AND status='active'""",
                    (now_iso, new_pay_status, bill_id),
                )
        except OutOfStockError as exc:
            flash(
                f"Cannot accept bulk order #{bill_id}: '{exc.product_name}' only has {exc.available} in stock. "
                "Restock first and try again.",
                "error",
            )
            return redirect(url_for("admin_bulk"))

        flash(f"Bulk order #{bill_id} accepted! Stock deducted and customer payment is now unlocked.", "success")
        return redirect(url_for("admin_bulk"))

    @application.post("/admin/bulk/orders/<int:bill_id>/reject")
    @owner_required
    def reject_bulk_order(bill_id: int):
        con = get_db()
        reason = request.form.get("reason", "").strip()[:200] or "Declined by owner"
        now_iso = now_ist().isoformat(timespec="seconds")
        with transaction(con):
            cur = con.execute(
                """UPDATE bills
                   SET approval_status='rejected', status='voided', order_status='cancelled',
                       voided_at=?, void_reason=?, rejection_reason=?
                   WHERE id=? AND is_bulk_request=1 AND approval_status='pending' AND status='active'""",
                (now_iso, reason, reason, bill_id),
            )
        if cur.rowcount == 1:
            flash(f"Bulk order #{bill_id} rejected. No stock was deducted.", "info")
        else:
            flash(f"Bulk order #{bill_id} is no longer pending.", "info")
        return redirect(url_for("admin_bulk"))

    @application.errorhandler(400)
    @application.errorhandler(403)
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
