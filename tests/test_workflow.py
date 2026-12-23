"""Core behaviour that should work."""
from app import ai, db, poller_bg, policies
from app.config import resolve_healtence_store
H = {"x-webhook-secret": "qa-secret"}

def test_happy_path_draft_then_send(admin, ticket, mail):
    tid = ticket()
    t = admin.get(f"/api/tickets/{tid}").json()
    assert t["status"] == "pending_approval" and t["draft_body"]
    r = admin.post(f"/api/tickets/{tid}/approve", json={"subject": "S", "body": "edited"})
    assert r.status_code == 200 and r.json()["status"] == "sent"
    msg, rcpt = mail.smtp.sent[0]
    assert rcpt == ["ali@example.com"] and "edited" in msg.get_content()
    assert msg["In-Reply-To"] == "<m1@example.com>"
    assert [e["event_type"] for e in admin.get(f"/api/tickets/{tid}").json()["events"]] == ["received", "ai_drafted", "sent"]

def test_second_approve_blocked(admin, ticket, mail):
    tid = ticket(); admin.post(f"/api/tickets/{tid}/approve", json={})
    assert admin.post(f"/api/tickets/{tid}/approve", json={}).status_code == 409
    assert len(mail.smtp.sent) == 1

def test_login_failures_and_logout(admin, anon):
    assert anon.post("/api/auth/login", json={"username": "admin", "password": "no"}).status_code == 401
    assert anon.get("/api/tickets").status_code == 401
    assert anon.get("/", follow_redirects=False).headers["location"] == "/login"
    admin.post("/api/auth/logout"); assert admin.get("/api/tickets").status_code == 401

def test_viewer_is_read_only(viewer, ticket):
    tid = ticket()
    assert viewer.get(f"/api/tickets/{tid}").status_code == 200
    for m, p in [("post", "/approve"), ("post", "/reject"), ("post", "/retry-ai"), ("patch", ""), ("delete", "")]:
        kw = {} if m == "delete" else {"json": {}}
        assert getattr(viewer, m)(f"/api/tickets/{tid}{p}", **kw).status_code == 403

def test_webhook_json_form_and_dedupe(anon):
    p = {"from": "a@b.co", "subject": "s", "body": "b", "message_id": "<x@y>"}
    a = anon.post("/webhooks/inbound-email", json=p, headers=H).json()
    b = anon.post("/webhooks/inbound-email", json=p, headers=H).json()
    assert a["ticket_id"] == b["ticket_id"] and b["duplicate"]
    f = anon.post("/webhooks/inbound-email", data={"from": "c@d.co", "text": "hi", "headers": "Message-ID: <q@q>"}, headers=H)
    assert db.get_ticket(f.json()["ticket_id"])["message_id"] == "<q@q>"
    assert anon.post("/webhooks/inbound-email", json=p).status_code == 401

def test_ai_failure_is_recorded_and_retry_works(admin, ticket, llm):
    good = llm["draft"]; llm["draft"] = {"subject": "x", "body": ""}
    tid = ticket(); t = db.get_ticket(tid)
    assert t["status"] == "ai_failed" and t["retry_count"] == 1
    llm["draft"] = good
    admin.post(f"/api/tickets/{tid}/retry-ai")
    assert db.get_ticket(tid)["status"] == "pending_approval"

def test_edit_reject_delete_404(admin, ticket):
    tid = ticket()
    assert admin.patch(f"/api/tickets/{tid}", json={"draft_body": "new"}).json()["draft_body"] == "new"
    assert admin.post(f"/api/tickets/{tid}/reject", json={"note": "n"}).json()["status"] == "rejected"
    assert admin.delete(f"/api/tickets/{tid}").status_code == 200
    assert admin.get(f"/api/tickets/{tid}").status_code == 404

def test_poller_plain_email(mail):
    mail.imap.messages = {b"7": b"From: Bo <bo@x.co>\r\nTo: admin@healtence.com\r\nSubject: =?utf-8?b?U2Fsw6Rt?=\r\nMessage-ID: <7@x>\r\n\r\nhello"}
    poller_bg._poll_once(); poller_bg._poll_once()
    ts = db.list_tickets()
    assert len(ts) == 1 and ts[0]["subject"] == "Sal\u00e4m" and ts[0]["status"] == "pending_approval"
    assert not mail.imap.seen

def test_policy_selection():
    s = resolve_healtence_store("admin@healtence.com")
    for i in ai.VALID_INTENTS | {"junk"}:
        assert "REFUND" in policies.select_policies(s, i)
    assert "SHIPPING POLICY" in policies.select_policies(s, "shipping")

def test_json_parsing_with_code_fence():
    assert ai._parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert ai._parse_json('sure: {"a": 1} ok') == {"a": 1}

def test_invalid_draft_and_unknown_ticket(admin):
    assert admin.post("/api/tickets/999/approve", json={}).status_code == 404
    assert admin.post("/api/simulate", json={"subject": "x"}).status_code == 422
