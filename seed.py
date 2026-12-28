"""Seed realistic sample products, bills, and waste records for demos/portfolio.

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


def seed_demo_customers(db_path: str) -> dict:
    """Seed made-up customers and Bulk/Regular orders for testing & screenshots."""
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
        raise RuntimeError("Seed products first before calling seed_demo_customers().")

    today = date.today()
    demo_customers = [
        ("Ananya Demo", "9000000001"),
        ("Karthik Demo", "9000000002"),
        ("Meera Demo", "9000000003"),
        ("Rohan Demo", "9000000004"),
        ("Divya Demo", "9000000005"),
    ]

    # (customer_name, days_ago, lines, d_type, d_val, t_pct, key_suffix)
    demo_orders = [
        # Ananya Demo: 10 active orders (including 1 Bulk = 28 items) -> Star (Gold) by orders
        ("Ananya Demo", 2, [("Veg Puff", 20), ("Masala Bun", 8)], "percent", "10", "5", "a1"),
        ("Ananya Demo", 5, [("Chocolate Pastry", 2)], "percent", "0", "5", "a2"),
        ("Ananya Demo", 9, [("Milk Bread", 2)], "percent", "0", "5", "a3"),
        ("Ananya Demo", 14, [("Paneer Roll", 3)], "percent", "0", "5", "a4"),
        ("Ananya Demo", 19, [("Honey Cake Slice", 3)], "percent", "0", "5", "a5"),
        ("Ananya Demo", 24, [("Veg Puff", 4)], "percent", "0", "5", "a6"),
        ("Ananya Demo", 32, [("Butter Croissant", 2)], "percent", "0", "5", "a7"),
        ("Ananya Demo", 40, [("Masala Bun", 5)], "percent", "0", "5", "a8"),
        ("Ananya Demo", 48, [("Milk Bread", 1), ("Veg Puff", 2)], "percent", "0", "5", "a9"),
        ("Ananya Demo", 55, [("Coconut Biscuit Pack", 2)], "percent", "0", "5", "a10"),
        # Karthik Demo: 2 big orders totaling > ₹5,000 (incl. Bulk = 30 items) -> Star (Gold) by spend
        ("Karthik Demo", 3, [("Pineapple Cake (500g)", 10), ("Almond Cookies (250g)", 5)], "percent", "5", "5", "k1"),
        ("Karthik Demo", 18, [("Pineapple Cake (500g)", 5), ("Veg Puff", 25)], "flat", "100", "5", "k2"),
        # Meera Demo: 5 regular orders under ₹5,000 -> Regular (Silver)
        ("Meera Demo", 1, [("Milk Bread", 2), ("Honey Cake Slice", 2)], "percent", "0", "5", "m1"),
        ("Meera Demo", 7, [("Paneer Roll", 4)], "percent", "0", "5", "m2"),
        ("Meera Demo", 15, [("Chocolate Pastry", 3)], "percent", "0", "5", "m3"),
        ("Meera Demo", 27, [("Butter Croissant", 3)], "percent", "0", "5", "m4"),
        ("Meera Demo", 36, [("Coconut Biscuit Pack", 3)], "percent", "0", "5", "m5"),
        # Rohan Demo: 2 orders -> Normal (Bronze)
        ("Rohan Demo", 4, [("Veg Puff", 5)], "percent", "0", "5", "r1"),
        ("Rohan Demo", 12, [("Masala Bun", 4)], "percent", "0", "5", "r2"),
        # Divya Demo: 1 order older than 90 days -> Normal (Bronze) in last 90 days
        ("Divya Demo", 95, [("Pineapple Cake (500g)", 2)], "percent", "0", "5", "d1"),
    ]

    # Add 1 pure-waste loss day so graphs show loss markers & hatched bars clearly
    loss_day = (today - timedelta(days=6)).isoformat()

    con.execute("BEGIN IMMEDIATE")
    try:
        cmap = {}
        for name, phone in demo_customers:
            cur = con.execute(
                "INSERT INTO customers(name, phone, created_at) VALUES(?,?,?)",
                (name, phone, f"{today.isoformat()}T08:00:00"),
            )
            cmap[name] = cur.lastrowid

        # Grant active Annual Star Membership subscriptions to the two Star demo customers
        sub_end = (today + timedelta(days=364)).isoformat()
        for star_name in ("Ananya Demo", "Karthik Demo"):
            con.execute(
                """INSERT INTO star_subscriptions(
                       customer_id, plan_name, price, start_date, end_date,
                       status, payment_method, created_at
                   ) VALUES(?, 'Annual Star Membership', 499.0, ?, ?, 'active', 'in_store', ?)""",
                (cmap[star_name], today.isoformat(), sub_end, f"{today.isoformat()}T08:05:00"),
            )

        for cname, days_ago, lines, d_type, d_val, t_pct, suffix in demo_orders:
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
                    f"demo-cust-{suffix}",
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

    return {"skipped": False, "customers": len(demo_customers), "bills": len(demo_orders), "waste": 1}


def seed_demo_festival_specials(db_path: str) -> dict:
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
    s_win = (today - timedelta(days=2)).isoformat()
    e_win = (today + timedelta(days=10)).isoformat()

    specials = [
        ("Sweet Pongal Cup", 18.0, 40.0, 20, "eggless", "sankranti", s_win, e_win),
        ("Date & Walnut Cake (250g)", 75.0, 160.0, 10, "eggless", "eid_fitr", s_win, e_win),
        ("Rich Plum Cake (500g)", 140.0, 320.0, 12, "egg", "christmas", s_win, e_win),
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
            demo_offers = [
                ("Sankranti Sweet Pongal 10% Off", "percent", 10.0, pmap["Sweet Pongal Cup"], None, 1, 1, "sankranti", 0, s_win, e_win),
                ("Christmas Plum Cake ₹40 Off", "flat", 40.0, pmap["Rich Plum Cake (500g)"], None, 1, 1, "christmas", 0, s_win, e_win),
                ("Star Eid Celebration Combo (2x Date Cake + 4x Pongal Cup)", "combo", 80.0, pmap["Date & Walnut Cake (250g)"], pmap["Sweet Pongal Cup"], 2, 4, "eid_fitr", 1, s_win, e_win),
                ("Star Harvest Bulk Offer (15% Off)", "percent", 15.0, None, None, 1, 1, "sankranti", 1, s_win, e_win),
            ]
            now_iso = f"{today.isoformat()}T09:00:00"
            for o in demo_offers:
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


def seed_demo_bulk_menu(db_path: str) -> dict:
    """Seed 10 demo Bulk Orders menu options (separate from regular /shop menu)."""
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
        raise RuntimeError("Seed products first before calling seed_demo_bulk_menu().")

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
        ("Masala Bun Snack Pack", "Soft spiced buns ideal for community events.", "other_events", 15.0, 30, 24, [("Masala Bun", 1)]),
        ("Paneer Roll Box", "Savory paneer rolls packed warm for guests.", "house_parties", 30.0, 20, 24, [("Paneer Roll", 1)]),
        ("Office Tea Break Combo", "1 Veg Puff + 1 Masala Bun per guest box.", "other_events", 34.0, 20, 24, [("Veg Puff", 1), ("Masala Bun", 1)]),
        ("Birthday Celebration Combo", "1 Pineapple Cake (500g) + 2 Chocolate Pastries per set.", "parties", 420.0, 5, 48, [("Pineapple Cake (500g)", 1), ("Chocolate Pastry", 2)]),
        ("House Party Savoury Box", "1 Veg Puff + 1 Paneer Roll + 1 Masala Bun per box.", "house_parties", 65.0, 15, 24, [("Veg Puff", 1), ("Paneer Roll", 1), ("Masala Bun", 1)]),
        ("Sweet Bites Return Gift Box", "1 Honey Cake Slice + 1 Coconut Biscuit Pack.", "parties", 80.0, 15, 48, [("Honey Cake Slice", 1), ("Coconut Biscuit Pack", 1)]),
        ("Morning Meeting Croissant Pack", "2 Butter Croissants + 1 Milk Bread per table set.", "other_events", 125.0, 12, 48, [("Butter Croissant", 2), ("Milk Bread", 1)]),
        ("Premium Cookie Gift Hamper", "1 Almond Cookies (250g) + 1 Coconut Biscuit Pack.", "other_events", 160.0, 10, 48, [("Almond Cookies (250g)", 1), ("Coconut Biscuit Pack", 1)]),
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed sample data into Bakery Billing SQLite DB.")
    parser.add_argument("--db", default=os.environ.get("BAKERY_DB", "bakery.db"), help="SQLite DB path")
    parser.add_argument(
        "--with-customers",
        action="store_true",
        help="Also seed made-up demo customers and bulk/regular orders.",
    )
    parser.add_argument(
        "--with-festivals",
        action="store_true",
        help="Also seed the 3 starter festival specials (Sankranti, Eid al-Fitr, Christmas) and sample offers.",
    )
    parser.add_argument(
        "--with-bulk",
        action="store_true",
        help="Also seed 10 demo Bulk Orders menu options.",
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
        cres = seed_demo_customers(args.db)
        if cres["skipped"]:
            print(f"Skipped seeding customers in '{args.db}' (already exist).")
        else:
            print(
                f"Seeded made-up customers in '{args.db}': {cres['customers']} customers, "
                f"{cres['bills']} orders (incl. bulk & >90d), {cres['waste']} pure-waste loss entry."
            )
    if args.with_festivals:
        fres = seed_demo_festival_specials(args.db)
        print(f"Seeded festival specials in '{args.db}': {fres['items']} items, {fres['offers']} offers.")
    if args.with_bulk:
        bres = seed_demo_bulk_menu(args.db)
        if bres["skipped"]:
            print(f"Skipped seeding bulk menu in '{args.db}' (already exists).")
        else:
            print(f"Seeded bulk menu in '{args.db}': {bres['bulk_options']} bulk options.")


if __name__ == "__main__":
    main()
