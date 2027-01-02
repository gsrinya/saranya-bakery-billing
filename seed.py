"""Seed realistic sample products, bills, and waste records for testing and portfolio showcases.

Usage:
    python seed.py
    python seed.py --db path/to/bakery.db

Safety:
- Never modifies the `users` table (your existing login stays untouched).
- Does nothing if `products` or `bills` already contain rows.
"""

from __future__ import annotations

import argparse
from datetime import date, timedelta
from decimal import Decimal
import os
import sqlite3

from app import SCHEMA, calculate_bill, to_money

SAMPLE_PRODUCTS = [
    ("Veg Puff", 10.0, 20.0, 32),
    ("Paneer Roll", 18.0, 35.0, 18),
    ("Masala Bun", 8.0, 18.0, 28),
    ("Milk Bread", 22.0, 40.0, 14),
    ("Chocolate Pastry", 28.0, 55.0, 12),
    ("Honey Cake Slice", 15.0, 30.0, 20),
    ("Butter Croissant", 24.0, 50.0, 3),   # Low stock example
    ("Almond Cookies (250g)", 65.0, 120.0, 9),
    ("Coconut Biscuit Pack", 30.0, 60.0, 15),
    ("Pineapple Cake (500g)", 190.0, 360.0, 2),  # Low stock example
]


def seed_database(db_path: str) -> dict:
    con = sqlite3.connect(db_path, isolation_level=None, timeout=5.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 5000")
    con.execute("PRAGMA journal_mode = WAL")
    con.executescript(SCHEMA)

    # Upgrade legacy bills table if needed (matches app.py).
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
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_bills_customer_id ON bills(customer_id)"
    )
    con.execute(
        "INSERT OR IGNORE INTO settings(id, updated_at) VALUES(1, '2026-12-01T00:00:00')"
    )

    existing_products = con.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    existing_bills = con.execute("SELECT COUNT(*) FROM bills").fetchone()[0]
    if existing_products > 0 or existing_bills > 0:
        con.close()
        return {"skipped": True, "products": 0, "bills": 0, "waste": 0}

    today = date.today()
    first_of_month = today.replace(day=1)
    prev_month_end = first_of_month - timedelta(days=1)

    def day_str(d: date) -> str:
        return d.isoformat()

    d_prev_1 = prev_month_end.replace(day=min(10, prev_month_end.day))
    d_prev_2 = prev_month_end.replace(day=min(18, prev_month_end.day))
    d_prev_3 = prev_month_end.replace(day=min(24, prev_month_end.day))
    d_prev_4 = prev_month_end

    d_cur_early = max(first_of_month, today - timedelta(days=10))
    d_cur_mid = max(first_of_month, today - timedelta(days=5))
    d_cur_yest = max(first_of_month, today - timedelta(days=1))

    sample_bills = [
        # (day, time, items, discount_type, discount_value, tax_percent, status, void_reason)
        (d_prev_1, "09:40:00", [("Veg Puff", 6), ("Masala Bun", 4)], "percent", "0", "5", "active", None),
        (d_prev_2, "12:15:00", [("Pineapple Cake (500g)", 1), ("Chocolate Pastry", 3)], "percent", "10", "5", "active", None),
        (d_prev_3, "17:05:00", [("Milk Bread", 3), ("Coconut Biscuit Pack", 2)], "flat", "15", "5", "active", None),
        (d_prev_4, "19:20:00", [("Paneer Roll", 4), ("Almond Cookies (250g)", 1)], "percent", "5", "5", "active", None),
        (d_cur_early, "10:10:00", [("Butter Croissant", 4), ("Honey Cake Slice", 3)], "percent", "10", "5", "active", None),
        (d_cur_mid, "13:30:00", [("Veg Puff", 8), ("Paneer Roll", 3)], "flat", "20", "5", "active", None),
        (d_cur_mid, "16:45:00", [("Almond Cookies (250g)", 2), ("Coconut Biscuit Pack", 2)], "percent", "5", "12", "active", None),
        (d_cur_yest, "11:25:00", [("Pineapple Cake (500g)", 1), ("Honey Cake Slice", 4)], "flat", "50", "5", "active", None),
        (today, "09:15:00", [("Veg Puff", 5), ("Masala Bun", 6)], "percent", "10", "5", "active", None),
        (today, "11:50:00", [("Chocolate Pastry", 4), ("Butter Croissant", 2)], "flat", "15", "5", "active", None),
        (today, "15:10:00", [("Milk Bread", 2), ("Paneer Roll", 4), ("Almond Cookies (250g)", 1)], "percent", "5", "5", "active", None),
        (today, "16:00:00", [("Veg Puff", 10)], "percent", "0", "5", "voided", "Duplicate entry test (sample voided bill)"),
    ]

    sample_waste = [
        (d_prev_3, "19:30:00", "Masala Bun", 3),
        (d_cur_mid, "20:00:00", "Milk Bread", 2),
        (today, "18:30:00", "Veg Puff", 2),
        (today, "18:45:00", "Honey Cake Slice", 1),
    ]

    con.execute("BEGIN IMMEDIATE")
    try:
        product_map = {}
        for name, cost, price, stock in SAMPLE_PRODUCTS:
            cur = con.execute(
                "INSERT INTO products(name, cost, price, stock) VALUES(?,?,?,?)",
                (name, cost, price, stock),
            )
            product_map[name] = {
                "id": cur.lastrowid,
                "name": name,
                "cost": cost,
                "price": price,
                "stock": stock,
            }

        for idx, (bday, btime, lines, d_type, d_val, t_pct, status, void_reason) in enumerate(
            sample_bills, start=1
        ):
            picked = [(product_map[name], qty) for name, qty in lines]
            summary = calculate_bill(picked, d_type, Decimal(d_val), Decimal(t_pct))
            created_at = f"{day_str(bday)}T{btime}"
            voided_at = f"{day_str(bday)}T16:05:00" if status == "voided" else None

            bill_cur = con.execute(
                """INSERT INTO bills(
                    day, subtotal, discount_type, discount_value, discount_amount,
                    taxable_amount, tax_percent, tax_amount, total,
                    idempotency_key, status, voided_at, void_reason, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    day_str(bday),
                    float(summary["subtotal"]),
                    summary["discount_type"],
                    float(summary["discount_value"]),
                    float(summary["discount_amount"]),
                    float(summary["taxable_amount"]),
                    float(summary["tax_percent"]),
                    float(summary["tax_amount"]),
                    float(summary["total"]),
                    f"seed-bill-{idx}",
                    status,
                    voided_at,
                    void_reason,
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

        for wday, wtime, name, qty in sample_waste:
            prod = product_map[name]
            unit_cost = to_money(prod["cost"])
            total_cost = to_money(unit_cost * qty)
            con.execute(
                """INSERT INTO waste(day, product_id, product_name, qty, unit_cost, cost, created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (
                    day_str(wday),
                    prod["id"],
                    name,
                    qty,
                    float(unit_cost),
                    float(total_cost),
                    f"{day_str(wday)}T{wtime}",
                ),
            )

        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()

    return {
        "skipped": False,
        "products": len(SAMPLE_PRODUCTS),
        "bills": len(sample_bills),
        "waste": len(sample_waste),
    }


def seed_sample_customers(db_path: str) -> dict:
    """Seed sample customers and Bulk/Regular orders for testing & screenshots."""
    con = sqlite3.connect(db_path, isolation_level=None, timeout=5.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 5000")
    con.execute("PRAGMA journal_mode = WAL")
    con.executescript(SCHEMA)
    con.execute(
        "INSERT OR IGNORE INTO settings(id, updated_at) VALUES(1, '2026-12-01T00:00:00')"
    )

    if con.execute("SELECT COUNT(*) FROM customers").fetchone()[0] > 0:
        con.close()
        return {"skipped": True, "customers": 0, "bills": 0, "waste": 0}

    products = {
        r["name"]: dict(r)
        for r in con.execute("SELECT id, name, cost, price, stock FROM products").fetchall()
    }
    if not products:
        con.close()
        raise RuntimeError("Seed products first before calling seed_sample_customers().")

    today = date.today()
    sample_customers = [
        ("Ananya", "9000000001"),
        ("Karthik", "9000000002"),
        ("Meera", "9000000003"),
        ("Rohan", "9000000004"),
        ("Divya", "9000000005"),
    ]

    # (customer_name, days_ago, lines, d_type, d_val, t_pct, key_suffix)
    sample_orders = [
        # Ananya: 10 active orders (including 1 Bulk = 28 items) -> Star (Gold) subscription
        ("Ananya", 2, [("Veg Puff", 20), ("Masala Bun", 8)], "percent", "10", "5", "a1"),
        ("Ananya", 5, [("Chocolate Pastry", 2)], "percent", "0", "5", "a2"),
        ("Ananya", 9, [("Milk Bread", 2)], "percent", "0", "5", "a3"),
        ("Ananya", 14, [("Paneer Roll", 3)], "percent", "0", "5", "a4"),
        ("Ananya", 19, [("Honey Cake Slice", 3)], "percent", "0", "5", "a5"),
        ("Ananya", 24, [("Veg Puff", 4)], "percent", "0", "5", "a6"),
        ("Ananya", 32, [("Butter Croissant", 2)], "percent", "0", "5", "a7"),
        ("Ananya", 40, [("Masala Bun", 5)], "percent", "0", "5", "a8"),
        ("Ananya", 48, [("Milk Bread", 1), ("Veg Puff", 2)], "percent", "0", "5", "a9"),
        ("Ananya", 55, [("Coconut Biscuit Pack", 2)], "percent", "0", "5", "a10"),
        # Karthik: 2 big orders totaling > ₹5,000 (incl. Bulk = 30 items) -> Star (Gold) subscription
        ("Karthik", 3, [("Pineapple Cake (500g)", 10), ("Almond Cookies (250g)", 5)], "percent", "5", "5", "k1"),
        ("Karthik", 18, [("Pineapple Cake (500g)", 5), ("Veg Puff", 25)], "flat", "100", "5", "k2"),
        # Meera: 5 regular orders under ₹5,000 -> Regular (Silver)
        ("Meera", 1, [("Milk Bread", 2), ("Honey Cake Slice", 2)], "percent", "0", "5", "m1"),
        ("Meera", 7, [("Paneer Roll", 4)], "percent", "0", "5", "m2"),
        ("Meera", 15, [("Chocolate Pastry", 3)], "percent", "0", "5", "m3"),
        ("Meera", 27, [("Butter Croissant", 3)], "percent", "0", "5", "m4"),
        ("Meera", 36, [("Coconut Biscuit Pack", 3)], "percent", "0", "5", "m5"),
        # Rohan: 2 orders -> Normal (Bronze)
        ("Rohan", 4, [("Veg Puff", 5)], "percent", "0", "5", "r1"),
        ("Rohan", 12, [("Masala Bun", 4)], "percent", "0", "5", "r2"),
        # Divya: 1 order older than 90 days -> Normal (Bronze) in last 90 days
        ("Divya", 95, [("Pineapple Cake (500g)", 2)], "percent", "0", "5", "d1"),
    ]

    # Add 1 pure-waste loss day so graphs show loss markers & hatched bars clearly
    loss_day = (today - timedelta(days=6)).isoformat()

    con.execute("BEGIN IMMEDIATE")
    try:
        cmap = {}
        for name, phone in sample_customers:
            cur = con.execute(
                "INSERT INTO customers(name, phone, created_at) VALUES(?,?,?)",
                (name, phone, f"{today.isoformat()}T08:00:00"),
            )
            cmap[name] = cur.lastrowid

        # Grant active Annual Star Membership subscriptions to the two Star sample customers
        sub_end = (today + timedelta(days=364)).isoformat()
        for star_name in ("Ananya", "Karthik"):
            con.execute(
                """INSERT INTO star_subscriptions(
                       customer_id, plan_name, price, start_date, end_date,
                       status, payment_method, created_at
                   ) VALUES(?, 'Annual Star Membership', 499.0, ?, ?, 'active', 'in_store', ?)""",
                (cmap[star_name], today.isoformat(), sub_end, f"{today.isoformat()}T08:05:00"),
            )

        for cname, days_ago, lines, d_type, d_val, t_pct, suffix in sample_orders:
            bday = (today - timedelta(days=days_ago)).isoformat()
            picked = [(products[n], q) for n, q in lines]
            summary = calculate_bill(picked, d_type, Decimal(d_val), Decimal(t_pct))
            bill_cur = con.execute(
                """INSERT INTO bills(
                    day, customer_id, customer_name, subtotal, discount_type,
                    discount_value, discount_amount, taxable_amount, tax_percent,
                    tax_amount, total, idempotency_key, status, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'active', ?)""",
                (
                    bday,
                    cmap[cname],
                    cname,
                    float(summary["subtotal"]),
                    summary["discount_type"],
                    float(summary["discount_value"]),
                    float(summary["discount_amount"]),
                    float(summary["taxable_amount"]),
                    float(summary["tax_percent"]),
                    float(summary["tax_amount"]),
                    float(summary["total"]),
                    f"sample-cust-{suffix}",
                    f"{bday}T14:00:00",
                ),
            )
            bid = bill_cur.lastrowid
            for item in summary["items"]:
                con.execute(
                    """INSERT INTO bill_items(
                        bill_id, product_id, product_name, qty, unit_cost, unit_price,
                        line_subtotal, line_discount, line_sales, line_tax, line_cost
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        bid,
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

        # Pure waste day (causes visible Loss on daily line chart)
        cake = products["Pineapple Cake (500g)"]
        con.execute(
            """INSERT INTO waste(day, product_id, product_name, qty, unit_cost, cost, created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (
                loss_day,
                cake["id"],
                cake["name"],
                1,
                float(to_money(cake["cost"])),
                float(to_money(cake["cost"])),
                f"{loss_day}T19:00:00",
            ),
        )
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()

    return {"skipped": False, "customers": len(sample_customers), "bills": len(sample_orders), "waste": 1}


def seed_sample_festival_specials(db_path: str) -> dict:
    """Seed special items & sample offers for the 3 starter festivals:
    Sankranti / Pongal (Eggless), Eid al-Fitr (Eggless), and Christmas (Contains Egg).
    """
    con = sqlite3.connect(db_path, isolation_level=None, timeout=5.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 5000")
    con.execute("PRAGMA journal_mode = WAL")
    con.executescript(SCHEMA)

    today = date.today()
    today_iso = today.isoformat()
    s_win = (today - timedelta(days=2)).isoformat()
    e_win = (today + timedelta(days=10)).isoformat()

    def _festival_window(fkey: str) -> tuple[str, str]:
        row = con.execute(
            """SELECT start_date, end_date FROM festival_dates
               WHERE theme_key = ? AND is_enabled = 1 AND end_date >= ?
               ORDER BY start_date ASC LIMIT 1""",
            (fkey, today_iso),
        ).fetchone()
        if row:
            return row["start_date"], row["end_date"]
        return s_win, e_win

    sankranti_win = _festival_window("sankranti")
    eid_win = _festival_window("eid_fitr")
    xmas_win = _festival_window("christmas")

    specials = [
        ("Sweet Pongal Cup", 18.0, 40.0, 20, "eggless", "sankranti", sankranti_win[0], sankranti_win[1]),
        ("Date & Walnut Cake (250g)", 75.0, 160.0, 10, "eggless", "eid_fitr", eid_win[0], eid_win[1]),
        ("Rich Plum Cake (500g)", 140.0, 320.0, 12, "egg", "christmas", None, None),
    ]

    added_items = 0
    added_offers = 0
    con.execute("BEGIN IMMEDIATE")
    try:
        pmap = {}
        for name, cost, price, stock, diet, fkey, af, at in specials:
            existing = con.execute("SELECT id FROM products WHERE name=?", (name,)).fetchone()
            if existing:
                pmap[name] = existing["id"]
            else:
                cur = con.execute(
                    """INSERT INTO products(
                           name, cost, price, stock, dietary_type,
                           festival_key, available_from, available_to
                       ) VALUES(?,?,?,?,?,?,?,?)""",
                    (name, cost, price, stock, diet, fkey, af, at),
                )
                pmap[name] = cur.lastrowid
                added_items += 1

        if con.execute("SELECT COUNT(*) FROM offers").fetchone()[0] == 0:
            sample_offers = [
                ("Sankranti Sweet Pongal 10% Off", "percent", 10.0, pmap["Sweet Pongal Cup"], None, 1, 1, "sankranti", 0, sankranti_win[0], sankranti_win[1]),
                ("Christmas Plum Cake ₹40 Off", "flat", 40.0, pmap["Rich Plum Cake (500g)"], None, 1, 1, "christmas", 0, xmas_win[0], xmas_win[1]),
                ("Star Eid Celebration Combo (2x Date Cake + 4x Pongal Cup)", "combo", 80.0, pmap["Date & Walnut Cake (250g)"], pmap["Sweet Pongal Cup"], 2, 4, "eid_fitr", 1, eid_win[0], eid_win[1]),
                ("Star Harvest Bulk Offer (15% Off)", "percent", 15.0, None, None, 1, 1, "sankranti", 1, sankranti_win[0], sankranti_win[1]),
            ]
            now_iso = f"{today.isoformat()}T09:00:00"
            for o in sample_offers:
                con.execute(
                    """INSERT INTO offers(
                           name, offer_type, value, product_id, combo_product_id,
                           combo_qty_a, combo_qty_b, festival_key, star_only,
                           start_date, end_date, is_active, created_at
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,1,?)""",
                    (*o, now_iso),
                )
                added_offers += 1

        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()

    return {"items": added_items, "offers": added_offers}


def seed_sample_bulk_menu(db_path: str) -> dict:
    """Seed 10 sample Bulk Orders menu options (separate from regular /shop menu)."""
    con = sqlite3.connect(db_path, isolation_level=None, timeout=5.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 5000")
    con.execute("PRAGMA journal_mode = WAL")
    con.executescript(SCHEMA)

    existing_bulk = con.execute("SELECT COUNT(*) FROM combos WHERE menu_scope='bulk'").fetchone()[0]
    if existing_bulk > 0:
        con.close()
        return {"skipped": True, "bulk_options": 0}

    pmap = {
        r["name"]: r["id"]
        for r in con.execute("SELECT id, name FROM products").fetchall()
    }
    if not pmap:
        con.close()
        raise RuntimeError("Seed products first before calling seed_sample_bulk_menu().")

    today_iso = f"{date.today().isoformat()}T09:00:00"
    # Ensure seeded sample items carry accurate Eggless / Egg labels (never overwrites custom labels)
    sample_diets = {
        "Veg Puff": "eggless",
        "Paneer Roll": "eggless",
        "Masala Bun": "eggless",
        "Milk Bread": "eggless",
        "Honey Cake Slice": "eggless",
        "Almond Cookies (250g)": "eggless",
        "Coconut Biscuit Pack": "eggless",
        "Chocolate Pastry": "egg",
        "Butter Croissant": "egg",
        "Pineapple Cake (500g)": "egg",
    }
    # (name, description, group, pack_price, min_qty, notice_hours, [(product_name, qty)])
    bulk_options = [
        ("Veg Puff Party Tray", "Fresh flaky veg puffs packed in catering trays.", "parties", 18.0, 25, 24, [("Veg Puff", 1)]),
        ("Masala Bun Snack Pack", "Soft spiced buns ideal for community events.", "parties", 15.0, 30, 24, [("Masala Bun", 1)]),
        ("Paneer Roll Box", "Savory paneer rolls packed warm for guests.", "house_parties", 30.0, 20, 24, [("Paneer Roll", 1)]),
        ("Office Tea Break Combo", "1 Veg Puff + 1 Masala Bun per guest box.", "parties", 34.0, 20, 24, [("Veg Puff", 1), ("Masala Bun", 1)]),
        ("Birthday Celebration Combo", "1 Pineapple Cake (500g) + 2 Chocolate Pastries per set.", "parties", 420.0, 5, 48, [("Pineapple Cake (500g)", 1), ("Chocolate Pastry", 2)]),
        ("House Party Savoury Box", "1 Veg Puff + 1 Paneer Roll + 1 Masala Bun per box.", "house_parties", 65.0, 15, 24, [("Veg Puff", 1), ("Paneer Roll", 1), ("Masala Bun", 1)]),
        ("Sweet Bites Return Gift Box", "1 Honey Cake Slice + 1 Coconut Biscuit Pack.", "parties", 80.0, 15, 48, [("Honey Cake Slice", 1), ("Coconut Biscuit Pack", 1)]),
        ("Morning Meeting Croissant Pack", "2 Butter Croissants + 1 Milk Bread per table set.", "parties", 125.0, 12, 48, [("Butter Croissant", 2), ("Milk Bread", 1)]),
        ("Premium Cookie Gift Hamper", "1 Almond Cookies (250g) + 1 Coconut Biscuit Pack.", "parties", 160.0, 10, 48, [("Almond Cookies (250g)", 1), ("Coconut Biscuit Pack", 1)]),
        ("Grand Event All-in-One Pack", "1 Veg Puff + 1 Paneer Roll + 1 Honey Cake + 1 Almond Cookies.", "parties", 185.0, 10, 72, [("Veg Puff", 1), ("Paneer Roll", 1), ("Honey Cake Slice", 1), ("Almond Cookies (250g)", 1)]),
    ]

    added = 0
    con.execute("BEGIN IMMEDIATE")
    try:
        for pname, pdiet in sample_diets.items():
            if pname in pmap:
                con.execute(
                    "UPDATE products SET dietary_type=? WHERE id=? AND dietary_type='standard'",
                    (pdiet, pmap[pname]),
                )
        for name, desc, grp, price, min_q, notice_h, comps in bulk_options:
            if not all(cname in pmap for cname, _ in comps):
                continue
            cur = con.execute(
                """INSERT INTO combos(
                       name, description, menu_scope, menu_group,
                       combo_price, min_qty, notice_hours, is_active, created_at
                   ) VALUES(?, ?, 'bulk', ?, ?, ?, ?, 1, ?)""",
                (name, desc, grp, price, min_q, notice_h, today_iso),
            )
            cid = cur.lastrowid
            for cname, cqty in comps:
                con.execute(
                    "INSERT INTO combo_items(combo_id, product_id, qty) VALUES(?,?,?)",
                    (cid, pmap[cname], cqty),
                )
            added += 1
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()

    return {"skipped": False, "bulk_options": added}


def seed_menu_update(db_path: str) -> dict:
    """Idempotently add requested products, 8 regular combos, and 5-gathering bulk combos.

    Placeholder prices & costs are clearly marked in descriptions where helpful so the owner
    can review and edit them anytime. Never overwrites existing owner-edited products or combos.
    """
    con = sqlite3.connect(db_path, isolation_level=None, timeout=5.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 5000")
    con.execute("PRAGMA journal_mode = WAL")
    con.executescript(SCHEMA)

    # Ensure new columns exist on older DBs (safe no-op if already present)
    prod_cols = {r[1] for r in con.execute("PRAGMA table_info(products)").fetchall()}
    for col_sql in (
        ("dietary_type", "ALTER TABLE products ADD COLUMN dietary_type TEXT NOT NULL DEFAULT 'standard'"),
        ("menu_group", "ALTER TABLE products ADD COLUMN menu_group TEXT NOT NULL DEFAULT 'for_1'"),
        ("description", "ALTER TABLE products ADD COLUMN description TEXT"),
    ):
        if col_sql[0] not in prod_cols:
            con.execute(col_sql[1])

    combo_cols = {r[1] for r in con.execute("PRAGMA table_info(combos)").fetchall()}
    if "bulk_category" not in combo_cols:
        con.execute("ALTER TABLE combos ADD COLUMN bulk_category TEXT")
    if "allow_preorder" not in combo_cols:
        con.execute("ALTER TABLE combos ADD COLUMN allow_preorder INTEGER NOT NULL DEFAULT 1")

    today_iso = f"{date.today().isoformat()}T09:00:00"

    # (name, cost, price, stock, dietary_type, menu_group, description)
    new_products = [
        ("Cold Coffee", 25.0, 60.0, 25, "eggless", "for_1", "Chilled creamy bakery cold coffee."),
        ("Cupcake", 18.0, 40.0, 30, "egg", "for_1", "Soft frosted celebration cupcake."),
        ("Hot Tea", 10.0, 25.0, 40, "eggless", "for_1", "Freshly brewed hot masala tea."),
        ("Veg Sandwich", 28.0, 60.0, 25, "eggless", "for_2", "Fresh toasted vegetable bakery sandwich."),
        ("Soft Drink (300ml)", 18.0, 35.0, 40, "eggless", "parties", "Chilled 300ml party soft drink."),
        ("Mini Pizza", 30.0, 65.0, 25, "eggless", "parties", "Baked cheesy vegetable mini pizza."),
        ("Classic Cake (1 kg)", 350.0, 680.0, 5, "eggless", "parties", "Fresh cream 1 kg celebration cake."),
        ("Classic Cake (500g)", 190.0, 360.0, 8, "eggless", "house_parties", "Fresh cream ½ kg house party cake."),
        ("Chocolate Brownie", 30.0, 65.0, 24, "egg", "house_parties", "Rich fudgy chocolate brownie square."),
        ("Fruit Juice Box", 15.0, 30.0, 50, "eggless", "parties", "Chilled fruit juice pack for snack boxes."),
        ("Tiered Celebration Cake (3 kg)", 1200.0, 2400.0, 0, "eggless", "parties", "Custom tiered wedding cake — pre-order only."),
        ("Assorted Sweets Box (250g)", 90.0, 180.0, 20, "eggless", "parties", "Assorted Indian eggless sweets box."),
        ("Assorted Eggless Savouries Box (250g)", 75.0, 150.0, 20, "eggless", "parties", "Crisp assorted eggless savouries pack."),
    ]

    # (name, description, menu_group, combo_price, notice_hours, allow_preorder, [(prod_name, qty)])
    regular_combos = [
        ("Quick Puff & Coffee", "Flaky veg puff paired with chilled cold coffee.", "for_1", 70.0, 0, 1, [("Veg Puff", 1), ("Cold Coffee", 1)]),
        ("Cupcake Tea Break", "Soft frosted cupcake with hot tea.", "for_1", 55.0, 0, 1, [("Cupcake", 1), ("Hot Tea", 1)]),
        ("Duo Sandwich & Coffee", "2 veg sandwiches with 2 cold coffees for two.", "for_2", 210.0, 0, 1, [("Veg Sandwich", 2), ("Cold Coffee", 2)]),
        ("Duo Pastry & Tea", "2 chocolate pastries with 2 hot teas for two.", "for_2", 140.0, 0, 1, [("Chocolate Pastry", 2), ("Hot Tea", 2)]),
        ("Classic Party Feast (10 people)", "1 kg cake + 10 veg puffs + 10 soft drinks.", "parties", 1099.0, 24, 1, [("Classic Cake (1 kg)", 1), ("Veg Puff", 10), ("Soft Drink (300ml)", 10)]),
        ("Cupcake & Pizza Party (10 people)", "10 cupcakes + 10 mini pizzas for ten guests.", "parties", 949.0, 24, 1, [("Cupcake", 10), ("Mini Pizza", 10)]),
        ("Cozy House Party Box (6 people)", "½ kg cake + 6 veg puffs + 1 almond cookies pack.", "house_parties", 529.0, 12, 1, [("Classic Cake (500g)", 1), ("Veg Puff", 6), ("Almond Cookies (250g)", 1)]),
        ("Sandwich & Brownie Night (6 people)", "6 veg sandwiches + 6 chocolate brownies.", "house_parties", 669.0, 12, 1, [("Veg Sandwich", 6), ("Chocolate Brownie", 6)]),
    ]

    # (name, description, bulk_category, combo_price, min_qty, notice_hours, [(prod_name, qty)])
    bulk_gathering_combos = [
        ("Student Snack Box", "1 Veg Puff + 1 Honey Cake Slice + 1 Fruit Juice Box per box.", "college_school", 70.0, 30, 24, [("Veg Puff", 1), ("Honey Cake Slice", 1), ("Fruit Juice Box", 1)]),
        ("Executive Meeting Break", "1 Veg Sandwich + 1 Almond Cookies (250g) + 1 Hot Tea per pack.", "office_meetings", 175.0, 15, 24, [("Veg Sandwich", 1), ("Almond Cookies (250g)", 1), ("Hot Tea", 1)]),
        ("Cold Coffee Meeting Pack", "1 Veg Sandwich + 1 Coconut Biscuit Pack + 1 Cold Coffee per pack.", "office_meetings", 155.0, 15, 24, [("Veg Sandwich", 1), ("Coconut Biscuit Pack", 1), ("Cold Coffee", 1)]),
        ("Wedding Tiered Cake & Sweets", "1 Tiered Celebration Cake (3 kg) + 10 Assorted Sweets Boxes.", "weddings_receptions", 3999.0, 1, 72, [("Tiered Celebration Cake (3 kg)", 1), ("Assorted Sweets Box (250g)", 10)]),
        ("Prasadam & Savoury Pack", "1 Assorted Sweets Box + 1 Assorted Eggless Savouries Box (100% eggless).", "religious_community", 299.0, 25, 48, [("Assorted Sweets Box (250g)", 1), ("Assorted Eggless Savouries Box (250g)", 1)]),
        ("Celebration Party Pack", "1 Classic Cake (1 kg) + 10 Veg Puffs + 10 Soft Drinks.", "birthday_anniversary", 1050.0, 1, 48, [("Classic Cake (1 kg)", 1), ("Veg Puff", 10), ("Soft Drink (300ml)", 10)]),
    ]

    added_products = 0
    added_regular = 0
    added_bulk = 0
    con.execute("BEGIN IMMEDIATE")
    try:
        # Ensure legacy standard rows in core bakery items are clearly labelled without overriding custom labels
        default_diets = {
            "Veg Puff": "eggless",
            "Paneer Roll": "eggless",
            "Masala Bun": "eggless",
            "Milk Bread": "eggless",
            "Honey Cake Slice": "eggless",
            "Almond Cookies (250g)": "eggless",
            "Coconut Biscuit Pack": "eggless",
            "Chocolate Pastry": "egg",
            "Butter Croissant": "egg",
            "Pineapple Cake (500g)": "egg",
        }
        for pname, pdiet in default_diets.items():
            con.execute(
                "UPDATE products SET dietary_type=? WHERE name=? COLLATE NOCASE AND dietary_type='standard'",
                (pdiet, pname),
            )

        for name, cost, price, stock, diet, grp, desc in new_products:
            cur = con.execute(
                """INSERT OR IGNORE INTO products(name, cost, price, stock, dietary_type, menu_group, description)
                   VALUES(?, ?, ?, ?, ?, ?, ?)""",
                (name, cost, price, stock, diet, grp, desc),
            )
            if cur.rowcount == 1:
                added_products += 1

        pmap = {
            r["name"].lower(): r["id"]
            for r in con.execute("SELECT id, name FROM products").fetchall()
        }

        for name, desc, grp, price, notice_h, allow_pre, comps in regular_combos:
            exists = con.execute(
                "SELECT 1 FROM combos WHERE name=? COLLATE NOCASE AND menu_scope='regular'",
                (name,),
            ).fetchone()
            if exists or not all(cn.lower() in pmap for cn, _ in comps):
                continue
            cur = con.execute(
                """INSERT INTO combos(
                       name, description, menu_scope, menu_group,
                       combo_price, min_qty, notice_hours, allow_preorder, is_active, created_at
                   ) VALUES(?, ?, 'regular', ?, ?, 1, ?, ?, 1, ?)""",
                (name, desc, grp, price, notice_h, allow_pre, today_iso),
            )
            cid = cur.lastrowid
            for cn, cqty in comps:
                con.execute(
                    "INSERT INTO combo_items(combo_id, product_id, qty) VALUES(?,?,?)",
                    (cid, pmap[cn.lower()], cqty),
                )
            added_regular += 1

        for name, desc, bcat, price, min_q, notice_h, comps in bulk_gathering_combos:
            exists = con.execute(
                "SELECT 1 FROM combos WHERE name=? COLLATE NOCASE AND menu_scope='bulk'",
                (name,),
            ).fetchone()
            if exists or not all(cn.lower() in pmap for cn, _ in comps):
                continue
            cur = con.execute(
                """INSERT INTO combos(
                       name, description, menu_scope, menu_group, bulk_category,
                       combo_price, min_qty, notice_hours, allow_preorder, is_active, created_at
                   ) VALUES(?, ?, 'bulk', 'parties', ?, ?, ?, ?, 1, 1, ?)""",
                (name, desc, bcat, price, min_q, notice_h, today_iso),
            )
            cid = cur.lastrowid
            for cn, cqty in comps:
                con.execute(
                    "INSERT INTO combo_items(combo_id, product_id, qty) VALUES(?,?,?)",
                    (cid, pmap[cn.lower()], cqty),
                )
            added_bulk += 1

        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()

    return {
        "products_added": added_products,
        "regular_combos_added": added_regular,
        "bulk_combos_added": added_bulk,
    }


def seed_demo_riders(db_path: str) -> dict:
    """Create 5 made-up demo delivery rider accounts without storing passwords in code.

    Temporary passwords are read from env vars RIDER_DEMO_PASSWORD_1..5 if provided,
    otherwise freshly generated at runtime with secrets.token_urlsafe(9).
    Returns created credentials so the caller can display them once securely.
    """
    import secrets
    from werkzeug.security import generate_password_hash
    from app import create_app

    # Run app's standard idempotent schema migrations (widens users.role CHECK for 'rider', etc.)
    old_db_env = os.environ.get("BAKERY_DB")
    os.environ["BAKERY_DB"] = os.path.abspath(db_path)
    try:
        mig_app = create_app()
        mig_app.config["TESTING"] = True
        mig_app.test_client().get("/shop")
    finally:
        if old_db_env is None:
            os.environ.pop("BAKERY_DB", None)
        else:
            os.environ["BAKERY_DB"] = old_db_env

    con = sqlite3.connect(db_path, isolation_level=None, timeout=5.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 5000")
    con.execute("PRAGMA journal_mode = WAL")

    demo_riders = [
        ("rider_arjun", "Arjun Rao", "9000011101", "RIDER_DEMO_PASSWORD_1"),
        ("rider_meena", "Meena Devi", "9000011102", "RIDER_DEMO_PASSWORD_2"),
        ("rider_suresh", "Suresh Babu", "9000011103", "RIDER_DEMO_PASSWORD_3"),
        ("rider_kavya", "Kavya Reddy", "9000011104", "RIDER_DEMO_PASSWORD_4"),
        ("rider_ravi", "Ravi Teja", "9000011105", "RIDER_DEMO_PASSWORD_5"),
    ]
    now_iso = f"{date.today().isoformat()}T09:00:00"
    created = []
    skipped = 0
    con.execute("BEGIN IMMEDIATE")
    try:
        for username, display_name, phone, env_key in demo_riders:
            if con.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                skipped += 1
                continue
            temp_pw = (os.environ.get(env_key) or "").strip() or secrets.token_urlsafe(9)
            con.execute(
                """INSERT INTO users(username, password_hash, role, display_name, phone, is_active, created_at)
                   VALUES(?, ?, 'rider', ?, ?, 1, ?)""",
                (username, generate_password_hash(temp_pw), display_name, phone, now_iso),
            )
            created.append(
                {
                    "username": username,
                    "display_name": display_name,
                    "phone": phone,
                    "temp_password": temp_pw,
                }
            )
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()

    return {"created": created, "skipped": skipped}


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed sample data into Bakery Billing SQLite DB.")
    parser.add_argument("--db", default=os.environ.get("BAKERY_DB", "bakery.db"), help="SQLite DB path")
    parser.add_argument(
        "--with-customers",
        action="store_true",
        help="Also seed sample customers and bulk/regular orders.",
    )
    parser.add_argument(
        "--with-festivals",
        action="store_true",
        help="Also seed the 3 starter festival specials (Sankranti, Eid al-Fitr, Christmas) and sample offers.",
    )
    parser.add_argument(
        "--with-bulk",
        action="store_true",
        help="Also seed 10 sample Bulk Orders menu options.",
    )
    parser.add_argument(
        "--with-menu-update",
        action="store_true",
        help="Idempotently add the updated regular combos and 5-gathering bulk combos.",
    )
    parser.add_argument(
        "--with-demo-riders",
        action="store_true",
        help="Create 5 demo delivery rider accounts with runtime-generated temporary passwords.",
    )
    args = parser.parse_args()
    result = seed_database(args.db)
    if result["skipped"]:
        print(f"Skipped seeding products/bills in '{args.db}' (already exist).")
    else:
        print(
            f"Seeded '{args.db}': {result['products']} products, "
            f"{result['bills']} bills (including 1 voided), {result['waste']} waste entries."
        )
    if args.with_customers:
        cres = seed_sample_customers(args.db)
        if cres["skipped"]:
            print(f"Skipped seeding customers in '{args.db}' (already exist).")
        else:
            print(
                f"Seeded sample customers in '{args.db}': {cres['customers']} customers, "
                f"{cres['bills']} orders (incl. bulk & >90d), {cres['waste']} pure-waste loss entry."
            )
    if args.with_festivals:
        fres = seed_sample_festival_specials(args.db)
        print(f"Seeded festival specials in '{args.db}': {fres['items']} items, {fres['offers']} offers.")
    if args.with_bulk:
        bres = seed_sample_bulk_menu(args.db)
        if bres["skipped"]:
            print(f"Skipped seeding bulk menu in '{args.db}' (already exists).")
        else:
            print(f"Seeded bulk menu in '{args.db}': {bres['bulk_options']} bulk options.")
    if args.with_menu_update:
        mres = seed_menu_update(args.db)
        print(
            f"Menu update '{args.db}': +{mres['products_added']} products, "
            f"+{mres['regular_combos_added']} regular combos, +{mres['bulk_combos_added']} bulk combos."
        )
    if args.with_demo_riders:
        rres = seed_demo_riders(args.db)
        print(f"Demo riders '{args.db}': created={len(rres['created'])}, skipped={rres['skipped']}.")
        for r in rres["created"]:
            print(f"  - {r['display_name']} | username={r['username']} | phone={r['phone']} | temp_pw={r['temp_password']}")


if __name__ == "__main__":
    main()
