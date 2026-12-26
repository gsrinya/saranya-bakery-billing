# SARANYA BAKERY — Billing & Profit/Loss App

> *AS PURE AS SWAMIJI BLESSINGS*

A simple, mobile-friendly bakery billing, inventory, waste tracking, and profit & loss web app built with **Python, Flask, and SQLite**. All amounts are formatted in **Indian rupees (₹)**.

> **Note on sample data:** The screenshots and `seed.py` use sample products, bills, and waste records created for demonstration and portfolio preview. They are not real customer sales.

---

## Features

- **Authentication & security**
  - One-time `/setup` screen to create the owner account (automatically locked once a user exists).
  - Password hashing with Werkzeug (`generate_password_hash` / `check_password_hash`).
  - Change password page (`/account/password`) and login rate limiting (locks after 5 failed attempts for 5 minutes).
  - Per-session CSRF token checked with `hmac.compare_digest` on every `POST` request.
  - `SECRET_KEY` read from environment variable (random ephemeral key in local dev if unset).
  - Strict nonce-based `Content-Security-Policy`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, `HttpOnly` and `SameSite=Lax` cookies.
- **Billing & receipts**
  - Touch-friendly `−` / `+` quantity steppers, live item search, and a sticky bottom total bar on phones.
  - Supports **both percentage (`%`) and flat rupee (`₹`) discounts**, plus **GST / tax (`%`)**.
  - Exact money math using Python's `Decimal` (`ROUND_HALF_UP` to 2 decimal places) with running-total allocation so per-item discount and tax never round negative.
  - **Double-submit protection** (client button disable + server-side unique `idempotency_key` on `bills`).
  - **Printable receipt page** (`/bills/<id>`) with `@media print` styling and configurable shop name & caption (`BAKERY_NAME`, `BAKERY_CAPTION`).
  - **Void / Cancel bill** (`/bills/<id>/void`) restores stock for active products, displays a red `VOIDED` stamp, and excludes the bill from profit & loss reports.
- **Products, stock & waste**
  - Add, edit (with strict `seen_stock` optimistic locking so concurrent sales are never silently overwritten), delete, and quick **+Restock** products.
  - Historical snapshot design: `bill_items` and `waste` copy name, cost, and price at entry time so editing or deleting a product never changes old bills or reports.
  - Gentle warning when a selling price is set below cost.
  - Record waste (`POST /waste/<id>`) with recent waste log and **Undo** support.
- **Profit & loss reports**
  - Daily per-product breakdown and monthly summary using SQL `UNION ALL` across active `bill_items` and `waste`.
  - **Formula:** `Profit = Sales (after discount, without tax) − Cost of items sold or wasted`
  - Tax collected is displayed separately for reference and never counted as profit.
- **Mobile-first design**
  - Single-row desktop header; compact 2-row header on phones.
  - Tables automatically switch to compact card layouts with `44px` touch targets on narrow phone screens.

---

## Screenshots

### Billing (Desktop & Mobile)
| Desktop (`1280×800`) | Mobile (`390×844`) |
| :---: | :---: |
| ![Desktop billing screen](docs/screenshots/billing-desktop.png) | ![Mobile billing screen](docs/screenshots/billing-mobile.png) |

### Printable Receipt & Bills History
| Printable Receipt (`SARANYA BAKERY`) | Recent Bills (Active & Voided) |
| :---: | :---: |
| ![Printable receipt](docs/screenshots/receipt-desktop.png) | ![Recent bills list](docs/screenshots/bills-desktop.png) |

### Profit & Loss Reports (Desktop & Mobile)
| Desktop (`1280×800`) | Mobile (`390×844`) |
| :---: | :---: |
| ![Desktop profit and loss report](docs/screenshots/reports-desktop.png) | ![Mobile profit and loss report](docs/screenshots/reports-mobile.png) |

### Products, Waste Log & Login
| Products & Waste Log | Sign In |
| :---: | :---: |
| ![Products and waste log](docs/screenshots/products-desktop.png) | ![Login screen](docs/screenshots/login-desktop.png) |

---

## Project Structure

```text
bakery/
├── app.py                  # Flask application, SQLite schema, routes & business logic
├── seed.py                 # Safe, idempotent sample-data generator (preserves users)
├── test_app.py             # 16 pytest tests (auth, CSRF, billing math, stock, void, P&L)
├── requirements.txt        # Runtime dependency (Flask)
├── requirements-dev.txt    # Runtime + pytest
├── .gitignore              # Excludes .venv, *.db, backups, and cache files
├── templates/              # Mobile-first Jinja2 templates
└── docs/
    ├── CASE_STUDY.md       # Short project case study for portfolio
    ├── INTERVIEW_QA.md     # 10 interview questions with simple-English answers
    └── screenshots/        # Real captured desktop & mobile screenshots
```

---

## Setup & Run (Windows PowerShell)

```powershell
cd path\to\bakery-billing\bakery
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# Set a secret key so login sessions stay valid across restarts
$env:SECRET_KEY = "replace-with-a-long-random-secret"

# Optional: load sample products, bills, and waste records
python seed.py

# Start the app
python app.py
```

Open `http://127.0.0.1:5000`. If no user exists yet, the first screen lets you create the owner account.

## Setup & Run (macOS / Linux)

```bash
cd path/to/bakery-billing/bakery
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

export SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
python3 seed.py   # optional sample data
python3 app.py
```

## Optional Environment Variables

| Variable | Purpose | Default |
| --- | --- | --- |
| `SECRET_KEY` | Signs session cookies (required in production) | Random key per run |
| `BAKERY_DB` | Path to SQLite database file | `bakery.db` |
| `BAKERY_NAME` | Shop name shown in header & receipts | `SARANYA BAKERY` |
| `BAKERY_CAPTION` | Shop tagline shown under shop name | `AS PURE AS SWAMIJI BLESSINGS` |
| `BAKERY_USERNAME` | Optional initial owner username (when `users` is empty) | None |
| `BAKERY_PASSWORD` | Optional initial owner password (when `users` is empty) | None |
| `BAKERY_SECURE_COOKIE` | Set to `1` when serving over HTTPS | Unset |

---

## Running Tests

```powershell
pip install -r requirements-dev.txt
pytest -v
```

All 16 tests use isolated temporary SQLite databases (`tmp_path`), so they never modify your real `bakery.db`.

---

## Documentation for Portfolio & Interviews

- [Case Study](docs/CASE_STUDY.md)
- [10 Interview Questions & Answers](docs/INTERVIEW_QA.md)

## Known Limitations & Production Notes

- Uses Flask's built-in development server (`python app.py`), intended for local use. Before deploying publicly, run behind a production WSGI server (such as Waitress or Gunicorn) with HTTPS, set a persistent `SECRET_KEY`, and set `BAKERY_SECURE_COOKIE=1`.
- Login rate limiting is stored in memory, so it works for a single process; a multi-worker deployment would need Redis or a database-backed counter.
- Tested in desktop Chrome/Chromium viewports (`1280×800` and resized `390×844`), not on physical mobile hardware or thermal receipt printers.
- Single-owner login (no separate staff/cashier roles yet).
