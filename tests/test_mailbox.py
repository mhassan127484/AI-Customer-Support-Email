"""The Mailbox page, against a real IMAP server (Dovecot). Skipped where Dovecot is not installed."""
import imaplib, os, shutil, socket, ssl, subprocess, tempfile, time
from pathlib import Path

import pytest

from app import db, mailbox, poller_bg

DOVECOT = shutil.which("dovecot")
pytestmark = pytest.mark.skipif(not DOVECOT or os.geteuid() != 0, reason="needs Dovecot and root")
REAL_IMAP = imaplib.IMAP4_SSL
PORT = 19993


@pytest.fixture(scope="module")
def server():
    d = Path(tempfile.mkdtemp(prefix="dovecot-"))  # its mail user must be able to enter it
    d.chmod(0o755)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", d / "k.pem", "-out",
                    d / "c.pem", "-days", "2", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"],
                   check=True, capture_output=True)
    (d / "mail").mkdir(); shutil.chown(d / "mail", "mail", "mail")
    (d / "conf").write_text(f"""
base_dir = {d}/run
log_path = {d}/log
protocols = imap
ssl = required
ssl_cert = <{d}/c.pem
ssl_key = <{d}/k.pem
mail_location = maildir:{d}/mail/%u
first_valid_uid = 1
passdb {{
  driver = static
  args = password=fake
}}
userdb {{
  driver = static
  args = uid=mail gid=mail home={d}/mail/%u
}}
service imap-login {{
  inet_listener imap {{
    port = 0
  }}
  inet_listener imaps {{
    port = {PORT}
    address = 127.0.0.1
  }}
}}
namespace inbox {{
  inbox = yes
  separator = /
  mailbox "Junk Mail" {{
    auto = create
    special_use = \\Junk
  }}
}}
""")
    process = subprocess.Popen([DOVECOT, "-F", "-c", d / "conf"])
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", PORT), 1).close(); break
        except OSError:
            time.sleep(.1)
    yield d
    process.terminate(); process.wait(10)
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def titan(server, monkeypatch, mail):
    monkeypatch.setattr(imaplib, "IMAP4_SSL", REAL_IMAP)
    monkeypatch.setenv("TITAN_IMAP_HOST", "localhost"); monkeypatch.setenv("TITAN_IMAP_PORT", str(PORT))
    monkeypatch.setenv("SSL_CERT_FILE", str(server / "c.pem"))
    box = REAL_IMAP("localhost", PORT, ssl_context=ssl.create_default_context(cafile=str(server / "c.pem")))
    box.login("admin@healtence.com", "fake")
    for folder in ('"Junk Mail"', "INBOX"):
        status, count = box.select(folder)
        assert status == "OK"
        if int(count[0]):
            box.store("1:*", "+FLAGS", "\\Deleted"); box.expunge()
    def add(raw, seen=False, minutes_old=0, folder="INBOX"):
        when = imaplib.Time2Internaldate(time.time() - 60 * minutes_old)
        assert box.append(folder, "\\Seen" if seen else None, when, raw)[0] == "OK"
    add.box = box
    yield add
    box.logout()


def _mail(n, extra=b""):
    return b"From: \"Khan, Ali\" <a%d@b.co>\r\nSubject: =?utf-8?b?U2Fsw6Rt?= %d\r\nMessage-ID:\r\n <%d@x>\r\n%s\r\nhi %d" % (n, n, n, extra, n)


def _states(client):
    mailbox._cache["report"] = None
    report = client.get("/api/mailbox").json()
    return {e["subject"].split()[-1]: (e["read"], e["state"]) for e in report["emails"]}, report


def test_read_unread_and_missing_are_shown(admin, titan):
    titan(_mail(1), minutes_old=60)
    poller_bg._poll_once()
    titan(_mail(2), seen=True, minutes_old=30)      # opened in Titan before the app saw it
    titan(_mail(3))                                  # just arrived
    titan(_mail(4), minutes_old=30)                  # unread for long, still no ticket
    titan(_mail(9), folder='"Junk Mail"')
    states, report = _states(admin)
    assert states == {"1": (False, "in_app"), "2": (True, "missing"), "3": (False, "waiting"), "4": (False, "missing")}
    assert report["spam"] == 1 and report["total"] == 4
    newest = report["emails"][0]
    assert newest["from"] == "Khan, Ali" and newest["subject"] == "Sal\u00e4m 4" and newest["received_at"]
    assert _states(admin)[0] == states, "looking changes nothing"


def test_missing_emails_can_be_added(admin, viewer, titan):
    titan(_mail(1), seen=True); titan(_mail(2), seen=True)
    uids = [e["uid"] for e in _states(admin)[1]["emails"]]
    assert viewer.post("/api/mailbox/import", json={"uids": uids}).status_code == 403
    assert len(admin.post("/api/mailbox/import", json={"uids": uids}).json()["created"]) == 2
    assert admin.post("/api/mailbox/import", json={"uids": uids}).json()["created"] == []
    assert {s for _, s in _states(admin)[0].values()} == {"in_app"}
    assert {t["status"] for t in db.list_tickets()} == {"pending_approval"}


def test_email_marked_unread_stays_unread(admin, viewer, titan):
    titan(_mail(1)); poller_bg._poll_once()
    uid = _states(admin)[1]["emails"][0]["uid"]
    assert viewer.post("/api/mailbox/read", json={"uid": uid, "read": False}).status_code == 403
    assert admin.post("/api/mailbox/read", json={"uid": uid, "read": False}).status_code == 200
    poller_bg._processed_uids.clear()                # as after a restart
    poller_bg._poll_once()
    assert _states(admin)[0] == {"1": (False, "in_app")} and len(db.list_tickets()) == 1
    admin.post("/api/mailbox/read", json={"uid": uid, "read": True})
    assert _states(admin)[0] == {"1": (True, "in_app")}


def test_no_message_id_old_rows_and_deleted_tickets(admin, titan):
    titan(b"From: a@b.co\r\nSubject: none 1\r\n\r\nhi"); poller_bg._poll_once()
    titan(_mail(2), seen=True); titan(_mail(3), seen=True)
    db.insert_ticket_safe({"message_id": "\r\n <2@x>", "from_email": "a@b.co", "created_at": db.now()})
    tid, _ = db.insert_ticket_safe({"message_id": "<3@x>", "from_email": "a@b.co", "created_at": db.now()})
    admin.delete(f"/api/tickets/{tid}")
    assert {k: v[1] for k, v in _states(admin)[0].items()} == {"1": "in_app", "2": "in_app", "3": "deleted"}


def test_empty_mailbox(admin, titan):
    report = _states(admin)[1]
    assert report["emails"] == [] and report["total"] == 0


def test_mailbox_down_is_a_clear_error(admin, titan, monkeypatch):
    monkeypatch.setenv("TITAN_IMAP_PORT", "9")
    r = admin.get("/api/mailbox")
    assert r.status_code == 502 and "Titan" in r.json()["detail"]
    assert admin.post("/api/mailbox/import", json={"uids": [0]}).status_code == 422


def test_one_long_connection_sees_new_and_already_read_email(admin, titan):
    new, inbox = [], poller_bg._Inbox()
    titan(_mail(1), seen=True); titan(_mail(2))
    inbox.check(new.append); first = inbox.imap
    titan(_mail(3)); titan(_mail(4), seen=True)
    inbox.check(new.append); inbox.check(new.append)
    assert inbox.imap is first and [db.get_ticket(i)["from_email"] for i in new] == ["a2@b.co", "a3@b.co", "a4@b.co"]
    first.sock.close(); titan(_mail(5))
    inbox.check(new.append); inbox.close()
    assert len(new) == 4


def test_checks_work_on_an_empty_inbox(admin, titan):
    new, inbox = [], poller_bg._Inbox()
    inbox.check(new.append); inbox.check(new.append)
    titan(_mail(1), seen=True)
    inbox.check(new.append); inbox.close()
    assert len(new) == 1


def test_nothing_the_app_does_by_itself_marks_email_read(admin, titan):
    def unread(): assert titan.box.select("INBOX")[0] == "OK"; return len(titan.box.uid("SEARCH", None, "UNSEEN")[1][0].split())
    for i in (1, 2): titan(_mail(i))
    poller_bg._poll_once()
    assert len(db.list_tickets()) == 2 and unread() == 2
    titan(_mail(3), minutes_old=60); _states(admin)
    uid = admin.get("/api/mailbox").json()["emails"][0]["uid"]
    assert len(admin.post("/api/mailbox/import", json={"uids": [uid]}).json()["created"]) == 1 and unread() == 3
    poller_bg._processed_uids.clear(); poller_bg._poll_once()
    assert len(db.list_tickets()) == 3 and unread() == 3
