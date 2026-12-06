from datetime import datetime

import psycopg
import pytest

import api.auth as auth
import api.rides as rides
from api.config import AUTH_COOKIE
from tests.helpers import (
    CSRF_FIELD,
    PASSWORD,
    DatabaseMixin,
    WebMixin,
    notifications,
    scalar,
)

VALID_RIDE = {
    "pickup_location": "Airport",
    "dropoff_location": "Downtown Hotel",
    "pickup_time": "2030-01-15T14:30",
    "notes": "Two passengers, one large bag",
}


def user_id(connection, username):
    user = auth._get_user_by_username(connection, username)
    assert user is not None, f"No user named {username!r}"
    return user.id


class RideStorageTests(DatabaseMixin):
    @pytest.fixture(autouse=True)
    def _setup(self, _use_connection):
        auth.create_user(self.connection, "boss", PASSWORD, role="admin")
        self.admin_id = user_id(self.connection, "boss")

    def create(self, **overrides):
        values = {
            "pickup_location": "A",
            "dropoff_location": "B",
            "pickup_time": datetime(2030, 1, 1, 10, 0),
            "notes": "",
            "created_by": self.admin_id,
            **overrides,
        }
        return rides.create_ride(self.connection, **values)

    def test_create_ride_returns_id_and_stores_all_fields(self):
        ride_id = self.create(
            pickup_location="Airport",
            dropoff_location="Hotel",
            pickup_time=datetime(2030, 1, 15, 14, 30),
            notes="One bag",
        )

        [ride] = rides.list_rides(self.connection)
        assert ride.id == ride_id
        assert ride.pickup_location == "Airport"
        assert ride.dropoff_location == "Hotel"
        assert ride.pickup_time == datetime(2030, 1, 15, 14, 30)
        assert ride.notes == "One bag"
        assert ride.created_by == self.admin_id

    def test_new_rides_are_open_and_not_taken(self):
        self.create()

        [ride] = rides.list_rides(self.connection)
        assert ride.status == "open"
        assert ride.taken_by is None
        assert ride.taken_by_username is None
        assert ride.taken_at is None

    def take(self, ride_id, driver_id):
        self.connection.execute(
            "UPDATE rides SET status = 'taken', taken_by = %s, taken_at = now() WHERE id = %s",
            (driver_id, ride_id),
        )

    def test_a_taken_ride_shows_who_took_it_and_when(self):
        auth.create_user(self.connection, "alice", PASSWORD)
        driver_id = user_id(self.connection, "alice")
        ride_id = self.create()

        self.take(ride_id, driver_id)

        [ride] = rides.list_rides(self.connection)
        assert ride.status == "taken"
        assert ride.taken_by == driver_id
        assert ride.taken_by_username == "alice"
        assert ride.taken_at is not None

    def test_a_ride_can_be_cancelled(self):
        ride_id = self.create()

        self.connection.execute("UPDATE rides SET status = 'cancelled' WHERE id = %s", (ride_id,))

        assert rides.list_rides(self.connection)[0].status == "cancelled"

    def test_an_unknown_status_is_refused_by_the_database(self):
        ride_id = self.create()

        with pytest.raises(psycopg.errors.CheckViolation):
            self.connection.execute("UPDATE rides SET status = 'lost' WHERE id = %s", (ride_id,))
        self.connection.rollback()

    def test_the_status_column_defaults_to_open(self):
        self.create()

        assert scalar(self.connection, "SELECT status FROM rides") == "open"

    @pytest.mark.parametrize(
        "status, has_driver, has_time",
        [
            pytest.param("taken", False, False, id="taken without who and when"),
            pytest.param("taken", True, False, id="taken without when"),
            pytest.param("taken", False, True, id="taken without who"),
            pytest.param("open", True, False, id="open with a driver"),
            pytest.param("open", False, True, id="open with a time"),
            pytest.param("cancelled", True, True, id="cancelled with a driver"),
        ],
    )
    def test_who_took_a_ride_is_recorded_exactly_while_it_is_taken(
        self, status, has_driver, has_time
    ):
        auth.create_user(self.connection, "alice", PASSWORD)
        driver_id = user_id(self.connection, "alice")
        ride_id = self.create()

        with pytest.raises(psycopg.errors.CheckViolation):
            self.connection.execute(
                "UPDATE rides SET status = %s, taken_by = %s,"
                " taken_at = CASE WHEN %s THEN now() END WHERE id = %s",
                (status, driver_id if has_driver else None, has_time, ride_id),
            )
        self.connection.rollback()

    def test_a_taken_ride_can_return_to_open(self):
        auth.create_user(self.connection, "alice", PASSWORD)
        ride_id = self.create()
        self.take(ride_id, user_id(self.connection, "alice"))

        self.connection.execute(
            "UPDATE rides SET status = 'open', taken_by = NULL, taken_at = NULL WHERE id = %s",
            (ride_id,),
        )

        assert rides.list_rides(self.connection)[0].status == "open"

    def test_rides_are_listed_by_pickup_time(self):
        self.create(pickup_location="late", pickup_time=datetime(2030, 3, 1, 9, 0))
        self.create(pickup_location="early", pickup_time=datetime(2030, 1, 1, 9, 0))
        self.create(pickup_location="middle", pickup_time=datetime(2030, 2, 1, 9, 0))

        assert [ride.pickup_location for ride in rides.list_rides(self.connection)] == \
            ["early", "middle", "late"]

    def test_no_rides_gives_an_empty_list(self):
        assert rides.list_rides(self.connection) == []

    def test_ride_must_belong_to_an_existing_user(self):
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            self.create(created_by=9999)
        self.connection.rollback()


class AdminWebMixin(WebMixin):
    def login_as(self, username, role):
        auth.create_user(self.connection, username, PASSWORD, role=role)
        response = self.login(username)
        assert response.status_code == 303

    def login_admin(self):
        self.login_as("boss", "admin")

    def stored_rides(self):
        return rides.list_rides(self.connection)

    def create_ride(self, **overrides):
        return self.post_form("/admin/rides", page="/admin", **{**VALID_RIDE, **overrides})


class AdminAccessTests(AdminWebMixin):
    @pytest.mark.parametrize("method, url", (("get", "/admin"), ("post", "/admin/rides")))
    def test_anonymous_visitor_is_redirected_to_login(self, method, url):
        response = getattr(self.client, method)(url)

        assert response.status_code == 303
        assert response.headers["location"] == "/login"

    def test_driver_gets_403_on_dashboard(self):
        self.login_as("alice", "driver")

        assert self.client.get("/admin").status_code == 403

    def test_a_forbidden_request_publishes_nothing(self, event_listener):
        self.login_as("alice", "driver")
        token = self.csrf_token("/account")

        self.client.post("/admin/rides", data={"csrf_token": token, **VALID_RIDE})

        assert notifications(event_listener, wait=0.3) == []

    def test_driver_cannot_create_a_ride(self):
        self.login_as("alice", "driver")
        # A driver cannot load the form, so reuse a token from another page
        token = self.csrf_token("/account")

        response = self.client.post(
            "/admin/rides", data={"csrf_token": token, **VALID_RIDE})

        assert response.status_code == 403
        assert self.stored_rides() == []

    @pytest.mark.parametrize("data", [VALID_RIDE, {}], ids=["valid form", "empty form"])
    def test_anonymous_post_is_redirected_and_creates_nothing(self, data):
        token = self.csrf_token("/login")

        response = self.client.post("/admin/rides", data={"csrf_token": token, **data})

        assert response.status_code == 303
        assert response.headers["location"] == "/login"
        assert self.stored_rides() == []

    def test_invalid_session_cookie_is_redirected_to_login(self):
        self.client.cookies.set(AUTH_COOKIE, "not-a-jwt")

        response = self.client.get("/admin")

        assert response.status_code == 303
        assert response.headers["location"] == "/login"

    def test_admin_sees_the_dashboard_with_a_csrf_protected_form(self):
        self.login_admin()

        response = self.client.get("/admin")

        assert response.status_code == 200
        assert 'action="/admin/rides"' in response.text
        assert CSRF_FIELD.search(response.text)
        for field in ("pickup_location", "dropoff_location", "pickup_time", "notes"):
            assert f'name="{field}"' in response.text
        assert "No ride requests yet." in response.text

    def test_admin_link_is_shown_only_to_admins(self):
        self.login_as("alice", "driver")
        driver_home = self.client.get("/account")
        self.client.cookies.clear()
        self.login_admin()
        admin_home = self.client.get("/account")

        assert 'href="/admin"' not in driver_home.text
        assert 'href="/admin"' in admin_home.text


class CreateRideTests(AdminWebMixin):
    @pytest.fixture(autouse=True)
    def _setup(self, _use_client):
        self.login_admin()

    def test_admin_creates_a_ride_and_is_redirected(self):
        response = self.create_ride()

        assert response.status_code == 303
        assert response.headers["location"] == "/admin?created=true"
        [ride] = self.stored_rides()
        assert ride.pickup_location == "Airport"
        assert ride.dropoff_location == "Downtown Hotel"
        assert ride.pickup_time == datetime(2030, 1, 15, 14, 30)
        assert ride.notes == "Two passengers, one large bag"

    def test_creating_a_ride_publishes_an_event_with_only_its_id(self, event_listener):
        self.create_ride()

        [ride] = self.stored_rides()
        assert notifications(event_listener, count=1) == [
            f'{{"type":"ride_created","id":{ride.id}}}'
        ]

    def test_ride_records_the_admin_who_created_it(self):
        self.create_ride()

        [ride] = self.stored_rides()
        assert ride.created_by == user_id(self.connection, "boss")

    def test_new_ride_is_open_and_shown_as_open(self):
        self.create_ride()

        assert self.stored_rides()[0].status == "open"
        page = self.client.get("/admin")
        assert "Open" in page.text
        assert "text-bg-success" in page.text

    def test_cancelled_ride_is_shown_as_cancelled(self):
        self.create_ride()
        self.connection.execute("UPDATE rides SET status = 'cancelled'")
        self.connection.commit()

        page = self.client.get("/admin")

        assert "Cancelled" in page.text
        assert "text-bg-secondary" in page.text
        assert "text-bg-success" not in page.text

    def test_taken_ride_is_shown_with_the_driver_who_took_it(self):
        auth.create_user(self.connection, "alice", PASSWORD)
        self.create_ride()
        self.connection.execute(
            "UPDATE rides SET status = 'taken', taken_at = now(),"
            " taken_by = (SELECT id FROM users WHERE username = 'alice')"
        )
        self.connection.commit()

        page = self.client.get("/admin")

        assert "Taken" in page.text
        assert "by alice" in page.text
        assert "text-bg-primary" in page.text

    def test_the_status_cannot_be_set_through_the_form(self):
        self.create_ride(status="taken", taken_by="1", taken_at="2030-01-01T00:00")

        [ride] = self.stored_rides()
        assert ride.status == "open"
        assert ride.taken_by is None

    def test_created_ride_is_listed_on_the_dashboard(self):
        self.create_ride()

        page = self.client.get("/admin?created=true")

        assert "Ride request created." in page.text
        for text in ("Airport", "Downtown Hotel", "2030-01-15 14:30", "one large bag"):
            assert text in page.text
        assert "No ride requests yet." not in page.text

    def test_notes_are_optional(self):
        response = self.create_ride(notes="")

        assert response.status_code == 303
        assert self.stored_rides()[0].notes == ""

    def test_notes_field_may_be_left_out_entirely(self):
        fields = {k: v for k, v in VALID_RIDE.items() if k != "notes"}

        response = self.post_form("/admin/rides", page="/admin", **fields)

        assert response.status_code == 303

    def test_surrounding_whitespace_is_trimmed(self):
        self.create_ride(
            pickup_location="  Airport  ", dropoff_location=" Hotel ", notes="  hi  ")

        [ride] = self.stored_rides()
        assert (ride.pickup_location, ride.dropoff_location, ride.notes) == \
            ("Airport", "Hotel", "hi")

    def test_accepts_times_with_seconds(self):
        response = self.create_ride(pickup_time="2030-01-15T14:30:45")

        assert response.status_code == 303
        assert self.stored_rides()[0].pickup_time == datetime(2030, 1, 15, 14, 30, 45)

    def test_maximum_length_values_are_accepted(self):
        response = self.create_ride(
            pickup_location="p" * 200, dropoff_location="d" * 200, notes="n" * 1024)

        assert response.status_code == 303

    def test_each_ride_is_stored_separately(self):
        self.create_ride(pickup_location="First")
        self.create_ride(pickup_location="Second", pickup_time="2030-01-10T08:00")

        assert [ride.pickup_location for ride in self.stored_rides()] == ["Second", "First"]

    def test_markup_in_values_is_escaped_on_the_dashboard(self):
        self.create_ride(
            pickup_location="<script>alert(1)</script>", notes="<b>bold</b>")

        page = self.client.get("/admin")

        assert "<script>alert(1)</script>" not in page.text
        assert "<b>bold</b>" not in page.text
        assert "&lt;script&gt;" in page.text


class InvalidRideTests(AdminWebMixin):
    @pytest.fixture(autouse=True)
    def _setup(self, _use_client):
        self.login_admin()

    def test_a_rejected_ride_publishes_nothing(self, event_listener):
        self.assert_rejected(self.create_ride(pickup_location=""))

        assert notifications(event_listener, wait=0.3) == []

    def assert_rejected(self, response):
        assert response.status_code == 422
        assert "Enter a pickup and drop-off location" in response.text
        assert self.stored_rides() == []

    @pytest.mark.parametrize(
        "overrides",
        [
            pytest.param({"pickup_location": ""}, id="blank pickup"),
            pytest.param({"pickup_location": "   "}, id="spaces only pickup"),
            pytest.param({"dropoff_location": ""}, id="blank drop-off"),
            pytest.param({"dropoff_location": "   "}, id="spaces only drop-off"),
            pytest.param({"pickup_time": ""}, id="blank time"),
        ],
    )
    def test_missing_or_blank_required_fields_are_rejected(self, overrides):
        self.assert_rejected(self.create_ride(**overrides))

    @pytest.mark.parametrize("missing", ("pickup_location", "dropoff_location", "pickup_time"))
    def test_missing_fields_are_rejected(self, missing):
        fields = {k: v for k, v in VALID_RIDE.items() if k != missing}

        self.assert_rejected(
            self.post_form("/admin/rides", page="/admin", **fields))

    @pytest.mark.parametrize("value", ("tomorrow", "2030-13-45T25:61", "2030-02-30T10:00", "10:30"))
    def test_invalid_pickup_times_are_rejected(self, value):
        self.assert_rejected(self.create_ride(pickup_time=value))

    @pytest.mark.parametrize("value", ("2030-01-15T14:30Z", "2030-01-15T14:30:00+02:00"))
    def test_time_zone_aware_pickup_times_are_rejected(self, value):
        self.assert_rejected(self.create_ride(pickup_time=value))

    @pytest.mark.parametrize(
        "overrides",
        (
            {"pickup_location": "p" * 201},
            {"dropoff_location": "d" * 201},
            {"notes": "n" * 1025},
        ),
    )
    def test_over_long_values_are_rejected(self, overrides):
        self.assert_rejected(self.create_ride(**overrides))

    def test_form_keeps_what_was_typed(self):
        response = self.create_ride(pickup_time="tomorrow", notes="Keep me")

        assert 'value="Airport"' in response.text
        assert 'value="Downtown Hotel"' in response.text
        assert 'value="tomorrow"' in response.text
        assert "Keep me" in response.text

    def test_echoed_values_are_capped_and_escaped(self):
        response = self.create_ride(
            pickup_location="x" * 5000, notes="<script>alert(1)</script>" + "n" * 5000)

        assert response.status_code == 422
        assert "x" * 201 not in response.text
        assert "n" * 1000 not in response.text
        assert "<script>alert(1)</script>" not in response.text

    def test_rejected_page_still_lists_existing_rides_and_has_a_fresh_token(self):
        self.create_ride(pickup_location="Existing")

        response = self.create_ride(pickup_location="")

        assert "Existing" in response.text
        assert CSRF_FIELD.search(response.text)

    def test_bad_csrf_token_is_rejected(self):
        self.client.get("/admin")

        response = self.client.post(
            "/admin/rides", data={"csrf_token": "forged", **VALID_RIDE})

        assert response.status_code == 401
        assert self.stored_rides() == []

    def test_missing_csrf_token_is_rejected(self):
        self.client.get("/admin")

        response = self.client.post("/admin/rides", data=VALID_RIDE)

        assert response.status_code >= 400
        assert self.stored_rides() == []

    @pytest.mark.parametrize(
        "url", ["/api/rides", "/api/create_ride", "/rides", "/admin/rides.json"])
    def test_there_is_no_json_route_for_creating_rides(self, url):
        response = self.client.post(url, json=VALID_RIDE)

        assert response.status_code in (404, 405)
        assert self.stored_rides() == []

