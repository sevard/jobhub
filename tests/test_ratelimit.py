import json
import os
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import Response
from fastapi.testclient import TestClient

import api.auth as auth
import api.config as config
import api.pages as pages
import api.ratelimit as ratelimit
from api.config import AUTH_COOKIE
from api.main import app
from tests.helpers import CSRF_FIELD, PASSWORD, DatabaseMixin, WebMixin, present, scalar

BASE = Path(__file__).resolve().parents[1]
USER_LIMIT = config.LOGIN_MAX_FAILURES_PER_USER_AND_IP
IP_LIMIT = config.LOGIN_MAX_FAILURES_PER_IP
WINDOW = config.LOGIN_FAILURE_WINDOW_SECONDS


class LoginFailureStorageTests(DatabaseMixin):
    def record_failures(self, username="alice", ip="10.0.0.1", times=1):
        for _ in range(times):
            ratelimit.record_login_failure(self.connection, username, ip)

    def retry_after(self, username="alice", ip="10.0.0.1"):
        return ratelimit.login_retry_after(self.connection, username, ip)

    def add_failure_aged(self, age, username="alice", ip="10.0.0.1"):
        self.connection.execute(
            "INSERT INTO login_failures (username, ip, failed_at)"
            " VALUES (%s, %s, now() - make_interval(secs => %s))",
            (username, ip, age.total_seconds()),
        )
        self.connection.commit()

    def test_a_client_with_no_failures_is_not_blocked(self):
        assert self.retry_after() == 0

    def test_blocked_only_once_the_limit_is_reached(self):
        self.record_failures(times=USER_LIMIT - 1)
        assert self.retry_after() == 0

        self.record_failures()

        assert self.retry_after() > 0
        assert self.retry_after() <= WINDOW + 1

    def test_username_is_matched_ignoring_case_and_spaces(self):
        self.record_failures(username="Alice ", times=USER_LIMIT)

        assert self.retry_after(username="alice") > 0

    def test_other_usernames_and_other_ips_are_not_blocked(self):
        self.record_failures(times=USER_LIMIT)

        assert self.retry_after(username="bob") == 0
        assert self.retry_after(ip="10.0.0.2") == 0

    def test_one_ip_is_blocked_for_every_username_at_the_ip_limit(self):
        for number in range(IP_LIMIT - 1):
            self.record_failures(username=f"user{number}")
        assert self.retry_after(username="someone_new") == 0

        self.record_failures(username="one_more")

        assert self.retry_after(username="someone_new") > 0
        assert self.retry_after(username="someone_new", ip="10.0.0.2") == 0

    def test_failures_older_than_the_window_do_not_count(self):
        for _ in range(USER_LIMIT):
            self.add_failure_aged(timedelta(seconds=WINDOW + 60))

        assert self.retry_after() == 0

    def test_retry_time_is_when_the_oldest_counted_failure_ages_out(self):
        for _ in range(USER_LIMIT):
            self.add_failure_aged(timedelta(seconds=WINDOW - 60))

        assert self.retry_after() == pytest.approx(61, abs=3)

    def test_extra_failures_extend_the_block(self):
        for _ in range(USER_LIMIT):
            self.add_failure_aged(timedelta(seconds=WINDOW - 60))
        self.record_failures()

        # six failures: the second oldest has to age out, which is also about a minute away
        assert self.retry_after() == pytest.approx(61, abs=3)

    def test_recording_a_failure_removes_expired_rows(self):
        self.add_failure_aged(timedelta(seconds=WINDOW + 60), username="old")

        self.record_failures(username="new")

        usernames = [row[0] for row in self.connection.execute(
            "SELECT username FROM login_failures").fetchall()]
        assert usernames == ["new"]

    def test_clearing_forgets_only_that_client_and_username(self):
        self.record_failures(times=USER_LIMIT)
        self.record_failures(username="bob", ip="10.0.0.1")
        self.record_failures(ip="10.0.0.2")

        ratelimit.clear_login_failures(self.connection, "alice", "10.0.0.1")

        assert self.retry_after() == 0
        remaining = scalar(self.connection, "SELECT count(*) FROM login_failures")
        assert remaining == 2

    def test_very_long_usernames_are_shortened_in_the_key(self):
        self.record_failures(username="x" * 5000)

        stored = scalar(self.connection, "SELECT username FROM login_failures")
        assert len(stored) == 64


class LoginRateLimitTests(WebMixin):
    @pytest.fixture(autouse=True)
    def _setup(self, _use_client):
        auth.create_user(self.connection, "alice", PASSWORD)

    def wrong_logins(self, times, username="alice"):
        return [self.login(username=username, password="wrong-password") for _ in range(times)]

    def test_wrong_passwords_are_refused_until_the_limit_then_blocked(self):
        responses = self.wrong_logins(USER_LIMIT)
        assert {r.status_code for r in responses} == {401}

        blocked = self.login(username="alice", password="wrong-password")

        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) > 0
        assert "Too many failed login attempts" in blocked.text

    def test_the_correct_password_is_refused_while_blocked(self):
        self.wrong_logins(USER_LIMIT)

        response = self.login()

        assert response.status_code == 429
        assert AUTH_COOKIE not in response.headers.get("set-cookie", "")

    def test_a_blocked_attempt_does_not_check_the_password(self):
        self.wrong_logins(USER_LIMIT)

        with patch.object(pages, "authenticate_user") as authenticate:
            response = self.login()

        assert response.status_code == 429
        authenticate.assert_not_called()

    def test_unknown_usernames_are_limited_the_same_way(self):
        self.wrong_logins(USER_LIMIT, username="ghost")

        assert self.login(username="ghost").status_code == 429

    def test_a_blocked_attempt_is_not_counted_again(self):
        self.wrong_logins(USER_LIMIT + 3)

        count = scalar(self.connection, "SELECT count(*) FROM login_failures")
        assert count == USER_LIMIT

    def test_a_successful_login_clears_the_failures(self):
        self.wrong_logins(USER_LIMIT - 1)
        assert self.login().status_code == 303
        self.client.cookies.clear()

        responses = self.wrong_logins(USER_LIMIT - 1)

        assert {r.status_code for r in responses} == {401}

    def test_other_usernames_from_the_same_address_still_log_in(self):
        auth.create_user(self.connection, "bob", PASSWORD)
        self.wrong_logins(USER_LIMIT)

        assert self.login(username="bob").status_code == 303

    def test_the_same_username_from_another_address_still_logs_in(self):
        self.wrong_logins(USER_LIMIT)
        other = TestClient(app, follow_redirects=False, client=("203.0.113.9", 5000))
        token = present(re.search(CSRF_FIELD, other.get("/login").text)).group(1)

        response = other.post(
            "/login", data={"csrf_token": token, "username": "alice", "password": PASSWORD})

        assert response.status_code == 303

    def test_one_address_is_limited_across_usernames(self):
        for number in range(IP_LIMIT):
            self.wrong_logins(1, username=f"ghost{number}")

        assert self.login().status_code == 429

    def test_invalid_form_input_is_not_counted(self):
        self.login(username="a", password="x")

        count = scalar(self.connection, "SELECT count(*) FROM login_failures")
        assert count == 0


class TokenRateLimitTests(WebMixin):
    @pytest.fixture(autouse=True)
    def _setup(self, _use_client):
        auth.create_user(self.connection, "alice", PASSWORD)

    def token(self, password):
        return self.client.post("/token", data={"username": "alice", "password": password})

    def test_token_requests_are_limited_too(self):
        for _ in range(USER_LIMIT):
            assert self.token("wrong-password").status_code == 401

        blocked = self.token(PASSWORD)

        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) > 0

    def test_failures_are_shared_with_the_login_form(self):
        for _ in range(USER_LIMIT):
            self.login(password="wrong-password")

        assert self.token(PASSWORD).status_code == 429

    def test_a_successful_token_request_clears_the_failures(self):
        for _ in range(USER_LIMIT - 1):
            self.token("wrong-password")
        assert self.token(PASSWORD).status_code == 200

        for _ in range(USER_LIMIT - 1):
            assert self.token("wrong-password").status_code == 401


class SecureCookieTests(WebMixin):
    @pytest.fixture(autouse=True)
    def _setup(self, _use_client):
        auth.create_user(self.connection, "alice", PASSWORD)

    def auth_cookie_header(self, response):
        return next(h for h in response.headers.get_list("set-cookie") if h.startswith(AUTH_COOKIE))

    def test_cookies_are_not_secure_by_default(self):
        assert not config.COOKIE_SECURE

        response = self.login()

        assert "Secure" not in self.auth_cookie_header(response)

    def test_login_logout_and_renewed_cookies_are_secure_when_enabled(self):
        with patch.object(auth, "COOKIE_SECURE", True), patch.object(pages, "COOKIE_SECURE", True):
            login = self.login()
            # the client does not send a Secure cookie over http, so this is a logged-out page
            logout = self.client.post("/logout", data={"csrf_token": self.csrf_token("/login")})
            renewed = Response()
            auth.set_auth_cookie(renewed, "token")

        assert "Secure" in self.auth_cookie_header(login)
        assert "Secure" in self.auth_cookie_header(logout)
        assert "Secure" in renewed.headers["set-cookie"]
        for header in (self.auth_cookie_header(login), renewed.headers["set-cookie"]):
            assert "HttpOnly" in header

    def run_app_with_env(self, secure_cookies):
        script = (
            "import json, sys\n"
            "import api.db as db\n"
            "db.pool.open(wait=True, timeout=10)\n"
            "from fastapi.testclient import TestClient\n"
            "from api.main import app\n"
            "response = TestClient(app).get('/login')\n"
            "print(json.dumps(response.headers.get_list('set-cookie')))\n"
        )
        env = {**os.environ, "SECURE_COOKIES": secure_cookies}
        result = subprocess.run(
            [sys.executable, "-c", script], cwd=BASE, env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout.strip().splitlines()[-1])

    @pytest.mark.parametrize("value, expected", (("true", True), ("false", False)))
    def test_the_csrf_cookie_follows_the_setting(self, value, expected):
        cookies = self.run_app_with_env(value)

        assert cookies
        for header in cookies:
            assert ("Secure" in header) == expected, header

