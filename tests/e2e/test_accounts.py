"""E2E tests: first-run setup, registration with verification and approval,
password reset, temporary passwords and the account page (issue #86)."""
from __future__ import annotations

import pytest
from playwright.sync_api import Page

from tests.e2e.conftest import E2E_PASSWORD, E2E_USERNAME

pytestmark = pytest.mark.e2e


def _sign_in(page: Page, base: str, username: str, password: str) -> None:
    page.goto(f"{base}/login")
    page.fill("input[name='username']", username)
    page.fill("input[name='password']", password)
    page.click("form[action='/login'] button[type='submit']")
    page.wait_for_load_state("networkidle")


def _sign_out(page: Page, base: str) -> None:
    page.context.clear_cookies()


def test_first_run_setup(page: Page, fresh_server):
    base, app = fresh_server
    page.goto(f"{base}/")
    assert page.url.endswith("/setup")

    token = app.config["db"].get_site_setting("setup_token")
    page.fill("input[name='setup_token']", token)
    page.fill("input[name='username']", "owner")
    page.fill("input[name='email']", "owner@example.com")
    page.fill("input[name='password']", "ownerpass1")
    page.fill("input[name='confirm_password']", "ownerpass1")
    page.click("button[type='submit']")
    page.wait_for_load_state("networkidle")

    # Fake mail is on, so we're asked to verify the address.
    assert page.url.endswith("/account/email/verify")
    code = app.config["mailer"].last_code("owner@example.com")
    page.fill("input[name='code']", code)
    page.click("form[action='/account/email/verify'] button[type='submit']")
    page.wait_for_url(f"{base}/account")
    assert "verified" in page.content()

    page.goto(f"{base}/setup")
    assert "Not Found" in page.content() or "404" in page.content()


def test_register_verify_and_admin_approval(page: Page, server_url, e2e_app):
    mailer = e2e_app.config["mailer"]
    page.goto(f"{server_url}/register")
    page.fill("input[name='username']", "e2e_newcomer")
    page.fill("input[name='email']", "newcomer@example.com")
    page.fill("input[name='password']", "newcomerpass1")
    page.fill("input[name='confirm_password']", "newcomerpass1")
    page.click("form[action='/register'] button[type='submit']")
    page.wait_for_url(f"{server_url}/register/verify")

    page.fill("input[name='code']", mailer.last_code("newcomer@example.com"))
    page.click("form[action='/register/verify'] button[type='submit']")
    page.wait_for_url(f"{server_url}/register/pending")
    assert "approve" in page.content()

    # Can't sign in yet
    _sign_in(page, server_url, "e2e_newcomer", "newcomerpass1")
    assert "/login" in page.url
    assert "waiting for an administrator" in page.content()

    # Admin approves
    _sign_in(page, server_url, E2E_USERNAME, E2E_PASSWORD)
    page.goto(f"{server_url}/admin/users")
    row = page.locator("#pending-users tr", has_text="e2e_newcomer")
    row.locator("button", has_text="Approve").click()
    page.wait_for_load_state("networkidle")
    assert "Approved" in page.content()
    _sign_out(page, server_url)

    _sign_in(page, server_url, "e2e_newcomer", "newcomerpass1")
    assert page.url == f"{server_url}/"


def test_forgot_and_reset_password(page: Page, server_url, e2e_app, regular_user):
    db = e2e_app.config["db"]
    mailer = e2e_app.config["mailer"]
    uid = db.get_user_by_username(regular_user["username"])["id"]
    db.set_user_email(uid, "regular@example.com", verified=True)

    page.goto(f"{server_url}/login")
    page.click("text=Forgot password?")
    page.fill("input[name='identifier']", "regular@example.com")
    page.click("button[type='submit']")
    page.wait_for_url(f"{server_url}/reset-password")
    assert "If that account exists" in page.content()

    page.fill("input[name='code']", mailer.last_code("regular@example.com"))
    page.fill("input[name='password']", "regularpass456")
    page.fill("input[name='confirm_password']", "regularpass456")
    page.click("button[type='submit']")
    page.wait_for_url(f"{server_url}/login")

    _sign_in(page, server_url, regular_user["username"], "regularpass456")
    assert page.url == f"{server_url}/"

    # Put the shared fixture user's password back for other tests.
    from runcoach.accounts import set_password
    set_password(db, uid, regular_user["password"])


def test_temporary_password_forces_change(page: Page, server_url, deactivation_victim):
    _sign_in(page, server_url, E2E_USERNAME, E2E_PASSWORD)
    page.goto(f"{server_url}/admin/users")
    page.on("dialog", lambda d: d.accept())
    row = page.locator("tr", has_text=deactivation_victim["username"]).first
    row.locator("button", has_text="Temp password").click()
    page.wait_for_load_state("networkidle")
    assert deactivation_victim["username"] in page.locator("#temporary-password").inner_text()
    temp = page.locator("#temporary-password-value").inner_text().strip()
    assert temp
    # Shown only in the page, not kept in the session cookie
    assert all(temp not in c["value"] for c in page.context.cookies())
    page.click("text=Back to users")
    page.wait_for_url(f"{server_url}/admin/users")
    _sign_out(page, server_url)

    _sign_in(page, server_url, deactivation_victim["username"], temp)
    assert page.url.endswith("/account/password")
    assert "temporary password" in page.content()
    page.fill("input[name='current_password']", temp)
    page.fill("input[name='password']", deactivation_victim["password"])
    page.fill("input[name='confirm_password']", deactivation_victim["password"])
    page.click("form[action='/account/password'] button[type='submit']")
    page.wait_for_url(f"{server_url}/account")
    page.goto(f"{server_url}/")
    assert page.url == f"{server_url}/"


def test_account_page_from_menu(logged_in_page: Page, server_url):
    page = logged_in_page
    page.locator("#hamburger-btn").click()
    page.wait_for_timeout(300)
    page.locator(".menu-item", has_text="Account").click()
    page.wait_for_url(f"{server_url}/account")
    assert "athlete@example.com" in page.content()
    assert "Change password" in page.content()
