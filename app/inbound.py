"""Turns raw emails and webhook posts into clean ticket data. Input here is untrusted."""
import email
import hashlib
import html
import json
import re
from datetime import datetime, timezone
from email.header import decode_header
from email.message import Message
from email.utils import formataddr, getaddresses, parsedate_to_datetime
from html.parser import HTMLParser

from .config import resolve_healtence_store
from .settings import MAX_BODY_CHARS

DEFAULT_TO = "admin@healtence.com"
UNKNOWN_SENDER = "unknown"
_ADDRESS = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.\-]+@[A-Za-z0-9](?:[A-Za-z0-9.\-]*[A-Za-z0-9])?")


def clean_text(value, limit: int | None = None) -> str:
    """Drops characters the database cannot store."""
    text = "" if value is None else str(value)
    text = text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
    return text if limit is None else text[:limit]


def one_line(value, limit: int = 300) -> str:
    text = re.sub(r"[\x00-\x1f\x7f\u0085\u2028\u2029]+", " ", clean_text(value))
    return re.sub(r" {2,}", " ", text).strip()[:limit]


def is_address(value: str | None) -> bool:
    return bool(value) and len(value) <= 254 and bool(_ADDRESS.fullmatch(value))


def clean_message_id(value) -> str | None:
    text = re.sub(r"\s+", "", clean_text(value, 1000))
    return text or None


def auto_message_id(raw: bytes) -> str:
    """The id for an email that has none of its own."""
    return "auto-" + hashlib.sha256(raw).hexdigest()


def _decode_bytes(data: bytes, charset: str | None) -> str:
    try:
        return data.decode(charset or "utf-8", errors="replace")
    except (LookupError, ValueError):
        return data.decode("utf-8", errors="replace")


def decode_mime(value) -> str:
    if not value:
        return ""
    text = str(value)
    try:
        parts = decode_header(text)
    except Exception:
        return text
    return "".join(_decode_bytes(p, enc) if isinstance(p, bytes) else p for p, enc in parts)


def split_address(raw) -> tuple[str, str]:
    """Returns (name, address). The header is split before the name is decoded, so a
    comma or an address hidden in an encoded name cannot change who gets the reply."""
    text = one_line(raw, 2000)
    for name, addr in getaddresses([text]):
        if is_address(addr):
            return one_line(decode_mime(name), 200), addr
    # Malformed header: trust only an address in the final angle brackets.
    match = re.search(r"<([^<>]+)>\s*$", text)
    if match and is_address(match.group(1).strip()):
        name = text[: match.start()].strip().strip('"')
        return one_line(decode_mime(name), 200), match.group(1).strip()
    return one_line(decode_mime(text), 200), ""


class _TextExtractor(HTMLParser):
    SKIP = {"style", "script", "title", "template"}
    BLOCK = {"p", "div", "br", "tr", "li", "table", "ul", "ol", "blockquote",
             "h1", "h2", "h3", "h4", "h5", "h6", "hr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skipping: str | None = None

    def handle_starttag(self, tag, attrs):
        if self.skipping is None and tag in self.SKIP:
            self.skipping = tag
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag == self.skipping:
            self.skipping = None
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self.skipping is None:
            self.out.append(data)


def html_to_text(source: str) -> str:
    source = source[: MAX_BODY_CHARS * 5]
    try:
        parser = _TextExtractor()
        parser.feed(source)
        parser.close()
        text = "".join(parser.out)
    except Exception:
        text = html.unescape(re.sub(r"<[^>]*>", " ", source))
    if not text.strip():
        text = html.unescape(re.sub(r"<[^>]*>", " ", source))
    text = re.sub(r"[ \t\r\f\v\xa0]+", " ", text)
    text = re.sub(r" ?\n ?", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _attachment_name(part: Message) -> str | None:
    """A display name if this part is an attachment, else None."""
    try:
        name = part.get_filename()
    except Exception:
        name = None
    is_text = part.get_content_maintype() == "text"
    if not name and part.get_content_disposition() != "attachment" and (is_text or part.is_multipart()):
        return None
    return one_line(decode_mime(name), 150) or f"unnamed {part.get_content_type()}"


def _read_parts(msg: Message) -> tuple[str, list[str]]:
    plain, rich, attachments = [], [], []
    for part in msg.walk():
        if part.is_multipart():
            continue
        name = _attachment_name(part)
        if name:
            attachments.append(name)
            continue
        data = part.get_payload(decode=True) or b""
        text = _decode_bytes(data, part.get_content_charset())
        if part.get_content_type() == "text/html":
            rich.append(text)
        else:
            plain.append(text)
    body = "\n".join(t for t in plain if t.strip()).strip()
    if not body:
        body = "\n\n".join(filter(None, (html_to_text(t) for t in rich)))
    return re.sub(r"\n(?:[ \t\r]*\n){2,}", "\n\n", body), attachments[:50]


def sender_warning(authentication_results) -> str | None:
    """Reads the receiving server's own SPF, DKIM and DMARC result, which is the top header."""
    text = one_line(authentication_results, 4000).lower()
    if not text:
        return None

    def result(check: str) -> str:
        match = re.search(rf"\b{check}=([a-z]+)", text)
        return match.group(1) if match else ""

    dmarc, spf, dkim = result("dmarc"), result("spf"), result("dkim")
    failed = dmarc == "fail" or (
        dmarc != "pass" and dkim != "pass" and ("fail" in (spf, dkim) or spf == "softfail")
    )
    if failed:
        return "Sender could not be verified. This email may be forged."
    return None


def _email_date(header) -> str | None:
    """When the sender's program says the email was written, in UTC."""
    try:
        written = parsedate_to_datetime(one_line(header, 100))
        if written.tzinfo is None:
            written = written.replace(tzinfo=timezone.utc)
        return written.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def _apply_reply_to(from_email: str, header) -> tuple[str, list[str]]:
    """Contact forms and shop systems name the real customer in Reply-To."""
    _, reply_to = split_address(header)
    own = resolve_healtence_store()["support_email"].lower()
    if not reply_to or reply_to.lower() in {from_email.lower(), own}:
        return from_email, []
    return reply_to, [
        f"The reply goes to {reply_to} (Reply-To), but the email came from {from_email or 'an unknown address'}."
    ]


def parse_email(raw: bytes, *, partial: bool = False) -> dict:
    msg = email.message_from_bytes(raw)
    from_name, from_email = split_address(msg.get("From"))
    from_email, warnings = _apply_reply_to(from_email, msg.get("Reply-To"))
    forged = sender_warning(msg.get("Authentication-Results"))
    if forged:
        warnings.append(forged)
    if partial:
        warnings.append("This email is very large. Only its first part was read. Open the mailbox for the rest.")

    body, attachments = _read_parts(msg)
    return {
        "from_name": from_name,
        "from_email": from_email,
        "to": str(msg.get("To") or DEFAULT_TO),
        "email_date": _email_date(msg.get("Date")),
        "subject": decode_mime(one_line(msg.get("Subject"), 2000)),
        "body": body,
        "message_id": clean_message_id(msg.get("Message-ID")) or auto_message_id(raw),
        "attachments": attachments,
        "warnings": warnings,
    }


def parse_webhook(raw: dict) -> dict:
    """Accepts the JSON or form fields that inbound mail services post."""
    for key in ("from", "to", "subject", "body", "text", "html", "message_id"):
        if raw.get(key) is not None and not isinstance(raw[key], str):
            raise ValueError(f"{key} must be text")
    if not raw.get("from"):
        raise ValueError("from is required")

    headers = raw.get("headers")
    if isinstance(headers, str) and headers.lstrip().startswith("{"):
        try:
            headers = json.loads(headers)
        except (ValueError, RecursionError):
            headers = None
    elif isinstance(headers, str):
        headers = dict(email.message_from_string(headers.lstrip()).items())
    found = {str(k).lower(): v for k, v in headers.items()} if isinstance(headers, dict) else {}

    from_name, from_email = split_address(raw["from"])
    from_email, warnings = _apply_reply_to(from_email, found.get("reply-to"))
    names = raw.get("attachments")
    return {
        "from_name": from_name,
        "from_email": from_email,
        "from": raw["from"],
        "to": raw.get("to") or DEFAULT_TO,
        "subject": raw.get("subject"),
        "body": raw.get("text") or raw.get("body") or html_to_text(raw.get("html") or ""),
        "email_date": _email_date(found.get("date")),
        "message_id": raw.get("message_id") or found.get("message-id"),
        "attachments": [n for n in names if isinstance(n, str)][:50] if isinstance(names, list) else [],
        "warnings": warnings,
    }


def unreadable_email(raw: bytes) -> dict:
    """Last resort, so that an email the parser cannot handle still reaches a person."""
    return {
        "from": "",
        "subject": "(email could not be read)",
        "body": _decode_bytes(raw[:5000], "utf-8"),
        "message_id": auto_message_id(raw),
        "warnings": ["This email could not be read properly. Open it in the mailbox."],
    }


def ticket_fields(payload: dict) -> dict:
    """Validates a parsed email or webhook payload into ticket columns."""
    if payload.get("from_email"):
        from_name, from_email = payload.get("from_name") or "", payload["from_email"]
    else:
        from_name, from_email = split_address(payload.get("from"))
    warnings = list(payload.get("warnings") or [])
    if not is_address(from_email):
        from_email = UNKNOWN_SENDER
        warnings.append("No valid sender address was found, so a reply cannot be sent from here.")

    store = resolve_healtence_store()
    recipients = [a for _, a in getaddresses([one_line(payload.get("to"), 5000)]) if is_address(a)]
    known = {store["support_email"].lower(), *(a.lower() for a in store.get("inbound_aliases", []))}
    to_email = next((a for a in recipients if a.lower() in known), None)

    body = clean_text(payload.get("body")).strip()
    if len(body) > MAX_BODY_CHARS:
        body = body[:MAX_BODY_CHARS]
        warnings.append("This email was too long and has been shortened. Open the mailbox for the rest.")
    subject = one_line(payload.get("subject")) or "(no subject)"

    message_id = clean_message_id(payload.get("message_id"))
    if not message_id:
        # Same content on the same day counts as a webhook retry.
        day = datetime.now(timezone.utc).date().isoformat()
        digest = hashlib.sha256("\x1f".join([from_email, subject, body, day]).encode()).hexdigest()
        message_id = f"auto-{digest}"

    return {
        "message_id": message_id,
        "from_email": from_email,
        "from_name": one_line(from_name, 200) or None,
        "to_email": to_email or (recipients[0] if recipients else store["support_email"]),
        "subject": subject,
        "body": body,
        "email_date": payload.get("email_date"),
        "attachments": [one_line(a, 150) for a in payload.get("attachments") or []],
        "warnings": warnings,
    }


def format_sender(name: str | None, address: str) -> str:
    return formataddr((one_line(name, 200), address)) if name else address
