# Case Study: SARANYA BAKERY Billing & Profit/Loss App

## 1. The Problem
Small bakeries often track daily sales in paper notebooks and calculate profit at the end of the month by hand. That leads to three everyday problems:
1. **Slow billing on a counter phone** with manual discount and GST math.
2. **Wrong profit figures** when leftover/spoiled items (waste) or discounts are forgotten, or when tax is mistakenly counted as profit.
3. **Broken history** when product prices or names change over time.

## 2. Goal & Constraints
Build a clean, trustworthy billing and reporting app that works well on a phone while keeping the stack intentionally small and easy to understand:
- **Stack:** Python, Flask, SQLite, vanilla HTML/CSS/JavaScript (no heavy frontend framework, only `flask` at runtime).
- **Currency:** Indian rupees (`₹`) with Indian comma grouping (`₹1,23,456.50`).
- **Scope:** Local-first single-owner shop app, ready for portfolio review without inventing fake user claims or deploying prematurely.

## 3. Architecture & Data Model
Instead of keeping one flat `entries` table, the database separates live menu data from historical records:
- `users`: username and Werkzeug password hash.
- `products`: current menu item name, cost, selling price, and live stock count.
- `bills`: bill header (date, subtotal, `%` or flat `₹` discount, taxable amount, GST %, tax amount, grand total, `idempotency_key`, and `status`: `active` / `voided`).
- `bill_items`: one row per product sold, copying `product_name`, `unit_cost`, and `unit_price` as snapshots (`product_id` uses `ON DELETE SET NULL`).
- `waste`: spoiled/unsold stock entries, also storing snapshot name and cost.

**Why snapshots matter:** If "Almond Cookie" is renamed or its price doubles next month—or deleted entirely—every past receipt and profit report stays exactly as it happened on the day of sale.

## 4. Key Engineering Decisions
- **Exact money math (`Decimal`):** Floating-point arithmetic can produce `75.60000000000001`. Every calculation uses `Decimal` rounded `ROUND_HALF_UP` to `₹0.01`, and bill-level discount/tax is split across line items using **running totals** so rounding differences never go negative and always add up exactly.
- **Atomic stock updates & concurrency safety:** Stock deductions use `UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?` inside a `BEGIN IMMEDIATE` transaction with SQLite `WAL` mode and `busy_timeout = 5000`. Product edits require a `seen_stock` field so a stale edit form cannot overwrite stock that changed from a sale.
- **Preventing duplicate bills:** Submitting a bill includes a unique `idempotency_key` enforced with a `UNIQUE` index in SQLite, plus client-side button disabling on submit.
- **Security basics without extra bloat:** Environment-based `SECRET_KEY`, Werkzeug password hashing, custom per-session CSRF token checked via `hmac.compare_digest`, login lockout after 5 failed attempts, nonce-based `Content-Security-Policy` (no inline `onclick`/`onsubmit` handlers), `HttpOnly` + `SameSite=Lax` cookies, and safe local-only login redirect checks.
- **Clear profit rule:** `Profit = Sales (after discount, without tax) − Cost of sold or wasted items`. Daily per-product and monthly reports merge `bill_items` and `waste` via SQL `UNION ALL`, excluding voided bills.

## 5. Bugs Found During QA & Fixed
Testing the app like a real shop worker caught issues that unit tests alone missed:
1. **JS crash on empty billing screen:** With 0 products, `billing.html` tried to read `#discount_type` even though the form controls weren't rendered. Fixed with a null guard.
2. **`seen_stock` bypass on `edit_product`:** Missing or non-numeric `seen_stock` silently skipped the concurrency check (`? IS NULL OR stock=?`). Changed to reject missing/invalid values.
3. **Double-submit risk:** Added a server-side `idempotency_key` and submit-button lock.
4. **Over-stock live preview:** Typing `999` cheerfully showed `₹19,980.00` without warning. Added live stock validation and red border feedback.
5. **Form wipe on auth errors:** Preserved typed usernames on `/setup` and `/login` errors.
6. **Mobile friction:** Replaced tall stacked cards (`222px` each) with compact 2-row cards, added item search, sticky bottom total/save bar, widened discount input, and bumped action buttons to `44px` touch height.

## 6. Verification
- **Automated:** 16 `pytest` tests passing against isolated temporary SQLite databases (covering auth, CSRF, rate limiting, idempotency, strict `seen_stock`, rounding, voiding bills, restock/undo waste, snapshot preservation, branding/CSP, and idempotent seeding).
- **Manual browser QA:** Tested desktop (`1280×800`) and mobile viewport (`390×844`) across all routes with zero console errors and zero CSP violations.

## 7. Honest Limitations & Future Improvements
- **Not yet tested on:** physical mobile hardware, thermal receipt printers / real print dialog output, slow-network double-tap timing, or a multi-worker production server.
- **Next steps if deployed for real:** run under Waitress/Gunicorn + HTTPS (`BAKERY_SECURE_COOKIE=1`), move login rate limiting to shared storage (e.g., Redis), add cashier/owner roles, and add CSV export for accountants.
