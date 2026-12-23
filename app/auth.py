import base64
import hashlib
import hmac
import logging
import os
import secrets
import struct
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import db
from .inbound import one_line
from .settings import BASE_DIR, ON_FLY, env_int

log = logging.getLogger("agent.auth")
router = APIRouter()

COOKIE_NAME = "session_token"
# Marks a browser that has signed in before. It gives no access by itself.
DEVICE_COOKIE = "device_token"
DEVICE_DAYS = 90
SESSION_DAYS = env_int("SESSION_DAYS", 1)
# Always on in production. COOKIE_SECURE=0 is only for plain-HTTP local use.
COOKIE_SECURE = ON_FLY or os.getenv("COOKIE_SECURE", "1") != "0"

# Failed sign-ins allowed per time window: one person from one address, one account
# from anywhere, and one address across all accounts.
LOGIN_LIMITS = {"minutes": 15, "pair": 5, "account": 30, "address": 20}

PUBLIC_PATHS = {"/login", "/api/auth/login", "/health", "/livez", "/favicon.ico"}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=64)
    return f"scrypt$16384$8$1${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, n, r, p, salt_hex, hash_hex = stored_hash.split("$")
        if algo != "scrypt":
            return False
        dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(bytes.fromhex(hash_hex)),
        )
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


# Checked for unknown users, so response time does not reveal which usernames exist.
_DUMMY_HASH = hash_password(secrets.token_hex(16))


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode()


def totp_code(secret: str, step: int) -> str:
    """RFC 6238 code: SHA-1, 30 seconds, 6 digits, as authenticator apps expect."""
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"


def matching_totp_step(secret: str, code: str) -> int | None:
    """Accepts the current code and one either side, for clocks that differ a little."""
    current = int(time.time()) // 30
    for step in (current - 1, current, current + 1):
        if hmac.compare_digest(totp_code(secret, step).encode(), code.encode()):
            return step
    return None


def check_totp(user: dict, code: str) -> bool:
    step = matching_totp_step(user["totp_secret"], code)
    return step is not None and db.use_totp_step(user["id"], step)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_user_session(user: dict, user_agent: str = "") -> tuple[str, str]:
    token = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)).isoformat(timespec="seconds")
    db.create_session(_token_hash(token), user["id"], user["username"], expires, one_line(user_agent))
    return token, expires


def get_current_user(request: Request):
    token = request.cookies.get(COOKIE_NAME)
    return db.get_session(_token_hash(token)) if token else None


def client_ip(request: Request) -> str:
    # Fly's proxy sets this header itself. Anywhere else a visitor could fake it.
    if ON_FLY and request.headers.get("fly-client-ip"):
        return request.headers["fly-client-ip"][:64]
    return request.client.host if request.client else "unknown"


def is_public_path(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith("/static/")


class LoginBody(BaseModel):
    username: str = Field(max_length=100)
    password: str = Field(max_length=200)
    code: str = Field(default="", max_length=20)


@router.get("/login")
def login_page(request: Request):
    if get_current_user(request):
        return RedirectResponse(url="/", status_code=302)
    return FileResponse(os.path.join(BASE_DIR, "templates", "login.html"))


@router.post("/api/auth/login")
def api_login(body: LoginBody, request: Request, response: Response):
    username = one_line(body.username, 100).lower()
    ip = client_ip(request)
    device = request.cookies.get(DEVICE_COOKIE)
    known = bool(device) and db.is_known_device(_token_hash(device), username, db.ago(days=DEVICE_DAYS))
    if not db.register_login_attempt(username, ip, LOGIN_LIMITS, known):
        log.warning("Sign-in blocked by the attempt limit, ip=%s", ip)
        raise HTTPException(
            429,
            f"Too many sign-in attempts. Try again in {LOGIN_LIMITS['minutes']} minutes.",
            headers={"Retry-After": str(LOGIN_LIMITS["minutes"] * 60)},
        )

    user = db.get_user_by_username(username)
    password_ok = verify_password(body.password, user["password_hash"] if user else _DUMMY_HASH)
    if not user or not password_ok or not user["is_active"]:
        log.warning("Failed sign-in, ip=%s", ip)
        raise HTTPException(401, "Invalid username or password")

    if user["totp_secret"]:
        code = "".join(body.code.split())
        if not code:
            return JSONResponse(
                status_code=401,
                content={"detail": "Enter the 6-digit code from your authenticator app", "code_required": True},
            )
        if not check_totp(user, code):
            raise HTTPException(401, "That code is wrong or already used. Wait for the next one.")

    db.clear_login_attempts(username, ip)
    token, expires = create_user_session(user, request.headers.get("user-agent", ""))
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        secure=COOKIE_SECURE,
        samesite="lax",
        max_age=SESSION_DAYS * 24 * 3600,
        path="/",
    )
    if not known:
        device = secrets.token_urlsafe(32)
        db.add_known_device(_token_hash(device), user["id"], db.ago(days=DEVICE_DAYS))
        response.set_cookie(key=DEVICE_COOKIE, value=device, httponly=True, secure=COOKIE_SECURE,
                            samesite="lax", max_age=DEVICE_DAYS * 24 * 3600, path="/api/auth/login")
    return {"ok": True, "username": user["username"], "role": user["role"], "expires_at": expires}


@router.post("/api/auth/logout")
def api_logout(request: Request, response: Response):
    token = request.cookies.get(COOKIE_NAME)
    if token:
        db.delete_session(_token_hash(token))
    response.delete_cookie(COOKIE_NAME, path="/", secure=COOKIE_SECURE, httponly=True, samesite="lax")
    return {"ok": True}


@router.get("/api/auth/me")
def api_me(request: Request):
    user = request.state.user
    return {"username": user["username"], "role": user["role"], "expires_at": user["expires_at"]}
