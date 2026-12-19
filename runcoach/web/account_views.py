"""Web UI for accounts (issue #86): first-run setup, sign in/out,
registration with email verification and admin approval, password change
and reset, email management, and the admin actions that go with them.

Routes live on the main blueprint so endpoint names stay ``main.*``.
"""

from __future__ import annotations

import hmac
import logging
from functools import wraps

from flask import (
    abort,
    current_app,
    flash,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from runcoach import accounts
from runcoach.accounts import (
    PURPOSE_RESET_PASSWORD,
    PURPOSE_VERIFY_EMAIL,
    CodeResult,
    LoginBlock,
)
from runcoach.auth import hash_password, verify_password
from runcoach.mailer import Mailer
from runcoach.web.routes import (
    _admin_required,
    _current_user_id,
    _db,
    _login_required,
    _session_user,
    bp,
)

log = logging.getLogger(__name__)

# Endpoints that work before the first admin exists.
_SETUP_EXEMPT_ENDPOINTS = {
    "main.setup",
    "main.status",
    "main.offline",
    "main.privacy",
    "static",
    "api.server_info",
}

_GENERIC_RESET_MESSAGE = (
    "If that account exists and has a verified email address, we've sent it a "
    "reset code. It expires in 15 minutes."
)
_TOO_MANY_REQUESTS = "Too many requests. Please wait a while and try again."


def _mailer() -> Mailer:
    return current_app.config["mailer"]


def _secret() -> str:
    return current_app.config["SECRET_KEY"]


def _client_ip() -> str:
    return request.remote_addr or "unknown"


def _sign_in(user: dict) -> None:
    session.clear()
    session["user_id"] = user["id"]
    session["tv"] = user.get("token_version", 0)
    session.permanent = False


def _safe_next(next_url: str | None) -> str:
    """Only allow relative paths (guards against open redirects)."""
    if not next_url or not next_url.startswith("/") or next_url.startswith("//"):
        return url_for("main.index")
    return next_url


def _session_required(f):
    """Signed in, but don't force the account-setup pages (used by those pages)."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if _session_user() is None:
            return redirect(url_for("main.login", next=request.path))
        return f(*args, **kwargs)
    return decorated


# ---------------------------------------------------------------------------
# First-run setup
# ---------------------------------------------------------------------------

@bp.before_app_request
def _require_setup():
    """Until the first admin exists, send every page to /setup."""
    app = current_app
    if app.config.get("SETUP_COMPLETE"):
        return None
    if _db().count_users() > 0:
        app.config["SETUP_COMPLETE"] = True
        return None
    if request.endpoint is None or request.endpoint in _SETUP_EXEMPT_ENDPOINTS:
        return None
    if request.path.startswith("/api/"):
        return jsonify({
            "error": "This server hasn't been set up yet. Finish setup in a web browser.",
            "code": "setup_required",
        }), 503
    return redirect(url_for("main.setup"))


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    """Create the first admin. Only exists while there are no users, and needs
    the one-time token printed in the server log."""
    db = _db()
    expected_token = accounts.get_or_create_setup_token(db)
    if expected_token is None:
        abort(404)

    form: dict = {}
    if request.method == "POST":
        form = {
            "username": request.form.get("username", "").strip(),
            "email": accounts.normalize_email(request.form.get("email", "")),
        }
        token = request.form.get("setup_token", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        error = None
        if not hmac.compare_digest(token.encode(), expected_token.encode()):
            error = "That setup code isn't right. Copy it from the server log."
        elif (error := accounts.username_error(form["username"])) is not None:
            pass
        else:
            error = accounts.email_error(form["email"]) or accounts.password_error(password, confirm)
        if error:
            flash(error)
        else:
            user_id = db.create_user(
                form["username"], hash_password(password), email=form["email"]
            )
            db.set_user_admin(user_id, True)
            db.delete_site_setting(accounts.SITE_SETTING_SETUP_TOKEN)
            current_app.config["SETUP_COMPLETE"] = True
            log.info("Setup complete: created admin user %r", form["username"])
            user = db.get_user_by_id(user_id)
            _sign_in(user)
            if _mailer().enabled and accounts.send_verification_code(
                db, _mailer(), _secret(), user, form["email"], _client_ip()
            ):
                flash("Welcome! We've sent a code to verify your email address.", "info")
                return redirect(url_for("main.account_email_verify"))
            flash("Welcome to RunCoach! Your admin account is ready.", "info")
            return redirect(url_for("main.index"))
    return render_template("setup.html", form=form)


# ---------------------------------------------------------------------------
# Sign in / out
# ---------------------------------------------------------------------------

@bp.route("/login", methods=["GET", "POST"])
def login():
    """Session login for the web UI."""
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        db = _db()
        user = accounts.find_user_by_login(db, username)
        if accounts.login_limited(_client_ip(), user, username):
            flash(accounts.LOGIN_RATE_LIMITED_MESSAGE)
        elif user and verify_password(password, user["password_hash"]):
            block = accounts.login_block(user, _mailer())
            if block is LoginBlock.EMAIL_NOT_VERIFIED:
                session.clear()
                session["pending_user_id"] = user["id"]
                flash(accounts.LOGIN_BLOCK_MESSAGES[block])
                return redirect(url_for("main.register_verify"))
            if block is not None:
                flash(accounts.LOGIN_BLOCK_MESSAGES[block])
            else:
                _sign_in(user)
                db.update_last_login(user["id"])
                return redirect(_safe_next(request.form.get("next")))
        else:
            accounts.record_login_failure(_client_ip(), user, username)
            flash("Incorrect username or password.")
    next_url = request.args.get("next", "")
    return render_template(
        "login.html", next=next_url, password_reset_available=_mailer().enabled
    )


@bp.route("/logout", methods=["POST"])
def logout():
    """Clear session and redirect to login."""
    session.clear()
    return redirect(url_for("main.login"))


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

@bp.route("/register", methods=["GET", "POST"])
def register():
    """Self-registration. New accounts wait for an admin's approval unless
    auto-approval is on; with email set up they verify their address first."""
    db = _db()
    form: dict = {}
    if request.method == "POST":
        form = {
            "username": request.form.get("username", "").strip(),
            "email": accounts.normalize_email(request.form.get("email", "")),
        }
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        error = accounts.username_error(form["username"])
        if error is not None:
            pass
        elif db.get_user_by_username(form["username"]):
            error = "Username already taken."
        else:
            error = accounts.email_error(form["email"])
            if error is None and db.get_user_by_verified_email(form["email"]):
                error = "An account with that email address already exists."
            if error is None:
                error = accounts.password_error(password, confirm)
        if error:
            flash(error)
        else:
            user_id = db.create_user(
                form["username"], hash_password(password),
                email=form["email"], approval_status=accounts.PENDING,
            )
            user = db.get_user_by_id(user_id)
            if _mailer().enabled:
                accounts.send_verification_code(
                    db, _mailer(), _secret(), user, form["email"], _client_ip()
                )
                session.clear()
                session["pending_user_id"] = user_id
                return redirect(url_for("main.register_verify"))
            # No email on this server: nothing to verify; an admin approves.
            return redirect(url_for("main.register_pending"))
    return render_template(
        "register.html", form=form,
        auto_approve=accounts.auto_approve_enabled(db, _mailer()),
        mail_enabled=_mailer().enabled,
    )


def _pending_registration() -> dict | None:
    """The unverified, pending account this browser is registering, if any."""
    user_id = session.get("pending_user_id")
    if not user_id:
        return None
    user = _db().get_user_by_id(user_id)
    if (
        not user
        or user.get("approval_status") != accounts.PENDING
        or user.get("email_verified_at")
        or not user.get("email")
    ):
        session.pop("pending_user_id", None)
        return None
    return user


@bp.route("/register/verify", methods=["GET", "POST"])
def register_verify():
    user = _pending_registration()
    if user is None or not _mailer().enabled:
        return redirect(url_for("main.login"))
    if request.method == "POST":
        if not accounts.code_attempt_limiter.allow(_client_ip()):
            flash(_TOO_MANY_REQUESTS)
        else:
            result, _row = accounts.check_code(
                _db(), _secret(), user["id"], PURPOSE_VERIFY_EMAIL,
                request.form.get("code", ""),
            )
            if result is CodeResult.OK:
                user = accounts.complete_email_verification(_db(), _mailer(), user, user["email"])
                session.pop("pending_user_id", None)
                if user.get("approval_status") == accounts.APPROVED:
                    _sign_in(user)
                    flash("Email verified. Your account is ready.", "info")
                    return redirect(url_for("main.index"))
                return redirect(url_for("main.register_pending"))
            flash(accounts.CODE_RESULT_MESSAGES[result])
    return render_template("register_verify.html", email=user["email"])


@bp.route("/register/resend", methods=["POST"])
def register_resend():
    user = _pending_registration()
    if user is None or not _mailer().enabled:
        return redirect(url_for("main.login"))
    if not accounts.email_request_limiter.allow(_client_ip()) or not accounts.send_verification_code(
        _db(), _mailer(), _secret(), user, user["email"], _client_ip()
    ):
        flash(_TOO_MANY_REQUESTS)
    else:
        flash("We've sent you a new code.", "info")
    return redirect(url_for("main.register_verify"))


@bp.route("/register/pending")
def register_pending():
    return render_template("register_pending.html", mail_enabled=_mailer().enabled)


# ---------------------------------------------------------------------------
# Forgotten password
# ---------------------------------------------------------------------------

@bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if not _mailer().enabled:
        return render_template("forgot_password.html", mail_enabled=False)
    if request.method == "POST":
        identifier = request.form.get("identifier", "").strip()
        if not accounts.email_request_limiter.allow(_client_ip()):
            flash(_TOO_MANY_REQUESTS)
            return render_template("forgot_password.html", mail_enabled=True)
        user = accounts.find_user_by_login(_db(), identifier)
        if user is not None:
            accounts.send_password_reset_code(_db(), _mailer(), _secret(), user, _client_ip())
        session["reset_identifier"] = identifier
        flash(_GENERIC_RESET_MESSAGE, "info")
        return redirect(url_for("main.reset_password"))
    return render_template("forgot_password.html", mail_enabled=True)


@bp.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    if not _mailer().enabled:
        return redirect(url_for("main.forgot_password"))
    identifier = session.get("reset_identifier", "")
    if request.method == "POST":
        identifier = request.form.get("identifier", "").strip()
        code = request.form.get("code", "")
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        error = accounts.password_error(password, confirm)
        if error:
            flash(error)
        elif not accounts.code_attempt_limiter.allow(_client_ip()):
            flash(_TOO_MANY_REQUESTS)
        else:
            user = accounts.find_user_by_login(_db(), identifier)
            result = CodeResult.INVALID
            if user is not None:
                result, _row = accounts.check_code(
                    _db(), _secret(), user["id"], PURPOSE_RESET_PASSWORD, code
                )
            if result is CodeResult.OK:
                accounts.set_password(_db(), user["id"], password)
                session.clear()
                flash("Your password has been changed. Sign in with your new password.", "info")
                return redirect(url_for("main.login"))
            flash(accounts.CODE_RESULT_MESSAGES[result])
    return render_template("reset_password.html", identifier=identifier)


# ---------------------------------------------------------------------------
# Account settings (signed in)
# ---------------------------------------------------------------------------

@bp.route("/account")
@_login_required
def account():
    user = _db().get_user_by_id(_current_user_id())
    pending = _db().get_active_email_code(user["id"], PURPOSE_VERIFY_EMAIL)
    return render_template(
        "account.html",
        user=user,
        mail_enabled=_mailer().enabled,
        pending_email=pending["email"] if pending and pending["email"] != user.get("email") else None,
    )


@bp.route("/account/email", methods=["GET", "POST"])
@_session_required
def account_email():
    db = _db()
    user = db.get_user_by_id(_current_user_id())
    if request.method == "POST":
        email = accounts.normalize_email(request.form.get("email", ""))
        error = accounts.email_error(email)
        other = db.get_user_by_verified_email(email) if error is None else None
        if other is not None and other["id"] != user["id"]:
            error = "An account with that email address already exists."
        if error:
            flash(error)
        elif email == user.get("email") and (user.get("email_verified_at") or not _mailer().enabled):
            flash("That's already your email address.", "info")
            return redirect(url_for("main.account"))
        else:
            if not user.get("email") or not _mailer().enabled:
                # Nothing to keep: save it now (unverified) so the user can
                # carry on even if the verification email is slow to arrive.
                db.set_user_email(user["id"], email, verified=False)
            if not _mailer().enabled:
                flash("Email address saved.", "info")
                return redirect(url_for("main.index"))
            if not accounts.email_request_limiter.allow(_client_ip()) or not accounts.send_verification_code(
                db, _mailer(), _secret(), user, email, _client_ip()
            ):
                flash(_TOO_MANY_REQUESTS)
                return redirect(url_for("main.account"))
            flash(f"We've sent a verification code to {email}.", "info")
            return redirect(url_for("main.account_email_verify"))
    return render_template("account_email.html", user=user, mail_enabled=_mailer().enabled)


@bp.route("/account/email/verify", methods=["GET", "POST"])
@_session_required
def account_email_verify():
    db = _db()
    user = db.get_user_by_id(_current_user_id())
    pending = db.get_active_email_code(user["id"], PURPOSE_VERIFY_EMAIL)
    if not _mailer().enabled or pending is None:
        return redirect(url_for("main.account"))
    if request.method == "POST":
        if not accounts.code_attempt_limiter.allow(_client_ip()):
            flash(_TOO_MANY_REQUESTS)
        else:
            result, row = accounts.check_code(
                db, _secret(), user["id"], PURPOSE_VERIFY_EMAIL, request.form.get("code", "")
            )
            if result is CodeResult.OK:
                other = db.get_user_by_verified_email(row["email"])
                if other is not None and other["id"] != user["id"]:
                    flash("An account with that email address already exists.")
                    return redirect(url_for("main.account_email"))
                accounts.complete_email_verification(db, _mailer(), user, row["email"])
                flash("Email address verified.", "info")
                return redirect(url_for("main.account"))
            flash(accounts.CODE_RESULT_MESSAGES[result])
    return render_template("account_email_verify.html", email=pending["email"])


@bp.route("/account/email/resend", methods=["POST"])
@_session_required
def account_email_resend():
    db = _db()
    user = db.get_user_by_id(_current_user_id())
    pending = db.get_active_email_code(user["id"], PURPOSE_VERIFY_EMAIL)
    email = pending["email"] if pending else user.get("email")
    if not _mailer().enabled or not email:
        return redirect(url_for("main.account"))
    if pending is None and user.get("email_verified_at"):
        flash("Your email address is already verified.", "info")
        return redirect(url_for("main.account"))
    if not accounts.email_request_limiter.allow(_client_ip()) or not accounts.send_verification_code(
        db, _mailer(), _secret(), user, email, _client_ip()
    ):
        flash(_TOO_MANY_REQUESTS)
        return redirect(url_for("main.account"))
    flash(f"We've sent a verification code to {email}.", "info")
    return redirect(url_for("main.account_email_verify"))


@bp.route("/account/password", methods=["GET", "POST"])
@_session_required
def account_password():
    db = _db()
    user = db.get_user_by_id(_current_user_id())
    if request.method == "POST":
        current = request.form.get("current_password", "")
        new = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        if not verify_password(current, user["password_hash"]):
            flash("Your current password isn't right.")
        elif (error := accounts.password_error(new, confirm)) is not None:
            flash(error)
        elif new == current:
            flash("Choose a password different from your current one.")
        else:
            session["tv"] = accounts.set_password(db, user["id"], new)
            flash("Password changed. You've been signed out on your other devices.", "info")
            return redirect(url_for("main.account") if user.get("email") else url_for("main.account_email"))
    return render_template(
        "account_password.html", must_change=bool(user.get("must_change_password"))
    )


# ---------------------------------------------------------------------------
# Admin actions
# ---------------------------------------------------------------------------

def _admin_target(uid: int) -> dict | None:
    user = _db().get_user_by_id(uid)
    if user is None:
        flash("User not found.")
    return user


@bp.route("/admin/users/<int:uid>/approve", methods=["POST"])
@_admin_required
def admin_approve_user(uid):
    user = _admin_target(uid)
    if user is not None and user.get("approval_status") == accounts.PENDING:
        _db().set_user_approval_status(uid, accounts.APPROVED)
        accounts.notify_user_approved(_mailer(), user)
        flash(f"Approved '{user['username']}'.")
    return redirect(url_for("main.admin_users"))


@bp.route("/admin/users/<int:uid>/reject", methods=["POST"])
@_admin_required
def admin_reject_user(uid):
    user = _admin_target(uid)
    if user is not None and user.get("approval_status") == accounts.PENDING:
        _db().delete_user(uid)
        flash(f"Rejected '{user['username']}'; the account has been deleted.")
    return redirect(url_for("main.admin_users"))


@bp.route("/admin/users/<int:uid>/temporary-password", methods=["POST"])
@_admin_required
def admin_temporary_password(uid):
    if uid == _current_user_id():
        flash("Use Account → Change password for your own account.")
        return redirect(url_for("main.admin_users"))
    user = _admin_target(uid)
    if user is None:
        return redirect(url_for("main.admin_users"))
    temp = accounts.generate_temporary_password()
    accounts.set_password(_db(), uid, temp, must_change=True)
    # Shown in this response only: a flash message would put the password in
    # the (signed, not encrypted) session cookie.
    resp = make_response(render_template(
        "admin_temporary_password.html", target=user, temporary_password=temp
    ))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.route("/admin/users/<int:uid>/verify-email", methods=["POST"])
@_admin_required
def admin_verify_email(uid):
    user = _admin_target(uid)
    if user is not None and user.get("email") and not user.get("email_verified_at"):
        holder = _db().get_user_by_verified_email(user["email"])
        if holder is not None and holder["id"] != uid:
            flash(f"Another account has already verified {user['email']}.")
        else:
            _db().set_user_email(uid, user["email"], verified=True)
            flash(f"Marked {user['email']} as verified.")
    return redirect(url_for("main.admin_users"))
