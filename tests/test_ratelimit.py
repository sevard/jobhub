import json
import os
import re
import subprocess
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import tests.testdb  # noqa: E402,F401  (must come before any api import)
import api.auth as auth  # noqa: E402
import api.config as config  # noqa: E402
import api.pages as pages  # noqa: E402
import api.ratelimit as ratelimit  # noqa: E402
import tests.test_auth as base  # noqa: E402
from tests.helpers import present, scalar  # noqa: E402
from api.config import AUTH_COOKIE  # noqa: E402
from api.main import app  # noqa: E402
from fastapi import Response  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

PASSWORD = base.PASSWORD
USER_LIMIT = config.LOGIN_MAX_FAILURES_PER_USER_AND_IP
IP_LIMIT = config.LOGIN_MAX_FAILURES_PER_IP
WINDOW = config.LOGIN_FAILURE_WINDOW_SECONDS


class LoginFailureStorageTests(base.DatabaseTestCase):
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
        self.assertEqual(self.retry_after(), 0)

    def test_blocked_only_once_the_limit_is_reached(self):
        self.record_failures(times=USER_LIMIT - 1)
        self.assertEqual(self.retry_after(), 0)

        self.record_failures()

        self.assertGreater(self.retry_after(), 0)
        self.assertLessEqual(self.retry_after(), WINDOW + 1)

    def test_username_is_matched_ignoring_case_and_spaces(self):
        self.record_failures(username="Alice ", times=USER_LIMIT)

        self.assertGreater(self.retry_after(username="alice"), 0)

    def test_other_usernames_and_other_ips_are_not_blocked(self):
        self.record_failures(times=USER_LIMIT)

        self.assertEqual(self.retry_after(username="bob"), 0)
        self.assertEqual(self.retry_after(ip="10.0.0.2"), 0)

    def test_one_ip_is_blocked_for_every_username_at_the_ip_limit(self):
        for number in range(IP_LIMIT - 1):
            self.record_failures(username=f"user{number}")
        self.assertEqual(self.retry_after(username="someone_new"), 0)

        self.record_failures(username="one_more")

        self.assertGreater(self.retry_after(username="someone_new"), 0)
        self.assertEqual(self.retry_after(username="someone_new", ip="10.0.0.2"), 0)

    def test_failures_older_than_the_window_do_not_count(self):
        for _ in range(USER_LIMIT):
            self.add_failure_aged(timedelta(seconds=WINDOW + 60))

        self.assertEqual(self.retry_after(), 0)

    def test_retry_time_is_when_the_oldest_counted_failure_ages_out(self):
        for _ in range(USER_LIMIT):
            self.add_failure_aged(timedelta(seconds=WINDOW - 60))

        self.assertAlmostEqual(self.retry_after(), 61, delta=3)

    def test_extra_failures_extend_the_block(self):
        for _ in range(USER_LIMIT):
            self.add_failure_aged(timedelta(seconds=WINDOW - 60))
        self.record_failures()

        # six failures: the second oldest has to age out, which is also about a minute away
        self.assertAlmostEqual(self.retry_after(), 61, delta=3)

    def test_recording_a_failure_removes_expired_rows(self):
        self.add_failure_aged(timedelta(seconds=WINDOW + 60), username="old")

        self.record_failures(username="new")

        usernames = [row[0] for row in self.connection.execute(
            "SELECT username FROM login_failures").fetchall()]
        self.assertEqual(usernames, ["new"])

    def test_clearing_forgets_only_that_client_and_username(self):
        self.record_failures(times=USER_LIMIT)
        self.record_failures(username="bob", ip="10.0.0.1")
        self.record_failures(ip="10.0.0.2")

        ratelimit.clear_login_failures(self.connection, "alice", "10.0.0.1")

        self.assertEqual(self.retry_after(), 0)
        remaining = scalar(self.connection, "SELECT count(*) FROM login_failures")
        self.assertEqual(remaining, 2)

    def test_very_long_usernames_are_shortened_in_the_key(self):
        self.record_failures(username="x" * 5000)

        stored = scalar(self.connection, "SELECT username FROM login_failures")
        self.assertEqual(len(stored), 64)


class LoginRateLimitTests(base.WebTestCase):
    def setUp(self):
        super().setUp()
        auth.create_user(self.connection, "alice", PASSWORD)

    def wrong_logins(self, times, username="alice"):
        return [self.login(username=username, password="wrong-password") for _ in range(times)]

    def test_wrong_passwords_are_refused_until_the_limit_then_blocked(self):
        responses = self.wrong_logins(USER_LIMIT)
        self.assertEqual({r.status_code for r in responses}, {401})

        blocked = self.login(username="alice", password="wrong-password")

        self.assertEqual(blocked.status_code, 429)
        self.assertGreater(int(blocked.headers["retry-after"]), 0)
        self.assertIn("Too many failed login attempts", blocked.text)

    def test_the_correct_password_is_refused_while_blocked(self):
        self.wrong_logins(USER_LIMIT)

        response = self.login()

        self.assertEqual(response.status_code, 429)
        self.assertNotIn(AUTH_COOKIE, response.headers.get("set-cookie", ""))

    def test_a_blocked_attempt_does_not_check_the_password(self):
        self.wrong_logins(USER_LIMIT)

        with patch.object(pages, "authenticate_user") as authenticate:
            response = self.login()

        self.assertEqual(response.status_code, 429)
        authenticate.assert_not_called()

    def test_unknown_usernames_are_limited_the_same_way(self):
        self.wrong_logins(USER_LIMIT, username="ghost")

        self.assertEqual(self.login(username="ghost").status_code, 429)

    def test_a_blocked_attempt_is_not_counted_again(self):
        self.wrong_logins(USER_LIMIT + 3)

        count = scalar(self.connection, "SELECT count(*) FROM login_failures")
        self.assertEqual(count, USER_LIMIT)

    def test_a_successful_login_clears_the_failures(self):
        self.wrong_logins(USER_LIMIT - 1)
        self.assertEqual(self.login().status_code, 303)
        self.client.cookies.clear()

        responses = self.wrong_logins(USER_LIMIT - 1)

        self.assertEqual({r.status_code for r in responses}, {401})

    def test_other_usernames_from_the_same_address_still_log_in(self):
        auth.create_user(self.connection, "bob", PASSWORD)
        self.wrong_logins(USER_LIMIT)

        self.assertEqual(self.login(username="bob").status_code, 303)

    def test_the_same_username_from_another_address_still_logs_in(self):
        self.wrong_logins(USER_LIMIT)
        other = TestClient(app, follow_redirects=False, client=("203.0.113.9", 5000))
        token = present(re.search(base.CSRF_FIELD, other.get("/login").text)).group(1)

        response = other.post(
            "/login", data={"csrf_token": token, "username": "alice", "password": PASSWORD})

        self.assertEqual(response.status_code, 303)

    def test_one_address_is_limited_across_usernames(self):
        for number in range(IP_LIMIT):
            self.wrong_logins(1, username=f"ghost{number}")

        self.assertEqual(self.login().status_code, 429)

    def test_invalid_form_input_is_not_counted(self):
        self.login(username="a", password="x")

        count = scalar(self.connection, "SELECT count(*) FROM login_failures")
        self.assertEqual(count, 0)


class TokenRateLimitTests(base.WebTestCase):
    def setUp(self):
        super().setUp()
        auth.create_user(self.connection, "alice", PASSWORD)

    def token(self, password):
        return self.client.post("/token", data={"username": "alice", "password": password})

    def test_token_requests_are_limited_too(self):
        for _ in range(USER_LIMIT):
            self.assertEqual(self.token("wrong-password").status_code, 401)

        blocked = self.token(PASSWORD)

        self.assertEqual(blocked.status_code, 429)
        self.assertGreater(int(blocked.headers["retry-after"]), 0)

    def test_failures_are_shared_with_the_login_form(self):
        for _ in range(USER_LIMIT):
            self.login(password="wrong-password")

        self.assertEqual(self.token(PASSWORD).status_code, 429)

    def test_a_successful_token_request_clears_the_failures(self):
        for _ in range(USER_LIMIT - 1):
            self.token("wrong-password")
        self.assertEqual(self.token(PASSWORD).status_code, 200)

        for _ in range(USER_LIMIT - 1):
            self.assertEqual(self.token("wrong-password").status_code, 401)


class SecureCookieTests(base.WebTestCase):
    def setUp(self):
        super().setUp()
        auth.create_user(self.connection, "alice", PASSWORD)

    def auth_cookie_header(self, response):
        return next(h for h in response.headers.get_list("set-cookie") if h.startswith(AUTH_COOKIE))

    def test_cookies_are_not_secure_by_default(self):
        self.assertFalse(config.COOKIE_SECURE)

        response = self.login()

        self.assertNotIn("Secure", self.auth_cookie_header(response))

    def test_login_logout_and_renewed_cookies_are_secure_when_enabled(self):
        with patch.object(auth, "COOKIE_SECURE", True), patch.object(pages, "COOKIE_SECURE", True):
            login = self.login()
            # the client does not send a Secure cookie over http, so this is a logged-out page
            logout = self.client.post("/logout", data={"csrf_token": self.csrf_token("/login")})
            renewed = Response()
            auth.set_auth_cookie(renewed, "token")

        self.assertIn("Secure", self.auth_cookie_header(login))
        self.assertIn("Secure", self.auth_cookie_header(logout))
        self.assertIn("Secure", renewed.headers["set-cookie"])
        for header in (self.auth_cookie_header(login), renewed.headers["set-cookie"]):
            self.assertIn("HttpOnly", header)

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
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_the_csrf_cookie_follows_the_setting(self):
        for value, expected in (("true", True), ("false", False)):
            with self.subTest(secure_cookies=value):
                cookies = self.run_app_with_env(value)

                self.assertTrue(cookies)
                for header in cookies:
                    self.assertEqual("Secure" in header, expected, header)


if __name__ == "__main__":
    unittest.main()
