"""Emails people their finished translation through Resend.

The files are linked, not attached, because most videos are too big for an email.
"""
import os
import re
from html import escape

import httpx

# Plain addresses only: no display names, lists or line breaks.
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.)+[A-Za-z]{2,24}")


def public_url():
    """Where this server can be reached. Railway sets RAILWAY_PUBLIC_DOMAIN by itself."""
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN")
    return (os.getenv("PUBLIC_URL") or (f"https://{domain}" if domain else "")).rstrip("/")


def is_set_up():
    return bool(os.getenv("RESEND_API_KEY") and os.getenv("EMAIL_FROM") and public_url())


def valid_email(address):
    return isinstance(address, str) and len(address) <= 254 and bool(_EMAIL.fullmatch(address))


def _send(message):
    response = httpx.post("https://api.resend.com/emails", json={"from": os.environ["EMAIL_FROM"], **message},
                          headers={"Authorization": f"Bearer {os.environ['RESEND_API_KEY']}"}, timeout=20)
    response.raise_for_status()


def send_files(to, language, files, hours):
    """`files` is a list of (label, path on this server)."""
    links = [(label, public_url() + path) for label, path in files]
    note = (f"These links work for {hours} hours, then the files are deleted. "
            "You asked for this translation at krish544.com.")
    _send({
        "to": [to],
        "subject": f"Your video in {language} is ready",
        "html": f"<h2>Your video in {escape(language)}</h2><ul>"
                + "".join(f'<li><a href="{escape(url)}">{escape(label)}</a></li>' for label, url in links)
                + f"</ul><p>{note}</p>",
        "text": f"Your video in {language}\n\n" + "\n".join(f"{label}: {url}" for label, url in links) + f"\n\n{note}",
    })


def send_failure(to, reason):
    _send({"to": [to], "subject": "Your video couldn't be translated",
           "text": f"Sorry, your video couldn't be translated.\n\n{reason}\n\nYou can try again at https://krish544.com"})
