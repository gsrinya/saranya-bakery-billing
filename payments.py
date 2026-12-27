"""Razorpay TEST-MODE-only payment helper.

Reads credentials strictly from environment variables:
  - RAZORPAY_KEY_ID      (must start with 'rzp_test_')
  - RAZORPAY_KEY_SECRET

Live keys ('rzp_live_...') are intentionally rejected.
Card numbers, CVV, and UPI PINs are never handled or stored by this server.
"""

import base64
import hashlib
import hmac
import json
import os
import urllib.error
import urllib.request

RAZORPAY_ORDERS_URL = "https://api.razorpay.com/v1/orders"


def get_razorpay_config() -> dict:
    """Return Razorpay test-mode configuration status from env vars."""
    key_id = (os.environ.get("RAZORPAY_KEY_ID") or "").strip()
    key_secret = (os.environ.get("RAZORPAY_KEY_SECRET") or "").strip()

    if not key_id or not key_secret:
        return {
            "configured": False,
            "key_id": "",
            "key_secret": "",
            "error": (
                "Razorpay test keys are not configured. "
                "Set RAZORPAY_KEY_ID (rzp_test_...) and RAZORPAY_KEY_SECRET env vars."
            ),
        }

    if not key_id.startswith("rzp_test_"):
        return {
            "configured": False,
            "key_id": "",
            "key_secret": "",
            "error": (
                "Blocked non-test Razorpay key. "
                "Only test-mode keys starting with 'rzp_test_' are allowed."
            ),
        }

    return {
        "configured": True,
        "key_id": key_id,
        "key_secret": key_secret,
        "error": "",
    }


def create_razorpay_order(
    amount_paise: int,
    receipt: str,
    notes: dict | None = None,
) -> tuple[bool, dict | str]:
    """Create a Razorpay order server-side via HTTPS using test-mode credentials."""
    cfg = get_razorpay_config()
    if not cfg["configured"]:
        return False, cfg["error"]

    if not isinstance(amount_paise, int) or amount_paise < 100:
        return False, "Order amount must be at least ₹1.00 (100 paise) for Razorpay."

    payload: dict = {
        "amount": amount_paise,
        "currency": "INR",
        "receipt": str(receipt)[:40],
    }
    if notes:
        payload["notes"] = {str(k): str(v)[:100] for k, v in notes.items()}

    raw_auth = f"{cfg['key_id']}:{cfg['key_secret']}".encode("utf-8")
    auth_header = "Basic " + base64.b64encode(raw_auth).decode("ascii")
    body = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(
        RAZORPAY_ORDERS_URL,
        data=body,
        method="POST",
        headers={
            "Authorization": auth_header,
            "Content-Type": "application/json",
            "User-Agent": "SaranyaBakeryApp/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read().decode("utf-8", errors="ignore")
        except Exception:
            err_body = ""
        return False, f"Razorpay API error ({exc.code}): {err_body[:200]}"
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        return False, f"Could not reach Razorpay test API: {exc}"

    order_id = data.get("id")
    if not order_id:
        return False, "Razorpay did not return an order ID."
    return True, data


def verify_razorpay_signature(
    razorpay_order_id: str,
    razorpay_payment_id: str,
    razorpay_signature: str,
    key_secret: str,
) -> bool:
    """Verify Razorpay Checkout payment signature using HMAC-SHA256 (constant-time)."""
    if not (razorpay_order_id and razorpay_payment_id and razorpay_signature and key_secret):
        return False
    message = f"{razorpay_order_id}|{razorpay_payment_id}".encode("utf-8")
    expected = hmac.new(
        key_secret.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, razorpay_signature.strip())
