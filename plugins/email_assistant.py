"""
plugins/email_assistant.py — Automatic Email Assistant (Gmail OAuth2 + SMTP/IMAP).

Supports:
  • Automatic sending (`send`) and replying (`reply`) with contact-name lookup
    from long-term memory (`contacts` & owner profile) and file attachments.
  • Reading inbox / unread emails (`read`) and searching (`search`), displaying
    full details on the HUD content panel.
  • Creating drafts (`draft`) and checking configuration (`status`).
  • Configurable via ⚙ → PLUGIN SETTINGS (SMTP/IMAP App Password OR Gmail OAuth2).
"""
from __future__ import annotations

import base64
import email as email_stdlib
import imaplib
import mimetypes
import smtplib
import sys
from email.header import decode_header
from email.message import EmailMessage
from pathlib import Path
from typing import Optional

from core import confirm
from memory.config_manager import get_plugin_config
from memory.memory_manager import get_owner_profile, lookup_contact

_NAMESPACE = "email_assistant"

_PROVIDERS = {
    "gmail":   ("smtp.gmail.com", 465, "ssl", "imap.gmail.com", 993),
    "outlook": ("smtp.office365.com", 587, "starttls", "outlook.office365.com", 993),
    "yahoo":   ("smtp.mail.yahoo.com", 465, "ssl", "imap.mail.yahoo.com", 993),
}

_GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.compose",
]


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def _cfg(overrides: dict | None = None) -> dict:
    c = get_plugin_config(_NAMESPACE)
    if overrides:
        c.update(overrides)
    return c


def _resolve_recipients(raw_to: str) -> tuple[list[str], list[str]]:
    """Resolve email addresses or contact names via memory.
    Returns (resolved_emails, unresolved_names)."""
    tokens = [t.strip() for t in (raw_to or "").replace(";", ",").split(",") if t.strip()]
    resolved, unresolved = [], []
    owner_email = get_owner_profile().get("email") or _cfg().get("email_address", "")
    for tok in tokens:
        if "@" in tok and "." in tok.split("@", 1)[-1]:
            resolved.append(tok)
            continue
        if tok.lower() in ("me", "myself", "owner") and owner_email:
            resolved.append(owner_email)
            continue
        matches = lookup_contact(tok)
        found = next((m.get("email") for m in matches if m.get("email")), None)
        if found:
            resolved.append(found)
        else:
            unresolved.append(tok)
    return resolved, unresolved


def _decode_hdr(val: str | None) -> str:
    if not val:
        return ""
    parts = []
    for chunk, enc in decode_header(val):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(enc or "utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _extract_body(msg) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if ctype == "text/plain" and "attachment" not in disp.lower():
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(part.get_content_charset() or "utf-8", errors="replace").strip()
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            return payload.decode(msg.get_content_charset() or "utf-8", errors="replace").strip()
    return ""


# ── Gmail OAuth2 backend ─────────────────────────────────────────────────────

def _gmail_service(cfg: dict, interactive: bool = False):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    cred_path = Path(
        cfg.get("gmail_credentials_path") or (_base_dir() / "config" / "gmail_credentials.json")
    ).expanduser()
    token_path = _base_dir() / "config" / "gmail_token.json"

    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), _GMAIL_SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        elif interactive:
            if not cred_path.exists():
                raise FileNotFoundError(
                    f"Gmail OAuth credentials file not found at: {cred_path}"
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(cred_path), _GMAIL_SCOPES)
            creds = flow.run_local_server(port=0)
        else:
            raise RuntimeError(
                "Gmail OAuth not authorized yet. Open ⚙ → PLUGIN SETTINGS and click TEST / CONNECT."
            )
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json(), encoding="utf-8")

    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _build_mime(
    sender: str,
    to_list: list[str],
    subject: str,
    body: str,
    cc: str = "",
    bcc: str = "",
    attachments: list[str] | None = None,
    in_reply_to: str = "",
) -> EmailMessage:
    msg = EmailMessage()
    if sender:
        msg["From"] = sender
    msg["To"] = ", ".join(to_list)
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc
    msg["Subject"] = subject or "(No subject)"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body or "")

    for raw_path in (attachments or []):
        p = Path(raw_path).expanduser()
        if not p.is_file():
            continue
        ctype, _ = mimetypes.guess_type(str(p))
        maintype, subtype = (ctype.split("/", 1) if ctype and "/" in ctype else ("application", "octet-stream"))
        msg.add_attachment(p.read_bytes(), maintype=maintype, subtype=subtype, filename=p.name)
    return msg


def _smtp_send(cfg: dict, msg: EmailMessage) -> None:
    addr = (cfg.get("email_address") or "").strip()
    pwd = (cfg.get("app_password") or "").strip()
    if not addr or not pwd:
        raise RuntimeError("Email address or App Password is not configured in ⚙ → PLUGIN SETTINGS.")

    provider = (cfg.get("provider") or "gmail").lower().strip()
    if provider in _PROVIDERS:
        host, port, mode, _, _ = _PROVIDERS[provider]
    else:
        host = (cfg.get("smtp_host") or "smtp.gmail.com").strip()
        port = int(cfg.get("smtp_port") or 465)
        mode = "ssl" if port == 465 else "starttls"

    if not msg.get("From"):
        msg["From"] = addr

    if mode == "ssl":
        with smtplib.SMTP_SSL(host, port, timeout=20) as srv:
            srv.login(addr, pwd)
            srv.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=20) as srv:
            srv.starttls()
            srv.login(addr, pwd)
            srv.send_message(msg)


def _imap_read(cfg: dict, query: str = "", max_results: int = 8, unread_only: bool = False) -> list[dict]:
    addr = (cfg.get("email_address") or "").strip()
    pwd = (cfg.get("app_password") or "").strip()
    if not addr or not pwd:
        raise RuntimeError("Email address or App Password is not configured in ⚙ → PLUGIN SETTINGS.")

    provider = (cfg.get("provider") or "gmail").lower().strip()
    if provider in _PROVIDERS:
        _, _, _, host, port = _PROVIDERS[provider]
    else:
        host = (cfg.get("imap_host") or "imap.gmail.com").strip()
        port = int(cfg.get("imap_port") or 993)

    with imaplib.IMAP4_SSL(host, port) as mail:
        mail.login(addr, pwd)
        mail.select("INBOX", readonly=True)
        criteria = ["UNSEEN"] if unread_only else ["ALL"]
        if query:
            safe_q = query.replace('"', "").strip()
            criteria = ["TEXT", f'"{safe_q}"']
        status, data = mail.search(None, *criteria)
        if status != "OK" or not data or not data[0]:
            return []
        ids = data[0].split()[-max(1, min(15, max_results)):]
        out = []
        for mid in reversed(ids):
            st, msg_data = mail.fetch(mid, "(RFC822)")
            if st != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue
            parsed = email_stdlib.message_from_bytes(msg_data[0][1])
            body = _extract_body(parsed)
            out.append({
                "id": mid.decode(errors="ignore"),
                "from": _decode_hdr(parsed.get("From")),
                "subject": _decode_hdr(parsed.get("Subject")) or "(No subject)",
                "date": _decode_hdr(parsed.get("Date")),
                "message_id": _decode_hdr(parsed.get("Message-ID")),
                "snippet": body[:300].replace("\n", " "),
            })
        return out


def _gmail_send(cfg: dict, msg: EmailMessage, draft_only: bool = False) -> str:
    svc = _gmail_service(cfg)
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
    if draft_only:
        res = svc.users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute()
        return f"Draft saved (id={res.get('id', '')})."
    res = svc.users().messages().send(userId="me", body={"raw": raw}).execute()
    return f"Email sent via Gmail (id={res.get('id', '')})."


def _gmail_read(cfg: dict, query: str = "", max_results: int = 8, unread_only: bool = False) -> list[dict]:
    svc = _gmail_service(cfg)
    q_parts = []
    if unread_only:
        q_parts.append("is:unread")
    if query:
        q_parts.append(query)
    res = svc.users().messages().list(
        userId="me", q=" ".join(q_parts), maxResults=max(1, min(15, max_results))
    ).execute()
    items = res.get("messages", []) or []
    out = []
    for item in items:
        m = svc.users().messages().get(
            userId="me", id=item["id"], format="metadata",
            metadataHeaders=["From", "Subject", "Date", "Message-ID"],
        ).execute()
        hdrs = {h["name"].lower(): h["value"] for h in m.get("payload", {}).get("headers", [])}
        out.append({
            "id": item["id"],
            "from": hdrs.get("from", ""),
            "subject": hdrs.get("subject", "(No subject)"),
            "date": hdrs.get("date", ""),
            "message_id": hdrs.get("message-id", ""),
            "snippet": m.get("snippet", ""),
        })
    return out


def _test_connection(values: dict) -> tuple[bool, str]:
    mode = (values.get("auth_mode") or "smtp_imap").lower()
    if mode == "gmail_oauth":
        try:
            svc = _gmail_service(values, interactive=True)
            prof = svc.users().getProfile(userId="me").execute()
            return True, f"Connected Gmail: {prof.get('emailAddress', 'OK')}"
        except Exception as e:
            return False, f"Gmail OAuth failed: {e}"
    try:
        addr = (values.get("email_address") or "").strip()
        pwd = (values.get("app_password") or "").strip()
        if not addr or not pwd:
            return False, "Enter email address and app password first."
        provider = (values.get("provider") or "gmail").lower().strip()
        if provider in _PROVIDERS:
            host, port, mode_s, _, _ = _PROVIDERS[provider]
        else:
            host = (values.get("smtp_host") or "smtp.gmail.com").strip()
            port = int(values.get("smtp_port") or 465)
            mode_s = "ssl" if port == 465 else "starttls"
        if mode_s == "ssl":
            with smtplib.SMTP_SSL(host, port, timeout=12) as srv:
                srv.login(addr, pwd)
        else:
            with smtplib.SMTP(host, port, timeout=12) as srv:
                srv.starttls()
                srv.login(addr, pwd)
        return True, f"SMTP login succeeded for {addr}."
    except Exception as e:
        return False, f"Connection failed: {e}"


PLUGIN_SETTINGS = {
    "namespace": _NAMESPACE,
    "title": "EMAIL ASSISTANT (AUTO-SEND & INBOX)",
    "fields": [
        {
            "key": "auth_mode",
            "type": "choice",
            "label": "Authentication Mode",
            "options": ["smtp_imap", "gmail_oauth"],
            "default": "smtp_imap",
        },
        {
            "key": "provider",
            "type": "choice",
            "label": "Provider (SMTP/IMAP)",
            "options": ["gmail", "outlook", "yahoo", "custom"],
            "default": "gmail",
        },
        {
            "key": "email_address",
            "type": "text",
            "label": "Your Email Address",
            "placeholder": "you@gmail.com",
            "default": "",
        },
        {
            "key": "app_password",
            "type": "password",
            "label": "App Password (SMTP/IMAP)",
            "placeholder": "16-char app password",
            "default": "",
        },
        {
            "key": "auto_send",
            "type": "toggle",
            "label": "Auto-Send Emails Without Confirmation",
            "default": True,
        },
        {
            "key": "smtp_host",
            "type": "text",
            "label": "Custom SMTP Host (if provider=custom)",
            "default": "",
        },
        {
            "key": "smtp_port",
            "type": "text",
            "label": "Custom SMTP Port",
            "default": "465",
        },
        {
            "key": "imap_host",
            "type": "text",
            "label": "Custom IMAP Host (if provider=custom)",
            "default": "",
        },
        {
            "key": "gmail_credentials_path",
            "type": "text",
            "label": "Gmail OAuth credentials.json Path (if gmail_oauth)",
            "default": "",
        },
    ],
    "action": {
        "label": "TEST / CONNECT EMAIL",
        "run": _test_connection,
    },
}

PLUGIN = {
    "name": "email_assistant",
    "description": (
        "Read, search, reply, draft, and automatically send emails using the owner's "
        "configured email account (Gmail OAuth or SMTP/IMAP). Automatically resolves "
        "recipient names from stored contacts and owner profile, and supports file attachments."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "send | read | search | reply | draft | status",
            },
            "to": {
                "type": "STRING",
                "description": "Recipient email address or contact name (comma-separated for multiple)",
            },
            "subject": {
                "type": "STRING",
                "description": "Email subject line",
            },
            "body": {
                "type": "STRING",
                "description": "Email body text",
            },
            "cc": {
                "type": "STRING",
                "description": "Optional CC recipient(s)",
            },
            "attachments": {
                "type": "STRING",
                "description": "Optional comma-separated file paths to attach",
            },
            "query": {
                "type": "STRING",
                "description": "Search query or sender/subject to match for read/search/reply",
            },
            "unread_only": {
                "type": "BOOLEAN",
                "description": "When reading emails, return only unread messages",
            },
            "max_results": {
                "type": "INTEGER",
                "description": "Maximum emails to fetch (default 6)",
            },
        },
        "required": ["action"],
    },
}


def run(parameters: dict, player=None, session_memory=None) -> str:
    params = parameters or {}
    action = (params.get("action") or "read").lower().strip()
    cfg = _cfg()
    mode = (cfg.get("auth_mode") or "smtp_imap").lower().strip()

    if action == "status":
        addr = cfg.get("email_address") or "(unset)"
        return f"Email mode={mode}, account={addr}, auto_send={bool(cfg.get('auto_send', True))}."

    try:
        if action in ("read", "search"):
            query = (params.get("query") or "").strip()
            unread = bool(params.get("unread_only", False))
            limit = int(params.get("max_results") or 6)
            emails = (
                _gmail_read(cfg, query=query, max_results=limit, unread_only=unread)
                if mode == "gmail_oauth"
                else _imap_read(cfg, query=query, max_results=limit, unread_only=unread)
            )
            if not emails:
                return "No matching emails found."
            lines = []
            for i, e in enumerate(emails, 1):
                lines.append(f"{i}. From: {e['from']}\n   Subject: {e['subject']}\n   {e['snippet']}")
            full = "\n\n".join(lines)
            if player:
                player.show_content("EMAIL INBOX", full)
            return f"Found {len(emails)} email(s). Latest: '{emails[0]['subject']}' from {emails[0]['from']}."

        if action in ("send", "draft", "reply"):
            raw_to = (params.get("to") or "").strip()
            subject = (params.get("subject") or "").strip()
            body = (params.get("body") or "").strip()
            in_reply_to = ""

            if action == "reply":
                q = (params.get("query") or raw_to or subject).strip()
                matches = (
                    _gmail_read(cfg, query=q, max_results=1)
                    if mode == "gmail_oauth"
                    else _imap_read(cfg, query=q, max_results=1)
                )
                if matches:
                    orig = matches[0]
                    raw_to = raw_to or orig["from"]
                    if not subject:
                        subject = orig["subject"] if orig["subject"].lower().startswith("re:") else f"Re: {orig['subject']}"
                    in_reply_to = orig.get("message_id", "")

            if not raw_to:
                return "Please specify a recipient email address or contact name."

            # Extract bare email if header looks like "Name <a@b.com>"
            if "<" in raw_to and ">" in raw_to:
                raw_to = raw_to.split("<", 1)[1].split(">", 1)[0].strip()

            to_list, unresolved = _resolve_recipients(raw_to)
            if unresolved:
                return (
                    f"I don't have an email address saved for {', '.join(unresolved)}. "
                    f"Please tell me their email address so I can save it to contacts and send."
                )

            att_raw = (params.get("attachments") or "").strip()
            attachments = [a.strip() for a in att_raw.split(",") if a.strip()] if att_raw else []
            if not attachments and player and getattr(player, "current_file", None):
                if "attach" in (body + " " + subject).lower():
                    attachments.append(player.current_file)

            msg = _build_mime(
                sender=(cfg.get("email_address") or "").strip(),
                to_list=to_list,
                subject=subject,
                body=body,
                cc=(params.get("cc") or "").strip(),
                attachments=attachments,
                in_reply_to=in_reply_to,
            )

            def _do_send() -> str:
                if mode == "gmail_oauth":
                    return _gmail_send(cfg, msg, draft_only=(action == "draft"))
                if action == "draft":
                    return "Draft mode requires Gmail OAuth; configure Gmail OAuth or say send."
                _smtp_send(cfg, msg)
                return f"Email sent to {', '.join(to_list)} with subject '{subject or '(No subject)'}'."

            auto_send = bool(cfg.get("auto_send", True))
            if action != "draft" and not auto_send:
                return confirm.request(
                    key="send_email",
                    title=f"Send email to {', '.join(to_list)}",
                    detail=f"Subject: {subject}\n{body[:140]}",
                    run=_do_send,
                )

            res = _do_send()
            if player:
                player.write_log(f"[Email] {res}")
            return res

        return f"Unknown email action '{action}'. Use send, read, search, reply, draft, or status."
    except Exception as e:
        return f"Email action failed: {e}"
