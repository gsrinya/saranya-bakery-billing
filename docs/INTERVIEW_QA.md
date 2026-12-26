# 10 Interview Questions & Answers (Simple English)

Use these to explain your Bakery Billing app clearly and honestly in an interview.

---

### 1. What does your project do, and why did you build it?
It's a small billing and profit-and-loss web app for a bakery (`SARANYA BAKERY`), built with Python, Flask, and SQLite. It lets the owner manage products and stock, make bills in Indian rupees (`₹`) with percentage or flat discounts and GST/tax, print receipts, record spoiled items as waste, void mistaken bills, and check daily and monthly profit. I built it to keep everything simple, mobile-friendly, and accurate down to the paisa without needing heavy frameworks.

---

### 2. Why did you keep old bills accurate using "snapshot" columns instead of joining to the `products` table?
If you edit a product's name or raise its price later—or delete it from the menu—joining to the live `products` table would quietly rewrite history and break old receipts and profit reports. Instead, `bill_items` and `waste` copy the product's name, cost, and price at the moment the entry is saved. The `product_id` foreign key uses `ON DELETE SET NULL`, so deleting a product leaves every past bill and report unchanged.

---

### 3. Why did you use `Decimal` instead of normal Python floats for money?
Normal floating-point numbers can't store decimals like `0.1` or `75.60` cleanly, so you get tiny errors like `75.60000000000001`. I used Python's `Decimal` module rounded with `ROUND_HALF_UP` to 2 decimal places (`0.01`). When splitting a bill-level discount or tax across multiple items, I used running totals (cumulative differences), so the line items always add up exactly to the bill total and rounding never creates a negative discount or tax.

---

### 4. How does your profit and loss calculation work?
The formula is:
`Profit = Sales (after discount, without tax) − Cost of items sold or wasted`
GST/tax is shown in a separate column for reference because tax collected belongs to the government, not the bakery. I combine `bill_items` (from active bills only, ignoring voided ones) and `waste` using SQL `UNION ALL`, grouping by product for a selected day and by `YYYY-MM` for the monthly summary.

---

### 5. How do you stop the app from selling more than the stock in hand?
I check stock in three places: in the browser UI (red live warning and HTML `max`), in Python before writing, and atomically inside SQLite with:
```sql
UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?
```
That runs inside a `BEGIN IMMEDIATE` transaction (with SQLite `WAL` mode and `busy_timeout = 5000`). If the update affects 0 rows, the whole transaction rolls back, so two simultaneous requests can never push stock below zero.

---

### 6. What stops a double-click on "Save bill" from creating two duplicate bills?
First, JavaScript disables the Save button right after submission so impatient taps don't fire twice. More importantly, because client-side JS can be bypassed on a slow network, every billing form carries a unique `idempotency_key` stored with a `UNIQUE` index on the `bills` table. If the exact same form arrives twice, the server finds the existing bill and redirects to it instead of saving a duplicate or deducting stock twice.

---

### 7. What security measures did you add to this app?
- **Secrets:** `SECRET_KEY` is read from an environment variable (never hardcoded).
- **Passwords:** Hashed with Werkzeug's `generate_password_hash` and verified with `check_password_hash`, plus a change-password page and a lockout after 5 failed logins within 5 minutes.
- **CSRF protection:** Random per-session token included in every form and checked via `hmac.compare_digest` in `before_request`.
- **Headers & cookies:** Nonce-based `Content-Security-Policy` (no inline `onclick`/`onsubmit` handlers), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, `HttpOnly`, and `SameSite=Lax`.
- **Safe redirects:** Login `next` URLs are validated so external sites can't be used for open redirects.

---

### 8. What was the `seen_stock` bug you caught and fixed?
On the edit-product page, there's a hidden `seen_stock` field to check if stock changed (for example, due to a sale) while someone had the edit form open. Originally, the SQL check wrote `WHERE id=? AND (? IS NULL OR stock=?)`. That meant if `seen_stock` was missing or altered to non-numeric text, it became `None` and **quietly skipped the check**. I changed it to reject any missing or invalid `seen_stock` immediately and always enforce `WHERE id=? AND stock=?`.

---

### 9. How did you handle voiding a bill without deleting records?
Instead of deleting a bill row (which hides mistakes and breaks receipt numbering), voiding sets `status='voided'`, records `voided_at` and an optional `void_reason`, and restores stock inside a single transaction for every item whose product still exists. The receipt keeps a clear red `VOIDED` stamp, and profit & loss queries filter `WHERE b.status = 'active'` so voided bills are never counted in sales or profit.

---

### 10. How did you test it, and what would you improve before putting it online?
I wrote 16 `pytest` tests using temporary SQLite databases (`tmp_path`) to cover authentication, CSRF, rate limiting, `Decimal` math, idempotency, strict `seen_stock`, voiding bills, restock/undo waste, snapshot preservation, and seeding. I also clicked through desktop (`1280×800`) and mobile (`390×844`) views in the browser, fixing real issues like a JS error on an empty product list and cramped mobile inputs.

Before deploying online, I would run it behind a production WSGI server (Waitress or Gunicorn) with HTTPS, set a persistent `SECRET_KEY` and `BAKERY_SECURE_COOKIE=1`, move login rate limiting out of memory into shared storage (like Redis), and test on real phones and a receipt printer.
