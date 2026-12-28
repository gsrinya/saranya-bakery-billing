# Deploying SARANYA BAKERY on PythonAnywhere

This guide runs the entire app under **one HTTPS web link**:
`https://<your-username>.pythonanywhere.com`

---

## Before You Start (Safety Checklist)
- **Never upload your real `bakery.db`** (back up kept outside the repo).
- **Use `saranya_sample.db`** (contains only made-up sample products, bills, customers, combos, offers, and bulk options).
- **Never put real `SECRET_KEY`, `OWNER_SETUP_CODE`, passwords, or API keys in GitHub.** Set them only inside PythonAnywhere's WSGI file.
- **Debug mode stays OFF** (`application.debug = False`).

---

## Free Plan Limits (Honest Summary)
| Feature | Free Plan Status |
|---|---|
| Home (`/`), Menu (`/shop`), Bulk Orders (`/bulk-orders`), Events & Offers (`/events`) | Works |
| Owner & customer logins, hashed passwords, owner setup code, invites | Works |
| Billing (`/billing`), combos, bulk approval, reports & SVG graphs, festive themes | Works |
| SQLite database (`saranya_sample.db`) | Works (512 MB disk) |
| HTTPS (`https://<username>.pythonanywhere.com`) | Included free |
| WhatsApp share links (`wa.me`) | Works (opens in user's browser) |
| **Razorpay API (`api.razorpay.com`)** | **Limited** — blocked unless on PythonAnywhere's allowlist (cash on pickup works normally) |
| **Sending emails (SMTP)** | **Limited** — only Gmail SMTP is allowed directly on the free plan |
| **Traffic / workers** | 1 web worker, `100 CPU-sec/day` (fine for showcases & small shops) |
| **Keeping app online** | Must click **"Run until 1 month from today"** in the Web tab every month |

---

## Step-by-Step Deployment

### 1. Create a PythonAnywhere Account
1. Go to https://www.pythonanywhere.com and sign up for a **Beginner (Free)** account.
2. Remember your username — your single web link will be `https://<your-username>.pythonanywhere.com`.

### 2. Upload the Code (Without Real DB or Secrets)
Open a **Bash console** on PythonAnywhere and clone from GitHub:
```bash
git clone https://github.com/gsrinya/saranya-bakery-billing.git ~/saranya-bakery
```
*(Or upload a zip of the folder **excluding** `bakery.db`, `.env`, `.venv`, and backup folders.)*

### 3. Create a Virtual Environment & Install Packages
In the PythonAnywhere **Bash console**:
```bash
cd ~/saranya-bakery
mkvirtualenv bakery-env --python=/usr/bin/python3.12
pip install -r requirements.txt
```
*(If Python 3.12 isn't available, check `ls /usr/bin/python3.*` and use the newest Python 3.10+.)*

### 4. Build the Separate Sample Database (`saranya_sample.db`)
Still in the **Bash console**:
```bash
cd ~/saranya-bakery
python seed.py --db saranya_sample.db --with-customers --with-festivals --with-bulk
```
This creates **`saranya_sample.db`** with made-up sample data only.

*(Optional: to also create an initial owner account right away, you can set `BAKERY_USERNAME` and `BAKERY_PASSWORD` in the WSGI file in step 6, OR visit `/owner/signup` with your `OWNER_SETUP_CODE` after reloading.)*

### 5. Create the Web App
1. Go to the **Web** tab → **Add a new web app**.
2. Choose **Manual configuration** (NOT Flask wizard) → choose the same Python version as your virtualenv (e.g., **Python 3.12**).
3. Under **Virtualenv**, enter:
   `/home/<your-username>/.virtualenvs/bakery-env`
4. Under **Source code**, enter:
   `/home/<your-username>/saranya-bakery`
5. Turn on **Force HTTPS** under the **Security** section.

### 6. Edit the WSGI Configuration File
1. On the **Web** tab, click the **WSGI configuration file** link.
2. Replace its contents with `pythonanywhere_wsgi.py.example`.
3. Update:
   - `YOUR_USERNAME` → your PythonAnywhere username
   - `SECRET_KEY` → a fresh random string (`python -c "import secrets; print(secrets.token_hex(32))"`)
   - `OWNER_SETUP_CODE` → a strong secret code for creating owner accounts at `/owner/signup`
4. Click **Save**.

### 7. Reload & Verify
1. Click the green **Reload `<your-username>.pythonanywhere.com`** button.
2. Open `https://<your-username>.pythonanywhere.com` in your browser.
3. Check `/health` returns `{"ok": true}`.
4. Test as a **visitor** (`/`, `/shop`, `/bulk-orders`, `/events`, `/login`), a **customer** (register, add to cart, submit bulk request, check `/my-orders` & `/customer/account`), and the **owner** (`/owner/signup` or `/login` → `/billing`, `/admin/orders`, `/admin/bulk`, `/admin/combos`, `/offers`, `/customers`, `/reports`, `/settings`).

> Note: PythonAnywhere does **not** use Gunicorn (`start_server.py`) — it serves Flask directly through the WSGI file.
