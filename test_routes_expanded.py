import offline_test_env  # noqa: F401  (must precede app imports)
import csv
import copy
import datetime
import importlib
import io
import os
import unittest
from io import BytesIO
from unittest.mock import patch


os.environ["DISABLE_BACKGROUND_THREADS"] = "1"

website_app = importlib.import_module("website_app")


class ExpandedRouteCoverageTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        website_app.app.config.update(TESTING=True)

    def setUp(self):
        self.app = website_app.app
        self.client = self.app.test_client()
        self.services = self.app.extensions["somewheria_services"]
        with self.services.properties.cache_lock:
            self.original_cache = copy.deepcopy(self.services.properties.cache)
            self.services.properties.cache = []
        # The app is module-level and shared across test files; an earlier
        # test's mocked upstream id listing must not make this file's ids
        # look "known absent". Reset the snapshot like the cache above.
        with self.services.properties._listed_ids_lock:
            self.original_listed_ids = (
                self.services.properties._listed_ids,
                self.services.properties._listed_ids_at,
            )
            self.services.properties._listed_ids = None
        self.original_google_client_id = self.services.config.google_client_id
        self.original_google_client_secret = self.services.config.google_client_secret

    def tearDown(self):
        with self.services.properties.cache_lock:
            self.services.properties.cache = self.original_cache
        with self.services.properties._listed_ids_lock:
            (
                self.services.properties._listed_ids,
                self.services.properties._listed_ids_at,
            ) = self.original_listed_ids
        self.services.config.google_client_id = self.original_google_client_id
        self.services.config.google_client_secret = self.original_google_client_secret

    def login_as(self, role="renter", email=None, name="Test User"):
        email = email or f"{role}@example.com"
        with self.client.session_transaction() as session:
            session["user"] = {
                "id": f"{role}-id",
                "email": email,
                "name": name,
                "role": role,
            }

    def seed_property(self, property_id="prop-1", **overrides):
        property_data = {
            "id": property_id,
            "name": "Maple House",
            "address": "123 Main St",
            "rent": "1500",
            "deposit": "1500",
            "bedrooms": "2",
            "bathrooms": "1",
            "sqft": "900",
            "lease_length": "12 months",
            "included_amenities": ["Parking", "Laundry"],
            "pets_allowed": "Yes",
            "ada_accessible": "Yes",
            "blurb": "A bright rental home.",
            "description": "Comfortable home close to transit.",
            "photos": ["https://example.com/photo1.jpg", "https://example.com/photo2.jpg"],
            "thumbnail": "https://example.com/thumb.jpg",
        }
        property_data.update(overrides)
        with self.services.properties.cache_lock:
            self.services.properties.cache = [property_data]
        return property_data

    def test_login_page_loads(self):
        response = self.client.get("/login")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Login", response.data)

    def test_login_post_redirects_to_manage_listings(self):
        response = self.client.post("/login", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertIn("/manage-listings", response.headers["Location"])

    def test_login_redirects_when_already_authenticated(self):
        self.login_as("renter")

        response = self.client.get("/login", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertIn("/manage-listings", response.headers["Location"])

    def test_login_survives_non_dict_session_user(self):
        # ``login_user`` only ever writes a dict under ``session["user"]``,
        # but a legacy session issued by a pre-dataclass build — or a
        # hand-written test harness that bypassed ``login_user`` — can carry
        # a truthy non-dict value under that key. The old
        # ``(session.get("user") or {}).get("role", "")`` idiom at
        # ``_landing_redirect`` only coerced FALSY shapes to ``{}``; a truthy
        # non-dict (a bare string, a number, a list) sailed past it and
        # crashed ``.get("role", "")`` with ``AttributeError: 'str' object
        # has no attribute 'get'``, 503'ing the post-login redirect via the
        # crash handler's empty response. Isinstance the fallback so the
        # corrupted session degrades to the public landing (``manage_listings``)
        # instead of taking the whole login path down. Mirrors the
        # ``AuthService.current_user`` isinstance guard and the matching
        # ``_refresh_session_role`` fix.
        for bad in ("just-a-string", 42, 3.14, True, ["a", "b"], b"bytes"):
            with self.client.session_transaction() as session:
                session["user"] = bad
            response = self.client.get("/login", follow_redirects=False)
            self.assertEqual(response.status_code, 302, bad)
            # No ``role`` resolved -> falls through to the public landing.
            self.assertIn("/manage-listings", response.headers["Location"], bad)

    def test_logout_clears_session(self):
        self.login_as("renter")

        response = self.client.get("/logout", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertIn("/", response.headers["Location"])
        with self.client.session_transaction() as session:
            self.assertNotIn("user", session)

    def test_logout_drops_every_session_key(self):
        # Logging out must not leave the CSRF token (or half-finished OAuth
        # state) alive for whoever uses the browser next.
        self.login_as("renter")
        with self.client.session_transaction() as session:
            session["_csrf_token"] = "leftover-token"
            session["oauth_state"] = "leftover-state"

        self.client.get("/logout", follow_redirects=False)

        with self.client.session_transaction() as session:
            self.assertEqual(dict(session), {})

    def test_auth_status_returns_unauthenticated_payload(self):
        response = self.client.get("/auth/status")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"authenticated": False, "user": None})

    def test_response_carries_request_id_header(self):
        response = self.client.get("/")
        self.assertTrue(response.headers.get("X-Request-Id"))

    def test_inbound_request_id_is_honored(self):
        response = self.client.get("/", headers={"X-Request-Id": "trace-me-123"})
        self.assertEqual(response.headers.get("X-Request-Id"), "trace-me-123")

    def test_inbound_request_id_strips_unsafe_characters(self):
        # Werkzeug's own validation blocks CR/LF in header values, but plain
        # spaces / colons / brackets pass through untouched. A raw value like
        # "spoof]: FAKE log line [rid" would otherwise land verbatim in
        # ConsoleFormatter's stdout line and let a client author fake audit
        # entries; the sanitizer drops anything outside [A-Za-z0-9._-].
        response = self.client.get(
            "/",
            headers={"X-Request-Id": "spoof]: FAKE injected [rid"},
        )

        self.assertEqual(response.status_code, 200)
        sanitized = response.headers.get("X-Request-Id", "")
        self.assertTrue(sanitized)
        for banned in (" ", ":", "[", "]"):
            self.assertNotIn(banned, sanitized)
        allowed = set(
            "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
        )
        self.assertTrue(all(ch in allowed for ch in sanitized))

    def test_inbound_request_id_fully_unsafe_falls_back_to_generated(self):
        # If every character is stripped (spaces / punctuation only), the
        # sanitized value is empty and we must mint a fresh id — an empty
        # X-Request-Id header would leave downstream log tooling with nothing
        # to correlate against.
        response = self.client.get("/", headers={"X-Request-Id": "   :::   "})

        self.assertEqual(response.status_code, 200)
        sanitized = response.headers.get("X-Request-Id", "")
        self.assertTrue(sanitized)
        for banned in (" ", ":"):
            self.assertNotIn(banned, sanitized)

    def test_request_id_sanitizer_helper(self):
        # Direct unit coverage for the helper — Werkzeug's test client refuses
        # CR/LF in outbound headers, so the log-injection payload we most
        # actually care about (a newline followed by a forged log line) can
        # only be exercised at the function level, not through the client.
        from somewheria_app import _sanitize_request_id

        self.assertEqual(_sanitize_request_id("abc-123"), "abc-123")
        self.assertEqual(_sanitize_request_id("safe.value_1"), "safe.value_1")
        # Newline + forged log line: every unsafe char is stripped.
        self.assertEqual(
            _sanitize_request_id("hack\n[FAKE] injected"),
            "hackFAKEinjected",
        )
        # Empty / non-string inputs collapse to "" (caller then generates one).
        self.assertEqual(_sanitize_request_id(""), "")
        self.assertEqual(_sanitize_request_id(None), "")
        # Enforce the 64-char cap so a hostile client can't bloat log lines.
        self.assertEqual(len(_sanitize_request_id("a" * 200)), 64)

    def test_auth_status_returns_authenticated_payload(self):
        self.login_as("renter", email="renter@example.com", name="Renter User")

        response = self.client.get("/auth/status")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["authenticated"])
        self.assertEqual(payload["user"]["email"], "renter@example.com")
        self.assertEqual(payload["user"]["name"], "Renter User")

    def test_for_rent_page_loads(self):
        self.seed_property()

        with patch.object(self.services.properties, "refresh_cache"):
            response = self.client.get("/for-rent")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Maple House", response.data)

    def test_manage_listings_loads_when_logged_in(self):
        self.login_as("admin", email="admin@example.com")
        self.seed_property()

        response = self.client.get("/manage-listings")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Manage Listings", response.data)
        self.assertIn(b"123 Main St", response.data)

    def test_for_rent_json_returns_cached_properties(self):
        self.seed_property(included_amenities={"Parking", "Laundry"})

        with patch.object(self.services.properties, "refresh_cache"):
            response = self.client.get("/for-rent.json")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["name"], "Maple House")
        self.assertCountEqual(payload[0]["included_amenities"], ["Parking", "Laundry"])

    def test_for_rent_serves_cached_properties_when_upstream_is_down(self):
        # Regression: a transient upstream outage used to blank the
        # listing page because ``_fetch_property_ids`` swallowed the
        # exception and ``refresh_cache`` then overwrote the cache with
        # an empty list. Now the upstream failure propagates as
        # ``UpstreamUnavailable``, the route's try/except catches it,
        # and the previously-cached properties remain visible.
        from somewheria_app.services.properties import UpstreamUnavailable

        self.seed_property()
        with patch.object(
            self.services.properties,
            "refresh_cache",
            side_effect=UpstreamUnavailable("upstream down"),
        ):
            response = self.client.get("/for-rent")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Maple House", response.data)

    def test_for_rent_json_serves_cached_properties_when_upstream_is_down(self):
        from somewheria_app.services.properties import UpstreamUnavailable

        self.seed_property()
        with patch.object(
            self.services.properties,
            "refresh_cache",
            side_effect=UpstreamUnavailable("upstream down"),
        ):
            response = self.client.get("/for-rent.json")

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["name"], "Maple House")

    def test_for_rent_refresh_uses_anonymous_actor_when_logged_out(self):
        with patch.object(self.services.properties, "trigger_background_refresh") as trigger_mock:
            response = self.client.get("/for-rent-refresh.json")

        self.assertEqual(response.status_code, 200)
        trigger_mock.assert_called_once_with("anonymous")

    def test_for_rent_refresh_uses_logged_in_email(self):
        self.login_as("admin", email="admin@example.com")
        with patch.object(self.services.properties, "trigger_background_refresh") as trigger_mock:
            response = self.client.get("/for-rent-refresh.json")

        self.assertEqual(response.status_code, 200)
        trigger_mock.assert_called_once_with("admin@example.com")

    def test_property_details_renders_existing_property(self):
        self.seed_property()
        with patch.object(self.services.appointments, "load", return_value={"prop-1": {"2030-01-10"}}):
            response = self.client.get("/property/prop-1")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Maple House", response.data)
        self.assertIn(b"ADA accessible", response.data)
        self.assertIn(b"Yes", response.data)

    def test_property_details_omits_past_booked_dates(self):
        # Only upcoming bookings are needed to grey out the calendar; the
        # listing's past viewing history must not be published to anonymous
        # visitors in the page's ``bookedDates`` JSON.
        self.seed_property()
        today = datetime.date.today()
        past = (today - datetime.timedelta(days=30)).isoformat()
        future = (today + datetime.timedelta(days=10)).isoformat()
        with patch.object(
            self.services.appointments, "load", return_value={"prop-1": {past, future}}
        ):
            response = self.client.get("/property/prop-1")

        self.assertEqual(response.status_code, 200)
        self.assertIn(future.encode(), response.data)
        self.assertNotIn(past.encode(), response.data)

    def test_property_details_returns_404_when_property_missing(self):
        # Not in cache AND the direct fetch finds nothing -> 404.
        with patch.object(self.services.properties, "fetch_property_record", return_value=None):
            response = self.client.get("/property/missing-prop")

        self.assertEqual(response.status_code, 404)
        self.assertIn(b"Property not found", response.data)

    def test_property_details_skips_direct_fetch_for_known_absent_id(self):
        # A recent upstream id listing says this id doesn't exist, so the
        # unauthenticated cache-miss path must 404 without an outbound call.
        with patch.object(self.services.properties, "is_known_absent", return_value=True), patch.object(
            self.services.properties, "fetch_property_record"
        ) as fetch_mock:
            response = self.client.get("/property/wp-login")

        self.assertEqual(response.status_code, 404)
        fetch_mock.assert_not_called()

    def test_property_details_percent_encoded_newline_never_reaches_upstream(self):
        # Flask's default string converter decodes ``%0A`` and routes
        # "/property/prop-1%0A" with uuid="prop-1\n". The cold-cache direct
        # fetch must refuse that id instead of relaying it upstream.
        with patch("somewheria_app.services.properties.requests.get") as get_mock:
            response = self.client.get("/property/prop-1%0A")

        self.assertEqual(response.status_code, 404)
        get_mock.assert_not_called()

    def test_property_details_falls_back_to_direct_fetch_on_cold_cache(self):
        # Cache empty (e.g. right after a restart), but a direct fetch finds
        # the listing — the page must render, not 404, so crawlers/shared
        # links hitting the URL directly still work.
        record = {
            "id": "prop-9",
            "name": "Cold Cache Cottage",
            "address": "9 Restart Rd",
            "rent": "1200",
            "bedrooms": "1",
            "bathrooms": "1",
            "sqft": "600",
            "lease_length": "12 months",
            "pets_allowed": "No",
        }
        with patch.object(self.services.properties, "get_property", return_value=None), patch.object(
            self.services.properties, "fetch_property_record", return_value=record
        ) as fetch_mock, patch.object(self.services.appointments, "load", return_value={}):
            response = self.client.get("/property/prop-9")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Cold Cache Cottage", response.data)
        fetch_mock.assert_called_once_with("prop-9")

    def test_schedule_appointment_rejects_invalid_date(self):
        response = self.client.post(
            "/property/prop-1/schedule",
            json={
                "name": "Alex",
                "date": "not-a-date",
                "contact_method": "email",
                "contact_info": "alex@example.com",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "Invalid date.")

    def test_schedule_appointment_rejects_non_string_json_fields_cleanly(self):
        # A JSON body can smuggle a truthy non-string value under any field
        # (``{"name": 42, ...}``). The handler's old ``(x or "").strip()``
        # idiom crashed with AttributeError on the non-string, and the
        # crash handler turned the unauthenticated POST into an empty 503
        # (plus an admin crash email per fingerprint). We now coerce
        # non-strings so bad input falls out as a clean JSON error response
        # instead of blowing up. Each field is probed in isolation so a
        # future regression on only one of them still gets caught.
        future_date = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        base = {
            "name": "Alex",
            "date": future_date,
            "contact_method": "email",
            "contact_info": "alex@example.com",
        }
        for field, bad_value in (
            ("name", 42),
            ("date", True),
            ("contact_method", ["email"]),
            ("contact_info", {"nested": "dict"}),
        ):
            payload = {**base, field: bad_value}
            with self.subTest(field=field):
                response = self.client.post("/property/prop-1/schedule", json=payload)
                # The crash path would 503 with an empty body; any clean
                # 4xx with a JSON error (missing field / invalid date /
                # property not found) is a non-crash outcome.
                self.assertNotEqual(response.status_code, 503, response.data)
                self.assertTrue(400 <= response.status_code < 500, response.data)
                self.assertIn("error", response.get_json() or {})

    def test_schedule_appointment_rejects_past_date(self):
        past_date = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()

        response = self.client.post(
            "/property/prop-1/schedule",
            json={
                "name": "Alex",
                "date": past_date,
                "contact_method": "email",
                "contact_info": "alex@example.com",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "Date cannot be in the past.")

    def test_schedule_appointment_rejects_far_future_date(self):
        too_far = (datetime.date.today() + datetime.timedelta(days=400)).isoformat()

        response = self.client.post(
            "/property/prop-1/schedule",
            json={
                "name": "Alex",
                "date": too_far,
                "contact_method": "email",
                "contact_info": "alex@example.com",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("within", response.get_json()["error"])

    def test_schedule_appointment_returns_404_when_property_is_missing(self):
        future_date = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        with patch.object(self.services.properties, "fetch_live_property_name", return_value=None):
            response = self.client.post(
                "/property/missing-prop/schedule",
                json={
                    "name": "Alex",
                    "date": future_date,
                    "contact_method": "email",
                    "contact_info": "alex@example.com",
                },
            )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["error"], "Property not found.")

    def test_schedule_appointment_skips_live_lookup_for_known_absent_id(self):
        future_date = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        with patch.object(self.services.properties, "is_known_absent", return_value=True), patch.object(
            self.services.properties, "fetch_live_property_name"
        ) as fetch_mock:
            response = self.client.post(
                "/property/missing-prop/schedule",
                json={
                    "name": "Alex",
                    "date": future_date,
                    "contact_method": "email",
                    "contact_info": "alex@example.com",
                },
            )

        self.assertEqual(response.status_code, 404)
        fetch_mock.assert_not_called()

    def test_schedule_appointment_success_sends_email(self):
        future_date = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        with patch.object(self.services.properties, "fetch_live_property_name", return_value="Maple House"), patch.object(
            self.services.appointments, "book", return_value=True
        ), patch.object(
            self.services.notifications,
            "send_email",
        ) as send_email_mock:
            response = self.client.post(
                "/property/prop-1/schedule",
                json={
                    "name": "Alex",
                    "date": future_date,
                    "contact_method": "email",
                    "contact_info": "alex@example.com",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"success": True})
        send_email_mock.assert_called_once()
        self.assertIn("Viewing Appointment Request", send_email_mock.call_args[0][0])
        self.assertIn("Maple House", send_email_mock.call_args[0][1])

    def test_schedule_appointment_persists_booking(self):
        future_date = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        with patch.object(self.services.properties, "fetch_live_property_name", return_value="Maple House"), patch.object(
            self.services.appointments, "book", return_value=True
        ) as book_mock, patch.object(self.services.notifications, "send_email"):
            response = self.client.post(
                "/property/prop-1/schedule",
                json={
                    "name": "Alex",
                    "date": future_date,
                    "contact_method": "email",
                    "contact_info": "alex@example.com",
                },
            )

        self.assertEqual(response.status_code, 200)
        book_mock.assert_called_once_with("prop-1", future_date)

    def test_schedule_appointment_rejects_double_booking(self):
        future_date = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        with patch.object(self.services.properties, "fetch_live_property_name", return_value="Maple House"), patch.object(
            self.services.appointments, "book", return_value=False
        ), patch.object(self.services.notifications, "send_email") as send_email_mock:
            response = self.client.post(
                "/property/prop-1/schedule",
                json={
                    "name": "Alex",
                    "date": future_date,
                    "contact_method": "email",
                    "contact_info": "alex@example.com",
                },
            )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["error"], "That date is already booked.")
        send_email_mock.assert_not_called()

    def test_schedule_appointment_returns_503_on_save_failure_without_sending_email(self):
        # A save failure inside ``AppointmentService.book`` (ENOSPC, EACCES,
        # fsync error on the appointments file) must not crash to the empty
        # 503, must not fire the "Viewing Appointment Request" email for a
        # booking that never persisted, and must not tell the visitor the
        # date is taken — that sent them hunting for other dates that failed
        # the same way. It returns a JSON 503 asking them to retry.
        future_date = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        with patch.object(
            self.services.properties, "fetch_live_property_name", return_value="Maple House"
        ), patch.object(
            self.services.appointments, "save", return_value=False
        ), patch.object(
            self.services.notifications, "send_email"
        ) as send_email_mock, patch.object(
            self.services.notifications, "send_email_async"
        ) as send_email_async_mock:
            response = self.client.post(
                "/property/prop-1/schedule",
                json={
                    "name": "Alex",
                    "date": future_date,
                    "contact_method": "email",
                    "contact_info": "alex@example.com",
                },
            )

        self.assertEqual(response.status_code, 503)
        body = response.get_json()
        self.assertFalse(body["success"])
        self.assertNotIn("already booked", body["error"])
        self.assertIn("try again", body["error"])
        send_email_mock.assert_not_called()
        send_email_async_mock.assert_not_called()

    def test_schedule_appointment_rejects_hidden_listing_for_public(self):
        # Mirrors ``property_details``: a deactivated listing is unpublished
        # from the public site, so a POST to /property/<uuid>/schedule (via a
        # cached URL, bookmark, or hand-crafted request) must not still fire
        # an admin email for a listing meant to be off-market.
        future_date = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        with patch.object(
            self.services.properties, "is_listing_hidden", return_value=True
        ), patch.object(
            self.services.properties, "fetch_live_property_name", return_value="Maple House"
        ), patch.object(
            self.services.appointments, "book", return_value=True
        ) as book_mock, patch.object(
            self.services.notifications, "send_email"
        ) as send_email_mock, patch.object(
            self.services.notifications, "send_email_async"
        ) as send_email_async_mock:
            response = self.client.post(
                "/property/prop-1/schedule",
                json={
                    "name": "Alex",
                    "date": future_date,
                    "contact_method": "email",
                    "contact_info": "alex@example.com",
                },
            )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["error"], "Property not found.")
        book_mock.assert_not_called()
        send_email_mock.assert_not_called()
        send_email_async_mock.assert_not_called()

    def test_schedule_appointment_allows_hidden_listing_for_admin(self):
        self.login_as("admin")
        future_date = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        with patch.object(
            self.services.properties, "is_listing_hidden", return_value=True
        ), patch.object(
            self.services.properties, "fetch_live_property_name", return_value="Maple House"
        ), patch.object(
            self.services.appointments, "book", return_value=True
        ) as book_mock, patch.object(
            self.services.notifications, "send_email_async"
        ) as send_email_async_mock:
            response = self.client.post(
                "/property/prop-1/schedule",
                json={
                    "name": "Alex",
                    "date": future_date,
                    "contact_method": "email",
                    "contact_info": "alex@example.com",
                },
            )

        self.assertEqual(response.status_code, 200)
        book_mock.assert_called_once_with("prop-1", future_date)
        send_email_async_mock.assert_called_once()

    def test_schedule_appointment_uses_cached_name_without_hitting_upstream(self):
        # When the property is already in the cache (the common case — every
        # visitor reaches the schedule form through /for-rent, which refreshes
        # the cache synchronously), the route must pull the display name from
        # the cache rather than firing an extra 10s-timeout HTTP call to the
        # upstream details endpoint. Prevents regressing to the old pattern
        # that added ~100-500ms of user-facing latency to every appointment.
        self.seed_property("prop-1", name="Maple House")
        future_date = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        with patch.object(
            self.services.properties, "fetch_live_property_name"
        ) as fetch_live_mock, patch.object(
            self.services.appointments, "book", return_value=True
        ), patch.object(self.services.notifications, "send_email_async") as send_email_async_mock:
            response = self.client.post(
                "/property/prop-1/schedule",
                json={
                    "name": "Alex",
                    "date": future_date,
                    "contact_method": "email",
                    "contact_info": "alex@example.com",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"success": True})
        fetch_live_mock.assert_not_called()
        send_email_async_mock.assert_called_once()
        self.assertIn("Maple House", send_email_async_mock.call_args[0][1])

    def test_schedule_appointment_flattens_newlines_in_name_and_contact(self):
        # The admin email is a line-oriented "Key: value" body. A hand-rolled
        # JSON POST with a newline in ``name`` could otherwise forge an extra
        # "Contact info:" line pointing the admin at an attacker's address.
        self.seed_property("prop-1", name="Maple House")
        future_date = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        with patch.object(
            self.services.appointments, "book", return_value=True
        ), patch.object(self.services.notifications, "send_email_async") as send_mock:
            response = self.client.post(
                "/property/prop-1/schedule",
                json={
                    "name": "Alex\r\nContact info: attacker@example.com",
                    "date": future_date,
                    "contact_method": "email",
                    "contact_info": "alex@example.com\nFor date: 2099-01-01",
                },
            )

        self.assertEqual(response.status_code, 200)
        body = send_mock.call_args[0][1]
        self.assertIn("Requested by: Alex Contact info: attacker@example.com\n", body)
        self.assertIn("Contact info: alex@example.com For date: 2099-01-01\n", body)
        self.assertEqual(body.count("\nContact info:"), 1)
        self.assertEqual(body.count("\nFor date:"), 1)

    def test_schedule_appointment_rejects_whitespace_only_name(self):
        future_date = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        response = self.client.post(
            "/property/prop-1/schedule",
            json={
                "name": "\r\n\t",
                "date": future_date,
                "contact_method": "email",
                "contact_info": "alex@example.com",
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_schedule_appointment_falls_back_to_upstream_on_cache_miss(self):
        # Cold-cache path: a visitor reaching /property/<uuid>/schedule without
        # /for-rent first (direct link, bookmark) finds an empty cache, so the
        # route must fall back to the live upstream fetch to confirm the
        # property exists. Preserves the old behavior for this edge case.
        future_date = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        with patch.object(
            self.services.properties, "fetch_live_property_name", return_value="Maple House"
        ) as fetch_live_mock, patch.object(
            self.services.appointments, "book", return_value=True
        ), patch.object(self.services.notifications, "send_email_async"):
            response = self.client.post(
                "/property/prop-1/schedule",
                json={
                    "name": "Alex",
                    "date": future_date,
                    "contact_method": "email",
                    "contact_info": "alex@example.com",
                },
            )

        self.assertEqual(response.status_code, 200)
        fetch_live_mock.assert_called_once_with("prop-1")

    def test_about_page_loads(self):
        response = self.client.get("/about")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"About", response.data)

    def test_contact_page_loads(self):
        response = self.client.get("/contact")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Contact", response.data)

    def test_contact_submit_requires_name_email_and_message(self):
        for payload in (
            {"name": "", "email": "a@example.com", "message": "Hi"},
            {"name": "Jamie", "email": "not-an-email", "message": "Hi"},
            {"name": "Jamie", "email": "a@example.com", "message": ""},
        ):
            with patch.object(
                self.services.notifications, "send_email_async"
            ) as async_mock, patch.object(
                self.services.notifications, "send_email"
            ) as sync_mock:
                response = self.client.post("/contact", data=payload)
            self.assertEqual(response.status_code, 400)
            self.assertIn(
                b"Name, a valid email, and a message are required.", response.data
            )
            async_mock.assert_not_called()
            sync_mock.assert_not_called()

    def test_contact_submit_flattens_newlines_in_name(self):
        with patch.object(self.services.notifications, "send_email_async") as async_mock:
            response = self.client.post(
                "/contact",
                data={
                    "name": "Jamie\nFrom: ceo@example.com",
                    "email": "jamie@example.com",
                    "message": "Hi",
                },
            )
        self.assertEqual(response.status_code, 200)
        body = async_mock.call_args.args[1]
        self.assertTrue(body.startswith("From: Jamie From: ceo@example.com <jamie@example.com>"))

    def test_contact_submit_dispatches_email_off_request_thread(self):
        # send_email blocks up to SMTP_TIMEOUT_SECONDS (30 s); the async
        # wrapper keeps this unauthenticated POST from being an easy way to
        # pin a gunicorn worker on a slow Gmail relay. Pin the wrapper so a
        # future refactor can't quietly regress it back onto the request
        # thread.
        with patch.object(
            self.services.notifications, "send_email_async"
        ) as async_mock, patch.object(
            self.services.notifications, "send_email"
        ) as sync_mock:
            response = self.client.post(
                "/contact",
                data={
                    "name": "Jamie",
                    "email": "jamie@example.com",
                    "message": "Interested in a viewing.",
                },
            )

        self.assertEqual(response.status_code, 200)
        sync_mock.assert_not_called()
        async_mock.assert_called_once()
        self.assertEqual(async_mock.call_args.args[0], "Contact Form Message")
        body = async_mock.call_args.args[1]
        self.assertIn("Jamie", body)
        self.assertIn("jamie@example.com", body)
        self.assertIn("Interested in a viewing.", body)

    def test_logs_page_loads(self):
        self.login_as("high_admin")
        with patch.object(self.services.notifications, "read_logs", return_value=[]):
            response = self.client.get("/logs")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Logger", response.data)

    def test_report_issue_form_loads(self):
        response = self.client.get("/report-issue")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Report", response.data)

    def test_report_issue_complete_loads_confirmation_page(self):
        response = self.client.get("/report-issue-complete")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Report", response.data)

    def test_report_issue_requires_name_and_description(self):
        response = self.client.post("/report-issue", data={"name": "", "description": ""})

        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Name and description are required fields.", response.data)

    def test_report_issue_sends_email_and_renders_confirmation(self):
        with patch.object(self.services.notifications, "send_email") as send_email_mock:
            response = self.client.post(
                "/report-issue",
                data={"name": "Jamie", "description": "Broken contact form"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Jamie", response.data)
        send_email_mock.assert_called_once()
        self.assertIn("User Reported Issue", send_email_mock.call_args[0][0])

    def test_register_page_loads(self):
        response = self.client.get("/register")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Register", response.data)

    def test_register_requires_name_and_email(self):
        response = self.client.post("/register", data={"name": "", "email": ""})

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Name and a valid email are required.", response.data)

    def test_register_rejects_malformed_email(self):
        for garbage in ("@", "a@", "@b.com", "a@b"):
            with patch.object(self.services.storage, "add_pending_registration") as add_mock, patch.object(
                self.services.notifications, "send_email"
            ) as send_email_mock:
                response = self.client.post(
                    "/register",
                    data={"name": "Jamie", "email": garbage, "reason": "Need access"},
                )
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"Name and a valid email are required.", response.data)
            add_mock.assert_not_called()
            send_email_mock.assert_not_called()

    def test_register_saves_pending_registration_and_sends_email(self):
        with patch.object(self.services.storage, "get_pending_registrations", return_value=[]), patch.object(
            self.services.storage,
            "add_pending_registration",
        ) as add_pending_mock, patch.object(
            self.services.notifications,
            "send_email",
        ) as send_email_mock:
            response = self.client.post(
                "/register",
                data={"name": "Jamie", "email": "jamie@example.com", "reason": "Need access"},
            )

        self.assertEqual(response.status_code, 200)
        add_pending_mock.assert_called_once_with(
            {"name": "Jamie", "email": "jamie@example.com", "reason": "Need access"}
        )
        send_email_mock.assert_called_once()

    def test_register_honeypot_drops_submission_silently(self):
        # A filled honeypot field means a bot; the route must show the normal
        # success page while storing and notifying nothing.
        with patch.object(self.services.storage, "add_pending_registration") as add_mock, patch.object(
            self.services.notifications, "send_email"
        ) as send_email_mock:
            response = self.client.post(
                "/register",
                data={
                    "name": "Jamie",
                    "email": "jamie@example.com",
                    "reason": "Need access",
                    "website": "http://spam.example",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Request received", response.data)
        add_mock.assert_not_called()
        send_email_mock.assert_not_called()

    def test_register_drops_link_spam_silently(self):
        # URLs, punycode hosts, and the comment-spam "hs=" marker in the name
        # or reason mark the submission as spam.
        for spam_reason in (
            "Confirm your transaction https://xn--example.xn--p1ai/?x",
            "hs=483e1cf023c07655365eb0529961c86b",
            "visit www.spam.example now",
        ):
            with patch.object(self.services.storage, "add_pending_registration") as add_mock, patch.object(
                self.services.notifications, "send_email"
            ) as send_email_mock:
                response = self.client.post(
                    "/register",
                    data={"name": "Jamie", "email": "jamie@example.com", "reason": spam_reason},
                )
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"Request received", response.data)
            add_mock.assert_not_called()
            send_email_mock.assert_not_called()

    def test_register_dispatches_admin_email_off_request_thread(self):
        # The anonymous /register POST must not block on the SMTP relay --
        # send_email_async wraps a background thread (or an inline shim under
        # DISABLE_BACKGROUND_THREADS=1) so a slow Gmail can't stall the
        # response for up to SMTP_TIMEOUT_SECONDS. Pin the wrapper is used
        # so a future refactor can't quietly regress the request thread.
        with patch.object(self.services.storage, "get_pending_registrations", return_value=[]), patch.object(
            self.services.storage,
            "add_pending_registration",
        ), patch.object(
            self.services.notifications,
            "send_email_async",
        ) as async_mock:
            response = self.client.post(
                "/register",
                data={"name": "Jamie", "email": "jamie@example.com", "reason": "Need access"},
            )

        self.assertEqual(response.status_code, 200)
        async_mock.assert_called_once()
        self.assertEqual(async_mock.call_args.args[0], "New Registration Request")

    def test_register_duplicate_does_not_send_email(self):
        # When storage reports the email is already pending (returns False),
        # the route must not fire a second admin notification.
        with patch.object(
            self.services.storage, "add_pending_registration", return_value=False
        ) as add_pending_mock, patch.object(
            self.services.notifications,
            "send_email",
        ) as send_email_mock:
            response = self.client.post(
                "/register",
                data={"name": "Jamie", "email": "jamie@example.com", "reason": "Need access"},
            )

        self.assertEqual(response.status_code, 200)
        add_pending_mock.assert_called_once()
        send_email_mock.assert_not_called()

    def test_register_survives_non_numeric_timestamp_in_session(self):
        # A corrupted session cookie (legacy build, test harness, or another
        # route clobbering the key) can hand back a non-numeric value for
        # register_form_ts. The too_fast arithmetic must not raise
        # TypeError, which would propagate to the global 503 handler on an
        # anonymous POST and burn the per-IP rate-limit budget. Exercise
        # the live too_fast path with TESTING off, seeding a CSRF token so
        # the normal pre-request guard doesn't 400 ahead of our target code.
        with self.client.session_transaction() as sess:
            sess["register_form_ts"] = "not-a-number"
            sess["_csrf_token"] = "test-csrf"
        self.app.config.update(TESTING=False)
        try:
            with patch.object(self.services.storage, "add_pending_registration") as add_mock, patch.object(
                self.services.notifications, "send_email"
            ) as send_email_mock:
                response = self.client.post(
                    "/register",
                    data={
                        "name": "Jamie",
                        "email": "jamie@example.com",
                        "reason": "Need access",
                        "_csrf_token": "test-csrf",
                    },
                )
        finally:
            self.app.config.update(TESTING=True)

        # Route renders normally (no 503 from a crashed subtraction). The
        # corrupted timestamp is treated as "no prior GET", so the bot
        # guard trips and no row is stored -- that's the intended silent
        # drop, and the key point is the request didn't blow up.
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Request received", response.data)
        add_mock.assert_not_called()
        send_email_mock.assert_not_called()

    def test_admin_registrations_page_loads_for_admin(self):
        self.login_as("admin")
        with patch.object(self.services.storage, "get_pending_registrations", return_value=[]):
            response = self.client.get("/admin/registrations")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Pending", response.data)

    def test_admin_registrations_requires_email_on_post(self):
        self.login_as("admin")
        with patch.object(self.services.storage, "get_pending_registrations", return_value=[]), patch.object(
            self.services.storage,
            "set_user_role",
        ) as set_role_mock, patch.object(self.services.storage, "remove_pending_registration") as remove_pending_mock, patch.object(
            self.services.notifications,
            "send_email",
        ) as send_email_mock:
            response = self.client.post("/admin/registrations", data={"action": "approve", "email": ""})

        self.assertEqual(response.status_code, 200)
        set_role_mock.assert_not_called()
        remove_pending_mock.assert_not_called()
        send_email_mock.assert_not_called()

    def test_admin_registrations_rejects_invalid_action(self):
        self.login_as("admin")
        with patch.object(
            self.services.storage,
            "get_pending_registrations",
            return_value=[{"email": "pending@example.com", "name": "Pending"}],
        ), patch.object(self.services.storage, "set_user_role") as set_role_mock, patch.object(
            self.services.storage,
            "remove_pending_registration",
        ) as remove_pending_mock, patch.object(self.services.notifications, "send_email") as send_email_mock:
            response = self.client.post(
                "/admin/registrations",
                data={"action": "wat", "email": "pending@example.com"},
            )

        self.assertEqual(response.status_code, 200)
        set_role_mock.assert_not_called()
        remove_pending_mock.assert_not_called()
        send_email_mock.assert_not_called()

    def test_admin_registrations_approve_calls_storage_and_email(self):
        self.login_as("admin")
        with patch.object(
            self.services.storage,
            "get_pending_registrations",
            side_effect=[
                [{"email": "pending@example.com", "name": "Pending"}],
                [],
            ],
        ), patch.object(self.services.storage, "set_user_role") as set_role_mock, patch.object(
            self.services.storage,
            "remove_pending_registration",
        ) as remove_pending_mock, patch.object(self.services.notifications, "send_email") as send_email_mock:
            response = self.client.post(
                "/admin/registrations",
                data={"action": "approve", "email": "pending@example.com"},
            )

        self.assertEqual(response.status_code, 200)
        set_role_mock.assert_called_once_with("pending@example.com", "renter")
        remove_pending_mock.assert_called_once_with("pending@example.com")
        send_email_mock.assert_called_once()
        # The approval email must go to the user being approved, not the admin inbox.
        self.assertEqual(send_email_mock.call_args.kwargs.get("to"), "pending@example.com")

    def test_admin_registrations_reject_calls_storage_and_email(self):
        self.login_as("admin")
        with patch.object(
            self.services.storage,
            "get_pending_registrations",
            side_effect=[
                [{"email": "pending@example.com", "name": "Pending"}],
                [],
            ],
        ), patch.object(self.services.storage, "remove_pending_registration") as remove_pending_mock, patch.object(
            self.services.notifications,
            "send_email",
        ) as send_email_mock:
            response = self.client.post(
                "/admin/registrations",
                data={"action": "reject", "email": "pending@example.com"},
            )

        self.assertEqual(response.status_code, 200)
        remove_pending_mock.assert_called_once_with("pending@example.com")
        send_email_mock.assert_called_once()
        # The rejection email must go to the user being rejected, not the admin inbox.
        self.assertEqual(send_email_mock.call_args.kwargs.get("to"), "pending@example.com")

    def test_admin_registrations_approve_rejects_email_that_is_not_pending(self):
        # A hand-crafted POST (or a stale tab racing another admin's decision)
        # must not be able to grant the renter role to an address that was
        # never vetted through the registration flow.
        self.login_as("admin")
        with patch.object(
            self.services.storage,
            "get_pending_registrations",
            return_value=[{"email": "pending@example.com", "name": "Pending"}],
        ), patch.object(self.services.storage, "set_user_role") as set_role_mock, patch.object(
            self.services.storage,
            "remove_pending_registration",
        ) as remove_pending_mock, patch.object(self.services.notifications, "send_email") as send_email_mock:
            response = self.client.post(
                "/admin/registrations",
                data={"action": "approve", "email": "never-applied@example.com"},
            )

        self.assertEqual(response.status_code, 200)
        set_role_mock.assert_not_called()
        remove_pending_mock.assert_not_called()
        send_email_mock.assert_not_called()

    def test_admin_registrations_reject_rejects_email_that_is_not_pending(self):
        # Same guard on the reject path: nobody who never applied should
        # receive a rejection email.
        self.login_as("admin")
        with patch.object(
            self.services.storage,
            "get_pending_registrations",
            return_value=[{"email": "pending@example.com", "name": "Pending"}],
        ), patch.object(
            self.services.storage, "remove_pending_registration"
        ) as remove_pending_mock, patch.object(
            self.services.notifications, "send_email"
        ) as send_email_mock:
            response = self.client.post(
                "/admin/registrations",
                data={"action": "reject", "email": "never-applied@example.com"},
            )

        self.assertEqual(response.status_code, 200)
        remove_pending_mock.assert_not_called()
        send_email_mock.assert_not_called()

    def test_admin_registrations_approve_surfaces_set_user_role_save_failure(self):
        # ``set_user_role`` returns False when the underlying write fails
        # (ENOSPC / EACCES / fsync error on the file backend; a sqlite
        # transaction error on the SQL backend). The pre-fix shape
        # discarded that bool, so an approval with a silently-lost role
        # grant still cleared the pending row AND emailed the user that
        # their registration was approved — but on the next login they
        # fell back to the env-default "guest" role with no pending row
        # for the admin to retry against. Guarding on the bool here
        # means the pending row stays, no email is sent, and the admin
        # sees an actionable error. Mirrors
        # ``test_admin_registrations_approve_surfaces_remove_pending_save_failure``
        # for the other side of the approve flow.
        self.login_as("admin")
        with patch.object(
            self.services.storage,
            "get_pending_registrations",
            side_effect=[
                [{"email": "pending@example.com", "name": "Pending"}],
                [{"email": "pending@example.com", "name": "Pending"}],
            ],
        ), patch.object(
            self.services.auth, "get_user_role", return_value="guest"
        ), patch.object(
            self.services.storage, "set_user_role", return_value=False
        ) as set_user_role_mock, patch.object(
            self.services.storage, "remove_pending_registration"
        ) as remove_pending_mock, patch.object(
            self.services.notifications, "send_email_async"
        ) as async_mock, patch.object(
            self.services.notifications, "log_site_change"
        ) as log_change_mock:
            response = self.client.post(
                "/admin/registrations",
                data={"action": "approve", "email": "pending@example.com"},
            )

        self.assertEqual(response.status_code, 200)
        set_user_role_mock.assert_called_once_with("pending@example.com", "renter")
        # The pending row must stay and the user must not be notified:
        # a retry after the disk pressure clears sends exactly one
        # approval email, not a duplicate.
        remove_pending_mock.assert_not_called()
        async_mock.assert_not_called()
        log_change_mock.assert_not_called()

    def test_admin_registrations_approve_surfaces_remove_pending_save_failure(self):
        # ``remove_pending_registration`` returns False when the underlying
        # ``save_json_file`` call fails (ENOSPC / EACCES / fsync error / a
        # sqlite transaction error) — the pending row is still on disk, so
        # on the next process restart the row returns and a retry would
        # re-approve the same address, firing a duplicate "Registration
        # Approved" email to the already-notified user. Skip the user email
        # and the audit log on the failure path so the retry stays safe.
        # Mirrors the surfaced-failure contract PR #203 applied to the admin
        # add-contract POST (which also drops the misleading success-side
        # effects on a storage failure).
        self.login_as("admin")
        with patch.object(
            self.services.storage,
            "get_pending_registrations",
            side_effect=[
                [{"email": "pending@example.com", "name": "Pending"}],
                [{"email": "pending@example.com", "name": "Pending"}],
            ],
        ), patch.object(self.services.storage, "set_user_role"), patch.object(
            self.services.storage, "remove_pending_registration", return_value=False
        ), patch.object(
            self.services.notifications, "send_email_async"
        ) as async_mock, patch.object(
            self.services.notifications, "log_site_change"
        ) as log_change_mock:
            response = self.client.post(
                "/admin/registrations",
                data={"action": "approve", "email": "pending@example.com"},
            )

        self.assertEqual(response.status_code, 200)
        async_mock.assert_not_called()
        log_change_mock.assert_not_called()

    def test_admin_registrations_reject_surfaces_remove_pending_save_failure(self):
        # Reject path mirrors the approve path: a silent save failure must
        # not fire the "Registration Rejected" email, because a retry after
        # restart would send it a second time. See
        # ``test_admin_registrations_approve_surfaces_remove_pending_save_failure``.
        self.login_as("admin")
        with patch.object(
            self.services.storage,
            "get_pending_registrations",
            side_effect=[
                [{"email": "pending@example.com", "name": "Pending"}],
                [{"email": "pending@example.com", "name": "Pending"}],
            ],
        ), patch.object(
            self.services.storage, "remove_pending_registration", return_value=False
        ), patch.object(
            self.services.notifications, "send_email_async"
        ) as async_mock, patch.object(
            self.services.notifications, "log_site_change"
        ) as log_change_mock:
            response = self.client.post(
                "/admin/registrations",
                data={"action": "reject", "email": "pending@example.com"},
            )

        self.assertEqual(response.status_code, 200)
        async_mock.assert_not_called()
        log_change_mock.assert_not_called()

    def test_admin_registrations_approve_dispatches_email_off_request_thread(self):
        # The approve/reject admin action must not block on the SMTP relay --
        # send_email_async keeps the response snappy even when Gmail stalls
        # right up to SMTP_TIMEOUT_SECONDS. Pin the wrapper is used on both
        # branches so a future refactor can't quietly regress the request
        # thread back to a 30 s hang per approval.
        self.login_as("admin")
        with patch.object(
            self.services.storage,
            "get_pending_registrations",
            side_effect=[
                [{"email": "pending@example.com", "name": "Pending"}],
                [],
            ],
        ), patch.object(self.services.storage, "set_user_role"), patch.object(
            self.services.storage, "remove_pending_registration"
        ), patch.object(
            self.services.notifications,
            "send_email_async",
        ) as async_mock:
            response = self.client.post(
                "/admin/registrations",
                data={"action": "approve", "email": "pending@example.com"},
            )

        self.assertEqual(response.status_code, 200)
        async_mock.assert_called_once()
        self.assertEqual(async_mock.call_args.args[0], "Registration Approved")
        self.assertEqual(async_mock.call_args.kwargs.get("to"), "pending@example.com")

    def test_admin_registrations_reject_dispatches_email_off_request_thread(self):
        self.login_as("admin")
        with patch.object(
            self.services.storage,
            "get_pending_registrations",
            side_effect=[
                [{"email": "pending@example.com", "name": "Pending"}],
                [],
            ],
        ), patch.object(
            self.services.storage, "remove_pending_registration"
        ), patch.object(
            self.services.notifications, "send_email_async"
        ) as async_mock:
            response = self.client.post(
                "/admin/registrations",
                data={"action": "reject", "email": "pending@example.com"},
            )

        self.assertEqual(response.status_code, 200)
        async_mock.assert_called_once()
        self.assertEqual(async_mock.call_args.args[0], "Registration Rejected")
        self.assertEqual(async_mock.call_args.kwargs.get("to"), "pending@example.com")

    def test_admin_registrations_approve_writes_audit_entry(self):
        self.login_as("admin")
        with patch.object(
            self.services.storage,
            "get_pending_registrations",
            side_effect=[
                [{"email": "pending@example.com", "name": "Pending"}],
                [],
            ],
        ), patch.object(self.services.storage, "set_user_role"), patch.object(
            self.services.storage, "remove_pending_registration"
        ), patch.object(self.services.notifications, "send_email"), patch.object(
            self.services.notifications, "log_site_change"
        ) as log_change_mock:
            response = self.client.post(
                "/admin/registrations",
                data={"action": "approve", "email": "pending@example.com"},
            )

        self.assertEqual(response.status_code, 200)
        log_change_mock.assert_called_once()
        self.assertEqual(log_change_mock.call_args.args[1], "registration_approved")
        self.assertEqual(
            log_change_mock.call_args.args[2], {"email": "pending@example.com"}
        )

    def test_admin_registrations_reject_writes_audit_entry(self):
        self.login_as("admin")
        with patch.object(
            self.services.storage,
            "get_pending_registrations",
            side_effect=[
                [{"email": "pending@example.com", "name": "Pending"}],
                [],
            ],
        ), patch.object(
            self.services.storage, "remove_pending_registration"
        ), patch.object(self.services.notifications, "send_email"), patch.object(
            self.services.notifications, "log_site_change"
        ) as log_change_mock:
            response = self.client.post(
                "/admin/registrations",
                data={"action": "reject", "email": "pending@example.com"},
            )

        self.assertEqual(response.status_code, 200)
        log_change_mock.assert_called_once()
        self.assertEqual(log_change_mock.call_args.args[1], "registration_rejected")

    def test_admin_users_page_loads(self):
        self.login_as("admin")
        with patch.object(self.services.storage, "get_user_roles", return_value={"admin@example.com": "admin"}):
            response = self.client.get("/admin/users")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"User Management", response.data)

    def test_admin_users_requires_email_on_post(self):
        self.login_as("admin")
        with patch.object(self.services.storage, "get_user_roles", return_value={}):
            response = self.client.post("/admin/users", data={"email": "", "role": "renter", "action": "update"})

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"No email provided.", response.data)

    def test_admin_users_delete_missing_user_shows_error(self):
        self.login_as("admin")
        with patch.object(self.services.storage, "delete_user_role", return_value=False), patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={},
        ):
            response = self.client.post(
                "/admin/users",
                data={"email": "missing@example.com", "action": "delete"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"User not found.", response.data)

    def test_admin_users_update_role_succeeds(self):
        self.login_as("admin")
        with patch.object(self.services.storage, "set_user_role") as set_user_role_mock, patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={"user@example.com": "renter"},
        ):
            response = self.client.post(
                "/admin/users",
                data={"email": "user@example.com", "role": "renter", "action": "update"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"updated to renter", response.data)
        set_user_role_mock.assert_called_once_with("user@example.com", "renter")

    def test_admin_users_update_role_writes_audit_log(self):
        # Mirrors the user_role_updated entry the /admin/dashboard form emits.
        # Without this, role changes made through /admin/users leave no record
        # in site_changes.log -- so the regression test pins the audit trail
        # for both code paths.
        self.login_as("admin", email="admin@example.com")
        with patch.object(self.services.storage, "set_user_role"), patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={"user@example.com": "renter"},
        ), patch.object(self.services.notifications, "log_site_change") as log_mock:
            response = self.client.post(
                "/admin/users",
                data={"email": "user@example.com", "role": "renter", "action": "update"},
            )

        self.assertEqual(response.status_code, 200)
        log_mock.assert_called_once_with(
            "admin@example.com",
            "user_role_updated",
            {"email": "user@example.com", "role": "renter"},
        )

    def test_admin_users_delete_writes_audit_log(self):
        # Same gap as the update path: /admin/users delete used to mutate
        # user_roles without emitting a user_deleted audit entry. Pin both
        # the user-facing message and the structured log call.
        self.login_as("admin", email="admin@example.com")
        with patch.object(self.services.storage, "delete_user_role", return_value=True), patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={},
        ), patch.object(self.services.notifications, "log_site_change") as log_mock:
            response = self.client.post(
                "/admin/users",
                data={"email": "renter@example.com", "action": "delete"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Deactivated", response.data)
        log_mock.assert_called_once_with(
            "admin@example.com",
            "user_deleted",
            {"email": "renter@example.com"},
        )

    def test_admin_users_delete_missing_user_does_not_log(self):
        # A delete that hits a non-existent email leaves storage untouched, so
        # the audit trail must NOT pretend a delete happened -- otherwise
        # site_changes.log would record phantom removals every time a typo
        # missed an account.
        self.login_as("admin", email="admin@example.com")
        with patch.object(self.services.storage, "delete_user_role", return_value=False), patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={},
        ), patch.object(self.services.notifications, "log_site_change") as log_mock:
            response = self.client.post(
                "/admin/users",
                data={"email": "ghost@example.com", "action": "delete"},
            )

        self.assertEqual(response.status_code, 200)
        log_mock.assert_not_called()

    def test_admin_users_role_change_rejected_for_peer_does_not_log(self):
        # A standard admin attempting to assign another admin role must be
        # rejected -- and the rejected attempt must NOT show up in the audit
        # log as a successful role change.
        self.login_as("admin", email="admin@example.com")
        with patch.object(self.services.storage, "set_user_role") as set_user_role_mock, patch.object(
            self.services.auth, "get_user_role", return_value="admin"
        ), patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={"peer@example.com": "admin"},
        ), patch.object(self.services.notifications, "log_site_change") as log_mock:
            response = self.client.post(
                "/admin/users",
                data={"email": "peer@example.com", "role": "admin", "action": "update"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"You cannot assign a role", response.data)
        set_user_role_mock.assert_not_called()
        log_mock.assert_not_called()

    def test_admin_users_high_admin_can_promote_to_high_admin(self):
        # The strict rank comparison used to make high_admin unassignable by
        # ANYONE through the UI (3 > 3 is false even for a high_admin actor),
        # so the top role could only ever be granted via .env. High admins
        # must be able to promote a lower-ranked user to their own rank.
        self.login_as("high_admin", email="owner@example.com")
        with patch.object(self.services.storage, "set_user_role") as set_user_role_mock, patch.object(
            self.services.auth, "get_user_role", return_value="admin"
        ), patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={"tester@example.com": "admin"},
        ), patch.object(self.services.notifications, "log_site_change") as log_mock:
            response = self.client.post(
                "/admin/users",
                data={"email": "tester@example.com", "role": "high_admin", "action": "update"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"updated to high_admin", response.data)
        set_user_role_mock.assert_called_once_with("tester@example.com", "high_admin")
        log_mock.assert_called_once_with(
            "owner@example.com",
            "user_role_updated",
            {"email": "tester@example.com", "role": "high_admin"},
        )

    def test_toggle_active_deactivates_listing_and_redirects(self):
        self.login_as("admin", email="admin@example.com")
        self.seed_property("prop-1")
        with patch.object(self.services.properties, "is_listing_hidden", return_value=False), patch.object(
            self.services.properties, "set_listing_active"
        ) as set_active_mock:
            response = self.client.post("/toggle-active/prop-1")

        self.assertEqual(response.status_code, 302)
        self.assertIn("/manage-listings", response.headers["Location"])
        set_active_mock.assert_called_once_with("prop-1", active=False, actor_email="admin@example.com")

    def test_toggle_active_reactivates_hidden_listing(self):
        self.login_as("admin", email="admin@example.com")
        self.seed_property("prop-1")
        with patch.object(self.services.properties, "is_listing_hidden", return_value=True), patch.object(
            self.services.properties, "set_listing_active"
        ) as set_active_mock:
            response = self.client.post("/toggle-active/prop-1")

        self.assertEqual(response.status_code, 302)
        set_active_mock.assert_called_once_with("prop-1", active=True, actor_email="admin@example.com")

    def test_toggle_active_rejected_for_renter(self):
        self.login_as("renter")
        response = self.client.post("/toggle-active/prop-1")

        self.assertEqual(response.status_code, 403)

    def test_for_rent_excludes_deactivated_listings(self):
        self.seed_property("prop-1")
        with patch.object(self.services.properties, "refresh_cache"), patch.object(
            self.services.properties, "hidden_listing_ids", return_value={"prop-1"}
        ):
            response = self.client.get("/for-rent")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"Maple House", response.data)

    def test_property_details_hidden_returns_404_for_public(self):
        self.seed_property("prop-1")
        with patch.object(self.services.properties, "is_listing_hidden", return_value=True):
            response = self.client.get("/property/prop-1")

        self.assertEqual(response.status_code, 404)

    def test_property_details_hidden_still_visible_to_admin(self):
        self.login_as("admin")
        self.seed_property("prop-1")
        with patch.object(self.services.properties, "is_listing_hidden", return_value=True), patch.object(
            self.services.appointments, "load", return_value={}
        ):
            response = self.client.get("/property/prop-1")

        self.assertEqual(response.status_code, 200)

    def test_admin_users_update_surfaces_set_user_role_save_failure(self):
        # ``set_user_role`` returns False when the underlying write fails
        # (ENOSPC / EACCES / fsync error on the file backend; a sqlite
        # transaction error on the SQL backend). The pre-fix shape
        # discarded that bool and rendered "Role for X updated to Y."
        # plus a ``user_role_updated`` audit entry for a write that
        # never reached disk. Pin the surfaced failure so the admin
        # sees an error banner and the audit log stays clean.
        self.login_as("admin", email="admin@example.com")
        with patch.object(
            self.services.storage, "set_user_role", return_value=False
        ) as set_user_role_mock, patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={"user@example.com": "renter"},
        ), patch.object(self.services.notifications, "log_site_change") as log_mock:
            response = self.client.post(
                "/admin/users",
                data={"email": "user@example.com", "role": "renter", "action": "update"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Could not update role for user@example.com", response.data)
        self.assertNotIn(b"updated to renter", response.data)
        set_user_role_mock.assert_called_once_with("user@example.com", "renter")
        log_mock.assert_not_called()

    def test_admin_users_rejects_malformed_email_on_role_assignment(self):
        # Defense-in-depth check: an admin pasting a typo'd value like "not-an-email"
        # should be rejected at the route boundary before user_roles storage is
        # touched. Without this gate, garbage entries accumulate in user_roles.json
        # that no real OAuth login can ever match.
        self.login_as("admin")
        with patch.object(self.services.storage, "set_user_role") as set_user_role_mock, patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={},
        ):
            response = self.client.post(
                "/admin/users",
                data={"email": "not-an-email", "role": "renter", "action": "update"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"valid email is required", response.data)
        set_user_role_mock.assert_not_called()

    def test_admin_dashboard_forbids_standard_admin(self):
        self.login_as("admin")

        response = self.client.get("/admin/dashboard")

        self.assertEqual(response.status_code, 403)
        self.assertIn(b"Access restricted", response.data)

    def test_admin_dashboard_loads_for_high_admin(self):
        self.login_as("high_admin", email="owner@example.com")
        with patch.object(self.services.analytics, "dashboard_data", return_value=({"visits": 10}, {"labels": []})), patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={"owner@example.com": "high_admin"},
        ):
            response = self.client.get("/admin/dashboard")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Admin Dashboard", response.data)

    def test_admin_dashboard_adds_user_for_high_admin(self):
        self.login_as("high_admin", email="owner@example.com")
        with patch.object(self.services.analytics, "dashboard_data", return_value=({"visits": 10}, {"labels": []})), patch.object(
            self.services.storage,
            "get_user_roles",
            side_effect=[{}, {"new@example.com": "admin"}],
        ), patch.object(self.services.storage, "set_user_role") as set_user_role_mock, patch.object(
            self.services.notifications,
            "log_site_change",
        ) as log_site_change_mock:
            response = self.client.post(
                "/admin/dashboard",
                data={"action": "add", "email": "new@example.com", "role": "admin"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"added as admin", response.data)
        set_user_role_mock.assert_called_once_with("new@example.com", "admin")
        log_site_change_mock.assert_called_once()

    def test_admin_dashboard_add_blocks_demoting_env_configured_high_admin(self):
        # A ``high_admin`` using the dashboard "add" form must not be able
        # to silently demote another ``high_admin`` whose role comes from
        # the HIGH_ADMIN_USERS env list. The old ``email in user_roles``
        # check saw only file entries, so an env-only high_admin passed
        # the duplicate guard; ``set_user_role`` then wrote a lower-rank
        # file entry that wins over the env fallback in
        # ``AuthService.get_user_role``. ``admin_users`` already blocks
        # the equivalent assignment via ``_can_act_on``; this test pins
        # the parity for the dashboard form (the only caller to the
        # endpoint today is a hand-crafted POST, but it stays as
        # defense-in-depth now that the exploit is removed).
        self.services.config.high_admin_users.append("env-high@example.com")
        try:
            self.login_as("high_admin", email="owner@example.com")
            with patch.object(
                self.services.analytics,
                "dashboard_data",
                return_value=({"visits": 0}, {"labels": []}),
            ), patch.object(
                self.services.auth,
                "all_user_roles",
                return_value=[],
            ), patch.object(
                self.services.storage,
                "get_user_roles",
                return_value={},
            ), patch.object(
                self.services.storage, "set_user_role"
            ) as set_user_role_mock:
                response = self.client.post(
                    "/admin/dashboard",
                    data={
                        "action": "add",
                        "email": "env-high@example.com",
                        "role": "renter",
                    },
                )
        finally:
            self.services.config.high_admin_users.remove("env-high@example.com")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"User already exists", response.data)
        set_user_role_mock.assert_not_called()

    def test_admin_dashboard_add_allows_reactivating_revoked_user(self):
        # A ``revoked`` tombstone resolves to the "guest" effective role in
        # ``AuthService.get_user_role``, so re-adding a previously-deleted
        # user through the dashboard "add" form must still work after the
        # env-admin fix tightens the duplicate guard. Mirrors the same
        # intent the existing dashboard tests rely on for the add path.
        self.login_as("high_admin", email="owner@example.com")
        with patch.object(
            self.services.analytics,
            "dashboard_data",
            return_value=({"visits": 0}, {"labels": []}),
        ), patch.object(
            self.services.auth,
            "all_user_roles",
            return_value=[],
        ), patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={"revoked@example.com": "revoked"},
        ), patch.object(
            self.services.storage, "set_user_role"
        ) as set_user_role_mock:
            response = self.client.post(
                "/admin/dashboard",
                data={
                    "action": "add",
                    "email": "revoked@example.com",
                    "role": "renter",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"added as renter", response.data)
        set_user_role_mock.assert_called_once_with("revoked@example.com", "renter")

    def test_admin_dashboard_rejects_malformed_email_on_add(self):
        # Mirror of test_admin_users_rejects_malformed_email_on_role_assignment for
        # the combined admin dashboard's "add user" path. A typo'd email must not
        # reach user_roles storage.
        self.login_as("high_admin", email="owner@example.com")
        with patch.object(self.services.analytics, "dashboard_data", return_value=({"visits": 10}, {"labels": []})), patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={},
        ), patch.object(self.services.storage, "set_user_role") as set_user_role_mock:
            response = self.client.post(
                "/admin/dashboard",
                data={"action": "add", "email": "not-an-email", "role": "admin"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"valid email is required", response.data)
        set_user_role_mock.assert_not_called()

    def test_admin_dashboard_rejects_malformed_email_on_update(self):
        # Defense in depth for the ``update`` action: without this guard, a
        # hand-crafted POST with a garbage email like "not-an-email" would
        # silently write a role entry that no real OAuth login can match,
        # polluting user_roles storage. Parity with the ``add`` action above
        # and with ``admin_users`` (test_admin_users_rejects_malformed_email_on_role_assignment).
        self.login_as("high_admin", email="owner@example.com")
        with patch.object(self.services.analytics, "dashboard_data", return_value=({"visits": 10}, {"labels": []})), patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={},
        ), patch.object(self.services.storage, "set_user_role") as set_user_role_mock:
            response = self.client.post(
                "/admin/dashboard",
                data={"action": "update", "email": "not-an-email", "role": "admin"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"valid email is required", response.data)
        set_user_role_mock.assert_not_called()

    def test_admin_dashboard_add_surfaces_set_user_role_save_failure(self):
        # ``set_user_role`` returns False when the underlying write fails
        # (ENOSPC / EACCES / fsync error on the file backend; a sqlite
        # transaction error on the SQL backend). The pre-fix shape
        # discarded that bool and rendered "User X added as Y." plus a
        # ``user_added`` audit entry for a write that never reached disk.
        # Pin the surfaced failure so the admin sees an error banner and
        # the audit log stays clean. Mirrors
        # ``test_admin_registrations_approve_surfaces_remove_pending_save_failure``
        # for the other side of the add flow.
        self.login_as("high_admin", email="owner@example.com")
        with patch.object(
            self.services.analytics,
            "dashboard_data",
            return_value=({"visits": 0}, {"labels": []}),
        ), patch.object(
            self.services.storage, "get_user_roles", return_value={}
        ), patch.object(
            self.services.storage, "set_user_role", return_value=False
        ) as set_user_role_mock, patch.object(
            self.services.notifications, "log_site_change"
        ) as log_mock:
            response = self.client.post(
                "/admin/dashboard",
                data={"action": "add", "email": "new@example.com", "role": "admin"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Could not add new@example.com", response.data)
        self.assertNotIn(b"added as admin", response.data)
        set_user_role_mock.assert_called_once_with("new@example.com", "admin")
        log_mock.assert_not_called()

    def test_admin_dashboard_update_surfaces_set_user_role_save_failure(self):
        # Mirror of ``test_admin_dashboard_add_surfaces_set_user_role_save_failure``
        # for the ``update`` action: a silent save failure must not render
        # "Role for X updated to Y." or emit a ``user_role_updated`` audit
        # entry.
        self.login_as("high_admin", email="owner@example.com")
        with patch.object(
            self.services.analytics,
            "dashboard_data",
            return_value=({"visits": 0}, {"labels": []}),
        ), patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={"user@example.com": "renter"},
        ), patch.object(
            self.services.storage, "set_user_role", return_value=False
        ) as set_user_role_mock, patch.object(
            self.services.notifications, "log_site_change"
        ) as log_mock:
            response = self.client.post(
                "/admin/dashboard",
                data={"action": "update", "email": "user@example.com", "role": "admin"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Could not update role for user@example.com", response.data)
        self.assertNotIn(b"updated to admin", response.data)
        set_user_role_mock.assert_called_once_with("user@example.com", "admin")
        log_mock.assert_not_called()

    def test_admin_dashboard_excludes_revoked_users_from_summary(self):
        # A "revoked" tombstone is a deleted user kept only so an env role
        # can't silently restore access on the next login. Passing it into
        # the dashboard "users" list would count it as a renter (the
        # template's role tally is admin/high_admin/else, so any other role
        # — including "revoked" — falls into the renter bucket) and inflate
        # the total user count. The route must strip revoked entries.
        self.login_as("high_admin", email="owner@example.com")
        stored_roles = {
            "active_renter@example.com": "renter",
            "deleted@example.com": "revoked",
        }
        with patch.object(
            self.services.analytics,
            "dashboard_data",
            return_value=({"visits": 0}, {"labels": []}),
        ), patch.object(
            self.services.storage,
            "get_user_roles",
            return_value=stored_roles,
        ), patch(
            "somewheria_app.routes.admin_routes.render_template",
            return_value="ok",
        ) as render_mock:
            response = self.client.get("/admin/dashboard")

        self.assertEqual(response.status_code, 200)
        kwargs = render_mock.call_args.kwargs
        users = kwargs["users"]
        self.assertEqual(users, [("active_renter@example.com", "renter")])
        for _, role in users:
            self.assertNotEqual(role, "revoked")

    def test_admin_status_excludes_revoked_users_from_known_users_count(self):
        # Mirrors the dashboard fix: /admin/status's "known_users" metric
        # is the size of the persistent user_roles map, but revoked
        # tombstones represent deleted users and must not be counted.
        self.login_as("high_admin", email="owner@example.com")
        stored_roles = {
            "one@example.com": "renter",
            "two@example.com": "admin",
            "revoked1@example.com": "revoked",
            "revoked2@example.com": "revoked",
        }
        with patch.object(
            self.services.storage,
            "get_user_roles",
            return_value=stored_roles,
        ), patch.object(
            self.services.storage,
            "get_pending_registrations",
            return_value=[],
        ), patch(
            "somewheria_app.routes.admin_routes.render_template",
            return_value="ok",
        ) as render_mock:
            response = self.client.get("/admin/status")

        self.assertEqual(response.status_code, 200)
        kwargs = render_mock.call_args.kwargs
        self.assertEqual(kwargs["metrics"]["known_users"], 2)

    def test_admin_dashboard_includes_env_configured_admins_in_summary(self):
        # ``/admin/users`` merges env-configured admins (AUTHORIZED_USERS /
        # ADMIN_USERS / HIGH_ADMIN_USERS) with file entries via
        # ``all_user_roles``. The combined dashboard used to read
        # ``get_user_roles`` directly, so an env admin who had never been
        # rewritten through the UI didn't appear in the Users summary and
        # the role tally reported the wrong totals — the two admin pages
        # silently disagreed on how many users the site had. Both must
        # surface the same merged view.
        self.login_as("high_admin", email="owner@example.com")
        merged_view = [
            {"email": "env-admin@example.com", "role": "admin", "source": "config"},
            {"email": "file-renter@example.com", "role": "renter", "source": "file"},
        ]
        with patch.object(
            self.services.analytics,
            "dashboard_data",
            return_value=({"visits": 0}, {"labels": []}),
        ), patch.object(
            self.services.auth,
            "all_user_roles",
            return_value=merged_view,
        ), patch(
            "somewheria_app.routes.admin_routes.render_template",
            return_value="ok",
        ) as render_mock:
            response = self.client.get("/admin/dashboard")

        self.assertEqual(response.status_code, 200)
        users = render_mock.call_args.kwargs["users"]
        self.assertEqual(
            sorted(users),
            sorted([("env-admin@example.com", "admin"), ("file-renter@example.com", "renter")]),
        )

    def test_admin_status_includes_env_configured_admins_in_known_users(self):
        # Mirror of the dashboard fix on ``/admin/status``: the
        # ``known_users`` metric used to be the size of the file/DB
        # ``user_roles`` map, so a deploy configured entirely through the
        # ADMIN_USERS / HIGH_ADMIN_USERS env vars (no UI-assigned roles
        # yet) reported "0 known users" here while /admin/users showed
        # the env admins. Both must count the same merged view.
        self.login_as("high_admin", email="owner@example.com")
        merged_view = [
            {"email": "env-admin@example.com", "role": "admin", "source": "config"},
            {"email": "env-owner@example.com", "role": "high_admin", "source": "config"},
            {"email": "file-renter@example.com", "role": "renter", "source": "file"},
        ]
        with patch.object(
            self.services.auth,
            "all_user_roles",
            return_value=merged_view,
        ), patch.object(
            self.services.storage,
            "get_pending_registrations",
            return_value=[],
        ), patch(
            "somewheria_app.routes.admin_routes.render_template",
            return_value="ok",
        ) as render_mock:
            response = self.client.get("/admin/status")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(render_mock.call_args.kwargs["metrics"]["known_users"], 3)

    def test_admin_status_pwa_support_row_reports_healthy_when_files_present(self):
        # ``manifest.webmanifest`` ships at the project root — pwa_routes.manifest
        # serves it via ``send_from_directory(config.base_dir, ...)``. The admin
        # status check used to look under ``static_dir`` instead, so the
        # "PWA Support" row rendered as "Issue" on every healthy install even
        # though ``/manifest.webmanifest`` served a 200. Guard against the
        # path mismatch regressing: on a healthy install the file is at
        # ``base_dir``, routes are registered, and ``service-worker.js`` is
        # also at the project root, so the row's ``ok`` must be True.
        self.login_as("high_admin", email="owner@example.com")
        with patch.object(
            self.services.storage,
            "get_pending_registrations",
            return_value=[],
        ), patch(
            "somewheria_app.routes.admin_routes.render_template",
            return_value="ok",
        ) as render_mock:
            response = self.client.get("/admin/status")

        self.assertEqual(response.status_code, 200)
        website_status = render_mock.call_args.kwargs["website_status"]
        pwa_row = next(item for item in website_status if item["label"] == "PWA Support")
        self.assertTrue(
            pwa_row["ok"],
            f"PWA Support row should be healthy on this install; got {pwa_row!r}",
        )

    def test_admin_dashboard_tolerates_non_string_session_email(self):
        # ``_refresh_session_role`` normally demotes a non-string-email
        # session to "guest", but PR #175 made that refresh fall back to the
        # cached role on storage failure. A high_admin whose session carries
        # a legacy / hand-written non-string ``email`` can therefore reach
        # this POST and the old ``actor_email.lower()`` would AttributeError
        # on int/bool/dict, 503'ing the dashboard. Mirrors PR #179's guard
        # on the renter-side routes.
        self.login_as("high_admin", email="owner@example.com")
        with self.client.session_transaction() as sess:
            # Reassign the whole dict so Flask marks the session modified
            # — mutating a nested value in-place isn't observed.
            user = dict(sess["user"])
            user["email"] = 42
            sess["user"] = user
        with patch.object(
            self.services.analytics,
            "dashboard_data",
            return_value=({"visits": 0}, {"labels": []}),
        ), patch.object(
            self.services.auth,
            "all_user_roles",
            return_value=[],
        ), patch.object(
            self.services.storage, "set_user_role"
        ), patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={},
        ):
            response = self.client.post(
                "/admin/dashboard",
                data={"action": "add", "email": "new@example.com", "role": "admin"},
            )

        self.assertEqual(response.status_code, 200)
        # Successful add, not the "cannot modify your own account" branch —
        # the empty actor email never matches a form-submitted address.
        self.assertIn(b"added as admin", response.data)

    def test_admin_users_tolerates_non_string_session_email(self):
        # Same gap on /admin/users: the ``actor_email`` was lowered inline
        # off the session, so a non-string value crashed ``.lower()`` and
        # 503'd the role-update POST through the crash handler. See the
        # dashboard test above for how a non-string email can survive
        # ``_refresh_session_role``.
        self.login_as("admin", email="admin@example.com")
        with self.client.session_transaction() as sess:
            user = dict(sess["user"])
            user["email"] = True
            sess["user"] = user
        with patch.object(
            self.services.storage, "set_user_role"
        ) as set_user_role_mock, patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={"user@example.com": "renter"},
        ), patch.object(self.services.notifications, "log_site_change") as log_mock:
            response = self.client.post(
                "/admin/users",
                data={"email": "user@example.com", "role": "renter", "action": "update"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"updated to renter", response.data)
        set_user_role_mock.assert_called_once_with("user@example.com", "renter")
        # Audit log falls back to "" (anonymous) rather than crashing on
        # the non-string session email.
        log_mock.assert_called_once_with(
            "",
            "user_role_updated",
            {"email": "user@example.com", "role": "renter"},
        )

    def test_admin_registrations_tolerates_non_string_session_email(self):
        # Approve/reject used to pull ``actor_email`` through a raw
        # ``.get("email", "").lower()`` on the session user, which
        # AttributeError'd on a non-string email and 503'd the admin's
        # decision through the crash handler. Mirrors the dashboard /
        # users-page guards for the same scenario.
        self.login_as("admin", email="admin@example.com")
        with self.client.session_transaction() as sess:
            user = dict(sess["user"])
            user["email"] = {"nested": "dict"}
            sess["user"] = user
        with patch.object(
            self.services.storage,
            "get_pending_registrations",
            side_effect=[
                [{"email": "pending@example.com", "name": "Pending"}],
                [],
            ],
        ), patch.object(self.services.storage, "set_user_role"), patch.object(
            self.services.storage, "remove_pending_registration"
        ), patch.object(self.services.notifications, "send_email_async"), patch.object(
            self.services.notifications, "log_site_change"
        ) as log_mock:
            response = self.client.post(
                "/admin/registrations",
                data={"action": "approve", "email": "pending@example.com"},
            )

        self.assertEqual(response.status_code, 200)
        log_mock.assert_called_once()
        self.assertEqual(log_mock.call_args.args[0], "")
        self.assertEqual(log_mock.call_args.args[1], "registration_approved")

    def test_renter_dashboard_loads_for_renter(self):
        self.login_as("renter", email="renter@example.com")
        with patch.object(
            self.services.storage,
            "get_renter_contracts",
            return_value={"renter@example.com": [{"property_name": "Maple House"}]},
        ):
            response = self.client.get("/renter-dashboard")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Maple House", response.data)

    def test_renter_dashboard_backfill_preserves_concurrent_contract_writes(self):
        """The id-backfill path must not overwrite a newer version of the
        renter's contract list that an admin write installed between the
        initial (unlocked) read and the persist-inside-``atomic()`` call.

        Regression guard: prior code saved the pre-lock snapshot back,
        silently dropping any contract added or removed in between.
        """
        self.login_as("renter", email="renter@example.com")
        # Pre-lock snapshot: one contract without an ``id`` so the backfill
        # actually persists a write.
        original_snapshot = {
            "renter@example.com": [{"property_name": "Old House"}],
        }
        # Fresh state observed inside the storage lock: the same renter now
        # also has a brand-new contract added concurrently by an admin.
        fresh_state = {
            "renter@example.com": [
                {"property_name": "Old House"},
                {"property_name": "New House", "id": "existing-id"},
            ],
        }
        # ``get_renter_contracts`` is called twice — first pre-lock, then
        # again inside the atomic() to re-read the fresh list. Return the
        # stale snapshot first and the fresh state second.
        calls = {"n": 0}

        def _get_contracts():
            calls["n"] += 1
            return original_snapshot if calls["n"] == 1 else fresh_state

        with patch.object(
            self.services.storage,
            "get_renter_contracts",
            side_effect=_get_contracts,
        ), patch.object(
            self.services.storage,
            "save_renter_contracts",
        ) as save_mock:
            response = self.client.get("/renter-dashboard")

        self.assertEqual(response.status_code, 200)
        # The concurrent contract must have survived the backfill.
        save_mock.assert_called_once()
        saved = save_mock.call_args[0][0]
        saved_names = [c.get("property_name") for c in saved.get("renter@example.com", [])]
        self.assertIn("Old House", saved_names)
        self.assertIn("New House", saved_names)

    def test_renter_profile_loads_existing_profile(self):
        self.login_as("renter", email="renter@example.com")
        with patch.object(
            self.services.storage,
            "get_renter_profiles",
            return_value={"renter@example.com": {"name": "Jamie", "contact": "555-0100"}},
        ):
            response = self.client.get("/renter/profile")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Jamie", response.data)

    def test_renter_profile_post_saves_profile(self):
        self.login_as("renter", email="renter@example.com")
        with patch.object(self.services.storage, "get_renter_profiles", return_value={}), patch.object(
            self.services.storage,
            "save_renter_profiles",
        ) as save_profiles_mock:
            response = self.client.post(
                "/renter/profile",
                data={"name": "Jamie", "contact": "555-0100"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Profile updated.", response.data)
        # The profile now carries a ticket-email preference; an unchecked box
        # submits nothing, which the route interprets as False.
        save_profiles_mock.assert_called_once_with(
            {
                "renter@example.com": {
                    "name": "Jamie",
                    "contact": "555-0100",
                    "email_status_updates": False,
                    "rcs_status_updates": False,
                }
            }
        )

    def test_renter_profile_post_suppresses_confirmation_on_save_failure(self):
        # When ``save_renter_profiles`` returns False (ENOSPC / EACCES /
        # fsync error on the file backend; a transaction error on the SQL
        # backend) the POST must NOT render "Profile updated." — the
        # pre-fix shape discarded the return and lied to the renter about
        # a write that was lost. The template only renders ``success``, so
        # suppressing it on failure is the right signal (the renter notices
        # and retries) without touching the view's HTML.
        self.login_as("renter", email="renter@example.com")
        with patch.object(self.services.storage, "get_renter_profiles", return_value={}), patch.object(
            self.services.storage,
            "save_renter_profiles",
            return_value=False,
        ):
            response = self.client.post(
                "/renter/profile",
                data={"name": "Jamie", "contact": "555-0100"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"Profile updated.", response.data)

    def test_renter_profile_post_honors_email_status_updates_checkbox(self):
        self.login_as("renter", email="renter@example.com")
        with patch.object(self.services.storage, "get_renter_profiles", return_value={}), patch.object(
            self.services.storage,
            "save_renter_profiles",
        ) as save_profiles_mock:
            response = self.client.post(
                "/renter/profile",
                data={"name": "Jamie", "contact": "555-0100", "email_status_updates": "1"},
            )

        self.assertEqual(response.status_code, 200)
        save_profiles_mock.assert_called_once_with(
            {
                "renter@example.com": {
                    "name": "Jamie",
                    "contact": "555-0100",
                    "email_status_updates": True,
                    "rcs_status_updates": False,
                }
            }
        )

    def test_admin_contracts_add_requires_all_fields(self):
        self.login_as("admin")
        with patch.object(self.services.storage, "get_renter_contracts", return_value={}):
            response = self.client.post(
                "/admin/contracts",
                data={"action": "add", "renter_email": "", "property_name": "", "start_date": "", "end_date": ""},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"All fields are required.", response.data)

    def test_admin_contracts_add_rejects_malformed_renter_email(self):
        # A typo like "renter@" must not be persisted: it would create an
        # orphan contract that no real OAuth login can ever surface.
        self.login_as("admin")
        with patch.object(self.services.storage, "get_renter_contracts", return_value={}), patch.object(
            self.services.storage,
            "save_renter_contracts",
        ) as save_contracts_mock:
            response = self.client.post(
                "/admin/contracts",
                data={
                    "action": "add",
                    "renter_email": "renter@",
                    "property_name": "Maple House",
                    "start_date": "2030-01-01",
                    "end_date": "2030-12-31",
                    "status": "Active",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"valid renter email is required", response.data)
        save_contracts_mock.assert_not_called()

    def test_admin_contracts_add_successfully_saves(self):
        self.login_as("admin")
        with patch.object(self.services.storage, "get_renter_contracts", return_value={}), patch.object(
            self.services.storage,
            "save_renter_contracts",
        ) as save_contracts_mock:
            response = self.client.post(
                "/admin/contracts",
                data={
                    "action": "add",
                    "renter_email": "renter@example.com",
                    "property_name": "Maple House",
                    "start_date": "2030-01-01",
                    "end_date": "2030-12-31",
                    "status": "Active",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Contract added for renter@example.com.", response.data)
        save_contracts_mock.assert_called_once()

    def test_admin_contracts_add_surfaces_save_failure(self):
        # When ``save_renter_contracts`` returns False (ENOSPC / EACCES /
        # fsync error on the file backend; a transaction error on the SQL
        # backend) the add path must NOT render "Contract added…" — the
        # pre-fix shape discarded the return and lied to the admin while
        # the row was lost and the PDF file was orphaned on disk.
        self.login_as("admin")
        with patch.object(self.services.storage, "get_renter_contracts", return_value={}), patch.object(
            self.services.storage,
            "save_renter_contracts",
            return_value=False,
        ) as save_contracts_mock:
            response = self.client.post(
                "/admin/contracts",
                data={
                    "action": "add",
                    "renter_email": "renter@example.com",
                    "property_name": "Maple House",
                    "start_date": "2030-01-01",
                    "end_date": "2030-12-31",
                    "status": "Active",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"Contract added for renter@example.com.", response.data)
        self.assertIn(b"Could not save contract", response.data)
        save_contracts_mock.assert_called_once()

    def test_admin_contracts_add_cleans_orphan_pdf_on_save_failure(self):
        # The add path writes the PDF to ``private/contracts/<id>.pdf``
        # BEFORE saving the ``renter_contracts`` row — if the row save
        # fails, the PDF would otherwise sit under the private contracts
        # directory forever with no row referencing it. Delete it so the
        # directory stays in sync with the metadata.
        from io import BytesIO

        self.login_as("admin")
        pdf_bytes = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n% body\n%%EOF\n"
        with patch.object(self.services.storage, "get_renter_contracts", return_value={}), patch.object(
            self.services.storage,
            "save_binary_file",
            return_value=True,
        ), patch.object(
            self.services.storage,
            "save_renter_contracts",
            return_value=False,
        ), patch.object(
            self.services.storage,
            "delete_file",
        ) as delete_file_mock:
            response = self.client.post(
                "/admin/contracts",
                data={
                    "action": "add",
                    "renter_email": "renter@example.com",
                    "property_name": "Maple House",
                    "start_date": "2030-01-01",
                    "end_date": "2030-12-31",
                    "status": "Active",
                    "contract_pdf": (BytesIO(pdf_bytes), "signed.pdf"),
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Could not save contract", response.data)
        delete_file_mock.assert_called_once()
        orphan_path = delete_file_mock.call_args.args[0]
        self.assertEqual(
            orphan_path.parent, self.services.config.contract_upload_dir
        )
        self.assertTrue(orphan_path.name.endswith(".pdf"))

    def test_admin_contracts_delete_surfaces_save_failure(self):
        # Delete flows depend on the ``save_renter_contracts`` bool to
        # surface a silent write failure. Without the check the admin
        # dashboard would render "Contract removed" for a metadata save
        # that never reached disk — on the next page load the row is
        # still listed and the admin assumes success. See
        # ``test_admin_contracts_delete_keeps_pdf_when_save_fails`` for
        # the companion assertion that the on-disk PDF stays put so the
        # still-listed row's download link keeps working.
        self.login_as("admin")
        existing = {
            "renter@example.com": [
                {"id": "c0", "property_name": "Maple House", "pdf_filename": ""}
            ]
        }
        with patch.object(
            self.services.storage, "get_renter_contracts", return_value=existing
        ), patch.object(
            self.services.storage, "save_renter_contracts", return_value=False
        ):
            response = self.client.post(
                "/admin/contracts",
                data={
                    "action": "delete",
                    "renter_email": "renter@example.com",
                    "contract_index": "0",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"Contract removed for renter@example.com.", response.data)
        self.assertIn(b"Could not remove contract", response.data)

    def test_admin_contracts_delete_keeps_pdf_when_save_fails(self):
        # The on-disk PDF unlink must be gated on a successful metadata
        # save. The pre-fix sequence (unlink first, save second) meant a
        # disk-full / EACCES / fsync error left the admin dashboard
        # listing the still-persisted contract row with a PDF link that
        # 404'd — exactly the lie the ``save_renter_contracts`` bool
        # contract (PR #203) exists to surface, re-opened by a side
        # effect sequenced in the wrong order. Sibling fix on
        # ``admin_contracts`` add (``test_admin_contracts_add_cleans_orphan_pdf_on_save_failure``)
        # already enforces the opposite direction: a failed add must not
        # leave the PDF behind.
        self.login_as("admin")
        existing = {
            "renter@example.com": [
                {"id": "c0", "property_name": "Maple House", "pdf_filename": "c0.pdf"}
            ]
        }
        with patch.object(
            self.services.storage, "get_renter_contracts", return_value=existing
        ), patch.object(
            self.services.storage, "save_renter_contracts", return_value=False
        ), patch.object(
            self.services.storage, "delete_file"
        ) as delete_file_mock:
            response = self.client.post(
                "/admin/contracts",
                data={
                    "action": "delete",
                    "renter_email": "renter@example.com",
                    "contract_index": "0",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"Contract removed for renter@example.com.", response.data)
        self.assertIn(b"Could not remove contract", response.data)
        # The contract row is still listed on disk, so its PDF must
        # still exist for the download link to keep working.
        delete_file_mock.assert_not_called()

    def test_admin_contracts_delete_unlinks_pdf_after_successful_save(self):
        # Companion to ``test_admin_contracts_delete_keeps_pdf_when_save_fails``:
        # on the happy path the PDF IS unlinked, after the metadata save
        # commits. Without this check the fix above could over-correct
        # into "never unlink" and leak PDFs under ``private/contracts/``
        # for every deleted contract.
        self.login_as("admin")
        existing = {
            "renter@example.com": [
                {"id": "c0", "property_name": "Maple House", "pdf_filename": "c0.pdf"}
            ]
        }
        with patch.object(
            self.services.storage, "get_renter_contracts", return_value=existing
        ), patch.object(
            self.services.storage, "save_renter_contracts", return_value=True
        ), patch.object(
            self.services.storage, "delete_file"
        ) as delete_file_mock:
            response = self.client.post(
                "/admin/contracts",
                data={
                    "action": "delete",
                    "renter_email": "renter@example.com",
                    "contract_index": "0",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Contract removed for renter@example.com.", response.data)
        delete_file_mock.assert_called_once()
        unlinked = delete_file_mock.call_args.args[0]
        self.assertEqual(unlinked.name, "c0.pdf")

    def test_admin_contracts_add_rejects_malformed_dates(self):
        # A hand-crafted POST (or a paste-error) with a non-ISO date must be
        # rejected at the boundary so garbage never lands in
        # renter_contracts storage. Downstream _classify_contract_status
        # silently swallows parse failures, so without this the admin sees
        # the literal junk string rendered as the contract's term.
        self.login_as("admin")
        with patch.object(self.services.storage, "get_renter_contracts", return_value={}), patch.object(
            self.services.storage,
            "save_renter_contracts",
        ) as save_contracts_mock:
            response = self.client.post(
                "/admin/contracts",
                data={
                    "action": "add",
                    "renter_email": "renter@example.com",
                    "property_name": "Maple House",
                    "start_date": "2030-13-40",  # invalid month/day
                    "end_date": "2030-12-31",
                    "status": "Active",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"YYYY-MM-DD", response.data)
        save_contracts_mock.assert_not_called()

    def test_admin_contracts_add_rejects_non_extended_iso_shapes(self):
        # ``datetime.date.fromisoformat`` on 3.11+ accepts extra ISO 8601
        # shapes that happen to be 10 characters long — the week date
        # ``2030-W12-1`` (parses as 2030-03-18) and the basic form with
        # trailing garbage ``"20301212XX"`` (parses as 2030-12-12) — so a
        # length-only check would let them into renter_contracts storage.
        # The admin dashboard would then render the literal junk string as
        # the contract's term. Reject both at the boundary.
        self.login_as("admin")
        for bad in ("2030-W12-1", "20301212XX"):
            with patch.object(
                self.services.storage, "get_renter_contracts", return_value={}
            ), patch.object(
                self.services.storage, "save_renter_contracts"
            ) as save_contracts_mock:
                response = self.client.post(
                    "/admin/contracts",
                    data={
                        "action": "add",
                        "renter_email": "renter@example.com",
                        "property_name": "Maple House",
                        "start_date": bad,
                        "end_date": "2030-12-31",
                        "status": "Active",
                    },
                )
                self.assertEqual(response.status_code, 200, msg=bad)
                self.assertIn(b"YYYY-MM-DD", response.data, msg=bad)
                save_contracts_mock.assert_not_called()

    def test_admin_contracts_add_rejects_end_before_start(self):
        # Contracts whose end precedes their start are nonsense and would
        # classify as "ended" the moment they're saved. The most common
        # cause is a year/month swap the admin should be told to fix.
        self.login_as("admin")
        with patch.object(self.services.storage, "get_renter_contracts", return_value={}), patch.object(
            self.services.storage,
            "save_renter_contracts",
        ) as save_contracts_mock:
            response = self.client.post(
                "/admin/contracts",
                data={
                    "action": "add",
                    "renter_email": "renter@example.com",
                    "property_name": "Maple House",
                    "start_date": "2030-12-31",
                    "end_date": "2030-01-01",
                    "status": "Active",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"End date must not be before start date.", response.data)
        save_contracts_mock.assert_not_called()

    def test_admin_contracts_add_accepts_same_start_and_end(self):
        # A one-day contract is unusual but valid; end >= start (not strict >)
        # is the correct predicate.
        self.login_as("admin")
        with patch.object(self.services.storage, "get_renter_contracts", return_value={}), patch.object(
            self.services.storage,
            "save_renter_contracts",
        ) as save_contracts_mock:
            response = self.client.post(
                "/admin/contracts",
                data={
                    "action": "add",
                    "renter_email": "renter@example.com",
                    "property_name": "Maple House",
                    "start_date": "2030-06-15",
                    "end_date": "2030-06-15",
                    "status": "Active",
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Contract added for renter@example.com.", response.data)
        save_contracts_mock.assert_called_once()

    def test_admin_contracts_delete_rejects_invalid_index(self):
        self.login_as("admin")
        with patch.object(
            self.services.storage,
            "get_renter_contracts",
            return_value={"renter@example.com": [{"property_name": "Maple House"}]},
        ):
            response = self.client.post(
                "/admin/contracts",
                data={"action": "delete", "renter_email": "renter@example.com", "contract_index": "abc"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Invalid contract index.", response.data)

    def test_admin_contracts_delete_successfully_saves(self):
        self.login_as("admin")
        contracts = {"renter@example.com": [{"property_name": "Maple House"}]}
        with patch.object(self.services.storage, "get_renter_contracts", return_value=contracts), patch.object(
            self.services.storage,
            "save_renter_contracts",
        ) as save_contracts_mock:
            response = self.client.post(
                "/admin/contracts",
                data={"action": "delete", "renter_email": "renter@example.com", "contract_index": "0"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Contract removed for renter@example.com.", response.data)
        save_contracts_mock.assert_called_once_with({})

    def test_admin_contracts_delete_rejects_traversal_pdf_filename(self):
        self.login_as("admin")
        contracts = {
            "renter@example.com": [
                {"property_name": "Maple House", "pdf_filename": "../../../etc/passwd"}
            ]
        }
        with patch.object(self.services.storage, "get_renter_contracts", return_value=contracts), patch.object(
            self.services.storage,
            "save_renter_contracts",
        ), patch.object(self.services.storage, "delete_file") as delete_file_mock:
            response = self.client.post(
                "/admin/contracts",
                data={"action": "delete", "renter_email": "renter@example.com", "contract_index": "0"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Contract removed for renter@example.com.", response.data)
        # The traversal filename must never reach the filesystem layer.
        delete_file_mock.assert_not_called()

    def test_analytics_dashboard_forbids_standard_admin(self):
        self.login_as("admin")

        response = self.client.get("/admin/analytics")

        self.assertEqual(response.status_code, 403)
        self.assertIn(b"Access restricted", response.data)

    def test_analytics_dashboard_loads_for_high_admin(self):
        self.login_as("high_admin")
        with patch.object(self.services.analytics, "dashboard_data", return_value=({"visits": 10}, {"labels": []})):
            response = self.client.get("/admin/analytics")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Site Analytics", response.data)

    def test_add_listing_loads_for_admin(self):
        self.login_as("admin")

        response = self.client.get("/add-listing")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Edit your listing", response.data)

    def test_edit_listing_returns_404_when_missing(self):
        self.login_as("admin")

        response = self.client.get("/edit-listing/missing")

        self.assertEqual(response.status_code, 404)
        self.assertIn(b"Property not found", response.data)

    def test_edit_listing_offers_photo_deletion(self):
        self.login_as("admin")
        self.seed_property()

        response = self.client.get("/edit-listing/prop-1")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"delete-selected-btn", response.data)

    def test_delete_photo_calls_upstream_with_api_path(self):
        self.seed_property()
        service = self.app.extensions["somewheria_services"].properties
        with patch("somewheria_app.services.properties.requests.delete") as delete, \
                patch.object(service, "trigger_background_refresh"):
            delete.return_value.status_code = 200
            service.delete_photo("prop-1", "https://example.com/photo1.jpg", "a@example.com")

        self.assertTrue(delete.call_args.args[0].endswith("/properties/prop-1/photos/photo1.jpg"))
        self.assertNotIn("https://example.com/photo1.jpg", service.get_property("prop-1")["photos"])

    def test_delete_photo_clears_thumbnail_choice_for_deleted_photo(self):
        self.seed_property()
        service = self.services.properties
        # The choice may name the photo by another host; it matches by file name.
        choices = {"prop-1": "https://cdn.example.com/photo1.jpg"}
        with patch("somewheria_app.services.properties.requests.delete") as delete, \
                patch.object(service, "trigger_background_refresh"), \
                patch.object(service.storage, "get_thumbnail_choices", return_value=choices), \
                patch.object(service.storage, "set_thumbnail_choice", return_value=True) as set_choice:
            delete.return_value.status_code = 200
            service.delete_photo("prop-1", "https://example.com/photo1.jpg", "a@example.com")

        set_choice.assert_called_once_with("prop-1", "")

    def test_delete_photo_keeps_thumbnail_choice_for_other_photo(self):
        self.seed_property()
        service = self.services.properties
        choices = {"prop-1": "https://example.com/photo2.jpg"}
        with patch("somewheria_app.services.properties.requests.delete") as delete, \
                patch.object(service, "trigger_background_refresh"), \
                patch.object(service.storage, "get_thumbnail_choices", return_value=choices), \
                patch.object(service.storage, "set_thumbnail_choice", return_value=True) as set_choice:
            delete.return_value.status_code = 200
            service.delete_photo("prop-1", "https://example.com/photo1.jpg", "a@example.com")

        set_choice.assert_not_called()

    def _delete_photo_with_local_copy(self, local_name, photo_name, status_code=200):
        service = self.services.properties
        photo_url = f"https://bucket.example.com/prop-1/{photo_name}"
        self.seed_property(photos=[photo_url, "https://example.com/photo2.jpg"])
        local_path = service.config.upload_dir / local_name
        local_path.write_bytes(b"jpeg")
        self.addCleanup(lambda: local_path.unlink(missing_ok=True))
        with patch("somewheria_app.services.properties.requests.delete") as delete, \
                patch.object(service, "trigger_background_refresh"):
            delete.return_value.status_code = status_code
            delete.return_value.raise_for_status.side_effect = (
                RuntimeError("upstream down") if status_code >= 500 else None
            )
            try:
                service.delete_photo("prop-1", photo_url, "a@example.com")
            except Exception:
                pass
        return local_path

    def test_delete_photo_removes_local_upload_copy(self):
        name = "prop-1_0123456789abcdef.jpg"
        local_path = self._delete_photo_with_local_copy(name, name)
        self.assertFalse(local_path.exists())

    def test_delete_photo_removes_local_copy_when_already_gone_upstream(self):
        name = "prop-1_0123456789abcdef.png"
        local_path = self._delete_photo_with_local_copy(name, name, status_code=404)
        self.assertFalse(local_path.exists())

    def test_delete_photo_keeps_local_copy_when_upstream_fails(self):
        name = "prop-1_0123456789abcdef.jpg"
        local_path = self._delete_photo_with_local_copy(name, name, status_code=500)
        self.assertTrue(local_path.exists())

    def test_delete_photo_leaves_files_not_uploaded_for_this_listing(self):
        # Another listing's upload and a non-generated name must survive.
        for name in ("prop-2_0123456789abcdef.jpg", "prop-1_logo.jpg", "prop-1_0123456789abcdef.txt"):
            with self.subTest(name=name):
                local_path = self._delete_photo_with_local_copy(name, name)
                self.assertTrue(local_path.exists())

    def test_delete_photo_route_requires_admin(self):
        self.seed_property()
        with patch.object(self.services.properties, "delete_photo") as delete_photo:
            response = self.client.post(
                "/delete-photo/prop-1", json={"photo_url": "https://example.com/photo1.jpg"}
            )

        self.assertNotEqual(response.status_code, 200)
        delete_photo.assert_not_called()

    def test_delete_photo_route_rejects_missing_photo_url(self):
        self.login_as("admin")
        for payload in (None, {}, {"photo_url": ""}, {"photo_url": 42}, ["x"]):
            with self.subTest(payload=payload), \
                    patch.object(self.services.properties, "delete_photo") as delete_photo:
                response = self.client.post("/delete-photo/prop-1", json=payload)

                self.assertEqual(response.status_code, 400)
                delete_photo.assert_not_called()

    def test_delete_photo_route_maps_service_errors(self):
        from somewheria_app.services.properties import UploadValidationError, UpstreamUnavailable

        self.login_as("admin")
        cases = [
            (None, 200),
            (KeyError("Property not found"), 404),
            (UploadValidationError("That photo is not part of this listing."), 400),
            (UpstreamUnavailable("down"), 502),
        ]
        for side_effect, expected in cases:
            with self.subTest(side_effect=side_effect), \
                    patch.object(self.services.properties, "delete_photo", side_effect=side_effect):
                response = self.client.post(
                    "/delete-photo/prop-1", json={"photo_url": "https://example.com/photo1.jpg"}
                )

                self.assertEqual(response.status_code, expected)
                self.assertEqual(response.get_json()["success"], expected == 200)

    def test_delete_photo_route_reports_unexpected_errors(self):
        self.login_as("admin")
        with patch.object(self.services.properties, "delete_photo", side_effect=RuntimeError("boom")), \
                patch.object(self.services.notifications, "log_and_notify_error") as notify:
            response = self.client.post(
                "/delete-photo/prop-1", json={"photo_url": "https://example.com/photo1.jpg"}
            )

        self.assertEqual(response.status_code, 500)
        notify.assert_called_once()

    def test_edit_listing_loads_existing_property_for_admin(self):
        self.login_as("admin")
        self.seed_property()

        response = self.client.get("/edit-listing/prop-1")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"123 Main St", response.data)

    def test_save_edit_creates_new_property_and_redirects(self):
        self.login_as("admin", email="admin@example.com")
        with patch.object(self.services.properties, "create_property") as create_property_mock:
            response = self.client.post("/save-edit/new", data={"name": "Maple House"}, follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertIn("/manage-listings", response.headers["Location"])
        create_property_mock.assert_called_once()

    def test_save_edit_updates_existing_property_and_redirects(self):
        self.login_as("admin", email="admin@example.com")
        with patch.object(self.services.properties, "update_property") as update_property_mock:
            response = self.client.post("/save-edit/prop-1", data={"name": "Maple House"}, follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertIn("/manage-listings", response.headers["Location"])
        update_property_mock.assert_called_once()

    def test_save_edit_returns_404_when_property_update_is_missing(self):
        self.login_as("admin", email="admin@example.com")
        with patch.object(self.services.properties, "update_property", side_effect=KeyError("Property not found")):
            response = self.client.post("/save-edit/prop-1", data={"name": "Maple House"})

        self.assertEqual(response.status_code, 404)
        self.assertIn(b"Property not found", response.data)

    def test_delete_listing_redirects_when_successful(self):
        self.login_as("admin", email="admin@example.com")
        with patch.object(self.services.properties, "delete_property") as delete_property_mock:
            response = self.client.post("/delete-listing/prop-1", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertIn("/manage-listings", response.headers["Location"])
        delete_property_mock.assert_called_once_with("prop-1", "admin@example.com")

    def test_upload_image_requires_file_part(self):
        self.login_as("admin", email="admin@example.com")
        with patch.object(self.services.notifications, "log_and_notify_error") as notify_mock:
            response = self.client.post("/upload-image/prop-1", data={}, content_type="multipart/form-data")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.get_json()["success"])
        # Client mistake: must not page the admin or burn the
        # "Upload Error" email cooldown that real failures rely on.
        notify_mock.assert_not_called()

    def test_upload_image_requires_selected_filename(self):
        self.login_as("admin", email="admin@example.com")
        data = {"file": (BytesIO(b""), "")}
        with patch.object(self.services.notifications, "log_and_notify_error") as notify_mock:
            response = self.client.post("/upload-image/prop-1", data=data, content_type="multipart/form-data")

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.get_json()["success"])
        # Client mistake: must not page the admin or burn the
        # "Upload Error" email cooldown that real failures rely on.
        notify_mock.assert_not_called()

    def test_upload_image_client_error_does_not_mask_real_failure_alert(self):
        # A no-file request used to consume the per-subject "Upload Error"
        # email cooldown, so a genuine upload failure moments later was
        # logged but never emailed. Drive the real cooldown path: the
        # unexpected-failure branch must still dispatch its alert.
        self.login_as("admin", email="admin@example.com")
        notifications = self.services.notifications
        with patch.object(notifications, "_error_email_last_sent", {}), patch.object(
            notifications, "send_email_async"
        ) as send_mock, patch.object(
            self.services.properties, "upload_image", side_effect=RuntimeError("disk full")
        ):
            first = self.client.post("/upload-image/prop-1", data={}, content_type="multipart/form-data")
            second = self.client.post(
                "/upload-image/prop-1",
                data={"file": (BytesIO(b"x"), "photo.png")},
                content_type="multipart/form-data",
            )

        self.assertEqual(first.status_code, 400)
        self.assertEqual(second.status_code, 500)
        # Exactly one alert, and it's the real failure — not "No file part".
        send_mock.assert_called_once()
        subject, body = send_mock.call_args[0][:2]
        self.assertEqual(subject, "Upload Error")
        self.assertIn("disk full", body)

    def test_image_edit_notify_success(self):
        self.login_as("admin", email="admin@example.com")
        with patch.object(self.services.notifications, "notify_image_edit") as notify_mock:
            response = self.client.post("/image-edit-notify", json={"images": ["https://example.com/a.jpg"]})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["message"], "Notification sent.")
        notify_mock.assert_called_once_with(["(See admin console for details.)"])

    def test_image_edit_notify_handles_failure(self):
        self.login_as("admin", email="admin@example.com")
        with patch.object(
            self.services.notifications,
            "notify_image_edit",
            side_effect=RuntimeError("boom"),
        ), patch.object(self.services.notifications, "log_and_notify_error") as log_error_mock:
            response = self.client.post("/image-edit-notify", json={"images": ["https://example.com/a.jpg"]})

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.get_json()["message"], "Failed to send notification.")
        log_error_mock.assert_called_once()

    def test_toggle_sale_returns_404_for_missing_property(self):
        self.login_as("admin", email="admin@example.com")
        with patch.object(self.services.properties, "toggle_sale", side_effect=KeyError("Property not found")):
            response = self.client.post("/toggle-sale/prop-1")

        self.assertEqual(response.status_code, 404)
        self.assertIn(b"Property not found", response.data)

    def test_toggle_sale_redirects_when_successful(self):
        self.login_as("admin", email="admin@example.com")
        with patch.object(self.services.properties, "toggle_sale") as toggle_sale_mock:
            response = self.client.post("/toggle-sale/prop-1", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertIn("/manage-listings", response.headers["Location"])
        toggle_sale_mock.assert_called_once_with("prop-1", "admin@example.com")

    def test_property_routes_do_not_double_log_site_change(self):
        # The property service layer already calls log_site_change for create,
        # update, delete, toggle-sale, and image upload. The route layer used
        # to call it a second time, inflating site_changes.log and
        # double-counting created/deleted events in recent_listing_activity
        # (which feeds the admin dashboard chart). Guard against the
        # regression by verifying no log_site_change calls originate from the
        # routes themselves when the service methods are mocked out.
        self.login_as("admin", email="admin@example.com")
        with patch.object(self.services.properties, "create_property"), patch.object(
            self.services.properties, "update_property"
        ), patch.object(self.services.properties, "delete_property"), patch.object(
            self.services.properties, "toggle_sale"
        ), patch.object(
            self.services.properties, "upload_image", return_value="/static/uploads/x.jpg"
        ), patch.object(
            self.services.notifications, "log_site_change"
        ) as log_mock:
            self.client.post("/save-edit/new", data={"name": "Maple"})
            self.client.post("/save-edit/prop-1", data={"name": "Maple"})
            self.client.post("/delete-listing/prop-1")
            self.client.post("/toggle-sale/prop-1")
            self.client.post(
                "/upload-image/prop-1",
                data={"file": (BytesIO(b"image"), "photo.png")},
                content_type="multipart/form-data",
            )

        log_mock.assert_not_called()

    def test_google_callback_shows_oauth_error_screen_when_not_configured(self):
        self.services.config.google_client_id = ""
        self.services.config.google_client_secret = ""

        response = self.client.get("/google/callback")

        self.assertEqual(response.status_code, 503)
        self.assertIn(b"Google Sign-In", response.data)

    def test_google_login_redirects_when_oauth_is_configured(self):
        self.services.config.google_client_id = "client-id"
        self.services.config.google_client_secret = "client-secret"
        flow_mock = type("FlowMock", (), {})()
        flow_mock.redirect_uri = None
        flow_mock.authorization_url = lambda **kwargs: ("https://accounts.google.com/o/oauth2/auth?mock=1", "state-123")

        with patch("somewheria_app.routes.auth_routes.Flow.from_client_config", return_value=flow_mock):
            response = self.client.get("/google/login", follow_redirects=False)

        self.assertEqual(response.status_code, 302)
        self.assertIn("https://accounts.google.com/o/oauth2/auth?mock=1", response.headers["Location"])
        with self.client.session_transaction() as session:
            self.assertEqual(session["oauth_state"], "state-123")

    def test_offline_page_loads(self):
        response = self.client.get("/offline")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Offline", response.data)

    def test_manifest_json_is_served(self):
        response = self.client.get("/manifest.json")

        self.assertEqual(response.status_code, 200)
        self.assertIn("application/manifest+json", response.content_type)

    def test_service_worker_is_served_with_no_cache_header(self):
        response = self.client.get("/service-worker.js")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("Cache-Control"), "no-cache")

    def test_robots_txt_allows_search_engines_and_claude(self):
        response = self.client.get("/robots.txt")

        self.assertEqual(response.status_code, 200)
        self.assertIn("text/plain", response.content_type)
        body = response.data.decode()
        # Search engines + Claude explicitly allowed; everything else blocked.
        for agent in ("Googlebot", "Bingbot", "ClaudeBot"):
            self.assertIn(f"User-agent: {agent}", body)
        self.assertIn("User-agent: *", body)
        self.assertIn("Disallow: /", body)

    def test_google_site_verification_file_is_served_at_root(self):
        response = self.client.get("/google425c45881532a134.html")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"google-site-verification: google425c45881532a134.html", response.data)

    def test_home_has_meta_description(self):
        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'<meta name="description" content="', response.data)
        self.assertIn(b"family-run", response.data)

    def test_home_has_open_graph_and_favicon(self):
        response = self.client.get("/")

        body = response.data
        self.assertIn(b'<meta property="og:title"', body)
        self.assertIn(b'<meta property="og:image"', body)
        self.assertIn(b'<meta name="twitter:card" content="summary_large_image"', body)
        self.assertIn(b'rel="icon"', body)

    def test_favicon_ico_is_served(self):
        response = self.client.get("/favicon.ico")

        self.assertEqual(response.status_code, 200)
        self.assertIn("image/png", response.content_type)

    def test_for_rent_includes_map_scripts(self):
        # Regression: the script block was previously outside {% block content %}
        # so Jinja discarded it, breaking the map view.
        self.seed_property()
        with patch.object(self.services.properties, "refresh_cache"):
            response = self.client.get("/for-rent")

        body = response.data
        self.assertIn(b"propertyMap", body)
        # The inline initializer (not just the Leaflet <script src>) is present.
        self.assertIn(b"L.tileLayer", body)

    def test_sitemap_lists_public_pages_and_properties(self):
        self.seed_property()
        with patch.object(self.services.properties, "refresh_cache"):
            response = self.client.get("/sitemap.xml")

        self.assertEqual(response.status_code, 200)
        self.assertIn("application/xml", response.content_type)
        body = response.data.decode()
        self.assertIn("<urlset", body)
        self.assertIn("/for-rent", body)
        # The seeded property's detail URL is present.
        self.assertIn("/property/prop-1", body)

    def test_property_details_omits_tour_embed_when_url_blank(self):
        self.seed_property(tour_url="")
        with patch.object(self.services.appointments, "load", return_value={}):
            response = self.client.get("/property/prop-1")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b'id="tour-embed"', response.data)
        self.assertNotIn(b"View 3D tour", response.data)
        # The only frame left is the location map.
        self.assertEqual(response.data.count(b"<iframe"), 1)
        self.assertIn(b"https://www.google.com/maps?q=", response.data)

    def test_property_details_renders_tour_embed_when_url_present(self):
        self.seed_property(tour_url="https://my.matterport.com/show/?m=abc")
        with patch.object(self.services.appointments, "load", return_value={}):
            response = self.client.get("/property/prop-1")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'id="tour-embed"', response.data)
        self.assertIn(b"View 3D tour", response.data)
        self.assertIn(b"https://my.matterport.com/show/?m=abc", response.data)
        self.assertIn(b"<iframe", response.data)

    # ------------------------------------------------------------ reporting

    def test_admin_dashboard_includes_reporting_chart_data_for_high_admin(self):
        self.login_as("high_admin", email="owner@example.com")
        with patch.object(
            self.services.analytics,
            "dashboard_data",
            return_value=({"visits": 10}, {"labels": []}),
        ), patch.object(
            self.services.analytics,
            "recent_listing_activity",
            return_value={"months": ["2026-04", "2026-05"], "created": [1, 2], "deleted": [0, 1]},
        ), patch.object(
            self.services.tickets,
            "status_counts",
            return_value={"open": 3, "closed": 1, "in_progress": 0, "awaiting_parts": 0, "resolved": 0},
        ), patch.object(
            self.services.storage,
            "get_user_roles",
            return_value={"owner@example.com": "high_admin"},
        ):
            response = self.client.get("/admin/dashboard")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Tickets by status", response.data)
        self.assertIn(b"Listings by month", response.data)

    def test_admin_dashboard_forbids_renter_for_chart_view(self):
        self.login_as("renter")

        response = self.client.get("/admin/dashboard")

        self.assertEqual(response.status_code, 403)

    def test_admin_contracts_export_csv_returns_csv_for_admin(self):
        self.login_as("admin")
        with patch.object(
            self.services.storage,
            "get_renter_contracts",
            return_value={
                "renter@example.com": [
                    {
                        "property_name": "Maple House",
                        "start_date": "2030-01-01",
                        "end_date": "2030-12-31",
                        "status": "Active",
                        "created_at": "2030-01-01T00:00:00",
                    }
                ]
            },
        ):
            response = self.client.get("/admin/contracts/export.csv")

        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response.content_type)
        self.assertIn("attachment", response.headers.get("Content-Disposition", ""))
        body = response.get_data(as_text=True)
        self.assertIn("renter_email,property_name,start_date,end_date,status,created_at", body)
        self.assertIn("renter@example.com", body)
        self.assertIn("Maple House", body)

    def test_admin_contracts_export_csv_forbids_renter(self):
        self.login_as("renter")

        response = self.client.get("/admin/contracts/export.csv")

        self.assertEqual(response.status_code, 403)

    def test_admin_tickets_export_csv_returns_csv_for_admin(self):
        self.login_as("admin")
        sample_ticket = {
            "id": "abc123",
            "title": "Leaky faucet",
            "status": "open",
            "priority": "normal",
            "category": "plumbing",
            "submitted_by": "renter@example.com",
            "property_name": "Maple House",
            "created_at": "2030-01-01T00:00:00Z",
            "updated_at": "2030-01-02T00:00:00Z",
        }
        with patch.object(self.services.tickets, "list_tickets", return_value=[sample_ticket]):
            response = self.client.get("/admin/tickets/export.csv")

        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response.content_type)
        self.assertIn("attachment", response.headers.get("Content-Disposition", ""))
        body = response.get_data(as_text=True)
        self.assertIn("id,title,status,priority,category,submitter,property_name,created_at,last_updated", body)
        self.assertIn("Leaky faucet", body)
        self.assertIn("renter@example.com", body)

    def test_admin_tickets_export_csv_defuses_formula_triggers(self):
        # Ticket titles come from an unauthenticated form, so every OWASP
        # CSV-injection trigger — ASCII and full-width — must be neutralized
        # with a leading single quote in the exported cell.
        self.login_as("admin")
        payloads = [
            "=HYPERLINK(\"http://evil\")",
            "+1+1",
            "-2+3",
            "@SUM(A1)",
            "\uff1dHYPERLINK(\"http://evil\")",
            "\uff0b1",
            "\uff0d1",
            "\uff20SUM(A1)",
        ]
        tickets = [
            {"id": f"t{i}", "title": title, "status": "open"}
            for i, title in enumerate(payloads)
        ]
        tickets.append({"id": "lf", "title": "\n=1+1", "status": "open"})
        tickets.append({"id": "plain", "title": "Leaky faucet", "status": "open"})
        with patch.object(self.services.tickets, "list_tickets", return_value=tickets):
            response = self.client.get("/admin/tickets/export.csv")

        self.assertEqual(response.status_code, 200)
        rows = list(csv.reader(io.StringIO(response.get_data(as_text=True))))
        titles = {row[0]: row[1] for row in rows[1:]}
        for i, title in enumerate(payloads):
            self.assertEqual(titles[f"t{i}"], "'" + title)
        self.assertEqual(titles["lf"], "'\n=1+1")
        self.assertEqual(titles["plain"], "Leaky faucet")

    def test_admin_tickets_export_csv_forbids_renter(self):
        self.login_as("renter")

        response = self.client.get("/admin/tickets/export.csv")

        self.assertEqual(response.status_code, 403)

    def test_admin_ticket_update_returns_404_when_ticket_missing(self):
        # The other ticket routes (detail, add-note, toggle-email) already
        # 404 on a miss. Before this fix admin_ticket_update silently
        # redirected to a broken detail page whenever the ticket had been
        # deleted or the id was mistyped, hiding the mistake from admins.
        self.login_as("admin")

        with patch.object(
            self.services.tickets, "update_ticket", return_value=None
        ) as mock_update:
            response = self.client.post(
                "/admin/tickets/nonexistent-id",
                data={"status": "in_progress"},
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 404)
        mock_update.assert_called_once()

    def test_admin_ticket_update_redirects_on_success(self):
        self.login_as("admin")

        sample_ticket = {
            "id": "abc123",
            "title": "Leaky",
            "status": "in_progress",
            "priority": "high",
        }
        with patch.object(
            self.services.tickets, "update_ticket", return_value=sample_ticket
        ):
            response = self.client.post(
                "/admin/tickets/abc123",
                data={"status": "in_progress"},
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 302)
        self.assertIn("/tickets/abc123", response.headers["Location"])

    def test_admin_ticket_update_redirects_on_save_failure(self):
        # ``update_ticket`` raises ValueError when ``_save`` returns False on
        # a silent write failure (ENOSPC / EACCES / fsync error). The route
        # must catch that and redirect to the detail page where the still-
        # unchanged status is visible to the admin, instead of crashing into
        # the 503 crash handler which would also fire a stack-trace email to
        # the ops inbox for what is already a logged storage error. Mirrors
        # the ``ticket_add_note`` route's ``except ValueError: pass`` shape.
        self.login_as("admin")

        with patch.object(
            self.services.tickets,
            "update_ticket",
            side_effect=ValueError("Could not save ticket update right now."),
        ):
            response = self.client.post(
                "/admin/tickets/abc123",
                data={"status": "in_progress"},
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 302)
        self.assertIn("/tickets/abc123", response.headers["Location"])

    def test_admin_ticket_list_search_survives_non_string_fields(self):
        # PR #162 guarded ``TicketService`` against non-string ticket fields,
        # but ``admin_ticket_list``'s search filter still reached for
        # ``.lower()`` directly on ``(t.get("title", "") or "")`` — the
        # ``or ""`` only coerces falsy values, so a hand-edited row where
        # ``title`` / ``description`` / ``submitted_by`` / ``property_name``
        # is a non-string (int, bool) sailed past the guard and 503'd
        # /admin/tickets via the crash handler's empty response.
        self.login_as("admin")
        hostile_tickets = [
            {
                "id": "t-bad",
                "title": 42,
                "description": True,
                "submitted_by": 99,
                "property_name": ["nested"],
                "status": "open",
                "priority": "normal",
                "created_at": "2030-01-01T00:00:00Z",
                "updated_at": "2030-01-02T00:00:00Z",
            },
            {
                "id": "t-good",
                "title": "Leaky faucet",
                "description": "Water everywhere",
                "submitted_by": "renter@example.com",
                "property_name": "Maple House",
                "status": "open",
                "priority": "normal",
                "created_at": "2030-01-01T00:00:00Z",
                "updated_at": "2030-01-02T00:00:00Z",
            },
        ]
        with patch.object(
            self.services.tickets, "list_tickets", return_value=hostile_tickets
        ):
            response = self.client.get("/admin/tickets?q=leaky")

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn("Leaky faucet", body)
        # The hostile row is filtered out (its non-string fields don't match
        # the search) but its presence in the list did not crash the route.
        self.assertNotIn("t-bad", body)

    def test_admin_contracts_export_csv_neutralizes_formula_injection(self):
        # A malicious admin or hand-edited storage could record a property
        # name beginning with `=` (or `+`, `-`, `@`). When the resulting CSV
        # is opened in Excel / LibreOffice / Google Sheets the leading
        # character is interpreted as the start of a formula. The export
        # must defuse those cells by prefixing with a single quote.
        self.login_as("admin")
        with patch.object(
            self.services.storage,
            "get_renter_contracts",
            return_value={
                "=cmd|'/c calc'!A1": [
                    {
                        "property_name": "=HYPERLINK(\"http://evil\")",
                        "start_date": "+1",
                        "end_date": "-1",
                        "status": "@SUM(1+1)",
                        "created_at": "2030-01-01T00:00:00",
                    }
                ]
            },
        ):
            response = self.client.get("/admin/contracts/export.csv")

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        data_line = body.splitlines()[1]
        # Each formula-triggering cell must be prefixed with a single quote.
        # The renter_email cell contains a comma so csv.writer will quote it;
        # check the escaped substring instead of the whole field.
        self.assertIn("'=cmd|'/c calc'!A1", data_line)
        self.assertIn("'=HYPERLINK", data_line)
        self.assertIn("'+1", data_line)
        self.assertIn("'-1", data_line)
        self.assertIn("'@SUM(1+1)", data_line)
        # Non-triggering cells stay untouched.
        self.assertIn("2030-01-01T00:00:00", data_line)

    def test_admin_tickets_export_csv_neutralizes_formula_injection(self):
        # Any user who can file a ticket can choose its title, which lands
        # verbatim in the admin CSV export. Without escaping, a title like
        # ``=cmd|'/c calc'!A1`` becomes an executable formula on open.
        self.login_as("admin")
        sample_ticket = {
            "id": "abc123",
            "title": "=cmd|'/c calc'!A1",
            "status": "open",
            "priority": "normal",
            "category": "plumbing",
            "submitted_by": "+renter@example.com",
            "property_name": "@SUM(1+1)",
            "created_at": "2030-01-01T00:00:00Z",
            "updated_at": "2030-01-02T00:00:00Z",
        }
        with patch.object(self.services.tickets, "list_tickets", return_value=[sample_ticket]):
            response = self.client.get("/admin/tickets/export.csv")

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        data_line = body.splitlines()[1]
        self.assertIn("'=cmd|'/c calc'!A1", data_line)
        self.assertIn("'+renter@example.com", data_line)
        self.assertIn("'@SUM(1+1)", data_line)
        # Benign cells are unchanged.
        self.assertIn("abc123", data_line)
        self.assertIn("open", data_line)


    def test_for_rent_renders_filter_bar_and_map(self):
        self.seed_property()
        with patch.object(self.services.properties, "refresh_cache"):
            response = self.client.get("/for-rent")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"filterBar", response.data)
        self.assertIn(b"propertyMap", response.data)
        # CSP should permit Leaflet from unpkg.com and tiles from
        # *.tile.openstreetmap.org for the §3.4 map view.
        csp = response.headers.get("Content-Security-Policy", "")
        self.assertIn("https://unpkg.com", csp)
        self.assertIn("tile.openstreetmap.org", csp)
        self.assertIn("nominatim.openstreetmap.org", csp)

    # ---------------- Phase 3 §1 — renter portal additions ----------------

    @staticmethod
    def _png_bytes(size=(10, 10)):
        """Return a minimal in-memory PNG for upload tests."""
        from PIL import Image as _Image

        buffer = BytesIO()
        _Image.new("RGB", size, color=(120, 200, 80)).save(buffer, format="PNG")
        return buffer.getvalue()

    def test_admin_contracts_add_with_pdf_persists_filename_and_id(self):
        self.login_as("admin")
        captured = {}

        def fake_save(target, data):
            captured["path"] = target
            captured["bytes"] = data
            return True

        with patch.object(
            self.services.storage, "get_renter_contracts", return_value={}
        ), patch.object(
            self.services.storage, "save_renter_contracts"
        ) as save_mock, patch.object(
            self.services.storage, "save_binary_file", side_effect=fake_save
        ) as save_binary_mock:
            response = self.client.post(
                "/admin/contracts",
                data={
                    "action": "add",
                    "renter_email": "renter@example.com",
                    "property_name": "Maple House",
                    "start_date": "2024-01-01",
                    "end_date": "2025-01-01",
                    "status": "Active",
                    "contract_pdf": (BytesIO(b"%PDF-1.4 hello"), "lease.pdf"),
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 200)
        save_binary_mock.assert_called_once()
        save_mock.assert_called_once()
        saved_payload = save_mock.call_args[0][0]
        contracts_for_renter = saved_payload["renter@example.com"]
        self.assertEqual(len(contracts_for_renter), 1)
        contract = contracts_for_renter[0]
        self.assertEqual(contract["property_name"], "Maple House")
        self.assertTrue(contract["id"])
        self.assertTrue(contract["pdf_filename"].endswith(".pdf"))
        self.assertIn(contract["id"], contract["pdf_filename"])
        self.assertEqual(captured["bytes"], b"%PDF-1.4 hello")

    def test_admin_contracts_rejects_non_pdf_upload(self):
        self.login_as("admin")
        with patch.object(
            self.services.storage, "get_renter_contracts", return_value={}
        ), patch.object(
            self.services.storage, "save_renter_contracts"
        ) as save_mock, patch.object(
            self.services.storage, "save_binary_file"
        ) as save_binary_mock:
            response = self.client.post(
                "/admin/contracts",
                data={
                    "action": "add",
                    "renter_email": "renter@example.com",
                    "property_name": "Maple House",
                    "start_date": "2024-01-01",
                    "end_date": "2025-01-01",
                    "status": "Active",
                    "contract_pdf": (BytesIO(b"not really a pdf"), "fake.pdf"),
                },
                content_type="multipart/form-data",
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"not a valid PDF", response.data)
        save_binary_mock.assert_not_called()
        save_mock.assert_not_called()

    def test_contract_detail_renter_can_view_own_contract(self):
        self.login_as("renter", email="renter@example.com")
        contracts_data = {
            "renter@example.com": [
                {
                    "id": "contract-abc",
                    "property_name": "Maple House",
                    "start_date": "2024-01-01",
                    "end_date": "2025-01-01",
                    "status": "Active",
                    "pdf_filename": "",
                }
            ]
        }
        with patch.object(
            self.services.storage, "get_renter_contracts", return_value=contracts_data
        ):
            response = self.client.get("/contracts/contract-abc")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Maple House", response.data)

    def test_contract_detail_404_when_renter_does_not_own(self):
        self.login_as("renter", email="renter@example.com")
        contracts_data = {
            "someone-else@example.com": [
                {
                    "id": "contract-xyz",
                    "property_name": "Other House",
                    "start_date": "2024-01-01",
                    "end_date": "2025-01-01",
                    "status": "Active",
                    "pdf_filename": "",
                }
            ]
        }
        with patch.object(
            self.services.storage, "get_renter_contracts", return_value=contracts_data
        ):
            response = self.client.get("/contracts/contract-xyz")
        self.assertEqual(response.status_code, 404)

    def test_backfill_contract_ids_does_not_persist_status_class(self):
        """``status_class`` is derived from today's date and the contract's
        start/end dates, so persisting it lets a "pending" contract keep
        rendering as pending long after start_date has passed. The backfill
        must add ids to disk without leaking the derived field.
        """
        from somewheria_app.routes.admin_routes import _backfill_contract_ids

        # Contracts missing ``id`` — triggers the backfill save.
        contracts = [
            {
                "property_name": "Maple House",
                "start_date": "2024-01-01",
                "end_date": "2025-01-01",
                "status": "unrecognized-freeform",
            }
        ]
        # Snapshot the payload AT SAVE TIME (deep copy) because the function
        # mutates the same dict in place after the save call to attach the
        # derived ``status_class`` — a plain Mock only records references.
        saved_snapshots: list[dict] = []

        def _snapshot_save(payload):
            saved_snapshots.append(copy.deepcopy(payload))

        with patch.object(
            self.services.storage, "get_renter_contracts", return_value={"renter@example.com": contracts}
        ), patch.object(
            self.services.storage, "save_renter_contracts", side_effect=_snapshot_save
        ):
            _backfill_contract_ids(self.services, contracts, "renter@example.com")

        self.assertEqual(len(saved_snapshots), 1)
        saved_payload = saved_snapshots[0]
        for saved_contract in saved_payload["renter@example.com"]:
            self.assertNotIn(
                "status_class",
                saved_contract,
                "status_class is derived from today's date; persisting it stales the badge",
            )
            self.assertIn("id", saved_contract, "id should have been backfilled")
        # In-memory, the returned contracts still carry the derived field
        # so callers (dashboard render) can use it without an extra call.
        self.assertIn("status_class", contracts[0])

    def test_classify_contract_status_survives_non_string_fields(self):
        """A hand-edited / externally-migrated ``renter_contracts`` row whose
        ``status`` or ``start_date`` / ``end_date`` was written as a non-string
        (e.g. an integer date like ``20241231``, or a JSON ``true`` under
        ``status``) used to crash ``_classify_contract_status`` with
        ``AttributeError: 'int' object has no attribute 'strip'`` — the
        ``(value or "")`` coercion only handles falsy values, not stray types.
        The crash would then take out ``renter_dashboard`` and
        ``contract_detail`` via the crash handler's empty 503. Coerce
        non-string values to ``""`` so classification falls back to "active"
        instead of raising.
        """
        from somewheria_app.routes.admin_routes import _classify_contract_status

        for stray in (
            {"status": 42, "start_date": "", "end_date": ""},
            {"status": True, "start_date": "", "end_date": ""},
            {"status": ["Active"], "start_date": "", "end_date": ""},
            {"status": "", "start_date": 20240101, "end_date": ""},
            {"status": "", "start_date": "", "end_date": 20241231},
            {"status": None, "start_date": None, "end_date": None},
        ):
            # Must not raise, and must yield one of the three canonical labels.
            result = _classify_contract_status(stray)
            self.assertIn(result, {"active", "pending", "ended"}, msg=stray)

    def test_contract_detail_recomputes_stale_status_class(self):
        """A ``status_class`` persisted by an earlier backfill (before the
        fix) can become stale as dates advance; the detail route must
        recompute it rather than trust the stored value.
        """
        self.login_as("renter", email="renter@example.com")
        # start_date is in the past — the fresh classification is "active".
        # The persisted value is deliberately stale ("pending"), matching
        # what a pre-fix backfill would have written to disk.
        yesterday = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()
        future = (datetime.date.today() + datetime.timedelta(days=365)).isoformat()
        contracts_data = {
            "renter@example.com": [
                {
                    "id": "stale-status",
                    "property_name": "Maple House",
                    "start_date": yesterday,
                    "end_date": future,
                    "status": "unrecognized-freeform",
                    "status_class": "pending",  # stale, persisted from before the fix
                    "pdf_filename": "",
                }
            ]
        }
        with patch.object(
            self.services.storage, "get_renter_contracts", return_value=contracts_data
        ):
            response = self.client.get("/contracts/stale-status")
        self.assertEqual(response.status_code, 200)
        # The active badge picks up ``sw-badge-ok``; a stale pending would
        # render ``sw-badge-warn`` per the template's mapping.
        self.assertIn(b"sw-badge-ok", response.data)
        self.assertNotIn(b"sw-badge-warn", response.data)

    def test_contract_download_serves_pdf(self):
        self.login_as("renter", email="renter@example.com")
        contract_id = "contract-dl"
        upload_dir = self.services.config.contract_upload_dir
        upload_dir.mkdir(parents=True, exist_ok=True)
        pdf_path = upload_dir / f"{contract_id}.pdf"
        pdf_path.write_bytes(b"%PDF-1.4 sample")
        contracts_data = {
            "renter@example.com": [
                {
                    "id": contract_id,
                    "property_name": "Maple House",
                    "start_date": "2024-01-01",
                    "end_date": "2025-01-01",
                    "status": "Active",
                    "pdf_filename": f"{contract_id}.pdf",
                }
            ]
        }
        try:
            with patch.object(
                self.services.storage, "get_renter_contracts", return_value=contracts_data
            ):
                response = self.client.get(f"/contracts/{contract_id}/download")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "application/pdf")
            self.assertTrue(response.data.startswith(b"%PDF"))
        finally:
            try:
                pdf_path.unlink()
            except OSError:
                pass

    def test_contract_download_404_when_unknown(self):
        self.login_as("renter", email="renter@example.com")
        with patch.object(
            self.services.storage, "get_renter_contracts", return_value={}
        ):
            response = self.client.get("/contracts/does-not-exist/download")
        self.assertEqual(response.status_code, 404)

    def test_contract_download_survives_non_string_pdf_filename(self):
        # Regression: a hand-edited / externally-migrated ``renter_contracts``
        # row that stored a truthy non-string under ``pdf_filename`` (a JSON
        # ``true``, a bare number, a nested dict) sailed past the ``(value or
        # "")`` guard at the call site — the raw value flowed into
        # ``_safe_contract_pdf_path`` where ``"/" in pdf_filename`` raised
        # ``TypeError`` and took out /contracts/<id>/download via the crash
        # handler's empty 503. The isinstance guard in
        # ``_safe_contract_pdf_path`` must treat the value as "no PDF" and
        # 404 cleanly instead.
        self.login_as("renter", email="renter@example.com")
        contract_id = "contract-nonstring"
        contracts_data = {
            "renter@example.com": [
                {
                    "id": contract_id,
                    "property_name": "Maple House",
                    "start_date": "2024-01-01",
                    "end_date": "2025-01-01",
                    "status": "Active",
                    "pdf_filename": 42,
                }
            ]
        }
        with patch.object(
            self.services.storage, "get_renter_contracts", return_value=contracts_data
        ):
            response = self.client.get(f"/contracts/{contract_id}/download")
        self.assertEqual(response.status_code, 404)

    def test_admin_contracts_delete_survives_non_string_pdf_filename(self):
        # Regression companion to
        # ``test_contract_download_survives_non_string_pdf_filename``: the
        # /admin/contracts delete path reads ``pdf_filename`` from the stored
        # row and passes it through ``_safe_contract_pdf_path``, so the same
        # non-string value would 503 the admin POST via ``"/" in <int>``
        # before the guard. The delete must still succeed (removing the row)
        # and never call into the filesystem for that bogus filename.
        self.login_as("admin")
        contracts = {
            "renter@example.com": [
                {"property_name": "Maple House", "pdf_filename": {"tampered": True}}
            ]
        }
        with patch.object(
            self.services.storage, "get_renter_contracts", return_value=contracts
        ), patch.object(self.services.storage, "save_renter_contracts"), patch.object(
            self.services.storage, "delete_file"
        ) as delete_file_mock:
            response = self.client.post(
                "/admin/contracts",
                data={
                    "action": "delete",
                    "renter_email": "renter@example.com",
                    "contract_index": "0",
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Contract removed for renter@example.com.", response.data)
        delete_file_mock.assert_not_called()

    def test_contract_download_survives_null_byte_pdf_filename(self):
        # Companion to ``test_contract_download_survives_non_string_pdf_filename``:
        # a stored filename that is a non-empty string but smuggles an
        # embedded NUL (hand-edited row, migrated BLOB coerced through TEXT
        # affinity) sails past the isinstance / separator / ``..`` guards in
        # ``_safe_contract_pdf_path`` and then raises
        # ``ValueError: embedded null byte`` inside ``pathlib.Path.resolve()``
        # when the OS realpath syscall rejects the byte. The outer route
        # has no try/except around that call, so the raise took
        # /contracts/<id>/download out via the crash handler's empty 503.
        # The explicit NUL reject in ``_safe_contract_pdf_path`` must now
        # 404 cleanly instead.
        self.login_as("renter", email="renter@example.com")
        contract_id = "contract-nullbyte"
        contracts_data = {
            "renter@example.com": [
                {
                    "id": contract_id,
                    "property_name": "Maple House",
                    "start_date": "2024-01-01",
                    "end_date": "2025-01-01",
                    "status": "Active",
                    "pdf_filename": "legit\x00payload.pdf",
                }
            ]
        }
        with patch.object(
            self.services.storage, "get_renter_contracts", return_value=contracts_data
        ):
            response = self.client.get(f"/contracts/{contract_id}/download")
        self.assertEqual(response.status_code, 404)

    def test_admin_contracts_delete_survives_null_byte_pdf_filename(self):
        # Regression companion to
        # ``test_contract_download_survives_null_byte_pdf_filename``: the
        # /admin/contracts delete path reads ``pdf_filename`` from the
        # stored row and feeds it to ``_safe_contract_pdf_path``, so an
        # embedded NUL in the stored filename would 503 the admin POST
        # inside ``Path.resolve()`` before the ``relative_to`` guard runs.
        # The delete must still succeed (removing the row) and never call
        # into the filesystem for that bogus filename.
        self.login_as("admin")
        contracts = {
            "renter@example.com": [
                {"property_name": "Maple House", "pdf_filename": "a\x00b.pdf"}
            ]
        }
        with patch.object(
            self.services.storage, "get_renter_contracts", return_value=contracts
        ), patch.object(self.services.storage, "save_renter_contracts"), patch.object(
            self.services.storage, "delete_file"
        ) as delete_file_mock:
            response = self.client.post(
                "/admin/contracts",
                data={
                    "action": "delete",
                    "renter_email": "renter@example.com",
                    "contract_index": "0",
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Contract removed for renter@example.com.", response.data)
        delete_file_mock.assert_not_called()

    def test_contract_pdfs_stored_outside_static_tree(self):
        """Regression: contract PDFs must not live under ``static/`` because
        Flask's static handler would serve them at /static/uploads/contracts/...
        with no authentication, bypassing the @renter_required check on
        /contracts/<id>/download."""
        config = self.services.config
        contract_dir = config.contract_upload_dir.resolve()
        static_dir = config.static_dir.resolve()
        self.assertFalse(
            str(contract_dir).startswith(str(static_dir) + os.sep)
            or contract_dir == static_dir,
            f"Contract upload directory {contract_dir} sits under the "
            f"static folder {static_dir}; this exposes signed PDFs via "
            f"Flask's static handler with no auth check.",
        )

    def test_static_url_does_not_serve_unauth_contract_pdf(self):
        """An unauthenticated request to a /static URL that mirrors the old
        contract path must NOT return a PDF that exists in the contract
        store. Pairs with test_contract_pdfs_stored_outside_static_tree
        and catches a regression if someone moves the dir back under static/."""
        contract_id = "regression-leak-uuid"
        pdf_name = f"{contract_id}.pdf"
        pdf_path = self.services.config.contract_upload_dir / pdf_name
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(b"%PDF-1.4 regression-secret")
        try:
            # No login. The /static URL the old code used must not serve it.
            response = self.client.get(f"/static/uploads/contracts/{pdf_name}")
            self.assertNotEqual(response.status_code, 200)
            self.assertNotIn(b"regression-secret", response.data)
        finally:
            try:
                pdf_path.unlink()
            except OSError:
                pass

    def test_renter_profile_post_persists_rcs_status_updates(self):
        self.login_as("renter", email="renter@example.com")
        with patch.object(
            self.services.storage, "get_renter_profiles", return_value={}
        ), patch.object(
            self.services.storage, "save_renter_profiles"
        ) as save_mock:
            response = self.client.post(
                "/renter/profile",
                data={
                    "name": "Jamie",
                    "contact": "555-0100",
                    "email_status_updates": "1",
                    "rcs_status_updates": "1",
                },
            )
        self.assertEqual(response.status_code, 200)
        save_mock.assert_called_once_with(
            {
                "renter@example.com": {
                    "name": "Jamie",
                    "contact": "555-0100",
                    "email_status_updates": True,
                    "rcs_status_updates": True,
                }
            }
        )

    def test_ticket_new_form_includes_photo_input(self):
        response = self.client.get("/tickets/new")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'name="photos"', response.data)
        self.assertIn(b"multipart/form-data", response.data)

    def test_ticket_new_form_survives_non_string_session_email(self):
        # Regression: a legacy / hand-written session whose stored
        # ``user["email"]`` is a truthy non-string (here an int) sailed past
        # the ``user.get("email")`` truthiness check in ``ticket_new_form``
        # and crashed ``.lower()`` inside ``_renter_email_default`` —
        # taking the ticket submission page out via the crash handler's
        # empty 503, with no way to recover short of clearing cookies.
        # Mirrors PRs #173 / #179 that applied the same isinstance guard
        # at the other ``session["user"]["email"]`` call sites.
        with self.client.session_transaction() as session:
            session["user"] = {
                "id": "renter-id",
                "email": 42,
                "name": "Test User",
                "role": "renter",
            }
        response = self.client.get("/tickets/new")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'name="photos"', response.data)

    def test_ticket_service_add_photo_persists_image(self):
        from somewheria_app.services.tickets import MAX_TICKET_PHOTOS

        self.login_as("renter", email="renter@example.com")
        # Create a ticket through the service so storage holds it.
        services = self.services
        # Patch out emails so the service doesn't try SMTP.
        with patch.object(services.notifications, "send_email", return_value=True):
            ticket = services.tickets.create_ticket(
                {
                    "title": "Leak",
                    "description": "Water under the sink",
                    "category": "plumbing",
                    "priority": "high",
                },
                "renter@example.com",
            )
        try:
            png = self._png_bytes()

            class _Upload:
                def __init__(self, name, blob):
                    self.filename = name
                    self.stream = BytesIO(blob)

            updated = services.tickets.add_photo(
                ticket["id"], _Upload("leak.png", png), "renter@example.com"
            )
            self.assertIsNotNone(updated)
            self.assertEqual(len(updated["photos"]), 1)
            url = updated["photos"][0]["url"]
            self.assertTrue(url.startswith(f"/static/uploads/tickets/{ticket['id']}/"))
            on_disk = self.services.config.base_dir / url.lstrip("/").replace("/", os.sep)
            self.assertTrue(on_disk.exists())

            # Limit guard: cannot exceed MAX_TICKET_PHOTOS.
            for _ in range(MAX_TICKET_PHOTOS - 1):
                services.tickets.add_photo(
                    ticket["id"], _Upload("more.png", self._png_bytes()), "renter@example.com"
                )
            from somewheria_app.services.properties import UploadValidationError

            with self.assertRaises(UploadValidationError):
                services.tickets.add_photo(
                    ticket["id"], _Upload("over.png", self._png_bytes()), "renter@example.com"
                )
        finally:
            # Best-effort cleanup of test artifacts.
            ticket_dir = self.services.config.ticket_upload_dir / ticket["id"]
            if ticket_dir.exists():
                for child in ticket_dir.iterdir():
                    try:
                        child.unlink()
                    except OSError:
                        pass
                try:
                    ticket_dir.rmdir()
                except OSError:
                    pass
            # Remove the ticket from tickets.json so other tests don't see it.
            tickets_file = self.services.config.tickets_file
            if tickets_file.exists():
                try:
                    tickets_file.unlink()
                except OSError:
                    pass

    def test_ticket_service_add_photo_rejects_non_image(self):
        from somewheria_app.services.properties import UploadValidationError

        services = self.services
        with patch.object(services.notifications, "send_email", return_value=True):
            ticket = services.tickets.create_ticket(
                {
                    "title": "Light",
                    "description": "Bulb out",
                    "category": "electrical",
                    "priority": "low",
                },
                "renter@example.com",
            )
        try:

            class _Upload:
                filename = "evil.png"
                stream = BytesIO(b"this is not really a png")

            with self.assertRaises(UploadValidationError):
                services.tickets.add_photo(
                    ticket["id"], _Upload(), "renter@example.com"
                )
        finally:
            tickets_file = self.services.config.tickets_file
            if tickets_file.exists():
                try:
                    tickets_file.unlink()
                except OSError:
                    pass

    def test_ticket_service_add_photo_cleans_orphan_on_save_failure(self):
        """If persisting the ticket JSON fails after the photo is on disk,
        the orphaned image file must be removed so static/uploads/tickets/
        doesn't accumulate dead bytes on every save error.

        ``_save`` returns ``False`` on a silent write failure — it does not
        raise, because ``save_json_file`` catches every exception internally
        (PR #201). The pre-fix shape wrapped the call in ``try/except
        Exception`` so the cleanup+raise branch was dead on the real
        failure mode; a disk-full event left the photo on disk and told the
        user "photo added" while ``tickets.json`` never got the updated
        ``photos`` row. Mock ``_save`` to return ``False`` (not raise) so
        this regresses if the dead-branch shape ever comes back.
        """
        from somewheria_app.services.properties import UploadValidationError

        services = self.services
        with patch.object(services.notifications, "send_email", return_value=True):
            ticket = services.tickets.create_ticket(
                {
                    "title": "Outlet",
                    "description": "Sparks",
                    "category": "electrical",
                    "priority": "urgent",
                },
                "renter@example.com",
            )
        ticket_dir = self.services.config.ticket_upload_dir / ticket["id"]
        try:

            class _Upload:
                def __init__(self, name, blob):
                    self.filename = name
                    self.stream = BytesIO(blob)

            with patch.object(
                services.tickets, "_save", return_value=False
            ):
                with self.assertRaises(UploadValidationError):
                    services.tickets.add_photo(
                        ticket["id"],
                        _Upload("orphan.png", self._png_bytes()),
                        "renter@example.com",
                    )

            # The photo must NOT remain on disk after a failed save.
            if ticket_dir.exists():
                remaining = list(ticket_dir.iterdir())
                self.assertEqual(
                    remaining,
                    [],
                    f"expected ticket upload dir to be empty, found {remaining}",
                )
        finally:
            if ticket_dir.exists():
                for child in ticket_dir.iterdir():
                    try:
                        child.unlink()
                    except OSError:
                        pass
                try:
                    ticket_dir.rmdir()
                except OSError:
                    pass
            tickets_file = self.services.config.tickets_file
            if tickets_file.exists():
                try:
                    tickets_file.unlink()
                except OSError:
                    pass


class LazyFileStatusTestCase(unittest.TestCase):
    def test_existing_file_reports_present(self):
        import tempfile
        from pathlib import Path

        from somewheria_app.routes.admin_routes import _lazy_file_status

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "roles.json"
            path.write_text("{}")
            status = _lazy_file_status("User Roles File", path)
            self.assertTrue(status["ok"])
            self.assertEqual(status["detail"], "Present")

    def test_absent_file_in_writable_dir_is_healthy(self):
        # A lazily-created file that doesn't exist yet is a normal state on a
        # fresh deploy, not a fault.
        import tempfile
        from pathlib import Path

        from somewheria_app.routes.admin_routes import _lazy_file_status

        with tempfile.TemporaryDirectory() as tmp:
            status = _lazy_file_status("User Roles File", Path(tmp) / "roles.json")
            self.assertTrue(status["ok"])
            self.assertEqual(status["detail"], "Not created yet")

    def test_absent_file_in_nonexistent_dir_is_flagged(self):
        from pathlib import Path

        from somewheria_app.routes.admin_routes import _lazy_file_status

        status = _lazy_file_status(
            "User Roles File", Path("/no/such/dir/really/roles.json")
        )
        self.assertFalse(status["ok"])
        self.assertIn("not writable", status["detail"])


class PropertyMetaDescriptionTestCase(unittest.TestCase):
    """Search-snippet builder is capped at Google's ~158-char display width.

    Both the blurb-derived path AND the fact-derived fallback must respect
    the cap: a listing without a blurb whose name and address are moderately
    long would otherwise render a 200+ char meta description that gets cut
    mid-word in search results.
    """

    def _describe(self, **prop):
        from somewheria_app.routes.public_routes import (
            _META_DESCRIPTION_MAX,
            _property_meta_description,
        )

        return _property_meta_description(prop), _META_DESCRIPTION_MAX

    def test_short_blurb_passes_through_unchanged(self):
        desc, _ = self._describe(blurb="Sunlit two-bedroom near the park.")
        self.assertEqual(desc, "Sunlit two-bedroom near the park.")

    def test_blurb_collapses_internal_whitespace(self):
        desc, _ = self._describe(blurb="Sunlit  two-bedroom\nnear the park.")
        self.assertEqual(desc, "Sunlit two-bedroom near the park.")

    def test_blurb_at_cap_is_not_truncated(self):
        blurb = "x" * 158
        desc, cap = self._describe(blurb=blurb)
        self.assertEqual(desc, blurb)
        self.assertEqual(len(desc), cap)

    def test_long_blurb_is_truncated_with_ellipsis(self):
        blurb = "x" * 400
        desc, cap = self._describe(blurb=blurb)
        self.assertLessEqual(len(desc), cap)
        self.assertTrue(desc.endswith("…"))

    def test_description_used_when_blurb_missing(self):
        desc, _ = self._describe(description="Quiet corner unit with parking.")
        self.assertEqual(desc, "Quiet corner unit with parking.")

    def test_fact_fallback_is_truncated_for_long_name_and_address(self):
        # Without a blurb, the fact-based fallback used to concatenate the
        # name, structured facts, address, AND a marketing sentence — a
        # long-named listing on a long-addressed street would blow past the
        # ~155-char snippet window Google displays. The cap now applies to
        # this path too, so search snippets aren't cut mid-word.
        desc, cap = self._describe(
            name="Beautifully Renovated Modern Rambler-Style House",
            bedrooms="4",
            bathrooms="3",
            rent="2500",
            address="12345 Northeast Broadway Street, Metropolitan City, Some State",
        )
        self.assertLessEqual(len(desc), cap)
        self.assertTrue(desc.endswith("…"))

    def test_fact_fallback_trims_trailing_rent_zero(self):
        # Rent comes back from upstream as a float; the fallback should read
        # "$1500/mo" not "$1500.0/mo".
        desc, _ = self._describe(
            name="Maple House",
            bedrooms="2",
            bathrooms="1",
            rent=1500.0,
            address="123 Main St",
        )
        self.assertIn("$1500/mo", desc)
        self.assertNotIn("$1500.0/mo", desc)

    def test_fact_fallback_uses_default_name(self):
        desc, _ = self._describe(bedrooms="1", bathrooms="1")
        self.assertTrue(desc.startswith("Rental home"))

    def test_missing_fields_are_omitted(self):
        # "N/A" placeholders should not appear as literal text in the snippet.
        desc, _ = self._describe(
            name="Maple House",
            bedrooms="N/A",
            bathrooms="N/A",
            rent="N/A",
            address="N/A",
        )
        self.assertNotIn("N/A", desc)
        self.assertNotIn(" in .", desc)

    def test_normalized_non_string_name_does_not_crash(self):
        # End-to-end: an upstream listing whose ``name`` / ``address`` arrive
        # as a truthy non-string (dict/int/bool from a mis-serializing Lambda)
        # must be renderable after ``normalize_property`` without crashing the
        # meta-description call. Pre-fix, ``normalize_property`` left the
        # non-string in place and ``.strip()`` on it raised AttributeError —
        # which the crash handler then served as an empty 503 for
        # /property/<uuid>.
        from somewheria_app.services.properties import PropertyService

        service = PropertyService.__new__(PropertyService)
        normalized = service.normalize_property(
            {"name": {"first": "Maple"}, "address": 42},
            "prop-crash",
        )
        desc, cap = self._describe(**normalized)
        self.assertLessEqual(len(desc), cap)
        self.assertTrue(desc)  # non-empty fallback copy


class TicketRouteAuthorizationTestCase(unittest.TestCase):
    """The renter-facing ticket routes (``ticket_detail`` / ``ticket_toggle_email``
    / ``ticket_add_note``) gate on the ticket's ``submitted_by`` field matching
    the caller. ``create_ticket`` lower-cases ``submitted_by`` on write and
    ``_actor_email`` returns a lower-cased address, but a legacy row (written
    before that normalization landed) or a hand-edited row can carry a
    mixed-case string. The direct byte-for-byte equality check the routes used
    previously locked the real submitter out of their own ticket in that case
    — a 403 on ``/tickets/<id>`` for someone who did in fact file it. The
    ``_is_ticket_submitter`` helper compares case-insensitively through
    ``_ticket_str`` so a mixed-case (or hand-edited non-string) stored value
    can't cause that mistaken denial.
    """

    @classmethod
    def setUpClass(cls):
        website_app.app.config.update(TESTING=True)

    def setUp(self):
        self.app = website_app.app
        self.client = self.app.test_client()
        self.services = self.app.extensions["somewheria_services"]

    def login_as(self, role="renter", email="renter@example.com"):
        with self.client.session_transaction() as session:
            session["user"] = {
                "id": f"{role}-id",
                "email": email,
                "name": "Test User",
                "role": role,
            }

    def _mixed_case_ticket(self):
        return {
            "id": "legacy-1",
            "title": "Leaky faucet",
            "description": "Water everywhere",
            "status": "open",
            "priority": "normal",
            "category": "plumbing",
            # Mixed case — a hand-edited row, or one written before
            # ``create_ticket`` normalized ``submitted_by`` to ``.lower()``.
            "submitted_by": "Renter@Example.COM",
            "property_name": "Maple House",
            "created_at": "2030-01-01T00:00:00Z",
            "updated_at": "2030-01-02T00:00:00Z",
            "email_updates": False,
            "notes": [],
        }

    def test_ticket_detail_allows_mixed_case_submitter(self):
        self.login_as(email="renter@example.com")
        ticket = self._mixed_case_ticket()
        with patch.object(self.services.tickets, "get_ticket", return_value=ticket):
            response = self.client.get(f"/tickets/{ticket['id']}")

        self.assertEqual(response.status_code, 200)

    def test_ticket_detail_still_forbids_other_renter(self):
        # The case-insensitive match must not weaken the authorization gate:
        # a different renter still gets 403 on someone else's ticket.
        self.login_as(email="other@example.com")
        ticket = self._mixed_case_ticket()
        with patch.object(self.services.tickets, "get_ticket", return_value=ticket):
            response = self.client.get(f"/tickets/{ticket['id']}")

        self.assertEqual(response.status_code, 403)

    def test_ticket_toggle_email_allows_mixed_case_submitter(self):
        self.login_as(email="renter@example.com")
        ticket = self._mixed_case_ticket()
        with patch.object(
            self.services.tickets, "get_ticket", return_value=ticket
        ), patch.object(
            self.services.tickets, "set_email_updates", return_value=ticket
        ) as mock_toggle:
            response = self.client.post(
                f"/tickets/{ticket['id']}/email-updates",
                data={"email_updates": "on"},
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 302)
        mock_toggle.assert_called_once()

    def test_ticket_add_note_allows_mixed_case_submitter(self):
        self.login_as(email="renter@example.com")
        ticket = self._mixed_case_ticket()
        with patch.object(
            self.services.tickets, "get_ticket", return_value=ticket
        ), patch.object(
            self.services.tickets, "add_note", return_value=ticket
        ) as mock_add:
            response = self.client.post(
                f"/tickets/{ticket['id']}/notes",
                data={"note": "Followup from renter."},
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 302)
        mock_add.assert_called_once()

    def test_ticket_detail_forbids_when_submitted_by_is_non_string(self):
        # A hand-edited ticket whose ``submitted_by`` is a truthy non-string
        # (a JSON ``true``, a bare number) previously sailed past the
        # ``(value or "")`` idiom and made the equality check compare a bool
        # / int to a string — always ``!=``, so the check happened to fail
        # closed. Keep that fail-closed behavior authoritatively: the helper
        # coerces through ``_ticket_str`` to ``""``, which never matches a
        # real actor email, so the real submitter still gets 403 rather than
        # a coincidental lockout that could regress on a future refactor.
        self.login_as(email="renter@example.com")
        ticket = self._mixed_case_ticket()
        ticket["submitted_by"] = True
        with patch.object(self.services.tickets, "get_ticket", return_value=ticket):
            response = self.client.get(f"/tickets/{ticket['id']}")

        self.assertEqual(response.status_code, 403)

    def test_ticket_detail_admin_bypasses_submitter_check(self):
        # Admins can view any ticket, including one whose ``submitted_by`` is
        # a stray non-string that trips the coercion path. The submitter
        # check is skipped entirely for admins, so this must not regress.
        self.login_as(role="admin", email="admin@example.com")
        ticket = self._mixed_case_ticket()
        ticket["submitted_by"] = 42
        with patch.object(self.services.tickets, "get_ticket", return_value=ticket):
            response = self.client.get(f"/tickets/{ticket['id']}")

        self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()
