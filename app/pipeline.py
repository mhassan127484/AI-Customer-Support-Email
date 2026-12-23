"""Saves incoming emails as tickets and prepares AI drafts for them."""
import asyncio
import logging
import time

from . import ai, db, policies
from .config import resolve_healtence_store
from .inbound import one_line, ticket_fields
from .settings import AI_MAX_PER_HOUR, AI_MAX_PER_SENDER_HOUR

log = logging.getLogger("agent.pipeline")

# An AI run or a send that has taken longer than this was interrupted.
STALE_MINUTES = 5
INTERRUPTED_SEND = (
    "The app stopped while this reply was being sent, so it may already have reached the customer. "
    "Check the Sent folder before you send it again."
)


def ingest_inbound(payload: dict) -> tuple[int, bool]:
    fields = ticket_fields(payload)
    ticket_id, created = db.insert_ticket_safe(
        {**fields, "store_id": "healtence", "status": "received", "created_at": db.now()},
        event_detail=f"from={fields['from_email']}",
    )
    if created:
        log.info("New ticket %s from %s", ticket_id, fields["from_email"])
    return ticket_id, created


def _over_ai_limit(ticket: dict) -> str | None:
    sender, total = db.recent_volume(ticket["from_email"], ticket["id"])
    if sender > AI_MAX_PER_SENDER_HOUR:
        return "This sender wrote many emails in the last hour, so no automatic draft was made."
    if total > AI_MAX_PER_HOUR:
        return "Many emails arrived in the last hour, so no automatic draft was made."
    return None


# Drafts that failed are tried again after these many seconds.
RETRY_DELAYS = (120, 900, 3600)
_retries: dict[int, dict] = {}  # ticket id -> {"tries", "due"}
_retries_on = False


def _plan_retry(ticket_id: int) -> str:
    """Books another try and returns a note for the reviewer."""
    tries = _retries.get(ticket_id, {}).get("tries", 0)
    if not _retries_on or tries >= len(RETRY_DELAYS):
        _retries.pop(ticket_id, None)
        return ""
    delay = RETRY_DELAYS[tries]
    _retries[ticket_id] = {"tries": tries + 1, "due": time.monotonic() + delay}
    return f" The app will try again in {delay // 60} minutes."


async def retry_loop() -> None:
    """Tries failed drafts again. The plan is kept in memory, so an idle database is left alone."""
    global _retries_on
    _retries_on = True
    try:
        while True:
            await asyncio.sleep(20)
            for ticket_id in [i for i, r in list(_retries.items()) if r["due"] <= time.monotonic()]:
                _retries[ticket_id]["due"] = float("inf")
                try:
                    if await asyncio.to_thread(retry_failed_draft, ticket_id):
                        _retries.pop(ticket_id, None)
                except Exception:
                    _retries.pop(ticket_id, None)
                    log.exception("Ticket %s: automatic retry failed", ticket_id)
    finally:
        _retries_on = False
        _retries.clear()


def retry_failed_draft(ticket_id: int) -> bool:
    """Tries again only while the ticket is still failed, so a person's own reply is never replaced.
    Returns True when nothing is left to do."""
    return run_ai_pipeline(ticket_id, from_statuses=("ai_failed",)) is not False


def retry_recent_failures() -> None:
    """After a restart, which is often how a bad key or setting gets fixed."""
    failures = 0
    for ticket_id in db.recent_ticket_ids("ai_failed", db.ago(days=7)):
        failures = 0 if retry_failed_draft(ticket_id) else failures + 1
        if failures == 2:
            log.warning("The AI still fails, so the other failed tickets were left alone")
            return


def run_ai_pipeline(
    ticket_id: int,
    manual: bool = False,
    *,
    from_statuses: tuple[str, ...] = ("received",),
) -> bool | None:
    """Sorts an email and drafts a reply. It starts only from "received", so a job that waited in
    the queue cannot touch a ticket that a person has already worked on. The result is saved only
    if nobody acted on the ticket meanwhile. Returns True when done, False when the AI failed, None when there was nothing to do."""
    ticket = db.transition(ticket_id, from_statuses, status="received", error_detail=None)
    if not ticket:
        return None
    try:
        paused = None if manual else _over_ai_limit(ticket)
        if paused:
            db.transition(ticket_id, ("received",), event="ai_paused", detail=paused,
                          status="ai_failed", error_detail=paused)
            return True

        store = resolve_healtence_store()
        subject, body = ticket["subject"] or "", ticket["body"] or ""
        from_name = ticket["from_name"] or ""
        cls = ai.classify_email(subject, body, ticket["to_email"] or store["support_email"],
                                ticket["attachments"], from_name, ticket["from_email"].rpartition("@")[2])
        found = {
            "intent": cls["intent"],
            "order_id": cls["order_id"],
            "language": cls["language"],
            "ai_summary": cls["summary"],
            "ai_confidence": cls["confidence"],
        }
        if cls["automated"] and not ticket["reply_wanted"]:
            db.transition(ticket_id, ("received",), event="sorted", detail="automatic email, no reply needed",
                          status="no_reply", draft_subject=None, draft_body=None, draft_warnings=None, **found)
            log.info("Ticket %s: automatic email, no draft made", ticket_id)
            return True

        # The ticket is in its group at once. The draft takes a little longer.
        if not db.transition(ticket_id, ("received",), **found):
            return True
        draft = ai.draft_reply(
            store=store, classification=cls, from_name=from_name, subject=subject, body=body,
            policies_text=policies.select_policies(store, cls["intent"]), attachments=ticket["attachments"],
        )
        saved = db.transition(
            ticket_id, ("received",),
            event="ai_drafted", detail=f"intent={cls['intent']} conf={cls['confidence']}",
            draft_subject=draft["subject"],
            draft_body=draft["body"],
            draft_warnings=ai.check_draft(
                f"{draft['subject']}\n{draft['body']}", store=store,
                confidence=cls["confidence"], customer_email=ticket["from_email"],
            ),
            status="pending_approval",
            **found,
        )
        log.info("Ticket %s: draft %s", ticket_id, "ready" if saved else "dropped, a person acted first")
        return True
    except Exception as exc:
        reason = one_line(exc, 500)
        log.warning("Ticket %s: AI failed: %s", ticket_id, reason)
        db.transition(
            ticket_id, ("received",), event="ai_failed", detail=reason,
            status="ai_failed", error_detail=reason + _plan_retry(ticket_id),
            retry_count=(ticket["retry_count"] or 0) + 1,
        )
        return False


def flag_interrupted_sends() -> None:
    """A reply cut off by a crash is shown to a person. It is never sent again automatically."""
    cutoff = db.ago(minutes=STALE_MINUTES)
    for ticket_id in db.stale_ticket_ids("sending", cutoff):
        db.transition(ticket_id, ("sending",), older_than=cutoff, event="send_interrupted",
                      status="send_failed", error_detail=INTERRUPTED_SEND)


def resume_unfinished_drafts(older_than: str) -> None:
    for ticket_id in db.stale_ticket_ids("received", older_than):
        log.info("Resuming the draft for ticket %s", ticket_id)
        run_ai_pipeline(ticket_id)
