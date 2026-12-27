"""SMTP email helper for password resets and customer bill receipts.

Reads all configuration strictly from environment variables.
Never hardcode SMTP credentials or API keys in source code.
"""

from email.message import EmailMessage
import os
import smtplib
import ssl


def get_smtp_config() -> dict:
    """Return SMTP settings from environment variables."""
    host = (os.environ.get("SMTP_HOST") or "").strip()
    port_raw = (os.environ.get("SMTP_PORT") or "587").strip()
    try:
        port = int(port_raw)
    except ValueError:
        port = 587
    user = (os.environ.get("SMTP_USER") or "").strip()
    password = os.environ.get("SMTP_PASSWORD") or ""
    from_addr = (os.environ.get("SMTP_FROM") or user or "").strip()
    use_ssl = os.environ.get("SMTP_USE_SSL") == "1" or port == 465
    return {
        "host": host,
        "port": port,
        "user": user,
        "password": password,
        "from_addr": from_addr,
        "use_ssl": use_ssl,
    }


def is_smtp_configured() -> bool:
    """Return True if minimum SMTP settings are present."""
    cfg = get_smtp_config()
    return bool(cfg["host"] and cfg["from_addr"])


def send_email(
    to_addr: str,
    subject: str,
    text_body: str,
    html_body: str | None = None,
) -> tuple[bool, str]:
    """Send an email via configured SMTP server.

    Returns (ok, error_or_status_message).
    """
    recipient = (to_addr or "").strip()
    if not recipient or "@" not in recipient:
        return False, "No valid recipient email address."

    cfg = get_smtp_config()
    if not cfg["host"] or not cfg["from_addr"]:
        return False, "SMTP is not configured (set SMTP_HOST and SMTP_FROM env vars)."

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg["from_addr"]
    msg["To"] = recipient
    msg.set_content(text_body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    context = ssl.create_default_context()
    try:
        if cfg["use_ssl"]:
            with smtplib.SMTP_SSL(
                cfg["host"], cfg["port"], timeout=15, context=context
            ) as server:
                if cfg["user"] and cfg["password"]:
                    server.login(cfg["user"], cfg["password"])
                server.send_message(msg)
        else:
            with smtplib.SMTP(cfg["host"], cfg["port"], timeout=15) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                if cfg["user"] and cfg["password"]:
                    server.login(cfg["user"], cfg["password"])
                server.send_message(msg)
    except (OSError, smtplib.SMTPException) as exc:
        return False, f"Email could not be sent: {exc}"

    return True, "sent"
