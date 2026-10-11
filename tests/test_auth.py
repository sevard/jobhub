import atexit
import io
import re
import sys
import time
import unittest
import warnings
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

import tests.testdb  # noqa: E402,F401  (must come before any api import)
from tests.helpers import present, scalar  # noqa: E402
import api.auth as auth  # noqa: E402
import api.ws as ws  # noqa: E402
import utils.create_admin as create_admin  # noqa: E402
import api.db as db  # noqa: E402
from api.forms import LoginFormData, SignupFormData  # noqa: E402

warnings.filterwarnings("ignore", message=".*httpx.*")
import jwt  # noqa: E402
import psycopg  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from api.config import AUTH_COOKIE  # noqa: E402
from api.main import app  # noqa: E402

PASSWORD = "correct-horse"
CSRF_FIELD = re.compile(r'name="csrf_token" value="([^"]+)"')


atexit.register(db.pool.close)


class DatabaseTestCase(unittest.TestCase):
    """Runs each test against empty tables in the PostgreSQL test database."""

    @classmethod
    def setUpClass(cls):
        db.pool.open(wait=True, timeout=10)

    def setUp(self):
        db.init_db()
        with db.pool.connection() as connection:
            connection.execute("TRUNCATE rides, users, login_failures RESTART IDENTITY")
        self.connection = self.enterContext(db.pool.connection())

    def stored_user(self, username):
        return self.connection.execute(
            "SELECT username, password_hash, disabled FROM users WHERE lower(username) = lower(%s)",
            (username,),
        ).fetchone()

    def disable(self, username):
        self.connection.execute(
            "UPDATE users SET disabled = TRUE WHERE username = %s", (username,))
        self.connection.commit()


class PasswordTests(unittest.TestCase):
    def test_hash_verifies_only_the_original_password(self):
        hashed = auth.get_password_hash(PASSWORD)

        self.assertNotEqual(hashed, PASSWORD)
        self.assertTrue(auth.verify_password(PASSWORD, hashed))
        self.assertFalse(auth.verify_password("wrong-password", hashed))

    def test_hashing_is_salted(self):
        self.assertNotEqual(
            auth.get_password_hash(PASSWORD), auth.get_password_hash(PASSWORD))

    def test_empty_password_is_rejected(self):
        with self.assertRaises(ValueError):
            auth.get_password_hash("")


class FormModelTests(unittest.TestCase):
    def test_valid_credentials_are_accepted(self):
        for model in (SignupFormData, LoginFormData):
            with self.subTest(model=model.__name__):
                form = model(username="alice_01", password=PASSWORD)
                self.assertEqual(form.username, "alice_01")

    def test_invalid_credentials_are_rejected(self):
        invalid = [
            {"username": "ab", "password": PASSWORD},
            {"username": "a" * 33, "password": PASSWORD},
            {"username": "bad name!", "password": PASSWORD},
            {"username": "alice", "password": "short"},
            {"username": "alice", "password": "p" * 129},
            {"username": "alice"},
            {"password": PASSWORD},
        ]
        for model in (SignupFormData, LoginFormData):
            for data in invalid:
                with self.subTest(model=model.__name__, data=data):
                    with self.assertRaises(ValidationError):
                        model(**data)


class UserStorageTests(DatabaseTestCase):
    def test_create_user_returns_id_and_stores_hash_not_password(self):
        user_id = auth.create_user(self.connection, "alice", PASSWORD)

        self.assertIsInstance(user_id, int)
        username, password_hash, disabled = self.stored_user("alice")
        self.assertEqual(username, "alice")
        self.assertNotIn(PASSWORD, password_hash)
        self.assertTrue(auth.verify_password(PASSWORD, password_hash))
        self.assertFalse(disabled)

    def test_duplicate_username_returns_none(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        self.assertIsNone(auth.create_user(self.connection, "alice", "another-password"))

    def test_duplicate_username_is_case_insensitive(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        self.assertIsNone(auth.create_user(self.connection, "ALICE", "another-password"))
        count = scalar(self.connection, "SELECT COUNT(*) FROM users")
        self.assertEqual(count, 1)

    def test_create_user_with_empty_password_raises(self):
        with self.assertRaises(ValueError):
            auth.create_user(self.connection, "alice", "")

    def test_lookup_returns_user_or_none(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        user = present(auth._get_user_by_username(self.connection, "alice"))
        self.assertEqual(user.username, "alice")
        self.assertFalse(user.disabled)
        self.assertIsNone(auth._get_user_by_username(self.connection, "nobody"))


class AuthenticateUserTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        auth.create_user(self.connection, "alice", PASSWORD)

    def test_correct_credentials_return_the_user(self):
        user = auth.authenticate_user(self.connection, "alice", PASSWORD)

        self.assertEqual(user.username, "alice")

    def test_username_match_ignores_case(self):
        self.assertTrue(auth.authenticate_user(self.connection, "ALICE", PASSWORD))

    def test_wrong_password_returns_false(self):
        self.assertFalse(auth.authenticate_user(self.connection, "alice", "wrong-password"))

    def test_unknown_user_returns_false(self):
        self.assertFalse(auth.authenticate_user(self.connection, "nobody", PASSWORD))

    def test_unknown_user_still_runs_a_password_check(self):
        with patch.object(auth, "verify_password", return_value=False) as verify:
            auth.authenticate_user(self.connection, "nobody", PASSWORD)

        verify.assert_called_once_with(PASSWORD, auth.DUMMY_HASH)

    def test_disabled_user_still_authenticates(self):
        self.disable("alice")

        user = auth.authenticate_user(self.connection, "alice", PASSWORD)

        self.assertTrue(user.disabled)


class TokenTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        auth.create_user(self.connection, "alice", PASSWORD)

    def test_token_round_trips_to_the_user(self):
        token = auth.create_access_token({"sub": "alice"})

        self.assertEqual(present(auth.get_user_from_token(self.connection, token)).username, "alice")

    def test_session_token_lasts_24_hours_and_records_the_login_time(self):
        token = auth.create_session_token("alice")

        claims = jwt.decode(token, auth.SECRET_KEY, algorithms=[auth.ALGORITHM])
        self.assertEqual(claims["sub"], "alice")
        self.assertAlmostEqual(claims["auth_time"], time.time(), delta=5)
        self.assertAlmostEqual(claims["exp"], time.time() + 24 * 3600, delta=5)

    def test_session_token_expiry_never_passes_seven_days_after_the_login(self):
        started = time.time() - 6.5 * 24 * 3600

        claims = jwt.decode(
            auth.create_session_token("alice", started), auth.SECRET_KEY, algorithms=[auth.ALGORITHM])

        self.assertEqual(claims["auth_time"], int(started))
        self.assertEqual(claims["exp"], int(started) + 7 * 24 * 3600)

    def test_missing_or_garbage_token_gives_none(self):
        for token in (None, "", "not-a-jwt"):
            with self.subTest(token=token):
                self.assertIsNone(auth.get_user_from_token(self.connection, token))

    def test_expired_token_gives_none(self):
        token = auth.create_access_token(
            {"sub": "alice"}, expires_delta=timedelta(minutes=-1))

        self.assertIsNone(auth.get_user_from_token(self.connection, token))

    def test_token_signed_with_another_key_gives_none(self):
        with patch.object(auth, "SECRET_KEY", "some-other-secret-key-0123456789abcdef"):
            token = auth.create_access_token({"sub": "alice"})

        self.assertIsNone(auth.get_user_from_token(self.connection, token))

    def test_token_without_subject_gives_none(self):
        self.assertIsNone(auth.get_user_from_token(self.connection, auth.create_access_token({})))

    def test_token_for_deleted_user_gives_none(self):
        token = auth.create_access_token({"sub": "ghost"})

        self.assertIsNone(auth.get_user_from_token(self.connection, token))

    def test_default_expiry_is_fifteen_minutes(self):
        token = auth.create_access_token({"sub": "alice"})
        payload = auth.jwt.decode(token, auth.SECRET_KEY, algorithms=[auth.ALGORITHM])
        remaining = payload["exp"] - auth.datetime.now(auth.UTC).timestamp()

        self.assertTrue(14 * 60 < remaining <= 15 * 60)


class CurrentUserDependencyTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        auth.create_user(self.connection, "alice", PASSWORD)

    def test_get_current_user_returns_user_for_valid_token(self):
        token = auth.create_access_token({"sub": "alice"})

        user = auth.get_current_user(token, self.connection)

        self.assertEqual(user.username, "alice")

    def test_get_current_user_raises_401_for_missing_or_bad_token(self):
        for token in (None, "bad-token"):
            with self.subTest(token=token):
                with self.assertRaises(HTTPException) as caught:
                    auth.get_current_user(token, self.connection)
                self.assertEqual(caught.exception.status_code, 401)
                self.assertEqual(
                    caught.exception.headers, {"WWW-Authenticate": "Bearer"})

    def test_get_current_active_user_allows_enabled_user(self):
        user = present(auth._get_user_by_username(self.connection, "alice"))

        self.assertIs(auth.get_current_active_user(user), user)

    def test_get_current_active_user_rejects_disabled_user(self):
        self.disable("alice")
        user = present(auth._get_user_by_username(self.connection, "alice"))

        with self.assertRaises(HTTPException) as caught:
            auth.get_current_active_user(user)
        self.assertEqual(caught.exception.status_code, 400)


class RoleTests(DatabaseTestCase):
    def role_of(self, username):
        return scalar(
            self.connection, "SELECT role FROM users WHERE username = %s", (username,))

    def test_users_are_drivers_by_default(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        self.assertEqual(self.role_of("alice"), "driver")
        self.assertEqual(present(auth._get_user_by_username(self.connection, "alice")).role, "driver")

    def test_trusted_code_can_create_an_admin(self):
        auth.create_user(self.connection, "boss", PASSWORD, role="admin")

        self.assertEqual(present(auth._get_user_by_username(self.connection, "boss")).role, "admin")

    def test_unknown_roles_are_rejected(self):
        with self.assertRaises(ValueError):
            auth.create_user(self.connection, "alice", PASSWORD, role="superuser")  # ty: ignore[invalid-argument-type]
        self.assertIsNone(self.stored_user("alice"))

    def test_database_constraint_rejects_unknown_roles(self):
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.connection.execute(
                "INSERT INTO users (username, password_hash, role) VALUES ('x', 'h', 'superuser')")
        self.connection.rollback()

    def test_set_user_role_changes_role_and_reports_missing_users(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        self.assertTrue(auth.set_user_role(self.connection, "alice", "admin"))
        self.assertEqual(self.role_of("alice"), "admin")
        self.assertFalse(auth.set_user_role(self.connection, "nobody", "admin"))

    def test_role_dependencies_allow_only_the_matching_role(self):
        auth.create_user(self.connection, "alice", PASSWORD)
        auth.create_user(self.connection, "boss", PASSWORD, role="admin")
        driver = present(auth._get_user_by_username(self.connection, "alice"))
        admin = present(auth._get_user_by_username(self.connection, "boss"))

        self.assertIs(auth.get_current_driver(driver), driver)
        self.assertIs(auth.get_current_admin(admin), admin)
        for dependency, user in (
            (auth.get_current_admin, driver),
            (auth.get_current_driver, admin),
        ):
            with self.assertRaises(HTTPException) as caught:
                dependency(user)
            self.assertEqual(caught.exception.status_code, 403)

    def test_role_comes_from_the_database_not_the_token(self):
        auth.create_user(self.connection, "alice", PASSWORD)
        token = auth.create_access_token({"sub": "alice", "role": "admin"})

        self.assertEqual(present(auth.get_user_from_token(self.connection, token)).role, "driver")
        auth.set_user_role(self.connection, "alice", "admin")
        self.assertEqual(present(auth.get_user_from_token(self.connection, token)).role, "admin")


class CreateAdminTests(DatabaseTestCase):
    def run_cli(self, *argv, passwords=(PASSWORD, PASSWORD), answer="y"):
        answers = iter(passwords)
        stderr = io.StringIO()
        self.asked = []

        def ask(question):
            self.asked.append(question)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with redirect_stderr(stderr), redirect_stdout(io.StringIO()):
            code = create_admin.main(
                list(argv), prompt=lambda _: next(answers), ask=ask)
        return code, stderr.getvalue()

    def role_of(self, username):
        user = auth._get_user_by_username(self.connection, username)
        return user.role if user else None

    def test_creates_an_admin_who_can_log_in(self):
        code, _ = self.run_cli("boss")

        self.assertEqual(code, 0)
        self.assertEqual(self.role_of("boss"), "admin")
        self.assertTrue(auth.authenticate_user(self.connection, "boss", PASSWORD))

    def test_password_is_stored_hashed(self):
        self.run_cli("boss")

        self.assertNotIn(PASSWORD, self.stored_user("boss")[1])

    def test_mismatched_confirmation_creates_nothing(self):
        code, error = self.run_cli("boss", passwords=(PASSWORD, "different-pass"))

        self.assertEqual(code, 1)
        self.assertIn("do not match", error)
        self.assertIsNone(self.role_of("boss"))

    def test_invalid_username_or_password_creates_nothing(self):
        for username, password in (("ab", PASSWORD), ("boss", "short")):
            with self.subTest(username=username):
                code, error = self.run_cli(username, passwords=(password, password))

                self.assertEqual(code, 1)
                self.assertIn("Invalid", error)
                self.assertIsNone(self.role_of(username))

    def test_existing_user_is_not_changed_without_promote(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        code, error = self.run_cli("alice")

        self.assertEqual(code, 1)
        self.assertIn("--promote", error)
        self.assertEqual(self.role_of("alice"), "driver")

    def test_promote_asks_for_confirmation_then_keeps_password(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        code, _ = self.run_cli("alice", "--promote", passwords=())

        self.assertEqual(code, 0)
        self.assertEqual(len(self.asked), 1)
        self.assertIn("'alice' (driver)", self.asked[0])
        self.assertEqual(self.role_of("alice"), "admin")
        self.assertTrue(auth.authenticate_user(self.connection, "alice", PASSWORD))

    def test_promote_accepts_yes_in_any_case(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        code, _ = self.run_cli("alice", "--promote", passwords=(), answer=" YES ")

        self.assertEqual(code, 0)
        self.assertEqual(self.role_of("alice"), "admin")

    def test_promote_is_cancelled_unless_the_answer_is_yes(self):
        auth.create_user(self.connection, "alice", PASSWORD)
        for answer in ("", "n", "no", "maybe", EOFError()):
            with self.subTest(answer=repr(answer)):
                code, error = self.run_cli(
                    "alice", "--promote", passwords=(), answer=answer)

                self.assertEqual(code, 1)
                self.assertIn("Cancelled", error)
                self.assertEqual(self.role_of("alice"), "driver")

    def test_promote_with_yes_flag_skips_the_prompt(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        code, _ = self.run_cli("alice", "--promote", "--yes", passwords=())

        self.assertEqual(code, 0)
        self.assertEqual(self.asked, [])
        self.assertEqual(self.role_of("alice"), "admin")

    def test_promoting_an_admin_needs_no_prompt(self):
        auth.create_user(self.connection, "boss", PASSWORD, role="admin")

        code, _ = self.run_cli("boss", "--promote", passwords=())

        self.assertEqual(code, 0)
        self.assertEqual(self.asked, [])

    def test_promote_unknown_user_fails(self):
        code, error = self.run_cli("nobody", "--promote", passwords=())

        self.assertEqual(code, 1)
        self.assertIn("does not exist", error)


class WebTestCase(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.client = TestClient(app, follow_redirects=False)

    def csrf_token(self, page="/login"):
        match = CSRF_FIELD.search(self.client.get(page).text)
        assert match is not None
        return match.group(1)

    def post_form(self, url, page=None, **fields):
        token = self.csrf_token(page or url)
        return self.client.post(url, data={"csrf_token": token, **fields})

    def signup(self, username="alice", password=PASSWORD):
        return self.post_form("/signup", username=username, password=password)

    def login(self, username="alice", password=PASSWORD):
        return self.post_form("/login", username=username, password=password)

    def create_and_login(self, username="alice"):
        auth.create_user(self.connection, username, PASSWORD)
        response = self.login(username)
        self.assertEqual(response.status_code, 303)
        return response


class SignupRouteTests(WebTestCase):
    def test_signup_page_renders_form_with_csrf_token(self):
        response = self.client.get("/signup")

        self.assertEqual(response.status_code, 200)
        self.assertIn('action="/signup"', response.text)
        self.assertRegex(response.text, CSRF_FIELD)

    def test_signup_creates_user_and_redirects_to_login(self):
        response = self.signup()

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/login?created=true")
        self.assertIsNotNone(self.stored_user("alice"))

    def test_signup_does_not_log_the_user_in(self):
        response = self.signup()

        self.assertNotIn(AUTH_COOKIE, response.headers.get("set-cookie", ""))
        self.assertEqual(self.client.get("/account").status_code, 303)

    def test_signup_stores_a_hash_not_the_password(self):
        self.signup()

        self.assertNotIn(PASSWORD, self.stored_user("alice")[1])

    def test_signup_always_creates_a_driver(self):
        self.signup()

        self.assertEqual(present(auth._get_user_by_username(self.connection, "alice")).role, "driver")

    def test_forged_role_field_in_signup_is_ignored(self):
        for forged in ("admin", "superuser"):
            with self.subTest(role=forged):
                username = f"user_{forged}"
                response = self.post_form(
                    "/signup", page="/signup",
                    username=username, password=PASSWORD, role=forged)

                self.assertEqual(response.status_code, 303)
                self.assertEqual(present(auth._get_user_by_username(self.connection, username)).role, "driver")

    def test_duplicate_username_is_a_conflict_and_keeps_username(self):
        self.signup()

        response = self.signup(password="another-password")

        self.assertEqual(response.status_code, 409)
        self.assertIn("Username is already taken", response.text)
        self.assertIn('value="alice"', response.text)

    def test_duplicate_username_check_ignores_case(self):
        self.signup()

        self.assertEqual(self.signup(username="ALICE").status_code, 409)

    def test_invalid_input_rerenders_form_with_error(self):
        cases = {
            "short username": {"username": "ab", "password": PASSWORD},
            "bad characters": {"username": "bad name!", "password": PASSWORD},
            "short password": {"username": "alice", "password": "short"},
            "long password": {"username": "alice", "password": "p" * 129},
            "missing password": {"username": "alice"},
            "missing username": {"password": PASSWORD},
        }
        for name, fields in cases.items():
            with self.subTest(name):
                response = self.post_form("/signup", **fields)

                self.assertEqual(response.status_code, 422)
                self.assertIn("3-32 letters, digits or underscores", response.text)
                self.assertIsNone(self.stored_user(fields.get("username", "")))

    def test_invalid_signup_keeps_the_submitted_username(self):
        response = self.post_form("/signup", username="bad name!", password=PASSWORD)

        self.assertIn('value="bad name!"', response.text)

    def test_long_username_is_not_echoed_in_full(self):
        response = self.post_form("/signup", username="x" * 500, password=PASSWORD)

        self.assertEqual(response.status_code, 422)
        self.assertIn("x" * 32, response.text)
        self.assertNotIn("x" * 33, response.text)

    def test_bad_csrf_token_is_rejected(self):
        self.client.get("/signup")

        response = self.client.post(
            "/signup",
            data={"csrf_token": "forged", "username": "alice", "password": PASSWORD},
        )

        self.assertEqual(response.status_code, 401)
        self.assertIsNone(self.stored_user("alice"))

    def test_missing_csrf_token_is_rejected(self):
        self.client.get("/signup")

        response = self.client.post(
            "/signup", data={"username": "alice", "password": PASSWORD})

        self.assertGreaterEqual(response.status_code, 400)
        self.assertIsNone(self.stored_user("alice"))


class LoginRouteTests(WebTestCase):
    def test_login_page_renders_form_with_csrf_token(self):
        response = self.client.get("/login")

        self.assertEqual(response.status_code, 200)
        self.assertIn('action="/login"', response.text)
        self.assertRegex(response.text, CSRF_FIELD)

    def test_login_page_shows_notice_after_signup(self):
        plain = self.client.get("/login")
        created = self.client.get("/login?created=true")

        self.assertNotEqual(plain.text, created.text)

    def test_successful_login_sets_session_cookie_and_redirects(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        response = self.login()

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/account")
        set_cookie = response.headers["set-cookie"]
        self.assertIn(f"{AUTH_COOKIE}=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=lax", set_cookie)
        self.assertRegex(set_cookie, r"Max-Age=86400")

    def test_session_cookie_holds_a_token_for_the_user(self):
        self.create_and_login()

        token = self.client.cookies.get(AUTH_COOKIE)

        self.assertEqual(present(auth.get_user_from_token(self.connection, token)).username, "alice")

    def test_login_ignores_username_case(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        self.assertEqual(self.login(username="ALICE").status_code, 303)

    def test_wrong_password_is_unauthorized_and_sets_no_cookie(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        response = self.login(password="wrong-password")

        self.assertEqual(response.status_code, 401)
        self.assertIn("Incorrect username or password", response.text)
        self.assertIn('value="alice"', response.text)
        self.assertNotIn(AUTH_COOKIE, response.headers.get("set-cookie", ""))

    def test_unknown_user_gets_the_same_error_as_wrong_password(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        wrong_password = self.login(password="wrong-password")
        unknown_user = self.login(username="nobody")

        self.assertEqual(unknown_user.status_code, wrong_password.status_code)
        self.assertIn("Incorrect username or password", unknown_user.text)

    def test_invalid_login_input_gets_the_generic_error(self):
        cases = [
            {"username": "alice", "password": "short"},
            {"username": "ab", "password": PASSWORD},
            {"username": "alice"},
            {"password": PASSWORD},
        ]
        for fields in cases:
            with self.subTest(fields=fields):
                response = self.post_form("/login", **fields)

                self.assertEqual(response.status_code, 401)
                self.assertIn("Incorrect username or password", response.text)
                self.assertNotIn(AUTH_COOKIE, response.headers.get("set-cookie", ""))

    def test_long_username_is_not_echoed_in_full(self):
        response = self.login(username="x" * 500)

        self.assertEqual(response.status_code, 401)
        self.assertNotIn("x" * 33, response.text)

    def test_disabled_user_can_still_log_in(self):
        auth.create_user(self.connection, "alice", PASSWORD)
        self.disable("alice")

        response = self.login()

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/account")
        self.assertEqual(self.client.get("/account").status_code, 200)

    def test_bad_csrf_token_is_rejected(self):
        auth.create_user(self.connection, "alice", PASSWORD)
        self.client.get("/login")

        response = self.client.post(
            "/login",
            data={"csrf_token": "forged", "username": "alice", "password": PASSWORD},
        )

        self.assertEqual(response.status_code, 401)
        self.assertNotIn(AUTH_COOKIE, response.headers.get("set-cookie", ""))

    def test_logged_in_user_is_redirected_away_from_login_page(self):
        self.create_and_login()

        response = self.client.get("/login")

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/account")

    def test_invalid_session_cookie_still_shows_login_page(self):
        self.client.cookies.set(AUTH_COOKIE, "not-a-jwt")

        self.assertEqual(self.client.get("/login").status_code, 200)


class LogoutRouteTests(WebTestCase):
    def test_logout_clears_cookie_and_redirects_home(self):
        self.create_and_login()

        response = self.post_form("/logout", page="/account")

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/")
        self.assertRegex(response.headers["set-cookie"], rf"{AUTH_COOKIE}=(\"\")?;")
        self.assertIn("Max-Age=0", response.headers["set-cookie"])

    def test_account_is_inaccessible_after_logout(self):
        self.create_and_login()

        self.post_form("/logout", page="/account")
        response = self.client.get("/account")

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/login")

    def test_logout_requires_a_valid_csrf_token(self):
        self.create_and_login()
        self.client.get("/account")

        response = self.client.post("/logout", data={"csrf_token": "forged"})

        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.client.get("/account").status_code, 200)

    def test_logout_without_a_session_still_redirects_home(self):
        response = self.post_form("/logout", page="/login")

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/")


class AccountPageTests(WebTestCase):
    def test_anonymous_user_is_redirected_to_login(self):
        response = self.client.get("/account")

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/login")

    def test_logged_in_user_sees_their_account(self):
        self.create_and_login()

        response = self.client.get("/account")

        self.assertEqual(response.status_code, 200)
        self.assertIn("alice", response.text)
        self.assertIn('action="/logout"', response.text)
        self.assertRegex(response.text, CSRF_FIELD)

    def test_invalid_or_expired_cookie_redirects_to_login(self):
        auth.create_user(self.connection, "alice", PASSWORD)
        expired = auth.create_access_token(
            {"sub": "alice"}, expires_delta=timedelta(minutes=-1))
        for token in ("not-a-jwt", expired):
            with self.subTest(token=token[:10]):
                self.client.cookies.set(AUTH_COOKIE, token)

                response = self.client.get("/account")

                self.assertEqual(response.status_code, 303)
                self.assertEqual(response.headers["location"], "/login")

    def test_cookie_for_a_deleted_user_redirects_to_login(self):
        self.create_and_login()
        self.connection.execute("DELETE FROM users")
        self.connection.commit()

        self.assertEqual(self.client.get("/account").status_code, 303)

    def test_landing_page_offers_login_and_signup_to_anonymous_user(self):
        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn('href="/login"', response.text)
        self.assertIn('href="/signup"', response.text)

    def test_landing_page_redirects_logged_in_user_to_account(self):
        self.create_and_login()

        response = self.client.get("/")

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/account")

    def test_landing_page_shows_landing_for_invalid_cookie(self):
        self.client.cookies.set(AUTH_COOKIE, "not-a-jwt")

        self.assertEqual(self.client.get("/").status_code, 200)


class TokenEndpointTests(WebTestCase):
    def setUp(self):
        super().setUp()
        auth.create_user(self.connection, "alice", PASSWORD)

    def test_valid_credentials_return_a_bearer_token(self):
        response = self.client.post(
            "/token", data={"username": "alice", "password": PASSWORD})

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["token_type"], "bearer")
        self.assertEqual(
            present(auth.get_user_from_token(self.connection, body["access_token"])).username, "alice")

    def test_wrong_credentials_are_unauthorized(self):
        for data in (
            {"username": "alice", "password": "wrong-password"},
            {"username": "nobody", "password": PASSWORD},
        ):
            with self.subTest(data=data):
                response = self.client.post("/token", data=data)

                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.headers["www-authenticate"], "Bearer")

    def test_missing_fields_are_a_validation_error(self):
        response = self.client.post("/token", data={"username": "alice"})

        self.assertEqual(response.status_code, 422)
        self.assertIn("detail", response.json())

    def test_token_endpoint_does_not_need_a_csrf_token(self):
        response = self.client.post(
            "/token", data={"username": "alice", "password": PASSWORD})

        self.assertEqual(response.status_code, 200)


class SlidingSessionTests(WebTestCase):
    """A login token that is about to expire is renewed on the next page request."""

    def set_token(self, expires_delta, username="alice", logged_in_ago=timedelta(hours=1)):
        """Put a login cookie in the client: it expires in `expires_delta`, and the real login was `logged_in_ago`."""
        token = auth.create_access_token(
            {"sub": username, "auth_time": int(time.time() - logged_in_ago.total_seconds())},
            expires_delta=expires_delta,
        )
        self.client.cookies.clear()
        self.client.cookies.set(AUTH_COOKIE, token)
        return token

    def renewed_token(self, response):
        header = response.headers.get("set-cookie", "")
        match = re.search(rf"{AUTH_COOKIE}=([^;]+)", header)
        return match.group(1) if match else None

    def setUp(self):
        super().setUp()
        auth.create_user(self.connection, "alice", PASSWORD)

    def test_fresh_login_token_is_not_renewed(self):
        self.assertEqual(self.login().status_code, 303)

        response = self.client.get("/account")

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.renewed_token(response))

    def claims(self, token):
        return jwt.decode(token, auth.SECRET_KEY, algorithms=[auth.ALGORITHM])

    def test_login_records_the_login_time_in_the_token(self):
        before = int(time.time())
        self.assertEqual(self.login().status_code, 303)

        claims = self.claims(self.client.cookies[AUTH_COOKIE])

        self.assertGreaterEqual(claims["auth_time"], before)
        self.assertLessEqual(claims["auth_time"], time.time())
        self.assertAlmostEqual(claims["exp"], time.time() + 24 * 3600, delta=5)

    def test_token_with_less_than_half_its_life_left_is_renewed(self):
        old = self.set_token(timedelta(hours=1), logged_in_ago=timedelta(hours=23))

        response = self.client.get("/account")

        self.assertEqual(response.status_code, 200)
        new = self.renewed_token(response)
        self.assertIsNotNone(new)
        self.assertNotEqual(new, old)
        self.assertEqual(present(auth.get_user_from_token(self.connection, new)).username, "alice")
        claims = self.claims(new)
        self.assertGreater(claims["exp"] - time.time(), 23 * 3600)
        self.assertEqual(claims["auth_time"], self.claims(old)["auth_time"])
        header = response.headers["set-cookie"]
        self.assertIn("HttpOnly", header)
        self.assertIn("SameSite=lax", header)
        self.assertIn(f"Max-Age={auth.ACCESS_TOKEN_EXPIRE_SECONDS}", header)

    def test_renewed_token_keeps_the_session_alive(self):
        self.set_token(timedelta(hours=1), logged_in_ago=timedelta(hours=23))
        response = self.client.get("/account")
        self.client.cookies.set(AUTH_COOKIE, self.renewed_token(response))

        self.assertEqual(self.client.get("/account").status_code, 200)
        self.assertIsNone(self.renewed_token(self.client.get("/account")))

    def test_renewal_is_capped_at_seven_days_after_the_login(self):
        old = self.set_token(timedelta(hours=1), logged_in_ago=timedelta(days=7) - timedelta(hours=5))

        new = self.renewed_token(self.client.get("/account"))

        claims = self.claims(new)
        self.assertEqual(claims["exp"], claims["auth_time"] + 7 * 24 * 3600)
        self.assertAlmostEqual(claims["exp"], time.time() + 5 * 3600, delta=5)
        self.assertEqual(claims["auth_time"], self.claims(old)["auth_time"])

    def test_no_renewal_once_the_cap_is_reached(self):
        self.set_token(timedelta(hours=1), logged_in_ago=timedelta(days=7) - timedelta(hours=1))

        response = self.client.get("/account")

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.renewed_token(response))

    def test_no_renewal_after_the_cap(self):
        self.set_token(timedelta(hours=1), logged_in_ago=timedelta(days=8))

        response = self.client.get("/account")

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.renewed_token(response))

    def at(self, now):
        """Make the auth module think it is `now` (epoch seconds)."""
        return patch.multiple(
            auth,
            time=SimpleNamespace(time=lambda: now),
            datetime=SimpleNamespace(now=lambda tz=None: datetime.fromtimestamp(now, tz)),
        )

    def test_a_session_ends_seven_days_after_login_however_active(self):
        started = time.time()
        with self.at(started):
            self.assertEqual(self.login().status_code, 303)
        token = self.client.cookies[AUTH_COOKIE]
        # an active user comes back every 13 hours; the renewals must stop at 7 days
        now = started
        while True:
            now += 13 * 3600
            self.assertLess(now, started + 8 * 24 * 3600, "session never ended")
            self.client.cookies.clear()
            self.client.cookies.set(AUTH_COOKIE, token)
            with self.at(now):
                response = self.client.get("/account")
            renewed = self.renewed_token(response)
            if renewed is None:
                break
            token = renewed
        self.assertEqual(self.claims_ignoring_expiry(token)["exp"], int(started) + 7 * 24 * 3600)
        self.assertGreater(now, started + 6 * 24 * 3600)

    def claims_ignoring_expiry(self, token):
        return jwt.decode(
            token, auth.SECRET_KEY, algorithms=[auth.ALGORITHM], options={"verify_exp": False})

    def test_token_without_a_login_time_is_not_renewed(self):
        token = auth.create_access_token({"sub": "alice"}, timedelta(hours=1))
        self.client.cookies.clear()
        self.client.cookies.set(AUTH_COOKIE, token)

        response = self.client.get("/account")

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.renewed_token(response))

    def test_token_with_more_than_half_its_life_left_is_not_renewed(self):
        self.set_token(timedelta(hours=20))

        self.assertIsNone(self.renewed_token(self.client.get("/account")))

    def test_expired_token_is_not_renewed(self):
        self.set_token(timedelta(minutes=-1))

        response = self.client.get("/account")

        self.assertEqual(response.status_code, 303)
        self.assertIsNone(self.renewed_token(response))

    def test_token_of_a_deleted_user_is_not_renewed(self):
        self.set_token(timedelta(hours=1), username="ghost")

        response = self.client.get("/account")

        self.assertEqual(response.status_code, 303)
        self.assertIsNone(self.renewed_token(response))

    def test_landing_and_login_pages_renew_a_token_too(self):
        for url in ("/", "/login"):
            with self.subTest(url=url):
                self.set_token(timedelta(hours=1), logged_in_ago=timedelta(hours=23))
                response = self.client.get(url)

                self.assertEqual(response.status_code, 303)
                self.assertIsNotNone(self.renewed_token(response))

    def test_logout_still_clears_the_cookie(self):
        self.set_token(timedelta(hours=1))
        token = self.csrf_token("/account")

        response = self.client.post("/logout", data={"csrf_token": token})

        self.assertIn("Max-Age=0", response.headers["set-cookie"])

    def test_pages_without_a_cookie_set_no_cookie_from_this_feature(self):
        response = self.client.get("/login")

        self.assertNotIn(AUTH_COOKIE, response.headers.get("set-cookie", ""))

    def test_bearer_api_tokens_are_not_renewed(self):
        token = auth.create_access_token({"sub": "alice"}, timedelta(hours=1))

        response = TestClient(app).get("/api/health", headers={"Authorization": f"Bearer {token}"})

        self.assertNotIn("set-cookie", response.headers)


class WebSocketTests(WebTestCase):
    """/ws is for logged-in users and closes when their login token expires."""

    def setUp(self):
        super().setUp()
        auth.create_user(self.connection, "alice", PASSWORD)

    def assert_rejected(self):
        with self.assertRaises(WebSocketDisconnect) as caught:
            with self.client.websocket_connect("/ws"):
                pass
        self.assertEqual(caught.exception.code, 1008)

    def test_anonymous_connection_is_rejected(self):
        self.assert_rejected()

    def test_garbage_and_expired_tokens_are_rejected(self):
        expired = auth.create_access_token({"sub": "alice"}, timedelta(minutes=-1))
        for token in ("not-a-jwt", expired):
            with self.subTest(token=token[:10]):
                self.client.cookies.set(AUTH_COOKIE, token)
                self.assert_rejected()

    def test_token_of_an_unknown_user_is_rejected(self):
        self.client.cookies.set(AUTH_COOKIE, auth.create_access_token({"sub": "ghost"}))

        self.assert_rejected()

    def test_logged_in_user_can_connect_and_is_tracked(self):
        self.login()
        manager = ws.manager

        with self.client.websocket_connect("/ws") as websocket:
            self.assertEqual(len(manager.active_connections), 1)
            websocket.send_text("ignored")

        self.assertEqual(len(manager.active_connections), 0)

    def test_connection_is_closed_when_the_token_expires(self):
        self.client.cookies.set(
            AUTH_COOKIE, auth.create_access_token({"sub": "alice"}, timedelta(seconds=2)))

        with self.client.websocket_connect("/ws") as websocket:
            with self.assertRaises(WebSocketDisconnect) as caught:
                websocket.receive_text()

        self.assertEqual(caught.exception.code, 1008)
        self.assertEqual(len(ws.manager.active_connections), 0)


class WebSocketOriginTests(WebTestCase):
    """/ws refuses handshakes from other sites, so a visitor's cookie cannot be used from there."""

    def setUp(self):
        super().setUp()
        auth.create_user(self.connection, "alice", PASSWORD)
        self.login()

    def connect(self, origin):
        headers = {} if origin is None else {"Origin": origin}
        return self.client.websocket_connect("/ws", headers=headers)

    def assert_refused(self, origin):
        with self.assertRaises(WebSocketDisconnect) as caught:
            with self.connect(origin):
                pass
        self.assertEqual(caught.exception.code, 1008)
        self.assertEqual(len(ws.manager.active_connections), 0)

    def test_same_origin_is_accepted_whatever_the_case_or_scheme(self):
        # the test client sends Host: testserver
        for origin in ("http://testserver", "HTTP://TestServer", "https://testserver", "http://testserver/"):
            with self.subTest(origin=origin):
                with self.connect(origin):
                    self.assertEqual(len(ws.manager.active_connections), 1)

    def test_requests_without_an_origin_are_accepted(self):
        with self.connect(None):
            self.assertEqual(len(ws.manager.active_connections), 1)

    def test_other_sites_are_refused_even_with_a_valid_login(self):
        for origin in (
            "https://evil.example",
            "http://testserver.evil.example",
            "http://evil.example/testserver",
            "http://testserver@evil.example",
            "http://testserver:8080",
            "null",
            "",
            "not a url",
        ):
            with self.subTest(origin=origin):
                self.assert_refused(origin)

    def test_a_listed_origin_is_accepted_and_others_are_still_refused(self):
        with patch.object(ws, "WS_ALLOWED_ORIGINS", frozenset({"https://jobhub.example.com"})):
            with self.connect("https://JobHub.Example.com/"):
                self.assertEqual(len(ws.manager.active_connections), 1)
            self.assert_refused("https://evil.example")

    def test_the_origin_is_checked_before_the_login(self):
        self.client.cookies.clear()

        with patch.object(ws, "_token_expiry") as lookup:
            self.assert_refused("https://evil.example")

        lookup.assert_not_called()


class HealthTests(unittest.TestCase):
    def test_health_endpoint_reports_ok(self):
        response = TestClient(app).get("/api/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})


if __name__ == "__main__":
    unittest.main()
