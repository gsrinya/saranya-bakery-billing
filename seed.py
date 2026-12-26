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


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed sample data into Bakery Billing SQLite DB.")
    parser.add_argument("--db", default=os.environ.get("BAKERY_DB", "bakery.db"), help="SQLite DB path")
    args = parser.parse_args()
    result = seed_database(args.db)
    if result["skipped"]:
        print(f"Skipped seeding '{args.db}' because products or bills already exist.")
    else:
        print(
            f"Seeded '{args.db}': {result['products']} products, "
            f"{result['bills']} bills (including 1 voided), {result['waste']} waste entries."
        )


if __name__ == "__main__":
    main()
