"""Needs a throwaway Postgres in TEST_DATABASE_URL.
No live service is contacted: AI, SMTP and IMAP are all faked."""
import os, sys
from psycopg.conninfo import conninfo_to_dict

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEST_DB = os.environ.get("TEST_DATABASE_URL", "")
_db = conninfo_to_dict(TEST_DB)
# The tests erase every table, so they never use DATABASE_URL from .env.
if _db.get("host") not in {"localhost", "127.0.0.1"} or "test" not in _db.get("dbname", ""):
    raise SystemExit("Set TEST_DATABASE_URL to a local database with 'test' in its name. The tests erase it.")
os.environ.update(DATABASE_URL=TEST_DB, DRY_RUN="0", STORES_CONFIG="config/stores.yaml",
                  TITAN_HEALTENCE_PASS="fake", WEBHOOK_SECRET="qa-secret", COOKIE_SECURE="0",
                  TITAN_SMTP_HOST="smtp.invalid", TITAN_IMAP_HOST="imap.invalid",
                  TITAN_SMTP_PORT="587", TITAN_SMTP_SSL="0", TITAN_SENT_FOLDER="",
                  POLL_INTERVAL="15", SESSION_DAYS="1",
                  OPENAI_BASE_URL="http://127.0.0.1:9/", GEMINI_API_KEY="fake")
os.environ.pop("FLY_APP_NAME", None)
sys.path.insert(0, APP_DIR)
import pytest
from fastapi.testclient import TestClient
from app import ai, auth, db, mailbox, mailer, main, poller_bg

CLS = {"intent": "refund", "order_id": "#1001", "customer_name": "Ali", "language": "en",
       "summary": "Wants refund", "confidence": 0.9}
DRAFT = {"subject": "Re: Refund", "body": "Hi Ali, happy to help."}

@pytest.fixture(autouse=True)
def clean_db():
    db.init_db()
    with db.get_conn() as c:
        c.execute("TRUNCATE tickets, ticket_events, users, sessions, login_attempts, known_devices RESTART IDENTITY CASCADE")

@pytest.fixture(autouse=True)
def llm(monkeypatch):
    """state['cls'] / state['draft'] are what the fake model returns."""
    state = {"cls": dict(CLS), "draft": dict(DRAFT), "calls": 0}
    def fake(system, user, temperature=0.2):
        state["calls"] += 1
        return state["cls"] if "triage assistant" in system else state["draft"]
    monkeypatch.setattr(ai, "_json_call", fake)
    return state

class FakeSMTP:
    sent = []
    tls = None
    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def ehlo(self): pass
    def starttls(self, **k): FakeSMTP.tls = k.get("context")
    def login(self, *a): pass
    def send_message(self, msg):
        from email.utils import getaddresses
        FakeSMTP.sent.append((msg, [a for _, a in getaddresses([str(msg["To"])])]))

class FakeIMAP:
    messages = {}      # uid -> raw bytes
    seen = set()
    def __init__(self, *a, **k): pass
    def login(self, *a): pass
    def select(self, *a, **k): return "OK", [b"1"]
    def logout(self): pass
    def noop(self): return "OK", []
    def list(self): return "OK", [b'(\\HasNoChildren) "/" "Sent"']
    def append(self, *a): return "OK", []
    def uid(self, cmd, *a):
        if cmd == "SEARCH":
            uids = list(self.messages)
            if a[1] == "UNSEEN": uids = [u for u in uids if u not in self.seen]
            elif a[2] == "*": uids = uids[-1:]
            else: uids = [u for u in uids if int(u) >= int(a[2].split(":")[0])] or uids[-1:]
            return "OK", [b" ".join(uids)]
        if cmd == "FETCH" and "HEADER" in a[1]:
            return "OK", [(b"1 (UID %s" % u, self.messages[u].split(b"\r\n\r\n")[0]) for u in a[0].encode().split(b",")]
        if cmd == "FETCH":
            return "OK", [(b"x", self.messages[a[0]])]
        if cmd == "STORE":
            (self.seen.add if a[1].startswith("+") else self.seen.discard)(a[0])
        return "OK", []

@pytest.fixture(autouse=True)
def mail(monkeypatch):
    FakeSMTP.sent, FakeIMAP.messages, FakeIMAP.seen = [], {}, set()
    for known in (poller_bg._processed_uids, poller_bg._arrived, poller_bg._failures): known.clear()
    poller_bg._state.update(started=0.0, last_ok=0.0, last_ok_at=None, error=None, wake=None, newest_uid=None, more=False)
    mailbox._cache["report"] = None
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(mailer.imaplib, "IMAP4_SSL", FakeIMAP)
    monkeypatch.setattr(mailer.time, "sleep", lambda s: None)
    class M: smtp, imap = FakeSMTP, FakeIMAP
    return M

def _client(role):
    db.create_user(role, auth.hash_password("pw-" + role), role)
    c = TestClient(main.app, raise_server_exceptions=False)   # no lifespan: poller off
    assert c.post("/api/auth/login", json={"username": role, "password": "pw-" + role}).status_code == 200
    return c

@pytest.fixture
def admin(): return _client("admin")
@pytest.fixture
def viewer(): return _client("viewer")
@pytest.fixture
def anon(): return TestClient(main.app, raise_server_exceptions=False)

@pytest.fixture
def ticket():
    def make(**kw):
        p = {"from": "Ali <ali@example.com>", "to": "admin@healtence.com", "subject": "Refund",
             "body": "Refund #1001 please", "message_id": "<m1@example.com>", **kw}
        tid, _ = main.ingest_inbound(p)
        main.run_ai_pipeline(tid)
        return tid
    return make
