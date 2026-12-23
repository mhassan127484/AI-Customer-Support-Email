"""Reads new mail from the support mailbox."""
import asyncio
import imaplib
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from email import message_from_bytes

import psycopg

from . import db, mailer
from .inbound import clean_message_id, one_line, parse_email, unreadable_email
from .pipeline import ingest_inbound, run_ai_pipeline
from .settings import MAX_EMAIL_BYTES, env_int

log = logging.getLogger("agent.poller")

_processed_uids: set[int] = set()
_arrived: set[int] = set()  # new since the app started, and not saved yet
_failures: dict[int, int] = {}
_state = {"started": 0.0, "last_ok": 0.0, "last_ok_at": None, "error": None, "wake": None,
          "newest_uid": None, "more": False}
BATCH = 25
RECONNECT_AFTER = 600
# Titan blocks an address that keeps trying a refused login, so those tries are far apart.
REFUSED_LOGIN_WAIT = 900


def _interval() -> int:
    """Seconds between checks. Never above 60, so that new email shows up within a minute or so."""
    return min(60, max(5, env_int("POLL_INTERVAL", 15)))


def mailbox_status() -> str:
    """off, checking (nothing is known yet), ok, or error."""
    if not _state["started"]:
        return "off"
    if _state["last_ok"] < _state["started"]:
        return "error" if _state["error"] else "checking"
    allowed = 300
    return "ok" if time.monotonic() - _state["last_ok"] < allowed else "error"


def last_error() -> str | None:
    """Why the latest check failed."""
    return _state["error"]


def last_check() -> str | None:
    """When the last mailbox check worked."""
    return _state["last_ok_at"]


def fetch_email(imap, uid: bytes) -> tuple[bytes | None, bool]:
    """Returns (raw email, whether only its first part was read)."""
    _, data = imap.uid("FETCH", uid, "(RFC822.SIZE)")
    info = data[0] if data and isinstance(data[0], bytes) else b""
    size = re.search(rb"RFC822\.SIZE (\d+)", info)
    partial = bool(size) and int(size.group(1)) > MAX_EMAIL_BYTES

    status, data = imap.uid("FETCH", uid, "(BODY.PEEK[]<0.300000>)" if partial else "(BODY.PEEK[])")
    if status != "OK":
        return None, partial
    return next((e[1] for e in data or [] if isinstance(e, tuple) and len(e) >= 2), None), partial


def parse_or_save_raw(raw: bytes, partial: bool) -> dict:
    try:
        return parse_email(raw, partial=partial)
    except Exception:
        log.exception("An email could not be parsed. Saving it as an unreadable ticket.")
        return unreadable_email(raw)


def _open_inbox():
    imap = mailer.connect_imap()
    try:
        status, _ = imap.select("INBOX", readonly=True)
        if status != "OK":
            raise RuntimeError("The inbox could not be opened")
    except Exception:
        mailer.close_imap(imap)
        raise
    return imap


def _search(imap, *what) -> list[int]:
    status, data = imap.uid("SEARCH", None, *what)
    if status != "OK":
        raise RuntimeError("The inbox could not be searched")
    return [int(uid) for uid in (data[0] or b"").split()]


def _find_new(imap) -> list[int]:
    """Unread emails, and emails that arrived since the last check even if someone already read them in Titan."""
    unread = _search(imap, "UNSEEN")
    newest = _state["newest_uid"]
    try:
        # The server always answers with its newest email, also when nothing is new.
        latest = _search(imap, "UID", "*" if newest is None else f"{newest + 1}:*")
    except imaplib.IMAP4.abort:
        raise
    except (imaplib.IMAP4.error, RuntimeError):
        latest = []  # some servers refuse this search on an empty inbox
    else:
        if newest is not None:
            _arrived.update(uid for uid in latest if uid > newest)
        _state["newest_uid"] = max([newest or 0, *latest])
    return [uid for uid in {*unread, *_arrived} if uid not in _processed_uids]


def _already_tickets(imap, uids: list[int]) -> set[int]:
    """Emails stay unread in Titan, so after a restart the app meets all of them again.
    Their Message-IDs show which ones are tickets, without downloading them."""
    if not uids:
        return set()
    status, data = imap.uid("FETCH", ",".join(map(str, uids)), "(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
    names = {}
    for i, entry in enumerate((data or []) if status == "OK" else []):
        if not isinstance(entry, tuple):
            continue
        after = data[i + 1] if i + 1 < len(data) and isinstance(data[i + 1], bytes) else b""
        uid = re.search(rb"\bUID (\d+)", entry[0] + after)
        name = clean_message_id(message_from_bytes(entry[1]).get("Message-ID"))
        if uid and name:
            names[int(uid.group(1))] = name
    known = db.tickets_by_message_id(list(names.values())) if names else {}
    return {uid for uid, name in names.items() if name in known}


def fetch_new_mail(on_new=None, imap=None) -> list[int]:
    """Saves new emails and returns their ticket ids. on_new is called for each ticket at once.
    Nothing changes in Titan: an unread email stays unread. A failure here means it is tried again."""
    created_ids, handled = [], 0
    own = imap is None
    imap = imap or _open_inbox()
    try:
        found = _find_new(imap)
        for start in range(0, len(found), 200):
            known = _already_tickets(imap, found[start:start + 200])
            _processed_uids.update(known)
            _arrived.difference_update(known)
        found = [uid for uid in found if uid not in _processed_uids]
        # Newest first, so a customer never waits behind a pile of old unread email or one that keeps failing.
        batch = sorted(sorted(found, key=lambda uid: (_failures.get(uid, 0), -uid))[:BATCH])
        for uid in batch:
            raw, partial = fetch_email(imap, str(uid).encode())
            if not raw:
                log.warning("Email %s could not be downloaded, will try again", uid)
                _failures[uid] = _failures.get(uid, 0) + 1
                if _failures[uid] >= 3:
                    _arrived.discard(uid)  # deleted in Titan. An unread one is found again anyway.
                continue
            try:
                ticket_id, created = ingest_inbound(parse_or_save_raw(raw, partial))
            except psycopg.OperationalError:
                raise
            except Exception:
                log.exception("Email %s could not be saved, will try again", uid)
                _failures[uid] = _failures.get(uid, 0) + 1
                continue
            _processed_uids.add(uid)
            handled += 1
            _arrived.discard(uid)
            _failures.pop(uid, None)
            if created:
                created_ids.append(ticket_id)
                if on_new:
                    on_new(ticket_id)
        _state["more"] = len(found) > BATCH and handled > 0
    except Exception:
        # Tickets saved before the failure still need their drafts.
        if not created_ids or on_new:
            raise
        log.exception("Mailbox check stopped early")
    finally:
        if own:
            mailer.close_imap(imap)
    return created_ids


def _poll_once() -> None:
    for ticket_id in fetch_new_mail():
        run_ai_pipeline(ticket_id)


class _Inbox:
    """Stays signed in between checks. Signing in every few seconds is slow, and Titan may block it."""

    def __init__(self):
        self.imap, self.since = None, 0.0

    def close(self) -> None:
        if self.imap:
            mailer.close_imap(self.imap)
        self.imap = None

    def check(self, on_new) -> None:
        if self.imap and time.monotonic() - self.since < RECONNECT_AFTER:
            try:
                self.imap.noop()
                fetch_new_mail(on_new, self.imap)
                return
            except psycopg.Error:
                raise
            except Exception as exc:
                log.info("The mailbox connection ended (%s), opening a new one", one_line(exc, 200))
        self.close()
        self.imap, self.since = _open_inbox(), time.monotonic()
        try:
            fetch_new_mail(on_new, self.imap)
        except psycopg.Error:
            raise
        except Exception:
            self.close()
            raise


def check_now() -> bool:
    """Ends the pause between two checks. After a failure the pause is kept, so Titan does not block the app."""
    wake = _state["wake"]
    if not wake or _state["error"]:
        return False
    wake.set()
    return True


async def _pause(seconds: float) -> None:
    try:
        await asyncio.wait_for(_state["wake"].wait(), seconds)
    except TimeoutError:
        return
    # Several people pressing Refresh still cause at most one check every few seconds.
    await asyncio.sleep(max(0.0, 3 - (time.monotonic() - _state["last_ok"])))


async def imap_poll_loop() -> None:
    interval = _interval()
    _state.update(started=time.monotonic(), error=None, wake=asyncio.Event())
    log.info("Mailbox checks started, every %ss", interval)
    failures = 0
    inbox = _Inbox()
    # Drafts run separately, so a slow AI service does not hold up new mail.
    drafts = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ai-draft")
    try:
        while True:
            wait = interval
            _state["wake"].clear()
            try:
                await asyncio.to_thread(inbox.check, lambda ticket_id: drafts.submit(run_ai_pipeline, ticket_id))
                _state.update(last_ok=time.monotonic(), last_ok_at=db.now(), error=None)
                failures = 0
                if _state["more"]:
                    wait = 1
            except Exception as exc:
                failures += 1
                _state["error"] = one_line(exc, 300) or type(exc).__name__
                log.error("Mailbox check failed (%s in a row): %s", failures, exc)
                # A short outage must not delay email by more than a minute. Only refused logins wait longer.
                wait = min(interval * 2 ** min(failures, 5), 60)
                if isinstance(exc, mailer.LoginRefused) and failures > 2:
                    wait = REFUSED_LOGIN_WAIT
            await _pause(wait)
    finally:
        _state.update(started=0.0, wake=None)
        inbox.close()
        drafts.shutdown(wait=False, cancel_futures=True)
