"""Account rules shared by the web UI and the JSON API (issue #86).

Covers validation, one-time email codes (verification and password reset),
password changes, registration approval and the emails that go with them.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from enum import Enum

from runcoach.auth import hash_password
from runcoach.db import RunCoachDB
from runcoach.mailer import Mailer

log = logging.getLogger(__name__)

PURPOSE_VERIFY_EMAIL = "verify_email"
PURPOSE_RESET_PASSWORD = "reset_password"

CODE_DIGITS = 6
CODE_TTL = timedelta(minutes=15)
CODE_MAX_ATTEMPTS = 5
# Per account, purpose and requesting client: at most this many codes per
# window. Counting per client means one client can't use up the quota and
# stop the account's owner from getting a code.
CODES_PER_WINDOW = 3
CODE_WINDOW = timedelta(minutes=15)
# Per account and purpose: wrong guesses allowed in a day, across all codes,
# so that guessing from many addresses stays hopeless (about 20 in 10^6 a day).
CODE_FAILURES_PER_DAY = 20
CODE_FAILURE_WINDOW = timedelta(days=1)

MIN_PASSWORD_LENGTH = 8
MAX_EMAIL_LENGTH = 254

SITE_SETTING_AUTO_APPROVE = "registration_auto_approve"
SITE_SETTING_SETUP_TOKEN = "setup_token"

APPROVED = "approved"
PENDING = "pending"

# Deliberately loose: one "@", something on each side, a dot in the domain,
# no spaces. The verification code is the real check.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def normalize_email(email: str) -> str:
    return email.strip().lower()


def email_error(email: str) -> str | None:
    """Return an error message for an invalid (normalised) email, else None."""
    if not email:
        return "Email is required."
    if len(email) > MAX_EMAIL_LENGTH or not _EMAIL_RE.match(email):
        return "Enter a valid email address."
    return None


def username_error(username: str) -> str | None:
    """Return an error message for an invalid (stripped) username, else None.
    Usernames can't contain "@" so that a username can never be mistaken for
    someone else's email address at sign-in."""
    if not username:
        return "Username is required."
    if "@" in username:
        return "Usernames can't contain @."
    return None


def password_error(password: str, confirm: str | None = None) -> str | None:
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    if confirm is not None and password != confirm:
        return "Passwords do not match."
    return None


def find_user_by_login(db: RunCoachDB, identifier: str) -> dict | None:
    """Look a user up by email if the identifier has an @, else by username.

    An email finds the account that verified it, or else the one account
    that claimed it unverified (several unverified claims find nobody). A
    username with an @ (from before they were refused) is only tried when
    no account has that email.
    """
    identifier = identifier.strip()
    if not identifier:
        return None
    if "@" not in identifier:
        return db.get_user_by_username(identifier)
    holders = db.get_users_by_email(normalize_email(identifier))
    if holders and (holders[0].get("email_verified_at") or len(holders) == 1):
        return holders[0]
    if holders:
        return None
    return db.get_user_by_username(identifier)


def auto_approve_enabled(db: RunCoachDB, mailer: Mailer) -> bool:
    """Auto-approval needs verified emails, so it's off without email."""
    return mailer.enabled and db.get_site_setting(SITE_SETTING_AUTO_APPROVE, "0") == "1"


# ---------------------------------------------------------------------------
# Login gate
# ---------------------------------------------------------------------------

class LoginBlock(str, Enum):
    """Why a user with a correct password may still not sign in."""
    DEACTIVATED = "account_deactivated"
    EMAIL_NOT_VERIFIED = "email_not_verified"
    PENDING_APPROVAL = "pending_approval"


LOGIN_BLOCK_MESSAGES = {
    LoginBlock.DEACTIVATED: "This account has been deactivated.",
    LoginBlock.EMAIL_NOT_VERIFIED: "Please verify your email address to finish creating your account.",
    LoginBlock.PENDING_APPROVAL: "Your account is waiting for an administrator's approval.",
}


def login_block(user: dict, mailer: Mailer) -> LoginBlock | None:
    if not user.get("is_active"):
        return LoginBlock.DEACTIVATED
    if user.get("approval_status", APPROVED) != APPROVED:
        if mailer.enabled and user.get("email") and not user.get("email_verified_at"):
            return LoginBlock.EMAIL_NOT_VERIFIED
        return LoginBlock.PENDING_APPROVAL
    return None


# ---------------------------------------------------------------------------
# One-time codes
# ---------------------------------------------------------------------------

class CodeResult(str, Enum):
    OK = "ok"
    INVALID = "invalid"     # wrong code, or no code issued
    EXPIRED = "expired"
    LOCKED = "locked"       # too many wrong attempts
    BLOCKED = "blocked"     # too many wrong guesses for this account today


CODE_RESULT_MESSAGES = {
    CodeResult.INVALID: "That code isn't right. Check it and try again.",
    CodeResult.EXPIRED: "That code has expired. Request a new one.",
    CodeResult.LOCKED: "Too many wrong attempts. Request a new code.",
    CodeResult.BLOCKED: (
        "Too many wrong codes have been tried for this account today. Try again "
        "tomorrow, or ask an administrator for help."
    ),
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _hash_code(secret_key: str, user_id: int, purpose: str, code: str) -> str:
    # Keyed with SECRET_KEY: six digits are trivial to brute-force from a
    # plain hash, so a copy of the database alone must not be enough.
    msg = f"{user_id}:{purpose}:{code}".encode()
    return hmac.new(secret_key.encode(), msg, hashlib.sha256).hexdigest()


def requester_key(secret_key: str, client_ip: str) -> str:
    """A keyed hash of the client's address, so codes can be counted per
    client without storing addresses."""
    return hmac.new(
        secret_key.encode(), f"requester:{client_ip}".encode(), hashlib.sha256
    ).hexdigest()[:32]


def issue_code(
    db: RunCoachDB, secret_key: str, user_id: int, purpose: str, email: str,
    client_ip: str,
) -> str | None:
    """Create a new code for this user and purpose and return it, or return
    None if this client has reached its limit for the account."""
    since = (_utcnow() - CODE_WINDOW).isoformat()
    requester = requester_key(secret_key, client_ip)
    if db.count_email_codes_since(user_id, purpose, since, requester) >= CODES_PER_WINDOW:
        return None
    code = f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}"
    db.create_email_code(
        user_id, purpose, _hash_code(secret_key, user_id, purpose, code),
        email, (_utcnow() + CODE_TTL).isoformat(), requester,
    )
    return code


def check_code(
    db: RunCoachDB, secret_key: str, user_id: int, purpose: str, code: str
) -> tuple[CodeResult, dict | None]:
    """Check a submitted code. On success the code is used up and its row
    (which holds the address it was sent to) is returned."""
    since = (_utcnow() - CODE_FAILURE_WINDOW).isoformat()
    if db.count_email_code_failures_since(user_id, purpose, since) >= CODE_FAILURES_PER_DAY:
        return CodeResult.BLOCKED, None
    row = db.get_active_email_code(user_id, purpose)
    if row is None:
        return CodeResult.INVALID, None
    if datetime.fromisoformat(row["expires_at"]) < _utcnow():
        return CodeResult.EXPIRED, None
    # Count the guess before checking it, atomically, so parallel requests
    # can't get more than CODE_MAX_ATTEMPTS guesses at one code.
    attempts = db.reserve_email_code_attempt(row["id"], CODE_MAX_ATTEMPTS)
    if attempts is None:
        return CodeResult.LOCKED, None
    expected = row["code_hash"]
    actual = _hash_code(secret_key, user_id, purpose, code.strip())
    if not hmac.compare_digest(expected, actual):
        return (CodeResult.LOCKED if attempts >= CODE_MAX_ATTEMPTS else CodeResult.INVALID), None
    if not db.consume_email_code(row["id"]):
        return CodeResult.INVALID, None
    return CodeResult.OK, row


# ---------------------------------------------------------------------------
# Emails
# ---------------------------------------------------------------------------

_SIGNATURE = "\n\n— RunCoach"


def send_verification_code(
    db: RunCoachDB, mailer: Mailer, secret_key: str, user: dict, email: str,
    client_ip: str,
) -> bool:
    """Send an email-verification code to ``email``. False if rate-limited."""
    code = issue_code(db, secret_key, user["id"], PURPOSE_VERIFY_EMAIL, email, client_ip)
    if code is None:
        return False
    mailer.send(
        email,
        "Your RunCoach verification code",
        f"Hi {user['username']},\n\nYour RunCoach verification code is: {code}\n\n"
        f"It expires in {int(CODE_TTL.total_seconds() // 60)} minutes. If you didn't "
        "ask for this, you can ignore this email." + _SIGNATURE,
    )
    return True


def send_password_reset_code(
    db: RunCoachDB, mailer: Mailer, secret_key: str, user: dict, client_ip: str
) -> None:
    """Send a reset code if the user has a verified email. Silent otherwise,
    so callers can't tell whether an account exists."""
    email = user.get("email")
    if not (mailer.enabled and email and user.get("email_verified_at") and user.get("is_active")):
        return
    code = issue_code(db, secret_key, user["id"], PURPOSE_RESET_PASSWORD, email, client_ip)
    if code is None:
        return
    mailer.send(
        email,
        "Reset your RunCoach password",
        f"Hi {user['username']},\n\nSomeone asked to reset the password for your RunCoach "
        f"account. Your reset code is: {code}\n\n"
        f"It expires in {int(CODE_TTL.total_seconds() // 60)} minutes. If this wasn't you, "
        "ignore this email; your password hasn't changed." + _SIGNATURE,
    )


def notify_admins_of_pending(db: RunCoachDB, mailer: Mailer, user: dict) -> None:
    if not mailer.enabled:
        return
    for admin in db.get_admin_users():
        if admin.get("email") and admin.get("email_verified_at"):
            mailer.send(
                admin["email"],
                "New RunCoach account waiting for approval",
                f"Hi {admin['username']},\n\n{user['username']} has created a RunCoach "
                "account and is waiting for approval. Approve or reject it on the "
                "Admin → Users page." + _SIGNATURE,
            )


def notify_user_approved(mailer: Mailer, user: dict) -> None:
    if mailer.enabled and user.get("email"):
        mailer.send(
            user["email"],
            "Your RunCoach account is ready",
            f"Hi {user['username']},\n\nAn administrator has approved your RunCoach "
            "account. You can sign in now." + _SIGNATURE,
        )


# ---------------------------------------------------------------------------
# State changes
# ---------------------------------------------------------------------------

def complete_email_verification(
    db: RunCoachDB, mailer: Mailer, user: dict, email: str
) -> dict:
    """Mark ``email`` verified for ``user``. For a pending registration this
    approves it (auto-approve) or tells the admins. Returns the updated user."""
    db.set_user_email(user["id"], email, verified=True)
    if user.get("approval_status") == PENDING:
        if auto_approve_enabled(db, mailer):
            db.set_user_approval_status(user["id"], APPROVED)
        else:
            notify_admins_of_pending(db, mailer, user)
    return db.get_user_by_id(user["id"])


def set_password(db: RunCoachDB, user_id: int, password: str, must_change: bool = False) -> int:
    """Hash and store a new password. Returns the new token_version."""
    return db.set_user_password(user_id, hash_password(password), must_change=must_change)


def generate_temporary_password() -> str:
    return secrets.token_urlsafe(9)


def get_or_create_setup_token(db: RunCoachDB) -> str | None:
    """Return the setup token while no users exist (creating it if needed),
    or None once the server is set up."""
    if db.count_users() > 0:
        return None
    token = db.get_site_setting(SITE_SETTING_SETUP_TOKEN)
    if not token:
        token = secrets.token_urlsafe(24)
        db.set_site_setting(SITE_SETTING_SETUP_TOKEN, token)
    return token


# ---------------------------------------------------------------------------
# Per-IP rate limiting
# ---------------------------------------------------------------------------

class RateLimiter:
    """In-memory sliding-window limiter keyed by e.g. client IP. The server
    runs as a single process, so memory is enough. Keys with no recent
    events are dropped, so many distinct keys can't grow memory forever."""

    _SWEEP_EVERY = 1000  # calls between sweeps of idle keys

    def __init__(self, max_events: int, window_s: float):
        self._max = max_events
        self._window = window_s
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._calls = 0

    def _recent(self, key: str, now: float) -> deque[float] | None:
        """Events for ``key`` inside the window (None if there are none).
        Caller holds the lock."""
        self._calls += 1
        if self._calls >= self._SWEEP_EVERY:
            self._calls = 0
            for k in [k for k, q in self._events.items() if not q or now - q[-1] > self._window]:
                del self._events[k]
        q = self._events.get(key)
        if q is None:
            return None
        while q and now - q[0] > self._window:
            q.popleft()
        if not q:
            del self._events[key]
            return None
        return q

    def allow(self, key: str) -> bool:
        """Record an event for ``key`` unless it is over the limit."""
        now = time.monotonic()
        with self._lock:
            q = self._recent(key, now)
            if q is not None and len(q) >= self._max:
                return False
            self._events.setdefault(key, deque()).append(now)
            return True

    def is_limited(self, key: str) -> bool:
        """True if ``key`` is over the limit, without recording anything."""
        now = time.monotonic()
        with self._lock:
            q = self._recent(key, now)
            return q is not None and len(q) >= self._max

    def record(self, key: str) -> None:
        """Record an event for ``key`` (e.g. a failed sign-in)."""
        now = time.monotonic()
        with self._lock:
            self._recent(key, now)
            self._events.setdefault(key, deque()).append(now)

    def reset(self) -> None:
        with self._lock:
            self._events.clear()
            self._calls = 0


# Shared by web and API: requests that send email, per client IP.
email_request_limiter = RateLimiter(max_events=10, window_s=3600)
# Code submissions per client IP, on top of the per-code attempt limit.
code_attempt_limiter = RateLimiter(max_events=30, window_s=900)
# Failed sign-ins: per client IP, and per account (a looser limit, so that
# guessing from many addresses is still slowed down).
login_failure_ip_limiter = RateLimiter(max_events=20, window_s=900)
login_failure_account_limiter = RateLimiter(max_events=50, window_s=3600)

LOGIN_RATE_LIMITED_MESSAGE = (
    "Too many failed sign-in attempts. Please wait a while and try again."
)


def login_limited(client_ip: str, user: dict | None, identifier: str) -> bool:
    """True if sign-in attempts from this client or for this account are
    currently refused. ``user`` is the account ``identifier`` found, if any."""
    return (
        login_failure_ip_limiter.is_limited(client_ip)
        or login_failure_account_limiter.is_limited(_login_account_key(user, identifier))
    )


def record_login_failure(client_ip: str, user: dict | None, identifier: str) -> None:
    login_failure_ip_limiter.record(client_ip)
    login_failure_account_limiter.record(_login_account_key(user, identifier))


def _login_account_key(user: dict | None, identifier: str) -> str:
    # Keyed on the account itself, so username and email share one limit.
    if user is not None:
        return f"user:{user['id']}"
    return "name:" + identifier.strip().lower()
