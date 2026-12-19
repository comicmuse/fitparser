"""Tests for accounts (issue #86): first-run setup, registration with email
verification and admin approval, password change/reset, temporary passwords,
email management, and the matching API endpoints."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from runcoach import accounts
from runcoach.accounts import CodeResult, PURPOSE_RESET_PASSWORD, PURPOSE_VERIFY_EMAIL
from runcoach.auth import create_access_token, hash_password, verify_password
from runcoach.config import Config
from runcoach.db import RunCoachDB
from runcoach.web import create_app
from tests.conftest import ADMIN_EMAIL, ADMIN_PASSWORD, FakeMailer, seed_admin

SECRET = "test-secret-key"
IP = "203.0.113.7"


def _make_app(tmp_path, mail=True, seed=True):
    config = Config(
        data_dir=tmp_path / "data",
        timezone="Europe/London",
        secret_key=SECRET,
        sync_interval_hours=0,
    )
    app = create_app(config)
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["mailer"] = FakeMailer(enabled=mail)
    app.config["scheduler"].stop()
    if seed:
        seed_admin(app.config["db"])
    return app


@pytest.fixture
def app(tmp_path):
    return _make_app(tmp_path, mail=True)


@pytest.fixture
def app_no_mail(tmp_path):
    return _make_app(tmp_path, mail=False)


@pytest.fixture
def db(app) -> RunCoachDB:
    return app.config["db"]


@pytest.fixture
def mailer(app) -> FakeMailer:
    return app.config["mailer"]


def _login(client, username, password):
    return client.post("/login", data={"username": username, "password": password})


def _signed_in_user_id(client):
    with client.session_transaction() as sess:
        return sess.get("user_id")


def _add_user(db, username="runner", password="runnerpass1", email="runner@example.com",
              verified=True, status="approved"):
    uid = db.create_user(username, hash_password(password), email=email, approval_status=status)
    if email and verified:
        db.set_user_email(uid, email, verified=True)
    return uid


# ---------------------------------------------------------------------------
# accounts module
# ---------------------------------------------------------------------------

class TestCodes:
    def test_code_roundtrip_and_single_use(self, temp_db):
        uid = temp_db.get_default_user_id()
        code = accounts.issue_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, "a@x.com", IP)
        assert code is not None and len(code) == 6 and code.isdigit()
        result, row = accounts.check_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, code)
        assert result is CodeResult.OK and row["email"] == "a@x.com"
        # Used up
        result, _ = accounts.check_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, code)
        assert result is CodeResult.INVALID

    def test_code_is_not_stored_in_plain_text(self, temp_db):
        uid = temp_db.get_default_user_id()
        code = accounts.issue_code(temp_db, SECRET, uid, PURPOSE_VERIFY_EMAIL, "a@x.com", IP)
        row = temp_db.get_active_email_code(uid, PURPOSE_VERIFY_EMAIL)
        assert code not in row["code_hash"]

    def test_code_is_bound_to_purpose(self, temp_db):
        uid = temp_db.get_default_user_id()
        code = accounts.issue_code(temp_db, SECRET, uid, PURPOSE_VERIFY_EMAIL, "a@x.com", IP)
        result, _ = accounts.check_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, code)
        assert result is CodeResult.INVALID

    def test_new_code_supersedes_old(self, temp_db):
        uid = temp_db.get_default_user_id()
        first = accounts.issue_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, "a@x.com", IP)
        second = accounts.issue_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, "a@x.com", IP)
        if first != second:
            assert accounts.check_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, first)[0] is CodeResult.INVALID
        assert accounts.check_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, second)[0] is CodeResult.OK

    def test_expired_code(self, temp_db):
        uid = temp_db.get_default_user_id()
        code = accounts.issue_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, "a@x.com", IP)
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        with temp_db._connect() as conn:
            conn.execute("UPDATE email_codes SET expires_at = ?", (past,))
        assert accounts.check_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, code)[0] is CodeResult.EXPIRED

    def test_locks_after_too_many_wrong_attempts(self, temp_db):
        uid = temp_db.get_default_user_id()
        code = accounts.issue_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, "a@x.com", IP)
        wrong = "000000" if code != "000000" else "111111"
        results = [accounts.check_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, wrong)[0]
                   for _ in range(accounts.CODE_MAX_ATTEMPTS)]
        assert results[-1] is CodeResult.LOCKED
        # Even the right code no longer works
        assert accounts.check_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, code)[0] is CodeResult.LOCKED

    def test_per_account_rate_limit(self, temp_db):
        uid = temp_db.get_default_user_id()
        for _ in range(accounts.CODES_PER_WINDOW):
            assert accounts.issue_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, "a@x.com", IP)
        assert accounts.issue_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, "a@x.com", IP) is None

    def test_one_client_cannot_use_up_another_clients_codes(self, temp_db):
        """Requests from an attacker don't stop the owner getting a code."""
        uid = temp_db.get_default_user_id()
        for _ in range(accounts.CODES_PER_WINDOW):
            accounts.issue_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, "a@x.com", "198.51.100.1")
        assert accounts.issue_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, "a@x.com", IP)

    def test_requester_is_not_stored_in_plain_text(self, temp_db):
        uid = temp_db.get_default_user_id()
        accounts.issue_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, "a@x.com", IP)
        row = temp_db.get_active_email_code(uid, PURPOSE_RESET_PASSWORD)
        assert row["requester"] and IP not in row["requester"]

    def test_daily_cap_on_wrong_codes(self, temp_db, monkeypatch):
        """Across many codes (e.g. requested from many addresses), an account
        only takes CODE_FAILURES_PER_DAY wrong guesses a day."""
        monkeypatch.setattr(accounts, "CODES_PER_WINDOW", 100)
        uid = temp_db.get_default_user_id()
        failures = 0
        while failures < accounts.CODE_FAILURES_PER_DAY:
            code = accounts.issue_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, "a@x.com", IP)
            wrong = "000000" if code != "000000" else "111111"
            for _ in range(accounts.CODE_MAX_ATTEMPTS):
                if failures >= accounts.CODE_FAILURES_PER_DAY:
                    break
                accounts.check_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, wrong)
                failures += 1
        code = accounts.issue_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, "a@x.com", IP)
        result, _ = accounts.check_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, code)
        assert result is CodeResult.BLOCKED
        # Other purposes are counted separately
        code = accounts.issue_code(temp_db, SECRET, uid, PURPOSE_VERIFY_EMAIL, "a@x.com", IP)
        assert accounts.check_code(temp_db, SECRET, uid, PURPOSE_VERIFY_EMAIL, code)[0] is CodeResult.OK

    def test_correct_code_is_not_counted_as_a_failure(self, temp_db):
        uid = temp_db.get_default_user_id()
        code = accounts.issue_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, "a@x.com", IP)
        accounts.check_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, code)
        since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        assert temp_db.count_email_code_failures_since(uid, PURPOSE_RESET_PASSWORD, since) == 0

    def test_attempts_are_reserved_atomically(self, temp_db):
        """Each guess takes an attempt before it is checked, so guesses that
        arrive together can't get past CODE_MAX_ATTEMPTS."""
        uid = temp_db.get_default_user_id()
        accounts.issue_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, "a@x.com", IP)
        row = temp_db.get_active_email_code(uid, PURPOSE_RESET_PASSWORD)
        reserved = [temp_db.reserve_email_code_attempt(row["id"], accounts.CODE_MAX_ATTEMPTS)
                    for _ in range(accounts.CODE_MAX_ATTEMPTS + 3)]
        assert reserved[:accounts.CODE_MAX_ATTEMPTS] == list(range(1, accounts.CODE_MAX_ATTEMPTS + 1))
        assert reserved[accounts.CODE_MAX_ATTEMPTS:] == [None, None, None]

    def test_parallel_guesses_are_capped(self, temp_db):
        import threading
        uid = temp_db.get_default_user_id()
        code = accounts.issue_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, "a@x.com", IP)
        wrong = "000000" if code != "000000" else "111111"
        results = []
        barrier = threading.Barrier(12)

        def guess():
            barrier.wait()
            results.append(accounts.check_code(temp_db, SECRET, uid, PURPOSE_RESET_PASSWORD, wrong)[0])

        threads = [threading.Thread(target=guess) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        row = temp_db.get_active_email_code(uid, PURPOSE_RESET_PASSWORD)
        assert row["attempts"] == accounts.CODE_MAX_ATTEMPTS
        checked = [r for r in results if r is CodeResult.INVALID]
        assert len(checked) <= accounts.CODE_MAX_ATTEMPTS

    def test_rate_limiter(self):
        limiter = accounts.RateLimiter(max_events=2, window_s=60)
        assert limiter.allow("ip") and limiter.allow("ip")
        assert not limiter.allow("ip")
        assert limiter.allow("other-ip")

    def test_rate_limiter_record_and_check(self):
        limiter = accounts.RateLimiter(max_events=2, window_s=60)
        assert not limiter.is_limited("ip")
        limiter.record("ip")
        assert not limiter.is_limited("ip")
        limiter.record("ip")
        assert limiter.is_limited("ip")

    def test_rate_limiter_drops_idle_keys(self, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(accounts.time, "monotonic", lambda: clock[0])
        limiter = accounts.RateLimiter(max_events=5, window_s=60)
        for i in range(accounts.RateLimiter._SWEEP_EVERY - 1):
            limiter.allow(f"spoofed-{i}")
        clock[0] += 120
        limiter.allow("fresh")  # this call sweeps
        assert set(limiter._events) == {"fresh"}


class TestValidation:
    @pytest.mark.parametrize("email", ["a@b.co", "first.last+tag@example.org"])
    def test_valid_emails(self, email):
        assert accounts.email_error(email) is None

    @pytest.mark.parametrize("email", ["", "nope", "a@b", "a b@c.com", "@b.com"])
    def test_invalid_emails(self, email):
        assert accounts.email_error(email) is not None

    def test_normalize_email(self):
        assert accounts.normalize_email("  Jane@Example.COM ") == "jane@example.com"

    def test_password_rules(self):
        assert accounts.password_error("short") is not None
        assert accounts.password_error("longenough", "different") == "Passwords do not match."
        assert accounts.password_error("longenough", "longenough") is None

    def test_find_user_by_login(self, temp_db):
        uid = temp_db.get_default_user_id()
        assert accounts.find_user_by_login(temp_db, "athlete")["id"] == uid
        assert accounts.find_user_by_login(temp_db, "ATHLETE@example.com")["id"] == uid
        assert accounts.find_user_by_login(temp_db, "nobody") is None

    def test_username_rules(self):
        assert accounts.username_error("") == "Username is required."
        assert accounts.username_error("someone@example.com") is not None
        assert accounts.username_error("runner_1") is None

    def test_email_login_wins_over_legacy_username(self, temp_db):
        """An old username that equals someone's email can't shadow them."""
        uid = temp_db.get_default_user_id()
        temp_db.create_user(ADMIN_EMAIL, "h")
        assert accounts.find_user_by_login(temp_db, ADMIN_EMAIL)["id"] == uid

    def test_legacy_username_with_at_still_signs_in(self, temp_db):
        other = temp_db.create_user("old@name", "h")
        assert accounts.find_user_by_login(temp_db, "old@name")["id"] == other

    def test_email_login_with_unverified_claims(self, temp_db):
        first = temp_db.create_user("first", "h", email="shared@example.com")
        assert accounts.find_user_by_login(temp_db, "shared@example.com")["id"] == first
        temp_db.create_user("second", "h", email="shared@example.com")
        # Two unverified claims: neither is found by email
        assert accounts.find_user_by_login(temp_db, "shared@example.com") is None


class TestMigration:
    def test_existing_users_are_approved_with_version_zero(self, tmp_path):
        """A database from before issue #86 keeps its users signed in."""
        path = tmp_path / "old.db"
        conn = sqlite3.connect(path)
        conn.execute(
            """CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT,
               username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
               created_at TEXT NOT NULL DEFAULT (datetime('now')),
               is_active INTEGER NOT NULL DEFAULT 1, is_admin INTEGER NOT NULL DEFAULT 0)"""
        )
        conn.execute("INSERT INTO users (username, password_hash, is_admin) VALUES ('old', 'h', 1)")
        conn.commit()
        conn.close()
        user = RunCoachDB(path).get_user_by_username("old")
        assert user["approval_status"] == "approved"
        assert user["token_version"] == 0
        assert user["must_change_password"] == 0
        assert user["email"] is None

    def test_verified_email_is_unique(self, temp_db):
        a = temp_db.create_user("other", "h", email="dup@example.com")
        b = temp_db.create_user("other2", "h", email="dup@example.com")  # unverified: allowed
        with temp_db._connect() as conn:
            conn.execute("UPDATE users SET email_verified_at = 'x' WHERE id = ?", (a,))
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("UPDATE users SET email_verified_at = 'x' WHERE id = ?", (b,))

    def test_verifying_takes_email_from_unverified_claims(self, temp_db):
        squatter = temp_db.create_user("squatter", "h", email="owner@example.com")
        owner = temp_db.create_user("owner", "h")
        temp_db.set_user_email(owner, "owner@example.com", verified=True)
        assert temp_db.get_user_by_id(squatter)["email"] is None
        assert temp_db.get_user_by_verified_email("owner@example.com")["id"] == owner

    def test_old_unique_email_index_is_replaced(self, tmp_path):
        """Databases created by earlier builds of this branch had a unique
        index on every email."""
        path = tmp_path / "branch.db"
        RunCoachDB(path)
        with sqlite3.connect(path) as conn:
            conn.execute("DROP INDEX idx_users_verified_email")
            conn.execute("CREATE UNIQUE INDEX idx_users_email ON users(email) WHERE email IS NOT NULL")
        db = RunCoachDB(path)
        db.create_user("a", "h", email="same@example.com")
        db.create_user("b", "h", email="same@example.com")


# ---------------------------------------------------------------------------
# First-run setup
# ---------------------------------------------------------------------------

class TestSetup:
    @pytest.fixture
    def fresh_app(self, tmp_path):
        return _make_app(tmp_path, mail=False, seed=False)

    def _token(self, app):
        return app.config["db"].get_site_setting(accounts.SITE_SETTING_SETUP_TOKEN)

    def _setup(self, client, token, **overrides):
        data = {
            "setup_token": token, "username": "admin", "email": "Admin@Example.com",
            "password": "adminpass1", "confirm_password": "adminpass1",
        }
        data.update(overrides)
        return client.post("/setup", data=data)

    def test_no_default_user_is_created(self, fresh_app, monkeypatch):
        monkeypatch.setenv("RUNCOACH_USERNAME", "athlete")
        monkeypatch.setenv("RUNCOACH_PASSWORD", "runcoach123")
        assert fresh_app.config["db"].count_users() == 0

    def test_token_is_generated_and_logged(self, tmp_path, caplog):
        caplog.set_level("WARNING")
        app = _make_app(tmp_path, seed=False)
        token = self._token(app)
        assert token and token in caplog.text

    def test_pages_redirect_to_setup(self, fresh_app):
        client = fresh_app.test_client()
        for path in ("/", "/login", "/register"):
            resp = client.get(path)
            assert resp.status_code == 302 and resp.headers["Location"].endswith("/setup")

    def test_status_and_api_while_not_set_up(self, fresh_app):
        client = fresh_app.test_client()
        assert client.get("/status").status_code == 200
        resp = client.post("/api/v1/auth/login", json={"username": "x", "password": "y"})
        assert resp.status_code == 503 and resp.get_json()["code"] == "setup_required"
        info = client.get("/api/v1/auth/server-info").get_json()
        assert info["setup_required"] is True

    def test_wrong_token_is_rejected(self, fresh_app):
        client = fresh_app.test_client()
        resp = self._setup(client, "wrong-token")
        assert resp.status_code == 200
        assert b"setup code isn" in resp.data
        assert fresh_app.config["db"].count_users() == 0

    def test_setup_creates_admin_and_signs_in(self, fresh_app):
        client = fresh_app.test_client()
        db = fresh_app.config["db"]
        resp = self._setup(client, self._token(fresh_app))
        assert resp.status_code == 302
        admin = db.get_user_by_username("admin")
        assert admin["is_admin"] == 1
        assert admin["approval_status"] == "approved"
        assert admin["email"] == "admin@example.com"
        assert verify_password("adminpass1", admin["password_hash"])
        assert _signed_in_user_id(client) == admin["id"]
        # Token is gone and the page no longer exists
        assert self._token(fresh_app) is None
        assert client.get("/setup").status_code == 404
        assert client.get("/").status_code == 200

    def test_setup_validates_fields(self, fresh_app):
        client = fresh_app.test_client()
        token = self._token(fresh_app)
        assert b"valid email" in self._setup(client, token, email="nope").data
        assert b"at least 8" in self._setup(client, token, password="short", confirm_password="short").data
        assert fresh_app.config["db"].count_users() == 0

    def test_setup_with_mail_sends_verification(self, tmp_path):
        app = _make_app(tmp_path, mail=True, seed=False)
        client = app.test_client()
        resp = self._setup(client, self._token(app))
        assert resp.headers["Location"].endswith("/account/email/verify")
        mailer = app.config["mailer"]
        code = mailer.last_code("admin@example.com")
        resp = client.post("/account/email/verify", data={"code": code})
        assert app.config["db"].get_user_by_username("admin")["email_verified_at"]


# ---------------------------------------------------------------------------
# Registration and approval
# ---------------------------------------------------------------------------

def _register(client, username="newbie", email="newbie@example.com", password="newbiepass1"):
    return client.post("/register", data={
        "username": username, "email": email,
        "password": password, "confirm_password": password,
    })


class TestRegistrationWithoutMail:
    def test_registration_is_pending(self, app_no_mail):
        client = app_no_mail.test_client()
        resp = _register(client)
        assert resp.headers["Location"].endswith("/register/pending")
        user = app_no_mail.config["db"].get_user_by_username("newbie")
        assert user["approval_status"] == "pending"
        assert user["email"] == "newbie@example.com"
        assert _signed_in_user_id(client) is None

    def test_pending_user_cannot_sign_in(self, app_no_mail):
        client = app_no_mail.test_client()
        _register(client)
        resp = _login(client, "newbie", "newbiepass1")
        assert resp.status_code == 200
        assert b"waiting for an administrator" in resp.data
        assert _signed_in_user_id(client) is None

    def test_email_is_required(self, app_no_mail):
        resp = _register(app_no_mail.test_client(), email="")
        assert b"Email is required" in resp.data
        assert app_no_mail.config["db"].get_user_by_username("newbie") is None

    def test_duplicate_email_is_rejected(self, app_no_mail):
        resp = _register(app_no_mail.test_client(), email=ADMIN_EMAIL.upper())
        assert b"already exists" in resp.data


class TestRegistrationWithMail:
    def test_verify_then_wait_for_approval(self, app, db, mailer):
        client = app.test_client()
        resp = _register(client)
        assert resp.headers["Location"].endswith("/register/verify")
        code = mailer.last_code("newbie@example.com")
        resp = client.post("/register/verify", data={"code": code})
        assert resp.headers["Location"].endswith("/register/pending")
        user = db.get_user_by_username("newbie")
        assert user["email_verified_at"] and user["approval_status"] == "pending"
        # Admin was told
        assert any(m["to"] == ADMIN_EMAIL and "waiting for approval" in m["subject"] for m in mailer.sent)

    def test_unverified_user_is_sent_to_verify_on_login(self, app, mailer):
        client = app.test_client()
        _register(client)
        other = app.test_client()
        resp = _login(other, "newbie", "newbiepass1")
        assert resp.headers["Location"].endswith("/register/verify")

    def test_wrong_code(self, app, db):
        client = app.test_client()
        _register(client)
        resp = client.post("/register/verify", data={"code": "not-it"})
        assert b"isn" in resp.data and b"right" in resp.data
        assert not db.get_user_by_username("newbie")["email_verified_at"]

    def test_auto_approve(self, app, db, mailer):
        db.set_site_setting("registration_auto_approve", "1")
        client = app.test_client()
        _register(client)
        resp = client.post("/register/verify", data={"code": mailer.last_code("newbie@example.com")})
        assert resp.headers["Location"].endswith("/")
        user = db.get_user_by_username("newbie")
        assert user["approval_status"] == "approved"
        assert _signed_in_user_id(client) == user["id"]

    def test_auto_approve_is_ignored_without_mail(self, app_no_mail):
        db = app_no_mail.config["db"]
        db.set_site_setting("registration_auto_approve", "1")
        _register(app_no_mail.test_client())
        assert db.get_user_by_username("newbie")["approval_status"] == "pending"

    def test_resend(self, app, mailer):
        client = app.test_client()
        _register(client)
        before = len(mailer.sent)
        client.post("/register/resend")
        assert len(mailer.sent) == before + 1


@pytest.fixture
def admin_client(app):
    client = app.test_client()
    _login(client, "athlete", ADMIN_PASSWORD)
    assert _signed_in_user_id(client)
    return client


class TestAdminApproval:
    def test_approve(self, app, db, mailer, admin_client):
        uid = _add_user(db, status="pending")
        resp = admin_client.get("/admin/users")
        assert b"Waiting for approval" in resp.data
        admin_client.post(f"/admin/users/{uid}/approve")
        assert db.get_user_by_id(uid)["approval_status"] == "approved"
        assert any(m["to"] == "runner@example.com" for m in mailer.sent)
        assert _login(app.test_client(), "runner", "runnerpass1").status_code == 302

    def test_reject_deletes_pending_account(self, db, admin_client):
        uid = _add_user(db, status="pending")
        admin_client.post(f"/admin/users/{uid}/reject")
        assert db.get_user_by_id(uid) is None

    def test_reject_ignores_approved_accounts(self, db, admin_client):
        uid = _add_user(db)
        admin_client.post(f"/admin/users/{uid}/reject")
        assert db.get_user_by_id(uid) is not None

    def test_non_admin_cannot_approve(self, app, db):
        uid = _add_user(db, status="pending")
        _add_user(db, username="plain", email="plain@example.com")
        client = app.test_client()
        _login(client, "plain", "runnerpass1")
        client.post(f"/admin/users/{uid}/approve")
        assert db.get_user_by_id(uid)["approval_status"] == "pending"

    def test_auto_approve_setting(self, db, admin_client):
        admin_client.post("/admin/settings", data={"section": "registration",
                                                   "registration_auto_approve": "on"})
        assert db.get_site_setting("registration_auto_approve") == "1"
        # Saving the LLM card doesn't touch it
        admin_client.post("/admin/settings", data={"llm_daily_limit_default": "5"})
        assert db.get_site_setting("registration_auto_approve") == "1"
        admin_client.post("/admin/settings", data={"section": "registration"})
        assert db.get_site_setting("registration_auto_approve") == "0"

    def test_mark_email_verified(self, db, admin_client):
        uid = _add_user(db, verified=False)
        admin_client.post(f"/admin/users/{uid}/verify-email")
        assert db.get_user_by_id(uid)["email_verified_at"]


# ---------------------------------------------------------------------------
# Signed-in account requirements
# ---------------------------------------------------------------------------

class TestAccountGates:
    def test_user_without_email_must_add_one(self, app, db):
        _add_user(db, email=None)
        client = app.test_client()
        _login(client, "runner", "runnerpass1")
        resp = client.get("/")
        assert resp.headers["Location"].endswith("/account/email")
        client.post("/account/email", data={"email": "runner@example.com"})
        user = db.get_user_by_username("runner")
        assert user["email"] == "runner@example.com" and not user["email_verified_at"]
        assert client.get("/").status_code == 200

    def test_without_mail_email_is_saved_directly(self, app_no_mail):
        db = app_no_mail.config["db"]
        _add_user(db, email=None)
        client = app_no_mail.test_client()
        _login(client, "runner", "runnerpass1")
        resp = client.post("/account/email", data={"email": "runner@example.com"})
        assert resp.headers["Location"].endswith("/")
        assert db.get_user_by_username("runner")["email"] == "runner@example.com"

    def test_change_email_keeps_old_until_verified(self, app, db, mailer, admin_client):
        admin_client.post("/account/email", data={"email": "new@example.com"})
        assert db.get_user_by_username("athlete")["email"] == ADMIN_EMAIL
        assert b"new@example.com" in admin_client.get("/account").data
        admin_client.post("/account/email/verify", data={"code": mailer.last_code("new@example.com")})
        user = db.get_user_by_username("athlete")
        assert user["email"] == "new@example.com" and user["email_verified_at"]

    def test_change_email_to_taken_address(self, db, admin_client):
        _add_user(db)
        resp = admin_client.post("/account/email", data={"email": "runner@example.com"})
        assert b"already exists" in resp.data

    def test_account_page(self, admin_client):
        resp = admin_client.get("/account")
        assert resp.status_code == 200
        assert ADMIN_EMAIL.encode() in resp.data and b"verified" in resp.data


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------

class TestChangePassword:
    def test_change_password_signs_out_other_sessions(self, app, db, admin_client):
        other = app.test_client()
        _login(other, "athlete", ADMIN_PASSWORD)
        assert other.get("/").status_code == 200

        resp = admin_client.post("/account/password", data={
            "current_password": ADMIN_PASSWORD, "password": "brandnewpass",
            "confirm_password": "brandnewpass",
        })
        assert resp.status_code == 302
        assert verify_password("brandnewpass", db.get_user_by_username("athlete")["password_hash"])
        # This session survives, the other doesn't
        assert admin_client.get("/").status_code == 200
        assert other.get("/").headers["Location"].startswith("/login")

    def test_wrong_current_password(self, db, admin_client):
        resp = admin_client.post("/account/password", data={
            "current_password": "wrong", "password": "brandnewpass",
            "confirm_password": "brandnewpass",
        })
        assert b"current password isn" in resp.data
        assert verify_password(ADMIN_PASSWORD, db.get_user_by_username("athlete")["password_hash"])

    def test_change_password_invalidates_api_tokens(self, app, db, admin_client):
        user = db.get_user_by_username("athlete")
        token = create_access_token(user["id"], SECRET, user["token_version"])
        headers = {"Authorization": f"Bearer {token}"}
        assert app.test_client().get("/api/v1/account", headers=headers).status_code == 200
        admin_client.post("/account/password", data={
            "current_password": ADMIN_PASSWORD, "password": "brandnewpass",
            "confirm_password": "brandnewpass",
        })
        assert app.test_client().get("/api/v1/account", headers=headers).status_code == 401


class TestTemporaryPassword:
    def test_temp_password_forces_change(self, app, db, admin_client):
        uid = _add_user(db)
        resp = admin_client.post(f"/admin/users/{uid}/temporary-password")
        assert resp.status_code == 200
        assert resp.headers["Cache-Control"] == "no-store"
        page = resp.data.decode()
        temp = page.split('id="temporary-password-value"')[1].split(">")[1].split("<")[0]
        # Shown in the page, never put in the session cookie
        assert temp not in resp.headers.get("Set-Cookie", "")
        with admin_client.session_transaction() as sess:
            assert temp not in str(dict(sess))
        user = db.get_user_by_id(uid)
        assert user["must_change_password"] == 1
        assert not verify_password("runnerpass1", user["password_hash"])

        client = app.test_client()
        _login(client, "runner", temp)
        assert client.get("/").headers["Location"].endswith("/account/password")
        client.post("/account/password", data={
            "current_password": temp, "password": "myownpass1", "confirm_password": "myownpass1",
        })
        assert db.get_user_by_id(uid)["must_change_password"] == 0
        assert client.get("/").status_code == 200

    def test_cannot_temp_password_self(self, db, admin_client):
        uid = db.get_user_by_username("athlete")["id"]
        admin_client.post(f"/admin/users/{uid}/temporary-password")
        assert db.get_user_by_id(uid)["must_change_password"] == 0


class TestPasswordReset:
    def _request(self, client, identifier):
        return client.post("/forgot-password", data={"identifier": identifier})

    def _reset(self, client, identifier, code, password="resetpass1"):
        return client.post("/reset-password", data={
            "identifier": identifier, "code": code,
            "password": password, "confirm_password": password,
        })

    def test_reset_with_code(self, app, db, mailer):
        uid = _add_user(db)
        other = app.test_client()
        _login(other, "runner", "runnerpass1")

        client = app.test_client()
        resp = self._request(client, "runner@example.com")
        assert resp.headers["Location"].endswith("/reset-password")
        code = mailer.last_code("runner@example.com")
        resp = self._reset(client, "runner@example.com", code)
        assert resp.headers["Location"].endswith("/login")
        assert verify_password("resetpass1", db.get_user_by_id(uid)["password_hash"])
        # Signed out elsewhere
        assert other.get("/").headers["Location"].startswith("/login")

    def test_same_response_for_unknown_account(self, app, mailer):
        client = app.test_client()
        known = self._request(client, "athlete")
        unknown = self._request(client, "nobody-here")
        assert known.status_code == unknown.status_code == 302
        follow = client.get("/reset-password")
        assert b"If that account exists" in follow.data
        assert all(m["to"] == ADMIN_EMAIL for m in mailer.sent)

    def test_no_code_for_unverified_email(self, app, db, mailer):
        _add_user(db, verified=False)
        self._request(app.test_client(), "runner")
        assert not mailer.sent

    def test_wrong_code_does_not_reset(self, app, db, mailer):
        uid = _add_user(db)
        client = app.test_client()
        self._request(client, "runner")
        resp = self._reset(client, "runner", "000000" if mailer.last_code() != "000000" else "111111")
        assert resp.status_code == 200
        assert verify_password("runnerpass1", db.get_user_by_id(uid)["password_hash"])

    def test_without_mail_reset_is_unavailable(self, app_no_mail):
        client = app_no_mail.test_client()
        resp = client.get("/forgot-password")
        assert b"Ask an administrator" in resp.data
        assert b"Forgot password?" not in client.get("/login").data

    def test_login_shows_forgot_link_with_mail(self, app):
        assert b"Forgot password?" in app.test_client().get("/login").data

    def test_ip_rate_limit(self, app, monkeypatch):
        monkeypatch.setattr(accounts, "email_request_limiter", accounts.RateLimiter(1, 3600))
        client = app.test_client()
        self._request(client, "athlete")
        resp = self._request(client, "athlete")
        assert b"Too many requests" in resp.data


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

def _api_login(client, username="athlete", password=ADMIN_PASSWORD):
    return client.post("/api/v1/auth/login", json={"username": username, "password": password})


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


class TestApi:
    def test_server_info(self, app, app_no_mail):
        assert app.test_client().get("/api/v1/auth/server-info").get_json() == {
            "setup_required": False, "password_reset_available": True,
        }
        assert app_no_mail.test_client().get("/api/v1/auth/server-info").get_json()[
            "password_reset_available"] is False

    def test_login_returns_account_state(self, app):
        data = _api_login(app.test_client()).get_json()
        assert data["email"] == ADMIN_EMAIL
        assert data["email_verified"] is True
        assert data["must_change_password"] is False

    def test_login_with_email(self, app):
        assert _api_login(app.test_client(), username=ADMIN_EMAIL).status_code == 200

    def test_login_pending(self, app_no_mail):
        db = app_no_mail.config["db"]
        _add_user(db, status="pending", verified=False)
        resp = _api_login(app_no_mail.test_client(), "runner", "runnerpass1")
        assert resp.status_code == 403 and resp.get_json()["code"] == "pending_approval"

    def test_login_email_not_verified(self, app, db):
        _add_user(db, status="pending", verified=False)
        resp = _api_login(app.test_client(), "runner", "runnerpass1")
        assert resp.status_code == 403 and resp.get_json()["code"] == "email_not_verified"

    def test_pending_user_token_is_rejected(self, app, db):
        uid = _add_user(db, status="pending")
        token = create_access_token(uid, SECRET)
        assert app.test_client().get("/api/v1/account", headers=_bearer(token)).status_code == 403

    def test_change_password(self, app, db):
        client = app.test_client()
        tokens = _api_login(client).get_json()
        resp = client.post("/api/v1/auth/change-password", headers=_bearer(tokens["access_token"]),
                           json={"current_password": ADMIN_PASSWORD, "new_password": "apinewpass1"})
        assert resp.status_code == 200
        new = resp.get_json()
        # Old tokens stop working, new ones work
        assert client.get("/api/v1/account", headers=_bearer(tokens["access_token"])).status_code == 401
        assert client.post("/api/v1/auth/refresh",
                           json={"refresh_token": tokens["refresh_token"]}).status_code == 401
        assert client.get("/api/v1/account", headers=_bearer(new["access_token"])).status_code == 200
        assert client.post("/api/v1/auth/refresh",
                           json={"refresh_token": new["refresh_token"]}).status_code == 200

    def test_change_password_wrong_current(self, app):
        client = app.test_client()
        token = _api_login(client).get_json()["access_token"]
        resp = client.post("/api/v1/auth/change-password", headers=_bearer(token),
                           json={"current_password": "nope", "new_password": "apinewpass1"})
        assert resp.status_code == 400 and resp.get_json()["code"] == "wrong_password"

    def test_forgot_and_reset(self, app, db, mailer):
        client = app.test_client()
        resp = client.post("/api/v1/auth/forgot-password", json={"identifier": "athlete"})
        assert resp.status_code == 200
        code = mailer.last_code(ADMIN_EMAIL)
        resp = client.post("/api/v1/auth/reset-password", json={
            "identifier": "athlete", "code": code, "new_password": "resetbyapi1"})
        assert resp.status_code == 200
        assert _api_login(client, password="resetbyapi1").status_code == 200

    def test_reset_bad_code(self, app, mailer):
        client = app.test_client()
        client.post("/api/v1/auth/forgot-password", json={"identifier": "athlete"})
        wrong = "000000" if mailer.last_code() != "000000" else "111111"
        resp = client.post("/api/v1/auth/reset-password", json={
            "identifier": "athlete", "code": wrong, "new_password": "resetbyapi1"})
        assert resp.status_code == 400 and resp.get_json()["code"] == "invalid_code"

    def test_forgot_unknown_account_same_response(self, app, mailer):
        resp = app.test_client().post("/api/v1/auth/forgot-password", json={"identifier": "ghost"})
        assert resp.status_code == 200 and not mailer.sent

    def test_forgot_without_mail(self, app_no_mail):
        resp = app_no_mail.test_client().post("/api/v1/auth/forgot-password", json={"identifier": "athlete"})
        assert resp.status_code == 400 and resp.get_json()["code"] == "reset_unavailable"

    def test_set_and_verify_email(self, app, db, mailer):
        uid = _add_user(db, email=None)
        client = app.test_client()
        token = _api_login(client, "runner", "runnerpass1").get_json()["access_token"]
        resp = client.put("/api/v1/account/email", headers=_bearer(token),
                          json={"email": "Runner@Example.com"})
        assert resp.get_json() == {"verification_sent": True}
        assert db.get_user_by_id(uid)["email"] == "runner@example.com"
        resp = client.post("/api/v1/account/email/verify", headers=_bearer(token),
                           json={"code": mailer.last_code("runner@example.com")})
        assert resp.status_code == 200 and resp.get_json()["email_verified"] is True

    def test_set_email_invalid(self, app):
        client = app.test_client()
        token = _api_login(client).get_json()["access_token"]
        resp = client.put("/api/v1/account/email", headers=_bearer(token), json={"email": "nope"})
        assert resp.status_code == 400 and resp.get_json()["code"] == "invalid_email"

    def test_old_tokens_without_version_still_work(self, app, db):
        """Tokens issued before this change have no "tv" claim."""
        import jwt
        uid = db.get_user_by_username("athlete")["id"]
        token = jwt.encode({"user_id": uid, "type": "access",
                            "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
                           SECRET, algorithm="HS256")
        assert app.test_client().get("/api/v1/account", headers=_bearer(token)).status_code == 200


# ---------------------------------------------------------------------------
# Review fixes: usernames, email claims, sign-in limits, config
# ---------------------------------------------------------------------------

class TestUsernamesCannotLookLikeEmails:
    def test_register_rejects_at(self, app_no_mail):
        resp = _register(app_no_mail.test_client(), username=ADMIN_EMAIL)
        assert b"can&#39;t contain @" in resp.data
        assert app_no_mail.config["db"].get_user_by_username(ADMIN_EMAIL) is None

    def test_setup_rejects_at(self, tmp_path):
        app = _make_app(tmp_path, mail=False, seed=False)
        token = app.config["db"].get_site_setting(accounts.SITE_SETTING_SETUP_TOKEN)
        resp = app.test_client().post("/setup", data={
            "setup_token": token, "username": "a@b.com", "email": "admin@example.com",
            "password": "adminpass1", "confirm_password": "adminpass1",
        })
        assert b"can&#39;t contain @" in resp.data
        assert app.config["db"].count_users() == 0

    def test_profile_rename_rejects_at(self, app, db):
        _add_user(db)
        client = app.test_client()
        _login(client, "runner", "runnerpass1")
        client.post("/athlete-profile", data={"username": ADMIN_EMAIL, "display_name": ""})
        assert db.get_user_by_username(ADMIN_EMAIL) is None
        assert db.get_user_by_username("runner") is not None

    def test_api_profile_rename_rejects_at(self, app, db):
        _add_user(db)
        client = app.test_client()
        token = _api_login(client, "runner", "runnerpass1").get_json()["access_token"]
        resp = client.put("/api/v1/athlete/profile", headers=_bearer(token),
                          json={"username": ADMIN_EMAIL})
        assert resp.status_code == 400
        assert db.get_user_by_username(ADMIN_EMAIL) is None

    def test_legacy_at_username_can_keep_its_name(self, app, db):
        uid = db.create_user("old@name", hash_password("oldnamepass1"), email="old@example.com")
        client = app.test_client()
        token = _api_login(client, "old@name", "oldnamepass1").get_json()["access_token"]
        resp = client.put("/api/v1/athlete/profile", headers=_bearer(token),
                          json={"username": "old@name", "display_name": "Old"})
        assert resp.status_code == 200
        assert db.get_user_by_id(uid)["display_name"] == "Old"


class TestUnverifiedEmailClaims:
    def test_unverified_claim_does_not_block_registration(self, app, db, mailer):
        _add_user(db, username="squatter", email="owner@example.com", verified=False,
                  status="pending")
        client = app.test_client()
        resp = _register(client, username="owner", email="owner@example.com")
        assert resp.headers["Location"].endswith("/register/verify")
        client.post("/register/verify", data={"code": mailer.last_code("owner@example.com")})
        assert db.get_user_by_username("owner")["email_verified_at"]
        assert db.get_user_by_username("squatter")["email"] is None

    def test_unverified_claim_does_not_block_adding_email(self, app, db, mailer, admin_client):
        _add_user(db, username="squatter", email="mine@example.com", verified=False)
        resp = admin_client.post("/account/email", data={"email": "mine@example.com"})
        assert resp.headers["Location"].endswith("/account/email/verify")
        admin_client.post("/account/email/verify", data={"code": mailer.last_code("mine@example.com")})
        assert db.get_user_by_username("athlete")["email"] == "mine@example.com"
        assert db.get_user_by_username("squatter")["email"] is None

    def test_api_unverified_claim_does_not_block(self, app, db, mailer):
        _add_user(db, username="squatter", email="mine@example.com", verified=False)
        client = app.test_client()
        token = _api_login(client).get_json()["access_token"]
        resp = client.put("/api/v1/account/email", headers=_bearer(token),
                          json={"email": "mine@example.com"})
        assert resp.get_json() == {"verification_sent": True}
        resp = client.post("/api/v1/account/email/verify", headers=_bearer(token),
                           json={"code": mailer.last_code("mine@example.com")})
        assert resp.status_code == 200 and resp.get_json()["email"] == "mine@example.com"

    def test_admin_cannot_verify_address_another_account_verified(self, db, admin_client):
        uid = _add_user(db, username="claimer", email=ADMIN_EMAIL, verified=False)
        resp = admin_client.post(f"/admin/users/{uid}/verify-email", follow_redirects=True)
        assert b"already verified" in resp.data
        assert not db.get_user_by_id(uid)["email_verified_at"]


class TestLoginRateLimits:
    def test_web_login_limited_per_ip(self, app, monkeypatch):
        monkeypatch.setattr(accounts, "login_failure_ip_limiter", accounts.RateLimiter(2, 900))
        client = app.test_client()
        _login(client, "athlete", "wrong-one")
        _login(client, "athlete", "wrong-two")
        # Even the right password is refused while limited
        resp = _login(client, "athlete", ADMIN_PASSWORD)
        assert b"Too many failed sign-in attempts" in resp.data
        assert _signed_in_user_id(client) is None

    def test_account_limit_is_shared_by_username_and_email(self, app, monkeypatch):
        monkeypatch.setattr(accounts, "login_failure_account_limiter", accounts.RateLimiter(2, 900))
        client = app.test_client()
        _api_login(client, "athlete", "wrong-one")
        _api_login(client, ADMIN_EMAIL, "wrong-two")
        resp = _api_login(client, "athlete", ADMIN_PASSWORD)
        assert resp.status_code == 429 and resp.get_json()["code"] == "rate_limited"

    def test_successful_logins_are_not_counted(self, app, monkeypatch):
        monkeypatch.setattr(accounts, "login_failure_ip_limiter", accounts.RateLimiter(2, 900))
        client = app.test_client()
        for _ in range(4):
            assert _api_login(client).status_code == 200


class TestApiPasswordChangeRequired:
    def _temp_login(self, app, db):
        uid = _add_user(db)
        db.set_user_password(uid, hash_password("temporary1"), must_change=True)
        client = app.test_client()
        resp = _api_login(client, "runner", "temporary1")
        assert resp.get_json()["must_change_password"] is True
        return client, resp.get_json()["access_token"]

    def test_other_endpoints_refused(self, app, db):
        client, token = self._temp_login(app, db)
        resp = client.get("/api/v1/runs", headers=_bearer(token))
        assert resp.status_code == 403 and resp.get_json()["code"] == "password_change_required"
        assert client.get("/api/v1/account", headers=_bearer(token)).status_code == 200

    def test_change_password_lifts_it(self, app, db):
        client, token = self._temp_login(app, db)
        resp = client.post("/api/v1/auth/change-password", headers=_bearer(token),
                           json={"current_password": "temporary1", "new_password": "myownpass1"})
        assert resp.status_code == 200
        new = resp.get_json()["access_token"]
        assert client.get("/api/v1/runs", headers=_bearer(new)).status_code == 200


class TestConfigHardening:
    @pytest.mark.parametrize("value", ["tls", "true", "STARTTLS-ish"])
    def test_unknown_smtp_security_refuses_to_start(self, monkeypatch, value):
        monkeypatch.setenv("SMTP_SECURITY", value)
        with pytest.raises(ValueError, match="SMTP_SECURITY"):
            Config.from_env()

    @pytest.mark.parametrize("value", ["starttls", "SSL", " none "])
    def test_known_smtp_security(self, monkeypatch, value):
        monkeypatch.setenv("SMTP_SECURITY", value)
        assert Config.from_env().smtp_security == value.strip().lower()

    def test_mailer_never_sends_with_unknown_security(self, monkeypatch, caplog):
        import smtplib
        from runcoach.mailer import Mailer
        cfg = Config(smtp_host="mail.example.com", smtp_from="rc@example.com",
                     smtp_security="tls")
        monkeypatch.setattr(smtplib, "SMTP", lambda *a, **k: pytest.fail("connected"))
        Mailer(cfg)._send_now("a@example.com", "Subject", "Body")
        assert "unknown SMTP security" in caplog.text

    def _seen_ip(self, tmp_path, hops):
        config = Config(data_dir=tmp_path / "data", secret_key=SECRET, sync_interval_hours=0,
                        trusted_proxy_hops=hops)
        app = create_app(config)
        app.config["scheduler"].stop()
        seed_admin(app.config["db"])  # otherwise every request goes to /setup
        seen = []

        @app.route("/_ip")
        def _ip():
            from flask import request
            seen.append(request.remote_addr)
            return ""

        app.test_client().get("/_ip", headers={"X-Forwarded-For": "6.6.6.6"},
                              environ_base={"REMOTE_ADDR": "10.0.0.1"})
        return seen[0]

    def test_forwarded_for_ignored_without_trusted_proxy(self, tmp_path):
        assert self._seen_ip(tmp_path, 0) == "10.0.0.1"

    def test_forwarded_for_used_behind_trusted_proxy(self, tmp_path):
        assert self._seen_ip(tmp_path, 1) == "6.6.6.6"
