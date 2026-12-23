"""What the app does when the mail server refuses the login. Uses a small real SMTP server."""
import asyncio, base64, imaplib, smtplib, socket, threading
import pytest
from app import ai, db, mailer, main, pipeline, poller_bg

real_smtp = smtplib.SMTP

class Server(threading.Thread):
    def __init__(self, reply):
        super().__init__(daemon=True)
        self.listener = socket.create_server(("127.0.0.1", 0)); self.passwords = []; self.reply = reply; self.start()
    def run(self):
        while True:
            conn, _ = self.listener.accept(); f = conn.makefile("rwb")
            def say(text): f.write(text.encode() + b"\r\n"); f.flush()
            say("220 hi")
            for line in f:
                line = line.decode().strip()
                if line.upper().startswith("EHLO"): say("250-x"); say("250 AUTH PLAIN")
                elif line.upper().startswith("AUTH"):
                    self.passwords.append(base64.b64decode(line.split()[2]).decode().split("\0")[2]); say(self.reply)
                elif line.upper().startswith("QUIT"): say("221 bye"); break
                else: say("250 ok")
            conn.close()

@pytest.fixture
def server(monkeypatch):
    def start(reply, password="pw"):
        srv = Server(reply)
        class Plain(real_smtp):
            def starttls(self, **k): pass
        monkeypatch.setattr(mailer.smtplib, "SMTP", Plain)
        for name, value in (("HOST", "127.0.0.1"), ("PORT", str(srv.listener.getsockname()[1]))):
            monkeypatch.setenv("TITAN_SMTP_" + name, value)
        monkeypatch.setenv("TITAN_HEALTENCE_PASS", password)
        return srv
    return start

@pytest.mark.parametrize("reply, tries", [("535 5.7.8 bad password", 1), ("550 account suspended", 1),
                                          ("454 4.7.0 try later", 2), ("421 too many logins", 1)])
def test_the_servers_reason_is_shown(admin, ticket, server, reply, tries):
    tid, srv = ticket(), server(reply)
    r = admin.post(f"/api/tickets/{tid}/approve", json={})
    assert r.status_code == 502 and reply in r.json()["detail"]
    saved = db.get_ticket(tid)
    assert saved["status"] == "send_failed" and reply in saved["error_detail"]
    assert len(srv.passwords) == tries

@pytest.mark.parametrize("saved", [" abc def \n", '"abc def"', "'abc def'", "\ufeffabc def"])
def test_copied_spaces_and_quotes_are_ignored(admin, ticket, server, saved, mail, monkeypatch):
    srv = server("535 no", saved); admin.post(f"/api/tickets/{ticket()}/approve", json={})
    assert srv.passwords == ["abc def"]
    seen = []; monkeypatch.setattr(mail.imap, "login", lambda self, *a: seen.append(a[1]))
    mailer.connect_imap()
    assert seen == ["abc def"]

def test_an_unreadable_password_is_not_shown(monkeypatch):
    monkeypatch.setenv("TITAN_HEALTENCE_PASS", "s\u201cecret")
    with pytest.raises(RuntimeError) as err: mailer.connect_imap()
    assert "\u201c" not in str(err.value) and "\\u201c" not in str(err.value)

def test_refused_mailbox_login_is_reported_and_slowed_down(admin, anon, mail, monkeypatch):
    def refuse(self, *a): raise imaplib.IMAP4.error(b"[AUTHENTICATIONFAILED] Invalid login")
    good = mail.imap.login
    monkeypatch.setattr(mail.imap, "login", refuse)
    waits, health = [], []
    async def pause(seconds):
        waits.append(seconds); health.append(poller_bg.mailbox_status())
        if len(waits) == 1:
            stats, r = (await asyncio.to_thread(admin.get, "/api/stats")).json(), await asyncio.to_thread(anon.get, "/health")
            assert "Invalid login" in stats["mailbox_error"] and r.status_code == 503 and r.json()["mailbox"] == "error"
        if len(waits) == 4: monkeypatch.setattr(mail.imap, "login", good)
        if len(waits) == 5: raise asyncio.CancelledError
    monkeypatch.setattr(poller_bg, "_pause", pause)
    with pytest.raises(asyncio.CancelledError): asyncio.run(poller_bg.imap_poll_loop())
    assert waits[0] < 60 and waits[2] == waits[3] == 900 and health == ["error"] * 4 + ["ok"] and waits[4] < 60
    assert "Invalid login" in admin.get("/api/mailbox").json().get("detail", "Invalid login")

def test_a_requested_reply_survives_an_ai_failure(admin, llm, monkeypatch):
    tid, _ = main.ingest_inbound({"from": "a@b.co", "message_id": "<1@x>"})
    llm["cls"]["kind"] = "automated"; main.run_ai_pipeline(tid)
    assert db.get_ticket(tid)["status"] == "no_reply"
    good = ai._json_call
    def down(*a, **k): raise RuntimeError("down")
    monkeypatch.setattr(ai, "_json_call", down); admin.post(f"/api/tickets/{tid}/retry-ai")
    assert db.get_ticket(tid)["status"] == "ai_failed"
    monkeypatch.setattr(ai, "_json_call", good); pipeline.retry_failed_draft(tid)
    assert db.get_ticket(tid)["status"] == "pending_approval"
