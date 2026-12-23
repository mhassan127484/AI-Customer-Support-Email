"""Failures in the mail server, database and AI service, and the command line."""
import asyncio
import threading
import smtplib
import time


import psycopg
import pytest

from app import ai, db, mailer, main, manage, pipeline, poller_bg

H = {"x-webhook-secret": "qa-secret"}


def _failing_send(monkeypatch, mail, error, times=99):
    calls = []
    real = mail.smtp.send_message
    def send(self, msg):
        calls.append(1)
        if len(calls) <= times:
            raise error
        real(self, msg)
    monkeypatch.setattr(mail.smtp, "send_message", send)
    return calls


def test_broken_connection_while_sending_is_not_retried(admin, ticket, mail, monkeypatch):
    tid = ticket()
    calls = _failing_send(monkeypatch, mail, smtplib.SMTPServerDisconnected("gone"))
    r = admin.post(f"/api/tickets/{tid}/approve", json={"body": "mine"})
    t = db.get_ticket(tid)
    assert r.status_code == 502 and len(calls) == 1
    assert t["status"] == "send_failed" and "may already" in t["error_detail"] and t["draft_body"] == "mine"


def test_temporary_refusal_is_retried_once(admin, ticket, mail, monkeypatch):
    calls = _failing_send(monkeypatch, mail, smtplib.SMTPDataError(451, b"later"), times=1)
    assert admin.post(f"/api/tickets/{ticket()}/approve", json={}).status_code == 200
    assert len(calls) == 2 and len(mail.smtp.sent) == 1


def test_permanent_refusal_can_be_fixed_and_sent(admin, ticket, mail, monkeypatch):
    tid = ticket()
    calls = _failing_send(monkeypatch, mail, smtplib.SMTPDataError(550, b"no"), times=1)
    assert admin.post(f"/api/tickets/{tid}/approve", json={}).status_code == 502
    assert len(calls) == 1 and db.get_ticket(tid)["status"] == "send_failed"
    assert admin.post(f"/api/tickets/{tid}/approve", json={}).json()["status"] == "sent"


def test_bad_goodbye_after_sending_is_still_sent(admin, ticket, mail, monkeypatch):
    def bye(self, *a): raise smtplib.SMTPResponseException(421, b"bye")
    monkeypatch.setattr(mail.smtp, "__exit__", bye)
    assert admin.post(f"/api/tickets/{ticket()}/approve", json={}).status_code == 200
    assert len(mail.smtp.sent) == 1


@pytest.mark.parametrize("value", ["1", "true", "", "yes"])
def test_only_zero_turns_real_sending_on(admin, ticket, mail, monkeypatch, value):
    monkeypatch.setenv("DRY_RUN", value)
    tid = ticket()
    assert admin.post(f"/api/tickets/{tid}/approve", json={}).status_code == 409
    assert not mail.smtp.sent and db.get_ticket(tid)["status"] == "pending_approval"


def test_interrupted_send_needs_a_person(admin, ticket):
    tid = ticket()
    with db.get_conn() as c:
        c.execute("UPDATE tickets SET status = 'sending', updated_at = %s", (db.ago(minutes=10),))
    pipeline.resume_unfinished_drafts(db.now()); admin.get("/api/stats")
    t = db.get_ticket(tid)
    assert t["status"] == "send_failed" and "Sent folder" in t["error_detail"]


def test_restart_resumes_unfinished_drafts():
    tid, _ = main.ingest_inbound({"from": "a@b.co", "message_id": "<1@x>"})
    pipeline.resume_unfinished_drafts(db.now())
    assert db.get_ticket(tid)["status"] == "pending_approval"


def test_saved_edit_survives_a_running_ai(admin, monkeypatch):
    tid, _ = main.ingest_inbound({"from": "a@b.co", "message_id": "<1@x>"})
    fake = ai._json_call
    def edit_meanwhile(*a, **k):
        monkeypatch.setattr(ai, "_json_call", fake)
        assert admin.patch(f"/api/tickets/{tid}", json={"draft_body": "by hand"}).status_code == 200
        return fake(*a, **k)
    monkeypatch.setattr(ai, "_json_call", edit_meanwhile)
    main.run_ai_pipeline(tid)
    assert db.get_ticket(tid)["draft_body"] == "by hand"


def test_second_ai_request_while_one_runs_is_refused(admin):
    tid, _ = main.ingest_inbound({"from": "a@b.co", "message_id": "<1@x>"})
    assert admin.post(f"/api/tickets/{tid}/retry-ai").status_code == 409


# ---- mailbox
@pytest.mark.parametrize("line,folder", [
    (rb'(\HasNoChildren) "/" Sent', "Sent"),
    (rb'(\HasNoChildren) "/" "Sent Items"', "Sent Items"),
    (rb'(\HasNoChildren \Sent) "." "INBOX.Gesendet"', "INBOX.Gesendet"),
])
def test_sent_folder_is_found_and_quoted(admin, ticket, mail, monkeypatch, line, folder):
    used = []
    monkeypatch.setattr(mail.imap, "list", lambda self: ("OK", [rb'(\HasNoChildren) "/" INBOX', line]))
    monkeypatch.setattr(mail.imap, "append", lambda self, f, *a: used.append(f) or ("OK", []))
    admin.post(f"/api/tickets/{ticket()}/approve", json={})
    assert used == [f'"{folder}"']


def test_email_stays_unread_when_the_database_is_down(mail, monkeypatch):
    mail.imap.messages = {b"1": b"From: a@b.co\r\n\r\nhi"}
    def down(*a, **k): raise psycopg.OperationalError("down")
    with monkeypatch.context() as m:
        m.setattr(db, "insert_ticket_safe", down)
        with pytest.raises(psycopg.OperationalError):
            poller_bg._poll_once()
    assert not mail.imap.seen
    poller_bg._poll_once()
    assert len(db.list_tickets()) == 1 and not mail.imap.seen


def test_unparseable_email_becomes_a_ticket(mail, monkeypatch):
    def broken(*a, **k): raise ValueError("boom")
    monkeypatch.setattr(poller_bg, "parse_email", broken)
    mail.imap.messages = {b"1": b"garbage"}
    poller_bg._poll_once()
    assert "could not be read" in db.list_tickets()[0]["subject"]


def test_two_emails_without_message_id_both_arrive(mail):
    mail.imap.messages = {b"1": b"From: a@b.co\r\n\r\none", b"2": b"From: a@b.co\r\n\r\ntwo"}
    poller_bg._poll_once()
    assert len(db.list_tickets()) == 2


def test_huge_email_is_read_in_part(mail, monkeypatch):
    asked = []
    class Big(mail.imap):
        def uid(self, cmd, *a):
            if cmd == "FETCH":
                asked.append(a[1])
                if "SIZE" in a[1]:
                    return "OK", [b"1 (UID 1 RFC822.SIZE 99000000)"]
            return super().uid(cmd, *a)
    monkeypatch.setattr(mailer.imaplib, "IMAP4_SSL", Big)
    mail.imap.messages = {b"1": b"From: a@b.co\r\nMessage-ID: <1@x>\r\n\r\nhi"}
    poller_bg._poll_once()
    assert "<0." in asked[-1] and "very large" in db.list_tickets()[0]["warnings"][0]


@pytest.mark.parametrize("raw", [
    b"", b"\xff\xfe\x00", b"From: \xff\xfe <a@b.co>\r\n\r\n\xff",
    b"From: =?x-bad?B?!!!?= <a@b.co>\r\nSubject: =?utf-8?B?a?=\r\n\r\nx",
    b"From: a@b.co\r\nContent-Type: multipart/mixed\r\n\r\nno boundary",
    b"From: a@b.co\r\nContent-Type: text/html\r\n\r\n<title>x<p>unclosed",
    b"From: a@b.co\r\nContent-Type: text/plain\r\nContent-Transfer-Encoding: base64\r\n\r\n!!!",
    b"From: a@b.co\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n--B\r\nContent-Disposition: attachment; filename*=x''%ff\r\n\r\nx\r\n--B--",
    b"From: a@b.co\r\nSubject: =?utf-8?Q?a=0D=0ABcc:_x=40y=2Ez?=\r\n\r\nx",
])
def test_odd_emails_always_become_tickets(admin, mail, raw):
    mail.imap.messages = {b"1": raw or b"\r\n"}
    poller_bg._poll_once()
    t = db.list_tickets()[0]
    assert "\n" not in t["subject"] and not mail.imap.seen
    assert admin.post(f"/api/tickets/{t['id']}/approve", json={"subject": "s", "body": "b"}).status_code in (200, 400)


@pytest.mark.parametrize("on_fly", [True, False])
def test_mailbox_is_checked_only_on_the_live_server(monkeypatch, on_fly):
    from fastapi.testclient import TestClient
    started = []
    async def loop(): started.append(1)
    monkeypatch.delenv("ENABLE_POLLER", raising=False)
    monkeypatch.setattr(main, "ON_FLY", on_fly)
    monkeypatch.setattr(poller_bg, "imap_poll_loop", loop)
    with TestClient(main.app) as client:
        assert client.get("/livez").status_code == 200
    assert bool(started) is on_fly


def test_a_copied_setting_cannot_switch_the_live_mailbox_off(monkeypatch):
    from fastapi.testclient import TestClient
    started = []
    async def loop(): started.append(1)
    monkeypatch.setenv("ENABLE_POLLER", "0"); monkeypatch.setattr(main, "ON_FLY", True)
    monkeypatch.setattr(poller_bg, "imap_poll_loop", loop)
    with TestClient(main.app) as client: client.get("/livez")
    assert started


def _mails(n, start=1):
    return {str(i).encode(): f"From: C{i} <c{i}@b.co>\r\nMessage-ID: <{i}@x>\r\n\r\nhi".encode() for i in range(start, start + n)}


def test_new_email_does_not_wait_behind_old_unread_email(mail):
    mail.imap.messages = _mails(60)
    poller_bg.fetch_new_mail()
    first = [t["from_email"] for t in db.list_tickets()]
    assert first[0] == "c60@b.co" and len(first) == 25 and poller_bg._state["more"]
    poller_bg.fetch_new_mail(); poller_bg.fetch_new_mail()
    assert len(db.list_tickets()) == 60 and not poller_bg._state["more"]


def test_email_opened_in_titan_first_is_still_picked_up(mail):
    mail.imap.messages = _mails(2); mail.imap.seen = {b"1"}
    poller_bg.fetch_new_mail()
    assert [t["from_email"] for t in db.list_tickets()] == ["c2@b.co"], "old read email stays out"
    mail.imap.messages.update(_mails(1, 3)); mail.imap.seen.add(b"3")
    poller_bg.fetch_new_mail(); poller_bg.fetch_new_mail()
    assert [t["from_email"] for t in db.list_tickets()] == ["c3@b.co", "c2@b.co"]


def test_one_sign_in_serves_many_checks_and_a_lost_one_is_replaced(mail, monkeypatch):
    logins, new = [], []
    monkeypatch.setattr(mail.imap, "login", lambda self, *a: logins.append(1))
    inbox = poller_bg._Inbox()
    for i in range(3):
        mail.imap.messages.update(_mails(1, i + 1)); inbox.check(new.append)
    assert len(new) == 3 and len(logins) == 1
    def lost(self): monkeypatch.setattr(mail.imap, "noop", lambda self: None); raise OSError("gone")
    monkeypatch.setattr(mail.imap, "noop", lost)
    mail.imap.messages.update(_mails(1, 9)); inbox.check(new.append)
    assert len(new) == 4 and len(logins) == 2


def test_refresh_button_looks_for_email_at_once(admin, mail, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("ENABLE_POLLER", "1"); monkeypatch.setenv("POLL_INTERVAL", "600")
    def until(check):
        end = time.monotonic() + 8
        while not check():
            assert time.monotonic() < end; threading.Event().wait(.05)
    with TestClient(main.app) as client:
        client.cookies = admin.cookies
        until(lambda: poller_bg.mailbox_status() == "ok")
        mail.imap.messages = _mails(1)
        assert client.post("/api/mailbox/check").json() == {"started": True}
        until(lambda: client.get("/api/tickets").json())
    assert admin.post("/api/mailbox/check").json() == {"started": False}


def test_filters_by_number_customer_order_and_date(admin):
    def add(n, **k): return main.ingest_inbound({"message_id": f"<{n}@x>", **k})[0]
    a = add(1, **{"from": "Kim Gillies <kim@b.co>", "subject": "Return", "body": "order #1450", "email_date": "2026-12-01T05:00:00+00:00"})
    b = add(2, **{"from": "Ali 1450 <ali@b.co>", "subject": "Hi", "email_date": "2026-12-10T05:00:00+00:00"})
    c = add(3, **{"from": "Zoe <zoe@b.co>", "subject": "x", "email_date": "2099-01-01T00:00:00+00:00"})
    def ids(**p): return [t["id"] for t in admin.get("/api/tickets", params=p).json()]
    assert ids(q="kim", field="customer") == [a] and ids(q="return", field="customer") == []
    assert ids(q="#1450", field="order") == ids(q="1450", field="order") == [a]
    assert ids(q=f"#{b}", field="id") == ids(q=str(b), field="id") == ids(q=f"#{b}") == [b]
    assert ids(q="abc", field="id") == [] and ids(q="9" * 30, field="id") == []
    assert ids(date_from="2026-12-01T00:00:00+05:00", date_to="2026-12-02T00:00:00+05:00") == [a]
    assert ids(date_from="2026-12-10T10:00:00+05:00") == [c, b], "a date in the future counts as the arrival time"
    assert ids(date_to="2026-12-10T10:00:00+05:00") == [a]
    for bad in ({"field": "x"}, {"date_from": "x"}, {"date_from": "0001-01-01T00:00:00+05:00"}):
        assert admin.get("/api/tickets", params=bad).status_code == 422


def test_a_connection_closed_by_the_database_is_replaced(admin):
    with db.get_conn() as c:
        c.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")
    for _ in range(12): assert admin.get("/api/stats").status_code == 200


def test_connections_are_used_again(admin):
    def opened(): return db._pool(db.DATABASE_URL).get_stats().get("connections_num", 0)
    before = opened()
    for _ in range(20): assert admin.get("/api/tickets").status_code == 200
    assert opened() - before <= 2


# ---- webhook
def test_form_webhook_reads_headers_html_and_files(anon):
    r = anon.post("/webhooks/inbound-email", headers=H, files={"attachment1": ("broken.jpg", b"x")}, data={
        "from": "Shop <mailer@forms.example>", "html": "<p>Hello</p>",
        "headers": "Received: x\nMessage-ID:\n <q@q>\nReply-To: Cust <cust@b.co>"})
    t = db.get_ticket(r.json()["ticket_id"])
    assert (t["from_email"], t["body"], t["message_id"], t["attachments"]) == (
        "cust@b.co", "Hello", "<q@q>", ["broken.jpg"])


# ---- AI service
class _Client:
    def __init__(self, answers):
        self.answers, self.models = answers, []
        self.chat = self.completions = self
    def create(self, model, **k):
        self.models.append(model)
        a = self.answers.pop(0)
        if isinstance(a, Exception): raise a
        msg = type("M", (), {"content": a})
        return type("R", (), {"choices": [type("C", (), {"message": msg})]})


@pytest.fixture
def real_ai(monkeypatch):
    import importlib
    original = importlib.util.find_spec("app.ai").loader.get_source("app.ai")
    scope = dict(vars(ai)); exec(compile(original, "app/ai.py", "exec"), scope)
    def use(*answers):
        client = _Client(list(answers)); scope["_client"] = lambda timeout: client
        scope["time"] = type("T", (), {"sleep": staticmethod(lambda s: None), "monotonic": staticmethod(__import__("time").monotonic)})
        return client, scope["_json_call"]
    return use


def _http_error(code):
    import httpx2 as httpx
    from openai import APIStatusError
    response = httpx.Response(code, request=httpx.Request("POST", "http://x"))
    return APIStatusError("x", response=response, body=None)


def test_ai_falls_back_to_the_next_model(real_ai):
    client, call = real_ai(_http_error(503), _http_error(503), "[1]", '{"a": 1}')
    assert call("s", "u") == {"a": 1} and len(set(client.models)) == 3


def test_ai_stops_at_once_on_a_bad_key(real_ai):
    client, call = real_ai(_http_error(401))
    with pytest.raises(RuntimeError, match="API key"):
        call("s", "u")
    assert len(client.models) == 1


# ---- upgrade and command line
def test_old_database_is_upgraded_without_losing_data():
    with db.get_conn() as c:
        c.execute("DROP TABLE login_attempts")
        c.execute("DROP TABLE known_devices")
        for col in ("attachments", "warnings", "draft_warnings", "deleted_at", "email_date", "reply_wanted"):
            c.execute(f"ALTER TABLE tickets DROP COLUMN {col}")
        c.execute("ALTER TABLE users DROP COLUMN totp_secret, DROP COLUMN totp_last_step")
        c.execute("ALTER TABLE ticket_events ADD CONSTRAINT ticket_events_ticket_id_fkey "
                  "FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE CASCADE")
        c.execute("INSERT INTO tickets (message_id, from_email, created_at) VALUES ('<o@x>', 'a@b.co', 'x')")
        c.execute("INSERT INTO users (username, password_hash, created_at) VALUES ('u', 'h', 'x')")
        c.execute("INSERT INTO sessions VALUES ('plain-token', 1, 'u', 'x', '9999')")
    db.init_db(); db.init_db()
    t = db.get_ticket(1)
    assert t["from_email"] == "a@b.co" and t["warnings"] == []
    with db.get_conn() as c:
        assert c.execute("SELECT count(*) AS n FROM sessions").fetchone()["n"] == 0


def test_first_admin_can_be_created_and_sign_in(anon, monkeypatch, capsys):
    monkeypatch.setattr(manage.getpass, "getpass", lambda prompt: "a long password")
    manage.main(["create", "Boss", "--role", "admin"])
    assert anon.post("/api/auth/login", json={"username": "boss", "password": "a long password"}).status_code == 200
    manage.main(["disable", "boss"])
    assert anon.get("/api/tickets").status_code == 401
    monkeypatch.setattr(manage.getpass, "getpass", lambda prompt: "short")
    with pytest.raises(SystemExit):
        manage.main(["set-password", "boss"])


# ---- automatic email, and failed drafts that are tried again
def test_automatic_email_gets_no_draft(admin, ticket, llm, mail):
    llm["cls"]["kind"] = "automated"
    tid = ticket(**{"from": "Healtence <store+1@t.shopifyemail.com>", "subject": "Order placed"})
    t = db.get_ticket(tid)
    assert t["status"] == "no_reply" and not t["draft_body"] and t["ai_summary"] and llm["calls"] == 1
    assert admin.post(f"/api/tickets/{tid}/approve", json={"subject": "s", "body": "b"}).status_code == 409
    assert not mail.smtp.sent
    assert len(admin.get("/api/tickets?status=no_reply").json()) == 1
    admin.post(f"/api/tickets/{tid}/retry-ai")       # a person decides to answer after all
    assert db.get_ticket(tid)["status"] == "pending_approval"


def test_person_can_mark_no_reply(admin, viewer, ticket):
    tid = ticket()
    assert viewer.post(f"/api/tickets/{tid}/no-reply").status_code == 403
    assert admin.post(f"/api/tickets/{tid}/no-reply").json()["status"] == "no_reply"
    sent = ticket(message_id="<2@x>"); admin.post(f"/api/tickets/{sent}/approve", json={})
    assert admin.post(f"/api/tickets/{sent}/no-reply").status_code == 409


def test_ai_sees_the_sender_domain_but_not_the_address(ticket, monkeypatch):
    prompts = []; fake = ai._json_call
    monkeypatch.setattr(ai, "_json_call", lambda s, u, **k: prompts.append(u) or fake(s, u))
    ticket(**{"from": "Ali <private.name@shop.example>"})
    assert "From domain: shop.example" in prompts[0] and "private.name" not in "".join(prompts)


def test_failed_drafts_are_retried_after_a_restart(ticket, llm):
    good = llm["draft"]; llm["draft"] = {}
    ids = [ticket(message_id=f"<{i}@x>") for i in range(3)]
    before = llm["calls"]
    pipeline.retry_recent_failures()
    assert llm["calls"] - before == 4, "stops after two failures in a row"
    llm["draft"] = good
    pipeline.retry_recent_failures()
    assert {db.get_ticket(i)["status"] for i in ids} == {"pending_approval"}


def test_failed_draft_is_retried_by_itself(admin, ticket, llm, monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(pipeline.asyncio, "sleep", lambda s: real_sleep(0.02))
    monkeypatch.setattr(pipeline, "RETRY_DELAYS", (0.15, 0.15, 0.15))
    good = llm["draft"]

    async def scenario(fix_after):
        loop = asyncio.create_task(pipeline.retry_loop()); await real_sleep(0)
        llm["draft"] = {}; start = llm["calls"]
        tid = await asyncio.to_thread(ticket, message_id=f"<{fix_after}@x>")
        deadline = time.monotonic() + 10
        while llm["calls"] - start < fix_after * 2 and time.monotonic() < deadline:
            await real_sleep(0.02)
        if fix_after < 4: llm["draft"] = good
        await real_sleep(0.8)
        loop.cancel()
        return db.get_ticket(tid), (llm["calls"] - start) // 2

    t, _ = asyncio.run(scenario(2))
    assert t["status"] == "pending_approval" and not pipeline._retries
    t, runs = asyncio.run(scenario(4))
    assert t["status"] == "ai_failed" and runs == 4, "one try and three retries"


def test_automatic_retry_never_replaces_a_persons_reply(admin, ticket, llm):
    llm["draft"] = {}
    tid = ticket()
    admin.patch(f"/api/tickets/{tid}", json={"draft_body": "by hand"})
    llm["draft"] = {"subject": "s", "body": "AI"}
    assert pipeline.retry_failed_draft(tid) is True
    assert db.get_ticket(tid)["draft_body"] == "by hand"


def test_queued_draft_keeps_a_saved_reply(admin, llm):
    tid, _ = main.ingest_inbound({"from": "a@b.co", "message_id": "<1@x>"})
    admin.patch(f"/api/tickets/{tid}", json={"draft_subject": "Mine"})
    main.run_ai_pipeline(tid)                         # the job that waited in the queue
    pipeline.resume_unfinished_drafts(db.now()); pipeline.retry_recent_failures()
    assert db.get_ticket(tid)["draft_subject"] == "Mine" and llm["calls"] == 0


def test_email_date_and_other_tickets_are_shown(admin, mail):
    mail.imap.messages = {
        b"1": b"From: Ali <a@b.co>\r\nDate: Mon, 21 Dec 2026 10:00:00 +0500\r\nSubject: one\r\n\r\na\r\n\r\n \r\n\r\nb",
        b"2": b"From: A@b.co\r\nDate: rubbish\r\nSubject: two\r\n\r\nx", b"3": b"From: c@d.co\r\n\r\nx"}
    poller_bg._poll_once()
    first = admin.get("/api/tickets/1").json()
    assert first["email_date"] == "2026-12-21T05:00:00+00:00" and "\r\n\r\n \r\n" not in first["body"]
    assert [r["subject"] for r in first["related"]] == ["two"]
    assert admin.get("/api/tickets/2").json()["email_date"] is None
    assert admin.get("/api/tickets/3").json()["related"] == []


def test_new_email_is_never_checked_less_than_once_a_minute(mail, monkeypatch):
    monkeypatch.setenv("POLL_INTERVAL", "1500")
    waits = []
    def down(self, *a): raise OSError("network is down")
    good = mail.imap.login; monkeypatch.setattr(mail.imap, "login", down)
    async def pause(seconds):
        waits.append(seconds)
        if len(waits) == 8: monkeypatch.setattr(mail.imap, "login", good)
        if len(waits) == 9: raise asyncio.CancelledError
    monkeypatch.setattr(poller_bg, "_pause", pause)
    with pytest.raises(asyncio.CancelledError): asyncio.run(poller_bg.imap_poll_loop())
    assert max(waits) <= 60


def test_tickets_are_sorted_into_groups(admin, viewer, llm):
    ids = {}
    for n, intent in enumerate(("refund", "cancellation", "return", "issue", "shipping", "product", "other"), 1):
        llm["cls"]["intent"] = intent
        ids[intent], _ = main.ingest_inbound({"from": f"c{n}@b.co", "message_id": f"<{n}@x>"})
        main.run_ai_pipeline(ids[intent])
    llm["cls"].update(intent="other", kind="automated")
    advert, _ = main.ingest_inbound({"from": "shop@b.co", "message_id": "<ad@x>"}); main.run_ai_pipeline(advert)
    def group(name, **p): return {t["id"] for t in admin.get("/api/tickets", params={"group": name, **p}).json()}
    assert group("refund") == {ids["refund"], ids["cancellation"]} and group("return") == {ids["return"]}
    assert group("issue") == {ids["issue"], ids["shipping"]} and group("inquiry") == {ids["product"], ids["other"]}
    assert group("inquiry", status="no_reply") == {advert}
    assert admin.get("/api/stats").json()["groups"] == {"inquiry": 2, "refund": 2, "return": 1, "issue": 2}
    before = db.get_ticket(ids["other"])
    assert admin.put(f"/api/tickets/{ids['other']}/group", json={"group": "issue"}).status_code == 200
    after = db.get_ticket(ids["other"])
    assert ids["other"] in group("issue") and (after["status"], after["draft_body"]) == (before["status"], before["draft_body"])
    assert viewer.put(f"/api/tickets/{ids['other']}/group", json={"group": "issue"}).status_code == 403
    assert admin.put(f"/api/tickets/{ids['other']}/group", json={"group": "x"}).status_code == 422
    assert admin.get("/api/tickets?group=x").status_code == 422


def test_a_ticket_is_sorted_before_its_draft_is_ready(monkeypatch):
    tid, _ = main.ingest_inbound({"from": "a@b.co", "message_id": "<1@x>"})
    seen = []
    def slow(**k): seen.append(db.get_ticket(tid)); raise RuntimeError("draft failed")
    monkeypatch.setattr(ai, "draft_reply", slow); main.run_ai_pipeline(tid)
    assert (seen[0]["status"], seen[0]["intent"]) == ("received", "refund")
    assert db.get_ticket(tid)["intent"] == "refund"


def test_the_app_never_marks_email_as_read(mail, monkeypatch):
    mail.imap.messages = _mails(60)
    real, commands = mail.imap.uid, []
    def uid(self, cmd, *a): commands.append((cmd, a)); return real(self, cmd, *a)
    monkeypatch.setattr(mail.imap, "uid", uid); monkeypatch.setenv("POLLER_MARK_READ", "1")
    for _ in range(3): poller_bg.fetch_new_mail()
    assert len(db.list_tickets()) == 60 and not mail.imap.seen and "STORE" not in {c for c, _ in commands}
    commands.clear(); poller_bg._processed_uids.clear(); poller_bg._state["newest_uid"] = None     # a restart
    assert poller_bg.fetch_new_mail() == [] and len(db.list_tickets()) == 60
    assert [a[1] for c, a in commands if c == "FETCH" and "HEADER" not in a[1]] == [], "nothing is downloaded again"
    mail.imap.messages.update(_mails(1, 61)); assert len(poller_bg.fetch_new_mail()) == 1
