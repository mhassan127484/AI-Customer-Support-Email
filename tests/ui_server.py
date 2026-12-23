"""Runs the real app with a fake AI service and fake sending, for ui_check.js."""
import json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class FakeAI(BaseHTTPRequestHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["content-length"])))
        answer = ({"intent": "refund", "order_id": "#1001", "customer_name": "Ali", "language": "en",
                   "summary": "Wants a refund", "confidence": 0.95}
                  if "triage assistant" in request["messages"][0]["content"]
                  else {"subject": "Re: Refund", "body": "AI DRAFT body, back in 90 days"})
        body = json.dumps({"id": "x", "object": "chat.completion", "created": 1, "model": "m", "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(answer)}}]}).encode()
        self.send_response(200); self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass

threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", 8901), FakeAI).serve_forever, daemon=True).start()
url = os.environ["TEST_DATABASE_URL"]
assert "@localhost/" in url and "test" in url.rsplit("/", 1)[1], "needs a local test database"
os.environ.update(DATABASE_URL=url, DRY_RUN="0", OPENAI_BASE_URL="http://127.0.0.1:8901/", GEMINI_API_KEY="fake",
                  ENABLE_POLLER="0", COOKIE_SECURE="0", TITAN_HEALTENCE_PASS="", WEBHOOK_SECRET="x")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import auth, db, mailer, main
import uvicorn

SENT = []
def fake_send(**k):
    time.sleep(1.2); SENT.append(k["body"]); return "sent"
mailer.send_email = fake_send
db.init_db()
with db.get_conn() as c:
    c.execute("TRUNCATE tickets, ticket_events, users, sessions, login_attempts, known_devices RESTART IDENTITY CASCADE")
for role in ("admin", "viewer"):
    db.create_user(role, auth.hash_password("pw"), role)
for i in range(120):
    fields = {"from": f"Cust{i} <c{i}@x.co>", "message_id": f"<{i}@x>", "body": "<script>window.XSS=1</script> hello",
              "subject": "<img src=x onerror=window.XSS=1> order" if i == 0 else f"Order {i}"}
    if i == 6:
        fields.update(attachments=["broken.jpg"], warnings=["Sender could not be verified. This email may be forged."])
        fields["email_date"] = "2026-12-21T05:00:00+00:00"
    if i in (6, 7):
        fields["from"] = "Cust6 <c6@x.co>" if i == 6 else "Cust7 <C6@x.co>"
    tid, _ = main.ingest_inbound(fields)
    if i < 8: main.run_ai_pipeline(tid, True)
    else: db.transition(tid, ("received",), status="rejected")

from app import mailbox
MAIL = [{"uid": i, "read": i % 2 == 0, "from": f"Cust{i}", "subject": f"Order {i}", "received_at": db.now(),
         "ticket_id": i if i < 6 else None, "state": "in_app" if i < 6 else "missing"} for i in range(8, 1, -1)]
mailbox._build_report = lambda: {"days": 7, "total": 7, "spam": 2, "emails": MAIL, "checked_at": db.now()}
def fake_import(uids):
    for m in MAIL:
        if m["uid"] in uids: m.update(state="in_app", ticket_id=m["uid"])
    mailbox._cache["report"] = None
    return []
mailbox.import_emails = fake_import
mailbox.set_read = lambda uid, read: next(m for m in MAIL if m["uid"] == uid).update(read=read)

@main.app.get("/test/sent")
def sent(): return SENT
auth.PUBLIC_PATHS.add("/test/sent")
uvicorn.run(main.app, port=8900, log_level="warning")
