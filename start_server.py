"""Production entrypoint for Railway / Gunicorn.

- Ensures the SQLite database directory (e.g. /data) exists.
- Initializes schema and, when BAKERY_SEED_SAMPLE=1 on an empty DB, loads sample data idempotently.
- Execs Gunicorn with 1 worker + 8 threads (best fit for SQLite WAL + in-memory rate limiter).
"""

import os
import sys

from app import create_app


def bootstrap_db() -> None:
    db_path = os.environ.get("BAKERY_DB", "bakery.db")
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    app = create_app()
    app.config["DB"] = db_path
    with app.test_client() as client:
        # Triggers schema creation, migrations, and env-based initial owner seed if configured.
        client.get("/health")
        client.get("/shop")

    if os.environ.get("BAKERY_SEED_SAMPLE") == "1":
        from seed import (
            seed_database,
            seed_menu_update,
            seed_sample_bulk_menu,
            seed_sample_customers,
            seed_sample_festival_specials,
        )

        seed_database(db_path)
        seed_sample_customers(db_path)
        seed_sample_festival_specials(db_path)
        seed_sample_bulk_menu(db_path)
        seed_menu_update(db_path)


def main() -> None:
    bootstrap_db()
    port = os.environ.get("PORT", "8000")
    cmd = [
        "gunicorn",
        "app:app",
        "--bind",
        f"0.0.0.0:{port}",
        "--workers",
        "1",
        "--threads",
        "8",
        "--timeout",
        "60",
        "--access-logfile",
        "-",
    ]
    os.execvp(cmd[0], cmd)


if __name__ == "__main__":
    main()
