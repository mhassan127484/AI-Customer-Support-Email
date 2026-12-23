import imaplib
import logging
import os
import re
import smtplib
import ssl
import time
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from .inbound import clean_message_id, is_address, one_line
from .settings import env_int

log = logging.getLogger("agent.mail")
TIMEOUT = 30


class NotSent(Exception):
    """The reply certainly did not go out, so it is safe to try again."""


class MaybeSent(Exception):
    """The connection broke while the mail server was accepting the reply."""


def is_dry_run() -> bool:
    """Real email goes out only when DRY_RUN is exactly 0."""
    return os.getenv("DRY_RUN", "1").strip() != "0"


def tls_context() -> ssl.SSLContext:
    """Checks the mail server's certificate and name before any password is sent."""
    return ssl.create_default_context()


class LoginRefused(RuntimeError):
    """The mail server answered, but did not accept the mailbox login."""


def mailbox_login() -> tuple[str, str]:
    """The mailbox name and password, without the spaces or quotes that copying often adds."""
    user = os.getenv("TITAN_HEALTENCE_USER", "admin@healtence.com").strip()
    password = os.getenv("TITAN_HEALTENCE_PASS", "").strip().strip("\ufeff")
    if len(password) > 2 and password[0] == password[-1] and password[0] in "\"'":
        log.warning("TITAN_HEALTENCE_PASS was saved with quotes around it. They are ignored.")
        password = password[1:-1].strip()
    if not password:
        raise RuntimeError("TITAN_HEALTENCE_PASS is missing")
    if not password.isascii():
        # Never pass this on to the mail library: its error message would show part of the password.
        raise RuntimeError("TITAN_HEALTENCE_PASS contains a special character that Titan cannot read. Set it again")
    return user, password


def _server_text(raw) -> str:
    return one_line(raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw, 300)


def connect_imap() -> imaplib.IMAP4_SSL:
    user, password = mailbox_login()
    imap = imaplib.IMAP4_SSL(
        os.getenv("TITAN_IMAP_HOST", "imap.titan.email"),
        env_int("TITAN_IMAP_PORT", 993),
        ssl_context=tls_context(),
        timeout=TIMEOUT,
    )
    try:
        imap.login(user, password)
    except imaplib.IMAP4.abort:
        close_imap(imap)
        raise
    except imaplib.IMAP4.error as exc:
        close_imap(imap)
        raise LoginRefused(f"Titan refused the mailbox login: {_server_text(exc.args[0] if exc.args else '')}") from exc
    except Exception:
        close_imap(imap)
        raise
    return imap


def close_imap(imap) -> None:
    try:
        imap.logout()
    except Exception:
        pass


_LIST_LINE = re.compile(r'\((?P<flags>[^)]*)\)\s+(?:"(?:\\.|[^"\\])*"|NIL)\s+(?P<name>.+)$')


def quote_folder(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def list_folders(imap) -> list[tuple[str, str]]:
    """Returns (lowercase flags, name) for each mailbox folder."""
    status, folders = imap.list()
    found = []
    for raw in (folders or []) if status == "OK" else []:
        match = _LIST_LINE.match(raw.decode("utf-8", "replace")) if isinstance(raw, bytes) else None
        if match:
            name = match["name"].strip()
            if name.startswith('"'):
                name = re.sub(r"\\(.)", r"\1", name[1:-1])
            found.append((match["flags"].lower(), name))
    return found


def _find_sent_folder(imap) -> str:
    preferred = os.getenv("TITAN_SENT_FOLDER", "").strip()
    if preferred:
        return preferred
    found = list_folders(imap)
    for flags, name in found:
        if "\\sent" in flags.split():
            return name
    for wanted in ("sent", "sent items", "inbox.sent", "inbox.sent items"):
        for _, name in found:
            if name.lower() == wanted:
                return name
    return next((name for _, name in found if "sent" in name.lower()), "Sent")


def _append_to_sent(msg: EmailMessage) -> None:
    """Keeps a copy in the mailbox. A failure here must never look like a failed send."""
    try:
        imap = connect_imap()
        try:
            folder = _find_sent_folder(imap)
            result, _ = imap.append(quote_folder(folder), "\\Seen", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
            if result != "OK":
                log.warning("The Sent copy was refused for folder %s", folder)
        finally:
            close_imap(imap)
    except Exception as exc:
        log.warning("The reply was sent, but its Sent copy failed: %s", exc)


def build_message(
    *, to_email: str, to_name: str | None, subject: str, body: str, store: dict, in_reply_to: str | None = None
) -> EmailMessage:
    if not is_address(to_email):
        raise NotSent("The customer's email address is not valid")
    msg = EmailMessage()
    try:
        msg["From"] = Address(f"{store['name']} Support", addr_spec=store["support_email"])
        # Address() quotes the name, so nothing inside it can become another recipient.
        msg["To"] = Address(one_line(to_name, 200), addr_spec=to_email)
        msg["Subject"] = one_line(subject)
    except Exception as exc:
        raise NotSent(f"The email could not be prepared: {exc}") from exc
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=store["domain"])

    original = clean_message_id(in_reply_to)
    if original and re.fullmatch(r"[^\s<>@]+@[^\s<>@]+", original):
        original = f"<{original}>"
    if original and re.fullmatch(r"<[^\s<>]+>", original) and original.isascii():
        msg["In-Reply-To"] = original
        msg["References"] = original
    msg.set_content(body)

    recipients = [a.addr_spec for a in msg["To"].addresses]
    if recipients != [to_email]:
        raise NotSent("The reply would reach someone other than the customer")
    return msg


def _deliver(msg: EmailMessage) -> None:
    try:
        user, password = mailbox_login()
    except RuntimeError as exc:
        raise NotSent(str(exc)) from None
    host = os.getenv("TITAN_SMTP_HOST", "smtp.titan.email")
    port = env_int("TITAN_SMTP_PORT", 587)
    # Port 465 always speaks TLS from the first byte.
    use_ssl = port == 465 or os.getenv("TITAN_SMTP_SSL", "0") == "1"

    stage = "connecting"
    try:
        if use_ssl:
            connection = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT, context=tls_context())
        else:
            connection = smtplib.SMTP(host, port, timeout=TIMEOUT)
        with connection as smtp:
            if not use_ssl:
                smtp.ehlo()
                smtp.starttls(context=tls_context())
                smtp.ehlo()
            smtp.login(user, password)
            stage = "sending"
            smtp.send_message(msg)
            stage = "sent"
    except Exception as exc:
        if stage == "sent":
            log.warning("The mail server accepted the reply but closed badly: %s", exc)
        elif stage == "sending" and isinstance(exc, (smtplib.SMTPServerDisconnected, OSError)) and not isinstance(
            exc, (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused, smtplib.SMTPNotSupportedError)
        ):
            raise MaybeSent(f"The connection broke while sending: {exc}") from exc
        elif isinstance(exc, smtplib.SMTPAuthenticationError):
            # The server uses this for a wrong password, but also for a blocked or suspended mailbox.
            answer = f"{exc.smtp_code} {_server_text(exc.smtp_error)}"
            log.warning("Titan refused the login for sending: %s", answer)
            raise NotSent(f"Titan refused the mailbox login: {answer}") from exc
        else:
            raise NotSent(f"The mail server did not accept the reply: {exc}") from exc


def send_email(**fields) -> str:
    """Sends one reply. Raises NotSent or MaybeSent. Only certain failures are tried again."""
    msg = build_message(**fields)
    if is_dry_run():
        raise NotSent("Test mode is on (DRY_RUN), so no email was sent")
    try:
        _deliver(msg)
    except NotSent as exc:
        cause = exc.__cause__
        # 421 on a login means too many attempts, so another one would make it worse.
        permanent = cause is None or isinstance(cause, ssl.SSLCertVerificationError) or (
            isinstance(cause, smtplib.SMTPResponseException)
            and (cause.smtp_code >= 500 or (isinstance(cause, smtplib.SMTPAuthenticationError) and cause.smtp_code == 421))
        )
        if permanent:
            raise
        log.warning("First send attempt failed: %s", exc)
        time.sleep(2)
        _deliver(msg)
    log.info("Reply sent to %s", fields["to_email"])
    _append_to_sent(msg)
    return "sent"
