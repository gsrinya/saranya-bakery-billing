SARANYA BAKERY — Billing & Profit/Loss App
("AS PURE AS SWAMIJI BLESSINGS")
=========================================
Built with Python, Flask, and SQLite. Currency: Indian rupees (₹).

Quick start (Windows PowerShell):
1. python -m venv .venv
2. .\.venv\Scripts\Activate.ps1
3. pip install -r requirements.txt
4. $env:SECRET_KEY = "replace-with-a-long-random-secret"
5. python seed.py   (optional: load sample products, bills, and waste)
6. python app.py
7. Open http://127.0.0.1:5000

Quick start (macOS / Linux):
1. python3 -m venv .venv
2. source .venv/bin/activate
3. pip install -r requirements.txt
4. export SECRET_KEY="replace-with-a-long-random-secret"
5. python3 seed.py  (optional)
6. python3 app.py

Run tests:
1. pip install -r requirements-dev.txt
2. pytest -v

Docs:
- README.md (features, screenshots, env vars)
- docs/CASE_STUDY.md (portfolio case study)
- docs/INTERVIEW_QA.md (10 interview Q&As)

Note: Do not expose Flask's development server directly to the internet.
Use a production WSGI server with HTTPS, a persistent SECRET_KEY, and
BAKERY_SECURE_COOKIE=1.
