# SARANYA BAKERY — Owner Billing & Customer Online Ordering App

> *AS PURE AS SWAMIJI BLESSINGS*

A mobile-friendly bakery **billing, inventory, loyalty, online ordering, and profit & loss** web app built with **Python, Flask, and SQLite**. All amounts are formatted in **Indian rupees (₹)**.

> **Note on sample data:** Screenshots and `seed.py` use sample products, customers, bills, offers, and waste records created for portfolio preview. They are not real customer sales.

---

## Features

### 1. Custom Brand Identity & Unified Login Flow
- **Original “S” wordmark (`templates/_brand_logo.html`):** Version C inline SVG dough-swirl “S” ending in a small 3-grain wheat ear with a centered red kumkum thilak, used directly as the first letter of **Saranya** across the owner header, customer header, guest shop header, and login/registration pages.
- **Two-column login page (`/login`):** Deep warm brown left panel with bakery illustration and headline; cream right panel with **Customer** (default) and **Owner** tabs, rounded fields, show/hide password toggle, tab-aware `Forgot password?`, and `New customer? Sign up` shown only on the Customer tab.
- **Security & role enforcement:**
  - Server always determines role from `users.role` in SQLite — never from which tab was clicked or any tampered form field.
  - Unauthenticated visitors opening protected pages are redirected to `/login?next=<path>` (never `403`), keeping any guest cart intact, and returned after sign-in.
  - Logged-in customers opening owner `GET` pages are redirected gently to `/shop` with no owner data loaded; unauthorized `POST` requests return `403`.
  - Werkzeug password hashing, shared login rate limiting (5 fails / 5 min → `429`), 60-minute idle session timeout (`SESSION_IDLE_MINUTES`), hashed single-use expiring password reset tokens (`password_resets`), per-session CSRF (`hmac.compare_digest`), strict internal-only `safe_next_url`, nonce-based `Content-Security-Policy` (scoped to allow `checkout.razorpay.com` only on unpaid Razorpay order pages), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, `HttpOnly` + `SameSite=Lax` cookies.

### 2. Owner Admin Panel (`/`, `/admin/orders`, `/bills`, `/products`, `/customers`, `/reports`, `/settings`)
- **In-store billing (`/`) & printable receipt (`/bills/<id>`):** Quantity steppers, live search, `%` and flat `₹` discounts, GST/tax, customer selection, auto-applied offers, `Decimal` (`ROUND_HALF_UP`) money math with running-total allocation, double-submit `idempotency_key`, and void/cancel bill restoring stock.
- **Online order queue (`/admin/orders`):** Live `new` order count pill in nav, KPI cards & filters (status, pickup/delivery, payment status, date range), controlled transitions (`new → preparing → ready → delivered / cancelled`), single-restore stock on cancel, paid-cancel manual refund warning, and `Mark Paid` allowed only for `cash_on_pickup` orders.
- **Bill sharing:** Email bills to online customers via env-configured SMTP (`POST /admin/orders/<id>/email`, zero cost/profit included, logs `emailed_at`/`email_error`) plus pre-filled **WhatsApp share** links (`https://wa.me/91...`).
- **Products, stock & waste:** Add, edit (with strict `seen_stock` optimistic locking), delete, quick `+Restock`, dietary labels (`Eggless` / `Egg`), festival special date windows, waste log + undo, and immutable historical snapshots on `bill_items` and `waste`.
- **Customers, loyalty tiers & bulk orders:** Rolling 90-day automatic categories (configurable in `/settings`): **Gold · Star** (`>=10` orders or `>=₹5,000`), **Silver · Regular** (`4–9` orders and `<₹5,000`), **Bronze · Normal** (everyone else), progress bars toward the next tier, and bulk vs regular order filters (default `25+` items).
- **Profit & loss reports + SVG graphs (`/reports`):** Daily P&L line chart, monthly bar chart, and product-wise profit chart (`charts.py`) with date-range filters and non-color-only loss markers (downward triangles `▼`, diagonal hatch bars, dashed `₹0 break-even` line).
  - `Profit = Sales (after offers & discount, without tax) − Cost of items sold or wasted`

### 3. Customer Panel (`/shop`, `/cart`, `/checkout`, `/my-orders`, `/customer/account`)
- **Public storefront (`/shop`):** Open to guests and signed-in customers; displays active items, dietary/stock badges, and active offers (zero cost price or profit exposed).
- **Guest-friendly cart & server-computed checkout:** Session cart stores only `{product_id: qty}`, preserved across login/register redirects. Prices, Star-only offers, GST (`ONLINE_TAX_PERCENT`, default `5%`), and totals are always calculated on the server.
- **Atomic last-item stock protection:** Checkout runs inside a SQLite `BEGIN IMMEDIATE` transaction with `UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?` so two customers cannot buy the last item.
- **Razorpay Test Mode (`payments.py`):** Reads `RAZORPAY_KEY_ID` / `RAZORPAY_KEY_SECRET` strictly from environment variables, **blocks live keys** (requires `rzp_test_`), creates orders server-side in paise, and marks orders `paid` only after constant-time **HMAC-SHA256** verification matching the saved `razorpay_order_id`. Never stores card numbers or UPI PINs.
- **Order history, timeline & bill download:** Customers see only their own orders (`WHERE id=? AND customer_id=?`), live status timeline, loyalty badge & progress, and standalone downloadable HTML bills (`saranya-bakery-bill-<id>.html`, zero cost/profit).

### 4. South Indian Festive Themes, Multi-Faith Calendar, Specials & Offers
- **6 South Indian festive themes + Eid al-Fitr & Christmas** (`festivals.py`, `static/festivals.css`): Sankranti/Pongal, Ugadi, Vinayaka Chavithi, Onam, Dasara, and Deepavali with offline CSS/SVG artwork, bilingual English & Telugu greetings, gentle reduced-motion-safe animations, auto date switching, theme preview, and off toggle.
- **Multi-faith calendar (`/festivals`):** 38 editable 2026–2027 entries across Hindu, Muslim, Christian, Sikh, Buddhist, Jain, Parsi, and New Year observances, with lunar-shift notes and **solemn-day protection** (Good Friday, Muharram/Ashura automatically pause celebration animations and offers).
- **Offers (`/offers`) & Star Events (`/star-events`):** Percentage, flat, and combo offers with start/end dates, below-cost warnings, default one-offer-per-item vs stacking toggle, and server-side Star-only enforcement.

---

## Screenshots

### Billing, Receipt & Reports
| Desktop Billing (`1280×800`) | Mobile Billing (`390×844`) | Printable Receipt |
| :---: | :---: | :---: |
| ![Desktop billing](docs/screenshots/billing-desktop.png) | ![Mobile billing](docs/screenshots/billing-mobile.png) | ![Printable receipt](docs/screenshots/receipt-desktop.png) |

### Graphs, Customers & Bulk Orders
| Daily P&L Line Chart | Monthly & Product Bar Charts | Customers & Loyalty Badges |
| :---: | :---: | :---: |
| ![Daily P&L line chart](docs/screenshots/reports-daily-chart.png) | ![Monthly and product bar charts](docs/screenshots/reports-bar-charts.png) | ![Customers list](docs/screenshots/customers-desktop.png) |

### Festive Themes, Calendar, Offers & Star Events
| Deepavali Theme | Onam Theme | Ugadi Theme |
| :---: | :---: | :---: |
| ![Deepavali theme](docs/screenshots/theme-deepavali.png) | ![Onam theme](docs/screenshots/theme-onam.png) | ![Ugadi theme](docs/screenshots/theme-ugadi.png) |

| Festival Calendar | Offers Manager | Star Events |
| :---: | :---: | :---: |
| ![Festival calendar](docs/screenshots/festivals-calendar.png) | ![Offers list](docs/screenshots/offers-list.png) | ![Star events](docs/screenshots/star-events.png) |

---

## Project Structure

```text
bakery/
├── app.py                  # Flask app, SQLite schema/migrations, RBAC, billing & shop routes
├── payments.py             # Razorpay test-mode helper (rzp_test_ guard + HMAC-SHA256)
├── mailer.py               # Stdlib SMTP email helper (password resets & bill emails)
├── charts.py               # Accessible inline SVG P&L charts (non-color-only loss markers)
├── festivals.py            # Offline festival SVG artwork, greetings & 2026–2027 dates
├── offers_engine.py        # Percent/flat/combo offer calculation, solemn & below-cost guards
├── seed.py                 # Idempotent sample seeders (--with-customers, --with-festivals, --with-bulk)
├── test_app.py             # 42 pytest tests covering all features, RBAC, race & security checks
├── requirements.txt        # Runtime dependency (Flask)
├── requirements-dev.txt    # Runtime + pytest
├── static/
│   └── festivals.css       # Offline festive & solemn theme styling (reduced-motion safe)
├── templates/              # Mobile-first Jinja2 templates + reusable _brand_logo.html
└── docs/
    ├── CASE_STUDY.md
    ├── INTERVIEW_QA.md
    └── screenshots/
```

---

## Setup & Run

### Windows (PowerShell)

```powershell
cd path\to\bakery-billing\bakery
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

$env:SECRET_KEY = "replace-with-a-long-random-secret"

# Optional sample data (products, bills, waste, sample customers, starter festival specials, bulk options)
python seed.py
python seed.py --with-customers
python seed.py --with-festivals
python seed.py --with-bulk

python app.py
```

### macOS / Linux

```bash
cd path/to/bakery-billing/bakery
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

export SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
python3 seed.py
python3 app.py
```

Open `http://127.0.0.1:5000`. If no owner exists yet, `/setup` lets you create the owner account. Shoppers can browse `/shop` immediately without signing in.

---

## Environment Variables

Never commit secrets or `.env` files to Git.

| Variable | Purpose | Default |
| --- | --- | --- |
| `SECRET_KEY` | Signs session cookies (required in production) | Random per run |
| `BAKERY_DB` | Path to SQLite database file | `bakery.db` |
| `BAKERY_NAME` | Shop name | `SARANYA BAKERY` |
| `BAKERY_CAPTION` | Shop tagline | `AS PURE AS SWAMIJI BLESSINGS` |
| `BAKERY_USERNAME` / `BAKERY_PASSWORD` / `BAKERY_OWNER_EMAIL` | Optional initial owner seed when no owner exists | None |
| `BAKERY_SECURE_COOKIE` | Set to `1` when serving over HTTPS | Unset |
| `SESSION_IDLE_MINUTES` | Idle session expiry timeout | `60` |
| `ONLINE_TAX_PERCENT` | GST `%` applied server-side to online orders | `5` |
| `RAZORPAY_KEY_ID` | Razorpay **test** key ID (must start with `rzp_test_`) | Unset |
| `RAZORPAY_KEY_SECRET` | Razorpay **test** key secret | Unset |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM` | Optional SMTP config for reset links & emailed bills | Unset |
| `ALLOW_DEV_RESET_LOG` | Set to `1` locally only to log reset URLs when SMTP isn't configured | Unset |

---

## Running Tests

```powershell
pip install -r requirements-dev.txt
pytest test_app.py -q
```

All **37 tests** run against isolated temporary SQLite databases (`tmp_path`), covering billing math, stock locking, concurrent last-item checkout race safety, RBAC, unified login & cross-card role enforcement, open-redirect protection, idle session expiry, hashed single-use password resets, Razorpay test-key blocking & HMAC-SHA256 verification, mocked SMTP emails, WhatsApp share links, loyalty categories, SVG charts, solemn-day blocking, offers, and Star-only enforcement.

---

## Known Limitations & Production Notes

- Uses Flask's built-in development server for local use; use a production WSGI server (Waitress/Gunicorn) behind HTTPS with a persistent `SECRET_KEY` and `BAKERY_SECURE_COOKIE=1` before deploying publicly.
- Live Razorpay Checkout popup and live SMTP delivery require setting `RAZORPAY_KEY_ID` (`rzp_test_...`), `RAZORPAY_KEY_SECRET`, and `SMTP_*` environment variables (both were tested via mocks in `pytest`).
- Login rate limiting is in-memory (single process); multi-worker deployments need a shared store such as Redis.
- Tested in desktop Chromium (`1280×800`) and resized mobile (`390×844`), not on physical mobile hardware or thermal receipt printers.
