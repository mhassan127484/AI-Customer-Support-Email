"""Compares the support mailbox with the tickets, so that a person can see what is missing.
Looking opens the mailbox read-only, so it never marks an email as read."""
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.utils import parsedate_to_datetime

from . import db, mailer, poller_bg
from .inbound import auto_message_id, clean_message_id, decode_mime, one_line, split_address
from .pipeline import ingest_inbound

log = logging.getLogger("agent.mailbox")

DAYS = 7
MAX_SHOWN = 200
# An unread email normally becomes a ticket within a minute. After this long it counts as missing.
WAITING_MINUTES = 5
_CACHE_SECONDS = 15
_FIELDS = "(UID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT)])"

_lock = threading.Lock()
_cache: dict = {"at": 0.0, "report": None}


def _open(imap, folder: str) -> None:
    status, _ = imap.select(mailer.quote_folder(folder), True)
    if status != "OK":
        raise RuntimeError(f"The folder {folder} could not be opened")


def _recent_uids(imap) -> list[bytes]:
    since = datetime.now(timezone.utc) - timedelta(days=DAYS)
    month = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()[since.month - 1]
    status, data = imap.uid("SEARCH", None, "SINCE", f"{since.day:02d}-{month}-{since.year}")
    if status != "OK":
        raise RuntimeError("The mailbox could not be searched")
    return sorted((data[0] or b"").split(), key=int)


def _spam_count(imap) -> int | None:
    """Recent emails in the spam folder, which the app never reads. None if there is no such folder."""
    try:
        folders = mailer.list_folders(imap)
        spam = next((n for f, n in folders if "\\junk" in f.split()), None) or next(
            (n for _, n in folders if re.search(r"(^|[./])(spam|junk)", n, re.I)), None
        )
        if not spam:
            return None
        _open(imap, spam)
        return len(_recent_uids(imap))
    except Exception as exc:
        log.warning("The spam folder could not be checked: %s", exc)
        return None


def _received_at(info: bytes) -> str | None:
    match = re.search(rb'INTERNALDATE "([^"]+)"', info)
    if not match:
        return None
    try:
        # "22-Dec-2026 14:30:00 +0000" differs from an email date only in its dashes.
        text = re.sub(r"^\s*(\d+)-(\w+)-(\d+)", r"\1 \2 \3", match.group(1).decode())
        return parsedate_to_datetime(text).astimezone(timezone.utc).isoformat(timespec="seconds")
    except ValueError:
        return None


def _read_headers(imap, uids: list[bytes]) -> list[dict]:
    status, data = imap.uid("FETCH", b",".join(uids).decode(), _FIELDS)
    if status != "OK":
        raise RuntimeError("The emails could not be read")
    emails = []
    for i, entry in enumerate(data or []):
        if not isinstance(entry, tuple):
            continue
        # A server may put the flags before or after the headers.
        after = data[i + 1] if i + 1 < len(data) and isinstance(data[i + 1], bytes) else b""
        info = entry[0] + after
        uid = re.search(rb"\bUID (\d+)", info)
        flags = re.search(rb"\bFLAGS \(([^)]*)\)", info)
        if not uid:
            continue
        headers = message_from_bytes(entry[1])
        name, address = split_address(headers.get("From"))
        emails.append({
            "uid": int(uid.group(1)),
            "read": b"\\seen" in flags.group(1).lower() if flags else False,
            "from": name or address or "unknown",
            "subject": one_line(decode_mime(one_line(headers.get("Subject"), 2000))) or "(no subject)",
            "received_at": _received_at(info),
            "message_id": clean_message_id(headers.get("Message-ID")),
        })
    return emails


def _build_report() -> dict:
    imap = mailer.connect_imap()
    try:
        _open(imap, "INBOX")
        uids = _recent_uids(imap)
        shown = uids[-MAX_SHOWN:]
        emails = _read_headers(imap, shown) if shown else []
        for item in emails:
            if not item["message_id"]:
                # Such emails are known by their whole content.
                raw, _ = poller_bg.fetch_email(imap, str(item["uid"]).encode())
                item["message_id"] = auto_message_id(raw) if raw else None
        spam = _spam_count(imap)
    finally:
        mailer.close_imap(imap)

    # Versions before this one stored emails without a Message-ID as imap-<uid>.
    names = {e["uid"]: [e["message_id"], f"imap-{e['uid']}"] for e in emails}
    known = db.tickets_by_message_id([n for pair in names.values() for n in pair if n])
    waiting_since = db.ago(minutes=WAITING_MINUTES)
    for item in emails:
        ticket = next((known[n] for n in names[item["uid"]] if n in known), None)
        item["ticket_id"] = ticket["id"] if ticket and not ticket["deleted"] else None
        if ticket:
            item["state"] = "deleted" if ticket["deleted"] else "in_app"
        elif not item["read"] and (item["received_at"] or "") > waiting_since:
            item["state"] = "waiting"
        else:
            item["state"] = "missing"
        del item["message_id"]
    emails.sort(key=lambda e: e["uid"], reverse=True)
    return {
        "days": DAYS,
        "total": len(uids),
        "spam": spam,
        "emails": emails,
        "checked_at": db.now(),
    }


def report() -> dict:
    """Several open dashboards share one connection to the mail host."""
    with _lock:
        if not _cache["report"] or time.monotonic() - _cache["at"] > _CACHE_SECONDS:
            _cache.update(report=_build_report(), at=time.monotonic())
        return {**_cache["report"], "auto_check": poller_bg.mailbox_status(),
                "last_auto_check": poller_bg.last_check()}


def import_emails(uids: list[int]) -> list[int]:
    """Saves the chosen emails as tickets and returns the new ticket ids. Known emails are skipped."""
    created_ids = []
    imap = mailer.connect_imap()
    try:
        _open(imap, "INBOX")
        for uid in uids:
            raw, partial = poller_bg.fetch_email(imap, str(uid).encode())
            if raw:
                ticket_id, created = ingest_inbound(poller_bg.parse_or_save_raw(raw, partial))
                if created:
                    created_ids.append(ticket_id)
    finally:
        mailer.close_imap(imap)
        with _lock:
            _cache["report"] = None
    return created_ids


def set_read(uid: int, read: bool) -> None:
    """Changes how Titan shows an email. The ticket does not change."""
    imap = mailer.connect_imap()
    try:
        status, _ = imap.select("INBOX")
        if status == "OK":
            status, _ = imap.uid("STORE", str(uid), "+FLAGS.SILENT" if read else "-FLAGS.SILENT", "(\\Seen)")
        if status != "OK":
            raise RuntimeError("The email could not be changed")
    finally:
        mailer.close_imap(imap)
        with _lock:
            _cache["report"] = None
