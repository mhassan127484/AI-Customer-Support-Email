"""One test for each bug found in the first QA pass."""
import threading, time
import pytest
from app import ai, db, mailer, main, poller_bg
H = {"x-webhook-secret": "qa-secret"}
HDR = b"To: admin@healtence.com\r\nSubject: Hi\r\n"

def poll(mail, raw):
    mail.imap.messages = {b"1": raw}
    poller_bg._poll_once()
    return db.list_tickets()

# ---- sending
def test_sent_folder_outage_does_not_resend(admin, ticket, mail, monkeypatch):
    tid = ticket()
    def down(*a, **k): raise OSError("imap down")
    monkeypatch.setattr(mailer.imaplib, "IMAP4_SSL", down)
    r = admin.post(f"/api/tickets/{tid}/approve", json={})
    print("status", r.status_code, "emails", len(mail.smtp.sent))
    assert len(mail.smtp.sent) == 1 and r.status_code == 200

def test_two_reviewers_approving_together_send_once(admin, ticket, mail, monkeypatch):
    tid = ticket(); orig = mail.smtp.send_message
    def slow(self, m): time.sleep(.4); orig(self, m)
    monkeypatch.setattr(mail.smtp, "send_message", slow)
    monkeypatch.setattr(mailer.time, "sleep", time.sleep)
    th = [threading.Thread(target=lambda: admin.post(f"/api/tickets/{tid}/approve", json={})) for _ in range(2)]
    [t.start() for t in th]; [t.join() for t in th]
    assert len(mail.smtp.sent) == 1

def test_sent_ticket_cannot_be_rejected_and_resent(admin, ticket, mail):
    tid = ticket(); admin.post(f"/api/tickets/{tid}/approve", json={})
    admin.post(f"/api/tickets/{tid}/reject", json={}); admin.post(f"/api/tickets/{tid}/approve", json={})
    assert len(mail.smtp.sent) == 1

def test_sent_reply_cannot_be_rewritten(admin, ticket):
    tid = ticket(); admin.post(f"/api/tickets/{tid}/approve", json={"body": "real"})
    admin.patch(f"/api/tickets/{tid}", json={"draft_body": "changed later"})
    assert db.get_ticket(tid)["draft_body"] == "real"

def test_slow_ai_does_not_reopen_sent_ticket(admin, ticket, mail, monkeypatch):
    tid, _ = main.ingest_inbound({"from": "a@b.co", "message_id": "<1@x>"}); fake = ai._json_call; gate = threading.Event()
    def slow(*a, **k): gate.wait(5); return fake(*a, **k)
    monkeypatch.setattr(ai, "_json_call", slow)
    th = threading.Thread(target=main.run_ai_pipeline, args=(tid,)); th.start(); time.sleep(.2)
    assert admin.post(f"/api/tickets/{tid}/approve", json={"subject": "s", "body": "b"}).status_code == 200
    gate.set(); th.join()
    assert db.get_ticket(tid)["status"] == "sent"

def test_cleared_reply_is_not_replaced_by_old_draft(admin, ticket, mail):
    tid = ticket()
    r = admin.post(f"/api/tickets/{tid}/approve", json={"subject": "S", "body": ""})
    assert r.status_code == 400 and not mail.smtp.sent

def test_env_example_port_465_uses_ssl(admin, ticket, mail, monkeypatch):
    """Uses the values shipped in .env.example."""
    monkeypatch.setenv("TITAN_SMTP_PORT", "465"); used = []
    monkeypatch.setattr(mailer.smtplib, "SMTP", lambda *a, **k: used.append("starttls") or mail.smtp())
    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", lambda *a, **k: used.append("ssl") or mail.smtp())
    admin.post(f"/api/tickets/{ticket()}/approve", json={})
    assert used == ["ssl"]

# ---- receiving
def test_folded_message_id_can_be_answered(admin, mail):
    t = poll(mail, b"From: a@b.co\r\n" + HDR + b"Message-ID:\r\n <LONGID@outlook.com>\r\n\r\nhi")[0]
    r = admin.post(f"/api/tickets/{t['id']}/approve", json={})
    print(r.status_code, r.text)
    assert r.status_code == 200

def test_long_folded_subject_is_one_line(mail):
    t = poll(mail, b"From: a@b.co\r\nTo: admin@healtence.com\r\nSubject: My order has not arrived\r\n and I am worried\r\nMessage-ID: <1@x>\r\n\r\nhi")[0]
    assert "\n" not in t["subject"] and "\r" not in t["subject"]

def test_encoded_name_with_comma_keeps_address(mail):
    t = poll(mail, b"From: =?utf-8?Q?Smith=2C_J=C3=BCrgen?= <j@b.co>\r\n" + HDR + b"Message-ID: <1@x>\r\n\r\nhi")[0]
    print(t["from_email"], "|", t["from_name"])
    assert t["from_email"] == "j@b.co"

def test_quoted_name_with_comma_sends_to_one_address(admin, mail):
    t = poll(mail, b'From: "Smith, John" <j@b.co>\r\n' + HDR + b"Message-ID: <1@x>\r\n\r\nhi")[0]
    r = admin.post(f"/api/tickets/{t['id']}/approve", json={})
    print(r.status_code, [x[1] for x in mail.smtp.sent])
    assert [x[1] for x in mail.smtp.sent] == [["j@b.co"]]

def test_reply_to_header_is_used(mail):
    t = poll(mail, b"From: Store <mailer@forms.example>\r\nReply-To: cust@b.co\r\n" + HDR + b"Message-ID: <1@x>\r\n\r\nhi")[0]
    assert t["from_email"] == "cust@b.co"

def test_unknown_charset_still_creates_ticket(mail):
    assert len(poll(mail, b"From: a@b.co\r\n" + HDR + b"Message-ID: <1@x>\r\nContent-Type: text/plain; charset=x-weird\r\n\r\nhi")) == 1

def test_nul_byte_still_creates_ticket(mail):
    assert len(poll(mail, b"From: a@b.co\r\n" + HDR + b"Message-ID: <1@x>\r\n\r\nhi\x00there")) == 1

def test_html_email_is_readable(mail):
    b = poll(mail, b"From: a@b.co\r\n" + HDR + b"Message-ID: <1@x>\r\nMIME-Version: 1.0\r\nContent-Type: multipart/alternative; boundary=B\r\n\r\n--B\r\nContent-Type: text/html\r\n\r\n<style>p{color:red}</style><p>Don&#39;t&nbsp;ship</p>\r\n--B--")[0]["body"]
    print(repr(b)); assert "color" not in b and "Don't" in b

def test_html_only_email_is_stripped(mail):
    b = poll(mail, b"From: a@b.co\r\n" + HDR + b"Message-ID: <1@x>\r\nContent-Type: text/html\r\n\r\n<p>Hello</p>")[0]["body"]
    assert "<p>" not in b

def test_attachment_is_visible_to_reviewer(mail):
    t = poll(mail, b"From: a@b.co\r\n" + HDR + b"Message-ID: <1@x>\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n--B\r\nContent-Type: text/plain\r\n\r\nbroken, see photo\r\n--B\r\nContent-Type: image/jpeg\r\nContent-Disposition: attachment; filename=broken.jpg\r\n\r\nxx\r\n--B--")[0]
    assert "broken.jpg" in str(t) + str(db.list_events(t["id"]))

def test_webhook_retry_without_message_id_is_not_duplicated(anon):
    p = {"from": "a@b.co", "subject": "s", "body": "b"}
    for _ in range(2): anon.post("/webhooks/inbound-email", json=p, headers=H)
    assert len(db.list_tickets()) == 1

@pytest.mark.parametrize("body", ["{bad", "[1]", '{"from": 5}'])
def test_malformed_webhook_is_4xx(anon, body):
    r = anon.post("/webhooks/inbound-email", content=body, headers={**H, "content-type": "application/json"})
    assert 400 <= r.status_code < 500

# ---- AI
def test_numeric_order_id_accepted(ticket, llm):
    llm["cls"]["order_id"] = 1001
    t = db.get_ticket(ticket()); print(t["status"], t["error_detail"])
    assert t["status"] == "pending_approval"

def test_zero_confidence_is_not_shown_as_90(ticket, llm):
    llm["cls"]["confidence"] = 0
    assert db.get_ticket(ticket())["ai_confidence"] == 0

def test_reject_during_ai_is_kept(admin, ticket, monkeypatch):
    tid, _ = main.ingest_inbound({"from": "a@b.co", "message_id": "<1@x>"}); fake = ai._json_call; gate = threading.Event()
    monkeypatch.setattr(ai, "_json_call", lambda *a, **k: (gate.wait(5), fake(*a, **k))[1])
    th = threading.Thread(target=main.run_ai_pipeline, args=(tid,)); th.start(); time.sleep(.2)
    admin.post(f"/api/tickets/{tid}/reject", json={}); gate.set(); th.join()
    assert db.get_ticket(tid)["status"] == "rejected"

# ---- API / ops
def test_negative_limit_is_422(admin):
    assert admin.get("/api/tickets?limit=-1").status_code == 422

def test_health_reports_database_down(anon, monkeypatch):
    monkeypatch.setattr(db, "DATABASE_URL", "postgresql://x@127.0.0.1:1/x")
    assert anon.get("/health").status_code != 200

def test_dashboard_counts_all_tickets(admin):
    for i in range(305):
        db.insert_ticket_safe({"message_id": str(i), "from_email": "a@b", "created_at": db.now()})
    assert admin.get("/api/stats").json()["counts"] == {"received": 305}
    first = admin.get("/api/tickets?limit=300").json()
    rest = admin.get(f"/api/tickets?limit=300&before_id={first[-1]['id']}").json()
    assert len(first) == 300 and len(rest) == 5
