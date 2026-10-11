import io
import re
import time
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import jwt
import psycopg
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

import api.auth as auth
import api.ws as ws
import utils.create_admin as create_admin
from api.config import AUTH_COOKIE
from api.forms import LoginFormData, SignupFormData
from api.main import app
from tests.helpers import (
    BAD_TOKENS,
    CSRF_FIELD,
    PASSWORD,
    DatabaseMixin,
    WebMixin,
    present,
    scalar,
)


class PasswordTests:
    def test_hash_verifies_only_the_original_password(self):
        hashed = auth.get_password_hash(PASSWORD)

        assert hashed != PASSWORD
        assert auth.verify_password(PASSWORD, hashed)
        assert not auth.verify_password("wrong-password", hashed)

    def test_hashing_is_salted(self):
        assert auth.get_password_hash(PASSWORD) != auth.get_password_hash(PASSWORD)

    def test_empty_password_is_rejected(self):
        with pytest.raises(ValueError):
            auth.get_password_hash("")


INVALID_CREDENTIALS = [
    {"username": "ab", "password": PASSWORD},
    {"username": "a" * 33, "password": PASSWORD},
    {"username": "bad name!", "password": PASSWORD},
    {"username": "alice", "password": "short"},
    {"username": "alice", "password": "p" * 129},
    {"username": "alice"},
    {"password": PASSWORD},
]


class FormModelTests:
    @pytest.mark.parametrize("model", (SignupFormData, LoginFormData))
    def test_valid_credentials_are_accepted(self, model):
        form = model(username="alice_01", password=PASSWORD)
        assert form.username == "alice_01"

    @pytest.mark.parametrize("model", [SignupFormData, LoginFormData])
    @pytest.mark.parametrize("data", INVALID_CREDENTIALS)
    def test_invalid_credentials_are_rejected(self, model, data):
        with pytest.raises(ValidationError):
            model(**data)


class UserStorageTests(DatabaseMixin):
    def test_create_user_returns_id_and_stores_hash_not_password(self):
        user_id = auth.create_user(self.connection, "alice", PASSWORD)

        assert isinstance(user_id, int)
        username, password_hash, disabled = self.stored_user("alice")
        assert username == "alice"
        assert PASSWORD not in password_hash
        assert auth.verify_password(PASSWORD, password_hash)
        assert not disabled

    def test_duplicate_username_returns_none(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        assert auth.create_user(self.connection, "alice", "another-password") is None

    def test_duplicate_username_is_case_insensitive(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        assert auth.create_user(self.connection, "ALICE", "another-password") is None
        count = scalar(self.connection, "SELECT COUNT(*) FROM users")
        assert count == 1

    def test_create_user_with_empty_password_raises(self):
        with pytest.raises(ValueError):
            auth.create_user(self.connection, "alice", "")

    def test_lookup_returns_user_or_none(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        user = present(auth._get_user_by_username(self.connection, "alice"))
        assert user.username == "alice"
        assert not user.disabled
        assert auth._get_user_by_username(self.connection, "nobody") is None


class AuthenticateUserTests(DatabaseMixin):
    @pytest.fixture(autouse=True)
    def _setup(self, _use_connection):
        auth.create_user(self.connection, "alice", PASSWORD)

    def test_correct_credentials_return_the_user(self):
        user = auth.authenticate_user(self.connection, "alice", PASSWORD)

        assert user.username == "alice"

    def test_username_match_ignores_case(self):
        assert auth.authenticate_user(self.connection, "ALICE", PASSWORD)

    def test_wrong_password_returns_false(self):
        assert not auth.authenticate_user(self.connection, "alice", "wrong-password")

    def test_unknown_user_returns_false(self):
        assert not auth.authenticate_user(self.connection, "nobody", PASSWORD)

    def test_unknown_user_still_runs_a_password_check(self):
        with patch.object(auth, "verify_password", return_value=False) as verify:
            auth.authenticate_user(self.connection, "nobody", PASSWORD)

        verify.assert_called_once_with(PASSWORD, auth.DUMMY_HASH)

    def test_disabled_user_still_authenticates(self):
        self.disable("alice")

        user = auth.authenticate_user(self.connection, "alice", PASSWORD)

        assert user.disabled


class TokenTests(DatabaseMixin):
    @pytest.fixture(autouse=True)
    def _setup(self, _use_connection):
        auth.create_user(self.connection, "alice", PASSWORD)

    def test_token_round_trips_to_the_user(self):
        token = auth.create_access_token({"sub": "alice"})

        assert present(auth.get_user_from_token(self.connection, token)).username == "alice"

    def test_session_token_lasts_24_hours_and_records_the_login_time(self):
        token = auth.create_session_token("alice")

        claims = jwt.decode(token, auth.SECRET_KEY, algorithms=[auth.ALGORITHM])
        assert claims["sub"] == "alice"
        assert claims["auth_time"] == pytest.approx(time.time(), abs=5)
        assert claims["exp"] == pytest.approx(time.time() + 24 * 3600, abs=5)

    def test_session_token_expiry_never_passes_seven_days_after_the_login(self):
        started = time.time() - 6.5 * 24 * 3600

        claims = jwt.decode(
            auth.create_session_token("alice", started), auth.SECRET_KEY, algorithms=[auth.ALGORITHM])

        assert claims["auth_time"] == int(started)
        assert claims["exp"] == int(started) + 7 * 24 * 3600

    @pytest.mark.parametrize("token", (None, "", "not-a-jwt"))
    def test_missing_or_garbage_token_gives_none(self, token):
        assert auth.get_user_from_token(self.connection, token) is None

    def test_expired_token_gives_none(self):
        token = auth.create_access_token(
            {"sub": "alice"}, expires_delta=timedelta(minutes=-1))

        assert auth.get_user_from_token(self.connection, token) is None

    def test_token_signed_with_another_key_gives_none(self):
        with patch.object(auth, "SECRET_KEY", "some-other-secret-key-0123456789abcdef"):
            token = auth.create_access_token({"sub": "alice"})

        assert auth.get_user_from_token(self.connection, token) is None

    def test_token_without_subject_gives_none(self):
        assert auth.get_user_from_token(self.connection, auth.create_access_token({})) is None

    def test_token_for_deleted_user_gives_none(self):
        token = auth.create_access_token({"sub": "ghost"})

        assert auth.get_user_from_token(self.connection, token) is None

    def test_default_expiry_is_fifteen_minutes(self):
        token = auth.create_access_token({"sub": "alice"})
        payload = auth.jwt.decode(token, auth.SECRET_KEY, algorithms=[auth.ALGORITHM])
        remaining = payload["exp"] - auth.datetime.now(auth.UTC).timestamp()

        assert 14 * 60 < remaining <= 15 * 60


class CurrentUserDependencyTests(DatabaseMixin):
    @pytest.fixture(autouse=True)
    def _setup(self, _use_connection):
        auth.create_user(self.connection, "alice", PASSWORD)

    def test_get_current_user_returns_user_for_valid_token(self):
        token = auth.create_access_token({"sub": "alice"})

        user = auth.get_current_user(token, self.connection)

        assert user.username == "alice"

    @pytest.mark.parametrize("token", (None, "bad-token"))
    def test_get_current_user_raises_401_for_missing_or_bad_token(self, token):
        with pytest.raises(HTTPException) as caught:
            auth.get_current_user(token, self.connection)
        assert caught.value.status_code == 401
        assert caught.value.headers == {"WWW-Authenticate": "Bearer"}

    def test_get_current_active_user_allows_enabled_user(self):
        user = present(auth._get_user_by_username(self.connection, "alice"))

        assert auth.get_current_active_user(user) is user

    def test_get_current_active_user_rejects_disabled_user(self):
        self.disable("alice")
        user = present(auth._get_user_by_username(self.connection, "alice"))

        with pytest.raises(HTTPException) as caught:
            auth.get_current_active_user(user)
        assert caught.value.status_code == 400


class RoleTests(DatabaseMixin):
    def role_of(self, username):
        return scalar(
            self.connection, "SELECT role FROM users WHERE username = %s", (username,))

    def test_users_are_drivers_by_default(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        assert self.role_of("alice") == "driver"
        assert present(auth._get_user_by_username(self.connection, "alice")).role == "driver"

    def test_trusted_code_can_create_an_admin(self):
        auth.create_user(self.connection, "boss", PASSWORD, role="admin")

        assert present(auth._get_user_by_username(self.connection, "boss")).role == "admin"

    def test_unknown_roles_are_rejected(self):
        with pytest.raises(ValueError):
            auth.create_user(self.connection, "alice", PASSWORD, role="superuser")  # ty: ignore[invalid-argument-type]
        assert self.stored_user("alice") is None

    def test_database_constraint_rejects_unknown_roles(self):
        with pytest.raises(psycopg.errors.CheckViolation):
            self.connection.execute(
                "INSERT INTO users (username, password_hash, role) VALUES ('x', 'h', 'superuser')")
        self.connection.rollback()

    def test_set_user_role_changes_role_and_reports_missing_users(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        assert auth.set_user_role(self.connection, "alice", "admin")
        assert self.role_of("alice") == "admin"
        assert not auth.set_user_role(self.connection, "nobody", "admin")

    def test_role_dependencies_allow_only_the_matching_role(self):
        auth.create_user(self.connection, "alice", PASSWORD)
        auth.create_user(self.connection, "boss", PASSWORD, role="admin")
        driver = present(auth._get_user_by_username(self.connection, "alice"))
        admin = present(auth._get_user_by_username(self.connection, "boss"))

        assert auth.get_current_driver(driver) is driver
        assert auth.get_current_admin(admin) is admin
        for dependency, user in (
            (auth.get_current_admin, driver),
            (auth.get_current_driver, admin),
        ):
            with pytest.raises(HTTPException) as caught:
                dependency(user)
            assert caught.value.status_code == 403

    def test_role_comes_from_the_database_not_the_token(self):
        auth.create_user(self.connection, "alice", PASSWORD)
        token = auth.create_access_token({"sub": "alice", "role": "admin"})

        assert present(auth.get_user_from_token(self.connection, token)).role == "driver"
        auth.set_user_role(self.connection, "alice", "admin")
        assert present(auth.get_user_from_token(self.connection, token)).role == "admin"


class CreateAdminTests(DatabaseMixin):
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

        assert code == 0
        assert self.role_of("boss") == "admin"
        assert auth.authenticate_user(self.connection, "boss", PASSWORD)

    def test_password_is_stored_hashed(self):
        self.run_cli("boss")

        assert PASSWORD not in self.stored_user("boss")[1]

    def test_mismatched_confirmation_creates_nothing(self):
        code, error = self.run_cli("boss", passwords=(PASSWORD, "different-pass"))

        assert code == 1
        assert "do not match" in error
        assert self.role_of("boss") is None

    @pytest.mark.parametrize("username, password", (("ab", PASSWORD), ("boss", "short")))
    def test_invalid_username_or_password_creates_nothing(self, username, password):
        code, error = self.run_cli(username, passwords=(password, password))

        assert code == 1
        assert "Invalid" in error
        assert self.role_of(username) is None

    def test_existing_user_is_not_changed_without_promote(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        code, error = self.run_cli("alice")

        assert code == 1
        assert "--promote" in error
        assert self.role_of("alice") == "driver"

    def test_promote_asks_for_confirmation_then_keeps_password(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        code, _ = self.run_cli("alice", "--promote", passwords=())

        assert code == 0
        assert len(self.asked) == 1
        assert "'alice' (driver)" in self.asked[0]
        assert self.role_of("alice") == "admin"
        assert auth.authenticate_user(self.connection, "alice", PASSWORD)

    def test_promote_accepts_yes_in_any_case(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        code, _ = self.run_cli("alice", "--promote", passwords=(), answer=" YES ")

        assert code == 0
        assert self.role_of("alice") == "admin"

    @pytest.mark.parametrize("answer", ("", "n", "no", "maybe", EOFError()), ids=repr)
    def test_promote_is_cancelled_unless_the_answer_is_yes(self, answer):
        auth.create_user(self.connection, "alice", PASSWORD)
        code, error = self.run_cli(
            "alice", "--promote", passwords=(), answer=answer)

        assert code == 1
        assert "Cancelled" in error
        assert self.role_of("alice") == "driver"

    def test_promote_with_yes_flag_skips_the_prompt(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        code, _ = self.run_cli("alice", "--promote", "--yes", passwords=())

        assert code == 0
        assert self.asked == []
        assert self.role_of("alice") == "admin"

    def test_promoting_an_admin_needs_no_prompt(self):
        auth.create_user(self.connection, "boss", PASSWORD, role="admin")

        code, _ = self.run_cli("boss", "--promote", passwords=())

        assert code == 0
        assert self.asked == []

    def test_promote_unknown_user_fails(self):
        code, error = self.run_cli("nobody", "--promote", passwords=())

        assert code == 1
        assert "does not exist" in error


class SignupRouteTests(WebMixin):
    def test_signup_page_renders_form_with_csrf_token(self):
        response = self.client.get("/signup")

        assert response.status_code == 200
        assert 'action="/signup"' in response.text
        assert CSRF_FIELD.search(response.text)

    def test_signup_creates_user_and_redirects_to_login(self):
        response = self.signup()

        assert response.status_code == 303
        assert response.headers["location"] == "/login?created=true"
        assert self.stored_user("alice") is not None

    def test_signup_does_not_log_the_user_in(self):
        response = self.signup()

        assert AUTH_COOKIE not in response.headers.get("set-cookie", "")
        assert self.client.get("/account").status_code == 303

    def test_signup_stores_a_hash_not_the_password(self):
        self.signup()

        assert PASSWORD not in self.stored_user("alice")[1]

    def test_signup_always_creates_a_driver(self):
        self.signup()

        assert present(auth._get_user_by_username(self.connection, "alice")).role == "driver"

    @pytest.mark.parametrize("forged", ("admin", "superuser"))
    def test_forged_role_field_in_signup_is_ignored(self, forged):
        username = f"user_{forged}"
        response = self.post_form(
            "/signup", page="/signup",
            username=username, password=PASSWORD, role=forged)

        assert response.status_code == 303
        assert present(auth._get_user_by_username(self.connection, username)).role == "driver"

    def test_duplicate_username_is_a_conflict_and_keeps_username(self):
        self.signup()

        response = self.signup(password="another-password")

        assert response.status_code == 409
        assert "Username is already taken" in response.text
        assert 'value="alice"' in response.text

    def test_duplicate_username_check_ignores_case(self):
        self.signup()

        assert self.signup(username="ALICE").status_code == 409

    @pytest.mark.parametrize(
        "fields",
        [
            pytest.param({"username": "ab", "password": PASSWORD}, id="short username"),
            pytest.param({"username": "bad name!", "password": PASSWORD}, id="bad characters"),
            pytest.param({"username": "alice", "password": "short"}, id="short password"),
            pytest.param({"username": "alice", "password": "p" * 129}, id="long password"),
            pytest.param({"username": "alice"}, id="missing password"),
            pytest.param({"password": PASSWORD}, id="missing username"),
        ],
    )
    def test_invalid_input_rerenders_form_with_error(self, fields):
        response = self.post_form("/signup", **fields)

        assert response.status_code == 422
        assert "3-32 letters, digits or underscores" in response.text
        assert self.stored_user(fields.get("username", "")) is None

    def test_invalid_signup_keeps_the_submitted_username(self):
        response = self.post_form("/signup", username="bad name!", password=PASSWORD)

        assert 'value="bad name!"' in response.text

    def test_long_username_is_not_echoed_in_full(self):
        response = self.post_form("/signup", username="x" * 500, password=PASSWORD)

        assert response.status_code == 422
        assert "x" * 32 in response.text
        assert "x" * 33 not in response.text

    def test_bad_csrf_token_is_rejected(self):
        self.client.get("/signup")

        response = self.client.post(
            "/signup",
            data={"csrf_token": "forged", "username": "alice", "password": PASSWORD},
        )

        assert response.status_code == 401
        assert self.stored_user("alice") is None

    def test_missing_csrf_token_is_rejected(self):
        self.client.get("/signup")

        response = self.client.post(
            "/signup", data={"username": "alice", "password": PASSWORD})

        assert response.status_code >= 400
        assert self.stored_user("alice") is None


class LoginRouteTests(WebMixin):
    def test_login_page_renders_form_with_csrf_token(self):
        response = self.client.get("/login")

        assert response.status_code == 200
        assert 'action="/login"' in response.text
        assert CSRF_FIELD.search(response.text)

    def test_login_page_shows_notice_after_signup(self):
        plain = self.client.get("/login")
        created = self.client.get("/login?created=true")

        assert plain.text != created.text

    def test_successful_login_sets_session_cookie_and_redirects(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        response = self.login()

        assert response.status_code == 303
        assert response.headers["location"] == "/account"
        set_cookie = response.headers["set-cookie"]
        assert f"{AUTH_COOKIE}=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=lax" in set_cookie
        assert re.search(r"Max-Age=86400", set_cookie)

    def test_session_cookie_holds_a_token_for_the_user(self):
        self.create_and_login()

        token = self.client.cookies.get(AUTH_COOKIE)

        assert present(auth.get_user_from_token(self.connection, token)).username == "alice"

    def test_login_ignores_username_case(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        assert self.login(username="ALICE").status_code == 303

    def test_wrong_password_is_unauthorized_and_sets_no_cookie(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        response = self.login(password="wrong-password")

        assert response.status_code == 401
        assert "Incorrect username or password" in response.text
        assert 'value="alice"' in response.text
        assert AUTH_COOKIE not in response.headers.get("set-cookie", "")

    def test_unknown_user_gets_the_same_error_as_wrong_password(self):
        auth.create_user(self.connection, "alice", PASSWORD)

        wrong_password = self.login(password="wrong-password")
        unknown_user = self.login(username="nobody")

        assert unknown_user.status_code == wrong_password.status_code
        assert "Incorrect username or password" in unknown_user.text

    @pytest.mark.parametrize(
        "fields",
        [
            {"username": "alice", "password": "short"},
            {"username": "ab", "password": PASSWORD},
            {"username": "alice"},
            {"password": PASSWORD},
        ],
    )
    def test_invalid_login_input_gets_the_generic_error(self, fields):
        response = self.post_form("/login", **fields)

        assert response.status_code == 401
        assert "Incorrect username or password" in response.text
        assert AUTH_COOKIE not in response.headers.get("set-cookie", "")

    def test_long_username_is_not_echoed_in_full(self):
        response = self.login(username="x" * 500)

        assert response.status_code == 401
        assert "x" * 33 not in response.text

    def test_disabled_user_can_still_log_in(self):
        auth.create_user(self.connection, "alice", PASSWORD)
        self.disable("alice")

        response = self.login()

        assert response.status_code == 303
        assert response.headers["location"] == "/account"
        assert self.client.get("/account").status_code == 200

    def test_bad_csrf_token_is_rejected(self):
        auth.create_user(self.connection, "alice", PASSWORD)
        self.client.get("/login")

        response = self.client.post(
            "/login",
            data={"csrf_token": "forged", "username": "alice", "password": PASSWORD},
        )

        assert response.status_code == 401
        assert AUTH_COOKIE not in response.headers.get("set-cookie", "")

    def test_logged_in_user_is_redirected_away_from_login_page(self):
        self.create_and_login()

        response = self.client.get("/login")

        assert response.status_code == 303
        assert response.headers["location"] == "/account"

    def test_invalid_session_cookie_still_shows_login_page(self):
        self.client.cookies.set(AUTH_COOKIE, "not-a-jwt")

        assert self.client.get("/login").status_code == 200


class LogoutRouteTests(WebMixin):
    def test_logout_clears_cookie_and_redirects_home(self):
        self.create_and_login()

        response = self.post_form("/logout", page="/account")

        assert response.status_code == 303
        assert response.headers["location"] == "/"
        assert re.search(rf"{AUTH_COOKIE}=(\"\")?;", response.headers["set-cookie"])
        assert "Max-Age=0" in response.headers["set-cookie"]

    def test_account_is_inaccessible_after_logout(self):
        self.create_and_login()

        self.post_form("/logout", page="/account")
        response = self.client.get("/account")

        assert response.status_code == 303
        assert response.headers["location"] == "/login"

    def test_logout_requires_a_valid_csrf_token(self):
        self.create_and_login()
        self.client.get("/account")

        response = self.client.post("/logout", data={"csrf_token": "forged"})

        assert response.status_code == 401
        assert self.client.get("/account").status_code == 200

    def test_logout_without_a_session_still_redirects_home(self):
        response = self.post_form("/logout", page="/login")

        assert response.status_code == 303
        assert response.headers["location"] == "/"


class AccountPageTests(WebMixin):
    def test_anonymous_user_is_redirected_to_login(self):
        response = self.client.get("/account")

        assert response.status_code == 303
        assert response.headers["location"] == "/login"

    def test_logged_in_user_sees_their_account(self):
        self.create_and_login()

        response = self.client.get("/account")

        assert response.status_code == 200
        assert "alice" in response.text
        assert 'action="/logout"' in response.text
        assert CSRF_FIELD.search(response.text)

    @BAD_TOKENS
    def test_invalid_or_expired_cookie_redirects_to_login(self, token):
        auth.create_user(self.connection, "alice", PASSWORD)
        self.client.cookies.set(AUTH_COOKIE, token)

        response = self.client.get("/account")

        assert response.status_code == 303
        assert response.headers["location"] == "/login"

    def test_cookie_for_a_deleted_user_redirects_to_login(self):
        self.create_and_login()
        self.connection.execute("DELETE FROM users")
        self.connection.commit()

        assert self.client.get("/account").status_code == 303

    def test_landing_page_offers_login_and_signup_to_anonymous_user(self):
        response = self.client.get("/")

        assert response.status_code == 200
        assert 'href="/login"' in response.text
        assert 'href="/signup"' in response.text

    def test_landing_page_redirects_logged_in_user_to_account(self):
        self.create_and_login()

        response = self.client.get("/")

        assert response.status_code == 303
        assert response.headers["location"] == "/account"

    def test_landing_page_shows_landing_for_invalid_cookie(self):
        self.client.cookies.set(AUTH_COOKIE, "not-a-jwt")

        assert self.client.get("/").status_code == 200


class TokenEndpointTests(WebMixin):
    @pytest.fixture(autouse=True)
    def _setup(self, _use_client):
        auth.create_user(self.connection, "alice", PASSWORD)

    def test_valid_credentials_return_a_bearer_token(self):
        response = self.client.post(
            "/token", data={"username": "alice", "password": PASSWORD})

        assert response.status_code == 200
        body = response.json()
        assert body["token_type"] == "bearer"
        assert present(auth.get_user_from_token(self.connection, body["access_token"])).username == "alice"

    @pytest.mark.parametrize(
        "data",
        (
            {"username": "alice", "password": "wrong-password"},
            {"username": "nobody", "password": PASSWORD},
        ),
    )
    def test_wrong_credentials_are_unauthorized(self, data):
        response = self.client.post("/token", data=data)

        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"

    def test_missing_fields_are_a_validation_error(self):
        response = self.client.post("/token", data={"username": "alice"})

        assert response.status_code == 422
        assert "detail" in response.json()

    def test_token_endpoint_does_not_need_a_csrf_token(self):
        response = self.client.post(
            "/token", data={"username": "alice", "password": PASSWORD})

        assert response.status_code == 200


class SlidingSessionTests(WebMixin):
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

    @pytest.fixture(autouse=True)
    def _setup(self, _use_client):
        auth.create_user(self.connection, "alice", PASSWORD)

    def test_fresh_login_token_is_not_renewed(self):
        assert self.login().status_code == 303

        response = self.client.get("/account")

        assert response.status_code == 200
        assert self.renewed_token(response) is None

    def claims(self, token):
        return jwt.decode(token, auth.SECRET_KEY, algorithms=[auth.ALGORITHM])

    def test_login_records_the_login_time_in_the_token(self):
        before = int(time.time())
        assert self.login().status_code == 303

        claims = self.claims(self.client.cookies[AUTH_COOKIE])

        assert claims["auth_time"] >= before
        assert claims["auth_time"] <= time.time()
        assert claims["exp"] == pytest.approx(time.time() + 24 * 3600, abs=5)

    def test_token_with_less_than_half_its_life_left_is_renewed(self):
        old = self.set_token(timedelta(hours=1), logged_in_ago=timedelta(hours=23))

        response = self.client.get("/account")

        assert response.status_code == 200
        new = self.renewed_token(response)
        assert new is not None
        assert new != old
        assert present(auth.get_user_from_token(self.connection, new)).username == "alice"
        claims = self.claims(new)
        assert claims["exp"] - time.time() > 23 * 3600
        assert claims["auth_time"] == self.claims(old)["auth_time"]
        header = response.headers["set-cookie"]
        assert "HttpOnly" in header
        assert "SameSite=lax" in header
        assert f"Max-Age={auth.ACCESS_TOKEN_EXPIRE_SECONDS}" in header

    def test_renewed_token_keeps_the_session_alive(self):
        self.set_token(timedelta(hours=1), logged_in_ago=timedelta(hours=23))
        response = self.client.get("/account")
        self.client.cookies.set(AUTH_COOKIE, self.renewed_token(response))

        assert self.client.get("/account").status_code == 200
        assert self.renewed_token(self.client.get("/account")) is None

    def test_renewal_is_capped_at_seven_days_after_the_login(self):
        old = self.set_token(timedelta(hours=1), logged_in_ago=timedelta(days=7) - timedelta(hours=5))

        new = self.renewed_token(self.client.get("/account"))

        claims = self.claims(new)
        assert claims["exp"] == claims["auth_time"] + 7 * 24 * 3600
        assert claims["exp"] == pytest.approx(time.time() + 5 * 3600, abs=5)
        assert claims["auth_time"] == self.claims(old)["auth_time"]

    def test_no_renewal_once_the_cap_is_reached(self):
        self.set_token(timedelta(hours=1), logged_in_ago=timedelta(days=7) - timedelta(hours=1))

        response = self.client.get("/account")

        assert response.status_code == 200
        assert self.renewed_token(response) is None

    def test_no_renewal_after_the_cap(self):
        self.set_token(timedelta(hours=1), logged_in_ago=timedelta(days=8))

        response = self.client.get("/account")

        assert response.status_code == 200
        assert self.renewed_token(response) is None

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
            assert self.login().status_code == 303
        token = self.client.cookies[AUTH_COOKIE]
        # an active user comes back every 13 hours; the renewals must stop at 7 days
        now = started
        while True:
            now += 13 * 3600
            assert now < started + 8 * 24 * 3600, "session never ended"
            self.client.cookies.clear()
            self.client.cookies.set(AUTH_COOKIE, token)
            with self.at(now):
                response = self.client.get("/account")
            renewed = self.renewed_token(response)
            if renewed is None:
                break
            token = renewed
        assert self.claims_ignoring_expiry(token)["exp"] == int(started) + 7 * 24 * 3600
        assert now > started + 6 * 24 * 3600

    def claims_ignoring_expiry(self, token):
        return jwt.decode(
            token, auth.SECRET_KEY, algorithms=[auth.ALGORITHM], options={"verify_exp": False})

    def test_token_without_a_login_time_is_not_renewed(self):
        token = auth.create_access_token({"sub": "alice"}, timedelta(hours=1))
        self.client.cookies.clear()
        self.client.cookies.set(AUTH_COOKIE, token)

        response = self.client.get("/account")

        assert response.status_code == 200
        assert self.renewed_token(response) is None

    def test_token_with_more_than_half_its_life_left_is_not_renewed(self):
        self.set_token(timedelta(hours=20))

        assert self.renewed_token(self.client.get("/account")) is None

    def test_expired_token_is_not_renewed(self):
        self.set_token(timedelta(minutes=-1))

        response = self.client.get("/account")

        assert response.status_code == 303
        assert self.renewed_token(response) is None

    def test_token_of_a_deleted_user_is_not_renewed(self):
        self.set_token(timedelta(hours=1), username="ghost")

        response = self.client.get("/account")

        assert response.status_code == 303
        assert self.renewed_token(response) is None

    @pytest.mark.parametrize("url", ("/", "/login"))
    def test_landing_and_login_pages_renew_a_token_too(self, url):
        self.set_token(timedelta(hours=1), logged_in_ago=timedelta(hours=23))
        response = self.client.get(url)

        assert response.status_code == 303
        assert self.renewed_token(response) is not None

    def test_logout_still_clears_the_cookie(self):
        self.set_token(timedelta(hours=1))
        token = self.csrf_token("/account")

        response = self.client.post("/logout", data={"csrf_token": token})

        assert "Max-Age=0" in response.headers["set-cookie"]

    def test_pages_without_a_cookie_set_no_cookie_from_this_feature(self):
        response = self.client.get("/login")

        assert AUTH_COOKIE not in response.headers.get("set-cookie", "")

    def test_bearer_api_tokens_are_not_renewed(self):
        token = auth.create_access_token({"sub": "alice"}, timedelta(hours=1))

        response = TestClient(app).get("/api/health", headers={"Authorization": f"Bearer {token}"})

        assert "set-cookie" not in response.headers


class WebSocketTests(WebMixin):
    """/ws is for logged-in users and closes when their login token expires."""

    @pytest.fixture(autouse=True)
    def _setup(self, _use_client):
        auth.create_user(self.connection, "alice", PASSWORD)

    def assert_rejected(self):
        with pytest.raises(WebSocketDisconnect) as caught:
            with self.client.websocket_connect("/ws"):
                pass
        assert caught.value.code == 1008

    def test_anonymous_connection_is_rejected(self):
        self.assert_rejected()

    @BAD_TOKENS
    def test_garbage_and_expired_tokens_are_rejected(self, token):
        self.client.cookies.set(AUTH_COOKIE, token)

        self.assert_rejected()

    def test_token_of_an_unknown_user_is_rejected(self):
        self.client.cookies.set(AUTH_COOKIE, auth.create_access_token({"sub": "ghost"}))

        self.assert_rejected()

    def test_logged_in_user_can_connect_and_is_tracked(self):
        self.login()
        manager = ws.manager

        with self.client.websocket_connect("/ws") as websocket:
            assert len(manager.active_connections) == 1
            websocket.send_text("ignored")

        assert len(manager.active_connections) == 0

    def test_connection_is_closed_when_the_token_expires(self):
        self.client.cookies.set(
            AUTH_COOKIE, auth.create_access_token({"sub": "alice"}, timedelta(seconds=2)))

        with self.client.websocket_connect("/ws") as websocket:
            with pytest.raises(WebSocketDisconnect) as caught:
                websocket.receive_text()

        assert caught.value.code == 1008
        assert len(ws.manager.active_connections) == 0


class WebSocketOriginTests(WebMixin):
    """/ws refuses handshakes from other sites, so a visitor's cookie cannot be used from there."""

    @pytest.fixture(autouse=True)
    def _setup(self, _use_client):
        auth.create_user(self.connection, "alice", PASSWORD)
        self.login()

    def connect(self, origin):
        headers = {} if origin is None else {"Origin": origin}
        return self.client.websocket_connect("/ws", headers=headers)

    def assert_refused(self, origin):
        with pytest.raises(WebSocketDisconnect) as caught:
            with self.connect(origin):
                pass
        assert caught.value.code == 1008
        assert len(ws.manager.active_connections) == 0

    @pytest.mark.parametrize(
        "origin",
        ["http://testserver", "HTTP://TestServer", "https://testserver", "http://testserver/"],
    )
    def test_same_origin_is_accepted_whatever_the_case_or_scheme(self, origin):
        with self.connect(origin):
            assert len(ws.manager.active_connections) == 1

    def test_requests_without_an_origin_are_accepted(self):
        with self.connect(None):
            assert len(ws.manager.active_connections) == 1

    @pytest.mark.parametrize(
        "origin",
        (
            "https://evil.example",
            "http://testserver.evil.example",
            "http://evil.example/testserver",
            "http://testserver@evil.example",
            "http://testserver:8080",
            "null",
            "",
            "not a url",
        ),
    )
    def test_other_sites_are_refused_even_with_a_valid_login(self, origin):
        self.assert_refused(origin)

    def test_a_listed_origin_is_accepted_and_others_are_still_refused(self):
        with patch.object(ws, "WS_ALLOWED_ORIGINS", frozenset({"https://jobhub.example.com"})):
            with self.connect("https://JobHub.Example.com/"):
                assert len(ws.manager.active_connections) == 1
            self.assert_refused("https://evil.example")

    def test_the_origin_is_checked_before_the_login(self):
        self.client.cookies.clear()

        with patch.object(ws, "_token_expiry") as lookup:
            self.assert_refused("https://evil.example")

        lookup.assert_not_called()


class HealthTests:
    def test_health_endpoint_reports_ok(self):
        response = TestClient(app).get("/api/health")

        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

