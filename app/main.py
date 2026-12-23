import asyncio
import json
import logging
import os
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated, Literal

import psycopg
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, BaseModel, Field

from . import ai, auth, db, mailbox, mailer, poller_bg
from .config import resolve_healtence_store
from .inbound import clean_text, format_sender, is_address, one_line, parse_webhook
from .pipeline import (
    STALE_MINUTES,
    flag_interrupted_sends,
    ingest_inbound,
    resume_unfinished_drafts,
    retry_loop,
    retry_recent_failures,
    run_ai_pipeline,
)
from .settings import BASE_DIR, MAX_REQUEST_BYTES, MAX_WEBHOOK_BYTES, ON_FLY, setup_logging

setup_logging()
log = logging.getLogger("agent.app")

STATUSES = {"received", "pending_approval", "ai_failed", "sending", "send_failed", "sent", "rejected", "no_reply"}


async def recover_interrupted_work():
    """Picks up what a restart cut off: once now, and once after any older instance has stopped."""
    for delay, age in ((2, 0), (60 * STALE_MINUTES + 30, STALE_MINUTES)):
        await asyncio.sleep(delay)
        try:
            await asyncio.to_thread(flag_interrupted_sends)
            await asyncio.to_thread(resume_unfinished_drafts, db.ago(minutes=age))
            if not age:
                await asyncio.to_thread(retry_recent_failures)
        except Exception:
            log.exception("Recovery after restart failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    if not os.getenv("WEBHOOK_SECRET"):
        log.warning("WEBHOOK_SECRET is not set, so the inbound webhook is switched off")
    if mailer.is_dry_run():
        log.warning("DRY_RUN is on: approved replies are not sent")
    tasks = [asyncio.create_task(retry_loop()), asyncio.create_task(recover_interrupted_work())]
    # The live site always reads the mailbox. A local copy does not, so it cannot take email away from the
    # live site. ENABLE_POLLER is only for local copies, because .env files with a 0 get copied to Fly.
    if ON_FLY or os.getenv("ENABLE_POLLER", "0").strip() == "1":
        tasks.append(asyncio.create_task(poller_bg.imap_poll_loop()))
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(title="Healtence AI Support Agent", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


class BodyLimit:
    """Refuses oversized requests before the app parses them."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = MAX_WEBHOOK_BYTES if scope["path"].startswith("/webhooks") else MAX_REQUEST_BYTES
        chunks, size, more = [], 0, True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunks.append(message.get("body", b""))
            size += len(chunks[-1])
            more = message.get("more_body", False)
            if size > limit:
                response = JSONResponse({"detail": "Request is too large"}, status_code=413)
                return await response(scope, receive, send)

        body = b"".join(chunks)
        delivered = False

        async def replay():
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)


app.add_middleware(BodyLimit)
app.add_middleware(GZipMiddleware, minimum_size=1000)

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    # An internal tool: keep it out of search engines.
    "X-Robots-Tag": "noindex, nofollow",
}


async def _gate(request: Request) -> Response | None:
    """Returns a refusal, or None when the request may go on."""
    path = request.url.path
    if path.startswith("/webhooks"):
        expected = os.getenv("WEBHOOK_SECRET", "")
        if not expected:
            return JSONResponse({"detail": "The webhook is switched off"}, status_code=503)
        got = request.headers.get("x-webhook-secret", "")
        if not secrets.compare_digest(got.encode(), expected.encode()):
            return JSONResponse({"detail": "Invalid webhook secret"}, status_code=401)
        return None

    if request.method not in ("GET", "HEAD") and request.headers.get("sec-fetch-site") == "cross-site":
        return JSONResponse({"detail": "Cross-site request refused"}, status_code=403)
    if auth.is_public_path(path):
        return None

    user = await asyncio.to_thread(auth.get_current_user, request)
    if not user:
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Not authenticated"}, status_code=401)
        return RedirectResponse(url="/login", status_code=302)
    request.state.user = user
    return None


def _database_down() -> JSONResponse:
    return JSONResponse({"detail": "The database is not reachable. Try again in a minute."}, status_code=503)


@app.middleware("http")
async def gate_and_headers(request: Request, call_next):
    started = time.monotonic()
    try:
        response = await _gate(request) or await call_next(request)
    except psycopg.OperationalError:
        log.exception("Database is not reachable")
        response = _database_down()
    for name, value in SECURITY_HEADERS.items():
        response.headers[name] = value
    if auth.COOKIE_SECURE:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    static = request.url.path.startswith("/static/")
    response.headers["Cache-Control"] = "no-cache" if static else "no-store"
    if not static and request.url.path != "/livez":
        # The query string is left out because searches can contain customer details.
        log.info("%s %s %s %dms", request.method, request.url.path, response.status_code,
                 (time.monotonic() - started) * 1000)
    return response


@app.exception_handler(psycopg.OperationalError)
def on_database_down(request: Request, exc: psycopg.OperationalError):
    log.error("Database is not reachable: %s", exc)
    return _database_down()


@app.exception_handler(psycopg.DataError)
def on_bad_data(request: Request, exc: psycopg.DataError):
    return JSONResponse({"detail": "The request has a value that cannot be stored"}, status_code=400)


def editor(request: Request) -> str:
    user = request.state.user
    if user["role"] not in {"admin", "reviewer"}:
        raise HTTPException(403, "Only an admin or reviewer can do this")
    return user["username"]


def admin(request: Request) -> str:
    user = request.state.user
    if user["role"] != "admin":
        raise HTTPException(403, "Only an admin can do this")
    return user["username"]


Editor = Annotated[str, Depends(editor)]
Admin = Annotated[str, Depends(admin)]

app.include_router(auth.router)
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")


@app.post("/webhooks/inbound-email")
async def inbound_email(request: Request, background: BackgroundTasks):
    if "application/json" in (request.headers.get("content-type") or "").lower():
        try:
            raw = json.loads(await request.body())
        except (ValueError, RecursionError):
            raise HTTPException(400, "The body is not valid JSON") from None
        if not isinstance(raw, dict):
            raise HTTPException(400, "The body must be a JSON object")
    else:
        form = await request.form()
        raw = {k: v for k, v in form.items() if isinstance(v, str)}
        raw["attachments"] = [v.filename or "unnamed" for _, v in form.multi_items() if not isinstance(v, str)]

    try:
        payload = parse_webhook(raw)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    ticket_id, created = await asyncio.to_thread(ingest_inbound, payload)
    if created:
        background.add_task(run_ai_pipeline, ticket_id)
    return {"status": "queued", "ticket_id": ticket_id, "duplicate": not created}


class SimulateBody(BaseModel):
    from_email: str = Field(max_length=254)
    from_name: str | None = Field(default=None, max_length=200)
    to_email: str = Field(default="admin@healtence.com", max_length=254)
    subject: str = Field(max_length=300)
    body: str = Field(max_length=100_000)


@app.post("/api/simulate")
def simulate(body: SimulateBody, actor: Editor):
    if not is_address(body.from_email):
        raise HTTPException(422, "from_email is not a valid email address")
    ticket_id, _ = ingest_inbound({
        "from": format_sender(body.from_name, body.from_email),
        "to": body.to_email,
        "subject": body.subject,
        "body": body.body,
        "message_id": f"simulated-{uuid.uuid4()}",
    })
    run_ai_pipeline(ticket_id)
    return db.get_ticket(ticket_id)


def _utc(moment: datetime | None) -> str | None:
    """The same text form as the dates in the database."""
    try:
        return moment and moment.astimezone(timezone.utc).isoformat(timespec="seconds")
    except OverflowError:
        raise HTTPException(422, "This date is not valid") from None


@app.get("/api/tickets")
def api_list_tickets(
    status: str = "",
    q: Annotated[str, Query(max_length=200)] = "",
    field: Literal["all", "id", "order", "customer"] = "all",
    date_from: AwareDatetime | None = None,
    date_to: AwareDatetime | None = None,
    group: Literal["", "inquiry", "refund", "return", "issue"] = "",
    before_id: int | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    statuses = [s for s in status.split(",") if s]
    if not STATUSES.issuperset(statuses):
        raise HTTPException(422, "Unknown status")
    return db.list_tickets(statuses, limit, intents=ai.GROUPS.get(group, ()), search=one_line(q), field=field, date_from=_utc(date_from),
                           date_to=_utc(date_to), before_id=before_id, summary_only=True)


@app.get("/api/stats")
def api_stats():
    counts = db.count_by_status()
    if counts.get("sending"):
        flag_interrupted_sends()
    open_intents = db.count_open_by_intent()
    groups = {name: sum(open_intents.get(i, 0) for i in intents) for name, intents in ai.GROUPS.items()}
    return {"counts": counts, "groups": groups, "dry_run": mailer.is_dry_run(), "mailbox": poller_bg.mailbox_status(),
            "mailbox_error": poller_bg.last_error()}


def _titan(action, *args):
    """Runs a mailbox action and turns its failures into one clear message."""
    try:
        return action(*args)
    except psycopg.Error:
        raise
    except Exception as exc:
        log.warning("Mailbox action failed: %s", exc)
        if isinstance(exc, mailer.LoginRefused):
            raise HTTPException(502, str(exc)) from exc
        raise HTTPException(502, "The Titan mailbox could not be reached. Try again in a minute.") from exc


MailUid = Annotated[int, Field(ge=1, le=4294967295)]


@app.get("/api/mailbox")
def api_mailbox():
    return _titan(mailbox.report)


class ImportBody(BaseModel):
    uids: list[MailUid] = Field(min_length=1, max_length=50)


@app.post("/api/mailbox/check")
async def api_check_mailbox():
    """Looks for new email now instead of at the next regular check."""
    return {"started": poller_bg.check_now()}


@app.post("/api/mailbox/import")
def api_import_emails(body: ImportBody, background: BackgroundTasks, actor: Editor):
    ticket_ids = _titan(mailbox.import_emails, body.uids)
    for ticket_id in ticket_ids:
        db.add_event(ticket_id, "added_by_hand", "from the Mailbox page", actor)
        background.add_task(run_ai_pipeline, ticket_id)
    return {"created": ticket_ids}


class ReadBody(BaseModel):
    uid: MailUid
    read: bool


@app.post("/api/mailbox/read")
def api_mark_email(body: ReadBody, actor: Editor):
    _titan(mailbox.set_read, body.uid, body.read)
    return {"ok": True}


def _ticket_or_404(ticket_id: int) -> dict:
    ticket = db.get_ticket(ticket_id)
    if not ticket:
        raise HTTPException(404, "Ticket not found")
    return ticket


def _conflict(ticket_id: int) -> HTTPException:
    """Explains why a ticket that was just refused cannot be changed."""
    status = _ticket_or_404(ticket_id)["status"]
    reasons = {
        "sent": "This reply was already sent",
        "sending": "This reply is being sent right now",
        "rejected": "This ticket was rejected",
        "no_reply": "This ticket is marked as needing no reply",
        "received": "The AI is still working on this ticket",
        "send_failed": "Sending failed for this ticket. Edit the reply or send it again.",
    }
    return HTTPException(409, reasons.get(status, "This ticket was changed by someone else"))


@app.get("/api/tickets/{ticket_id}")
def api_get_ticket(ticket_id: int):
    ticket = _ticket_or_404(ticket_id)
    ticket["events"] = db.list_events(ticket_id)
    ticket["related"] = db.related_tickets(ticket)
    return ticket


@app.post("/api/tickets/{ticket_id}/retry-ai")
def api_retry_ai(ticket_id: int, background: BackgroundTasks, actor: Editor):
    change = {"event": "ai_requested", "actor": actor, "status": "received", "error_detail": None}
    # Asking for a draft on an automatic email means that a person wants to answer it.
    ticket = db.transition(ticket_id, ("no_reply",), reply_wanted=True, **change) or db.transition(ticket_id, ("pending_approval", "ai_failed", "rejected"), **change) or db.transition(
        ticket_id, ("received",), older_than=db.ago(minutes=STALE_MINUTES), **change
    )
    if not ticket:
        raise _conflict(ticket_id)
    background.add_task(run_ai_pipeline, ticket_id, True)
    return {"status": "retrying", "ticket_id": ticket_id}


@app.delete("/api/tickets/{ticket_id}")
def api_delete_ticket(ticket_id: int, actor: Admin):
    if not db.delete_ticket(ticket_id, actor):
        raise _conflict(ticket_id)
    log.info("Ticket %s deleted by %s", ticket_id, actor)
    return {"ok": True, "deleted_id": ticket_id}


class EditBody(BaseModel):
    draft_subject: str | None = Field(default=None, max_length=300)
    draft_body: str | None = Field(default=None, max_length=50_000)


@app.patch("/api/tickets/{ticket_id}")
def api_edit_ticket(ticket_id: int, body: EditBody, actor: Editor):
    fields = {}
    if body.draft_subject is not None:
        fields["draft_subject"] = one_line(body.draft_subject)
    if body.draft_body is not None:
        fields["draft_body"] = clean_text(body.draft_body)
    if not fields:
        return _ticket_or_404(ticket_id)
    if any(value.strip() for value in fields.values()):
        # A ticket a person has worked on is out of reach for queued, running and repeated AI drafts.
        moved = db.transition(ticket_id, ("received", "ai_failed", "pending_approval"), event="edited",
                              detail=", ".join(fields), actor=actor, status="pending_approval",
                              error_detail=None, **fields)
        if moved:
            return moved
    ticket = db.transition(ticket_id, db.OPEN_STATUSES, event="edited", detail=", ".join(fields),
                           actor=actor, **fields)
    if not ticket:
        raise _conflict(ticket_id)
    return ticket


class GroupBody(BaseModel):
    group: Literal["inquiry", "refund", "return", "issue"]


@app.put("/api/tickets/{ticket_id}/group")
def api_set_group(ticket_id: int, body: GroupBody, actor: Editor):
    """Corrects the AI's sorting. The reply and the status stay as they are."""
    ticket = db.transition(ticket_id, tuple(STATUSES - {"received", "sending"}), event="group_changed",
                           detail=body.group, actor=actor, intent=body.group)
    if not ticket:
        raise _conflict(ticket_id)
    return ticket


class ApproveBody(BaseModel):
    subject: str | None = Field(default=None, max_length=300)
    body: str | None = Field(default=None, max_length=50_000)
    note: str | None = Field(default=None, max_length=2000)


def _finish_send(ticket_id: int, **change):
    """Records the outcome. A short database problem must not leave a sent reply unrecorded."""
    for attempt in range(3):
        try:
            return db.transition(ticket_id, ("sending",), **change)
        except psycopg.OperationalError:
            if attempt == 2:
                log.exception("Ticket %s: could not record %s", ticket_id, change.get("event"))
                raise HTTPException(503, "The reply may have been sent, but the database is not reachable. "
                                         "Check the Sent folder before you send it again.") from None
            time.sleep(1)


@app.post("/api/tickets/{ticket_id}/approve")
def api_approve_ticket(ticket_id: int, body: ApproveBody, actor: Editor):
    ticket = _ticket_or_404(ticket_id)
    if ticket["status"] not in db.OPEN_STATUSES:
        raise _conflict(ticket_id)

    # A box the reviewer emptied stays empty. The saved draft is used only when none was given.
    subject = one_line(ticket["draft_subject"] if body.subject is None else body.subject)
    text = clean_text(ticket["draft_body"] if body.body is None else body.body).strip()
    if not subject or not text:
        raise HTTPException(400, "The reply needs a subject and a message")
    if not is_address(ticket["from_email"]):
        raise HTTPException(400, "This ticket has no valid customer email address")
    if mailer.is_dry_run():
        raise HTTPException(409, "Test mode is on (DRY_RUN), so no email was sent")

    # Claiming the ticket is one database step, so only one approval can ever get past here.
    if not db.transition(ticket_id, db.OPEN_STATUSES, status="sending", draft_subject=subject,
                         draft_body=text, error_detail=None):
        raise _conflict(ticket_id)

    try:
        mailer.send_email(
            to_email=ticket["from_email"],
            to_name=ticket["from_name"],
            subject=subject,
            body=text,
            store=resolve_healtence_store(),
            in_reply_to=ticket["message_id"],
        )
    except mailer.NotSent as exc:
        reason = one_line(f"The reply was not sent. {exc}", 500)
        _finish_send(ticket_id, event="send_failed", detail=reason, actor=actor,
                     status="send_failed", error_detail=reason)
        raise HTTPException(502, reason) from exc
    except Exception as exc:
        log.exception("Ticket %s: send result is unknown", ticket_id)
        reason = one_line(
            f"This reply may already have reached the customer. Check the Sent folder before you send it again. ({exc})",
            500,
        )
        _finish_send(ticket_id, event="send_uncertain", detail=reason, actor=actor,
                     status="send_failed", error_detail=reason)
        raise HTTPException(502, reason) from exc

    sent = _finish_send(ticket_id, event="sent", detail=f"to={ticket['from_email']}", actor=actor,
                        status="sent", sent_at=db.now(), reviewed_at=db.now(), reviewer_note=body.note)
    return sent or db.get_ticket(ticket_id)


class RejectBody(BaseModel):
    note: str | None = Field(default=None, max_length=2000)


@app.post("/api/tickets/{ticket_id}/reject")
def api_reject_ticket(ticket_id: int, body: RejectBody, actor: Editor):
    note = clean_text(body.note)
    ticket = db.transition(ticket_id, db.OPEN_STATUSES, event="rejected", detail=note, actor=actor,
                           status="rejected", reviewer_note=note or None, reviewed_at=db.now())
    if not ticket:
        raise _conflict(ticket_id)
    return ticket


@app.post("/api/tickets/{ticket_id}/no-reply")
def api_no_reply(ticket_id: int, actor: Editor):
    ticket = db.transition(ticket_id, db.OPEN_STATUSES, event="sorted", detail="no reply needed", actor=actor,
                           status="no_reply", error_detail=None, reviewed_at=db.now())
    if not ticket:
        raise _conflict(ticket_id)
    return ticket


@app.get("/livez")
async def livez():
    """The process is up. It does not touch the database, so a free database plan can still sleep."""
    return {"status": "ok"}


@app.get("/health")
def health():
    """For an uptime monitor: fails when the database or the mailbox checks stop working."""
    mailbox_state = poller_bg.mailbox_status()
    try:
        db.ping()
        healthy = mailbox_state != "error"
    except psycopg.Error:
        healthy = False
    return JSONResponse({"status": "ok" if healthy else "degraded", "mailbox": mailbox_state},
                        status_code=200 if healthy else 503)


@app.get("/")
def inbox_ui():
    return FileResponse(os.path.join(BASE_DIR, "templates", "inbox.html"))
