import offline_test_env  # noqa: F401  (must precede app imports)
import datetime
import os
import shutil
import tempfile
import time
import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, mock_open, patch

from flask import Flask, session

from somewheria_app.services.appointments import AppointmentService
from somewheria_app.services.auth import AuthService
from somewheria_app.services.notifications import NotificationService
from somewheria_app.services.properties import PropertyService, UploadValidationError
from somewheria_app.services.storage import FileStorageService
from somewheria_app.services.validation import is_valid_email, single_line


class DummyForm:
    def __init__(self, values=None, lists=None):
        self.values = values or {}
        self.lists = lists or {}

    def get(self, key, default=None):
        return self.values.get(key, default)

    def getlist(self, key):
        return list(self.lists.get(key, []))


class AuthServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.storage = Mock()
        self.config = SimpleNamespace(
            authorized_users={"renter@example.com"},
            admin_users={"admin@example.com"},
            high_admin_users={"owner@example.com"},
        )
        self.service = AuthService(self.config, self.storage)

    def test_whitelist_configured_returns_true_when_authorized_users_exist(self):
        self.assertTrue(self.service.whitelist_configured())

    def test_get_user_role_prefers_storage_role(self):
        self.storage.get_user_roles.return_value = {"user@example.com": "admin"}

        role = self.service.get_user_role("user@example.com")

        self.assertEqual(role, "admin")

    def test_get_user_role_uses_high_admin_config(self):
        self.storage.get_user_roles.return_value = {}

        role = self.service.get_user_role("owner@example.com")

        self.assertEqual(role, "high_admin")

    def test_get_user_role_uses_admin_config(self):
        self.storage.get_user_roles.return_value = {}

        role = self.service.get_user_role("admin@example.com")

        self.assertEqual(role, "admin")

    def test_get_user_role_uses_authorized_users_as_renter(self):
        self.storage.get_user_roles.return_value = {}

        role = self.service.get_user_role("renter@example.com")

        self.assertEqual(role, "renter")

    def test_get_user_role_defaults_to_guest(self):
        self.storage.get_user_roles.return_value = {}

        role = self.service.get_user_role("guest@example.com")

        self.assertEqual(role, "guest")

    def test_get_user_role_returns_guest_for_non_string_email(self):
        # ``_refresh_session_role`` in ``create_app`` calls this on every
        # request with whatever ``session["user"]["email"]`` holds. A legacy
        # or hand-written session that carried a non-string value under
        # that key used to crash ``email.lower()``, taking the request out
        # via the crash handler's empty 503; because the same before_request
        # hook runs on every subsequent request, the visitor was soft-locked
        # until they cleared cookies. Return the "unknown address" fallback
        # instead so the request proceeds and the visitor lands on login.
        self.storage.get_user_roles.return_value = {}

        for bad in (None, 5, True, ["a@b.com"], {"email": "a@b.com"}, b"user@example.com"):
            self.assertEqual(self.service.get_user_role(bad), "guest", bad)
        # Storage must not have been consulted on the bail-out path — the
        # non-string never had a chance to become a lookup key.
        self.storage.get_user_roles.assert_not_called()

    def test_get_user_role_strips_whitespace_before_lookup(self):
        # Storage already strips email keys on read (PR #210) and every
        # write path already strips before storing; the lookup side was
        # the one place that did only ``.lower()``. A caller passing a
        # whitespace-wrapped email — a future call site that forgets the
        # ``.strip()``, or a legacy session whose stored email still
        # carries padding from a pre-#196 login — otherwise misses both
        # the file role AND the env-list fallback, silently demoting a
        # known admin to "guest" (which ``_refresh_session_role`` then
        # writes back to the session, soft-locking the user).
        self.storage.get_user_roles.return_value = {"user@example.com": "admin"}

        self.assertEqual(self.service.get_user_role("  user@example.com  "), "admin")
        # Env-list fallback must still resolve for a whitespace-wrapped
        # lookup against a stripped+lowered config entry.
        self.storage.get_user_roles.return_value = {}
        self.assertEqual(self.service.get_user_role(" owner@example.com\n"), "high_admin")
        self.assertEqual(self.service.get_user_role("\tadmin@example.com "), "admin")
        self.assertEqual(self.service.get_user_role("  renter@example.com"), "renter")

    def test_get_user_role_returns_guest_for_whitespace_only_email(self):
        # An email that strips to the empty string must never consult
        # storage — ``get_user_roles`` already drops empty-string keys
        # on read (PR #210), but a corrupted intermediate value that
        # hadn't yet been filtered should not match either, and the env
        # lists are ``_csv_env``-filtered so an ``""`` lookup against
        # them is always a miss. Short-circuiting here mirrors the
        # non-string early-return above.
        self.storage.get_user_roles.return_value = {"": "admin"}

        for blank in ("", "   ", "\t\n", "  \r\n  "):
            self.assertEqual(self.service.get_user_role(blank), "guest", blank)
        self.storage.get_user_roles.assert_not_called()

    def test_all_user_roles_includes_env_configured_admins(self):
        # On a fresh deploy user_roles.json is empty, but the .env-configured
        # admins must still show up on the user-management page.
        self.storage.get_user_roles.return_value = {}

        result = self.service.all_user_roles()

        by_email = {u["email"]: u for u in result}
        self.assertEqual(by_email["owner@example.com"]["role"], "high_admin")
        self.assertEqual(by_email["admin@example.com"]["role"], "admin")
        self.assertEqual(by_email["renter@example.com"]["role"], "renter")
        self.assertTrue(all(u["source"] == "config" for u in result))
        # Sorted by email for a stable table order.
        self.assertEqual([u["email"] for u in result], sorted(by_email))

    def test_all_user_roles_file_overrides_env_and_marks_source(self):
        self.storage.get_user_roles.return_value = {"admin@example.com": "high_admin"}

        by_email = {u["email"]: u for u in self.service.all_user_roles()}

        self.assertEqual(by_email["admin@example.com"]["role"], "high_admin")
        self.assertEqual(by_email["admin@example.com"]["source"], "file")

    def test_all_user_roles_hides_revoked_tombstones(self):
        self.storage.get_user_roles.return_value = {"owner@example.com": "revoked"}

        emails = {u["email"] for u in self.service.all_user_roles()}

        self.assertNotIn("owner@example.com", emails)

    def test_all_user_roles_includes_ui_assigned_user_not_in_env(self):
        self.storage.get_user_roles.return_value = {"new@example.com": "renter"}

        by_email = {u["email"]: u for u in self.service.all_user_roles()}

        self.assertEqual(by_email["new@example.com"]["role"], "renter")
        self.assertEqual(by_email["new@example.com"]["source"], "file")

    def test_all_user_roles_marks_source_as_file_for_legacy_mixed_case_key(self):
        # ``set_user_role`` lowercases on write, so new entries always key
        # the file dict by a lowered email. But a legacy / hand-edited
        # ``user_roles.json`` (or a direct SQL insert) can still carry a
        # mixed-case key like ``Admin@Example.com``. The lowering loop in
        # ``all_user_roles`` already normalizes the merged role (file wins
        # over env), but the previous ``source`` check compared the lowered
        # email against the raw file_roles dict — which missed the legacy
        # key and mis-labeled the row as "config" even though the file
        # override is what produced the role. The row's role must be the
        # file one AND its source must agree.
        self.storage.get_user_roles.return_value = {"Admin@Example.com": "renter"}

        by_email = {u["email"]: u for u in self.service.all_user_roles()}

        self.assertEqual(by_email["admin@example.com"]["role"], "renter")
        self.assertEqual(by_email["admin@example.com"]["source"], "file")

    def test_current_user_returns_none_for_non_dict_session_value(self):
        # ``login_user`` only ever writes a dict under ``session["user"]``,
        # but a legacy session issued by a pre-dataclass build — or a
        # hand-written test harness that bypassed ``login_user`` — can carry
        # a truthy non-dict value under that key (a bare string, a number, a
        # list, bytes). The ``session.get("user") or {}`` idiom at every
        # reader only coerces FALSY shapes; a truthy non-dict sailed past it
        # and crashed the first ``.get(...)`` call. ``current_user`` now
        # returns ``None`` for anything that isn't a dict so the standard
        # ``get_current_user() or {}`` fallback resolves cleanly. Mirrors the
        # isinstance guard PR #173 added at the ``user["email"]`` call sites.
        app = Flask(__name__)
        app.secret_key = "test"
        for bad in ("just-a-string", 42, 3.14, True, ["a", "b"], b"bytes"):
            with app.test_request_context():
                session["user"] = bad
                self.assertIsNone(self.service.current_user(), bad)

    def test_current_user_passes_through_dict_session_value(self):
        # The normal path: ``login_user`` wrote a dict, ``current_user``
        # returns it unchanged (no copying) so downstream reads see the live
        # session dict just as before the isinstance guard landed.
        app = Flask(__name__)
        app.secret_key = "test"
        user = {"email": "alice@example.com", "role": "renter"}
        with app.test_request_context():
            session["user"] = user
            self.assertEqual(self.service.current_user(), user)

    def test_current_user_returns_none_when_user_key_missing(self):
        app = Flask(__name__)
        app.secret_key = "test"
        with app.test_request_context():
            self.assertIsNone(self.service.current_user())


class FileStorageServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.config = SimpleNamespace(
            registration_file=Path("registrations.json"),
            user_roles_file=Path("roles.json"),
            renter_profile_file=Path("profiles.json"),
            contracts_file=Path("contracts.json"),
            lead_capture_file=Path("lead_captures.json"),
            hidden_listings_file=Path("hidden_listings.json"),
        )
        self.service = FileStorageService(self.config)

    def test_load_json_file_returns_default_when_file_is_missing(self):
        with patch.object(Path, "exists", return_value=False):
            loaded = self.service.load_json_file(self.config.registration_file, [])

        self.assertEqual(loaded, [])

    def test_load_json_file_reads_existing_json(self):
        with patch.object(Path, "exists", return_value=True), patch.object(
            Path,
            "open",
            mock_open(read_data='{"admin@example.com": "admin"}'),
        ):
            loaded = self.service.load_json_file(self.config.user_roles_file, {})

        self.assertEqual(loaded, {"admin@example.com": "admin"})

    def test_load_json_file_falls_back_when_expected_type_does_not_match(self):
        # File exists and contains valid JSON, but it's a dict where the
        # caller asked for a list. Without the type check, downstream code
        # that does ``.append`` on the return value would crash.
        with patch.object(Path, "exists", return_value=True), patch.object(
            Path,
            "open",
            mock_open(read_data='{"oops": "wrong shape"}'),
        ):
            loaded = self.service.load_json_file(
                self.config.registration_file, [], expected_type=list
            )

        self.assertEqual(loaded, [])

    def test_load_json_file_returns_loaded_value_when_type_matches(self):
        with patch.object(Path, "exists", return_value=True), patch.object(
            Path,
            "open",
            mock_open(read_data='[{"email": "a@example.com"}]'),
        ):
            loaded = self.service.load_json_file(
                self.config.registration_file, [], expected_type=list
            )

        self.assertEqual(loaded, [{"email": "a@example.com"}])

    def test_set_listing_hidden_appends_new_id(self):
        with patch.object(self.service, "get_hidden_listing_ids", return_value=["prop-1"]), patch.object(
            self.service,
            "save_json_file",
        ) as save_json_mock:
            self.service.set_listing_hidden("prop-2", True)

        save_json_mock.assert_called_once_with(self.config.hidden_listings_file, ["prop-1", "prop-2"])

    def test_set_listing_hidden_is_idempotent_for_existing_id(self):
        with patch.object(self.service, "get_hidden_listing_ids", return_value=["prop-1"]), patch.object(
            self.service,
            "save_json_file",
        ) as save_json_mock:
            self.service.set_listing_hidden("prop-1", True)

        save_json_mock.assert_called_once_with(self.config.hidden_listings_file, ["prop-1"])

    def test_set_listing_hidden_false_removes_id(self):
        with patch.object(
            self.service, "get_hidden_listing_ids", return_value=["prop-1", "prop-2"]
        ), patch.object(
            self.service,
            "save_json_file",
        ) as save_json_mock:
            self.service.set_listing_hidden("prop-1", False)

        save_json_mock.assert_called_once_with(self.config.hidden_listings_file, ["prop-2"])

    def test_set_listing_hidden_propagates_save_result(self):
        # ``save_json_file`` returns False on ENOSPC / EACCES / fsync error
        # (PR #201). The pre-fix shape discarded that bool and returned
        # ``None``, so ``PropertyService.set_listing_active`` emitted a
        # ``property_deactivated`` / ``property_reactivated`` audit entry
        # and let the route render a success redirect for a hidden-set
        # write that never reached disk. Propagating the bool lets
        # ``set_listing_active`` raise instead so the admin sees
        # "Operation failed. Please try again." and retries. Mirrors the
        # surfaced-failure contract pinned by
        # ``test_set_user_role_propagates_save_result``.
        with patch.object(
            self.service, "get_hidden_listing_ids", return_value=[]
        ), patch.object(self.service, "save_json_file", return_value=True):
            self.assertTrue(self.service.set_listing_hidden("prop-1", True))
        with patch.object(
            self.service, "get_hidden_listing_ids", return_value=[]
        ), patch.object(self.service, "save_json_file", return_value=False):
            self.assertFalse(self.service.set_listing_hidden("prop-1", True))

    def test_add_pending_registration_appends_and_saves(self):
        with patch.object(self.service, "get_pending_registrations", return_value=[{"email": "keep@example.com"}]), patch.object(
            self.service,
            "save_json_file",
        ) as save_json_mock:
            self.service.add_pending_registration({"email": "new@example.com", "name": "New User"})

        save_json_mock.assert_called_once_with(
            self.config.registration_file,
            [{"email": "keep@example.com"}, {"email": "new@example.com", "name": "New User"}],
        )

    def test_add_pending_registration_returns_true_when_new(self):
        with patch.object(self.service, "get_pending_registrations", return_value=[]), patch.object(
            self.service, "save_json_file"
        ):
            self.assertTrue(
                self.service.add_pending_registration({"email": "new@example.com"})
            )

    def test_add_pending_registration_dedupes_existing_email(self):
        # A repeated submission (case-insensitive) must not re-save or report
        # a new row, so the route won't fire a second admin notification.
        with patch.object(
            self.service, "get_pending_registrations", return_value=[{"email": "dup@example.com"}]
        ), patch.object(self.service, "save_json_file") as save_json_mock:
            result = self.service.add_pending_registration({"email": "DUP@example.com"})
        self.assertFalse(result)
        save_json_mock.assert_not_called()

    def test_add_pending_registration_ignores_missing_email(self):
        # Behaviour parity with ``SqlStorageService`` (see
        # ``test_add_pending_registration_ignores_missing_email`` in
        # test_sql_storage.py): entries missing an email are rejected
        # instead of piling up anonymous rows that no admin can approve.
        with patch.object(
            self.service, "get_pending_registrations", return_value=[]
        ), patch.object(self.service, "save_json_file") as save_json_mock:
            self.assertFalse(self.service.add_pending_registration({"name": "No Email"}))
            self.assertFalse(self.service.add_pending_registration({"email": "   "}))
            self.assertFalse(self.service.add_pending_registration({"email": None}))
        save_json_mock.assert_not_called()

    def test_remove_pending_registration_deletes_matching_entry(self):
        with patch.object(
            self.service,
            "get_pending_registrations",
            return_value=[{"email": "keep@example.com"}, {"email": "drop@example.com"}],
        ), patch.object(self.service, "save_json_file") as save_json_mock:
            self.service.remove_pending_registration("drop@example.com")

        save_json_mock.assert_called_once_with(
            self.config.registration_file,
            [{"email": "keep@example.com"}],
        )

    def test_remove_pending_registration_survives_null_email_row(self):
        # A stored ``{"email": null}`` row is a dict (so the isinstance filter
        # in ``get_pending_registrations`` keeps it) but the value is None. The
        # prior ``.get("email", "").lower()`` returned ``None`` — ``.get``'s
        # default only applies when the key is absent, not when the stored
        # value is None — and then crashed the filter with AttributeError,
        # taking out the /admin/registrations approve/reject POST via the
        # crash handler's empty 503.
        with patch.object(
            self.service,
            "get_pending_registrations",
            return_value=[
                {"email": None, "name": "corrupt"},
                {"email": "drop@example.com"},
                {"email": "keep@example.com"},
            ],
        ), patch.object(self.service, "save_json_file") as save_json_mock:
            self.service.remove_pending_registration("drop@example.com")
        save_json_mock.assert_called_once_with(
            self.config.registration_file,
            [
                {"email": None, "name": "corrupt"},
                {"email": "keep@example.com"},
            ],
        )

    def test_remove_pending_registration_propagates_save_result(self):
        # ``save_json_file`` returns False on ENOSPC / EACCES / fsync error
        # (PR #201). The pre-fix shape discarded that bool and returned
        # ``None``, so the /admin/registrations approve/reject route kept
        # going — logged the decision, emailed the user — for a pending row
        # that never cleared, and the next process restart surfaced the row
        # for a redundant decision that would send the same user-visible
        # email a second time. Propagating the bool lets ``admin_registrations``
        # render a visible error instead of lying. Mirrors the surfaced-
        # failure contract PR #203 pinned on ``save_renter_profiles``
        # / ``save_renter_contracts``.
        with patch.object(
            self.service,
            "get_pending_registrations",
            return_value=[{"email": "drop@example.com"}],
        ), patch.object(self.service, "save_json_file", return_value=True):
            self.assertTrue(self.service.remove_pending_registration("drop@example.com"))
        with patch.object(
            self.service,
            "get_pending_registrations",
            return_value=[{"email": "drop@example.com"}],
        ), patch.object(self.service, "save_json_file", return_value=False):
            self.assertFalse(self.service.remove_pending_registration("drop@example.com"))

    def test_add_pending_lead_capture_appends_and_saves(self):
        with patch.object(
            self.service, "get_pending_lead_captures", return_value=[{"email": "keep@example.com"}]
        ), patch.object(self.service, "save_json_file") as save_json_mock:
            result = self.service.add_pending_lead_capture(
                {"email": "new@example.com", "submitted_at": "2026-01-01"}
            )
        self.assertTrue(result)
        save_json_mock.assert_called_once_with(
            self.config.lead_capture_file,
            [
                {"email": "keep@example.com"},
                {"email": "new@example.com", "submitted_at": "2026-01-01"},
            ],
        )

    def test_add_pending_lead_capture_dedupes_existing_email(self):
        # Repeated submissions with the same email should not bloat the file,
        # and must report False so the route layer can skip the admin email
        # instead of replaying it on every duplicate POST.
        with patch.object(
            self.service, "get_pending_lead_captures", return_value=[{"email": "dup@example.com"}]
        ), patch.object(self.service, "save_json_file") as save_json_mock:
            result = self.service.add_pending_lead_capture({"email": "dup@example.com"})
        self.assertFalse(result)
        save_json_mock.assert_not_called()

    def test_add_pending_lead_capture_ignores_missing_email(self):
        # Behaviour parity with ``SqlStorageService`` (see
        # ``test_add_pending_lead_capture_ignores_missing_email`` in
        # test_sql_storage.py): leads without an email are rejected so
        # they can't accumulate as anonymous rows the admin UI can never
        # associate with a real person.
        with patch.object(
            self.service, "get_pending_lead_captures", return_value=[]
        ), patch.object(self.service, "save_json_file") as save_json_mock:
            self.assertFalse(
                self.service.add_pending_lead_capture({"submitted_at": "2026-01-01"})
            )
            self.assertFalse(self.service.add_pending_lead_capture({"email": ""}))
            self.assertFalse(self.service.add_pending_lead_capture({"email": None}))
        save_json_mock.assert_not_called()

    def test_remove_pending_lead_capture_filters_matching_email(self):
        with patch.object(
            self.service,
            "get_pending_lead_captures",
            return_value=[{"email": "keep@example.com"}, {"email": "drop@example.com"}],
        ), patch.object(self.service, "save_json_file") as save_json_mock:
            self.service.remove_pending_lead_capture("DROP@example.com")
        save_json_mock.assert_called_once_with(
            self.config.lead_capture_file,
            [{"email": "keep@example.com"}],
        )

    def test_add_pending_lead_capture_survives_null_email_row(self):
        # Same class of crash as
        # ``test_remove_pending_registration_survives_null_email_row``: a
        # ``{"email": null}`` row is a dict, slips past the isinstance filter,
        # then AttributeErrors inside the dedup ``any(...)`` walk because
        # ``.get("email", "")`` returned ``None`` and ``None.lower()`` raises.
        with patch.object(
            self.service,
            "get_pending_lead_captures",
            return_value=[{"email": None, "name": "corrupt"}],
        ), patch.object(self.service, "save_json_file") as save_json_mock:
            self.assertTrue(
                self.service.add_pending_lead_capture(
                    {"email": "new@example.com", "submitted_at": "2026-01-01"}
                )
            )
        save_json_mock.assert_called_once_with(
            self.config.lead_capture_file,
            [
                {"email": None, "name": "corrupt"},
                {"email": "new@example.com", "submitted_at": "2026-01-01"},
            ],
        )

    def test_remove_pending_lead_capture_survives_null_email_row(self):
        with patch.object(
            self.service,
            "get_pending_lead_captures",
            return_value=[
                {"email": None, "name": "corrupt"},
                {"email": "drop@example.com"},
                {"email": "keep@example.com"},
            ],
        ), patch.object(self.service, "save_json_file") as save_json_mock:
            self.service.remove_pending_lead_capture("DROP@example.com")
        save_json_mock.assert_called_once_with(
            self.config.lead_capture_file,
            [
                {"email": None, "name": "corrupt"},
                {"email": "keep@example.com"},
            ],
        )

    def test_get_pending_registrations_drops_non_dict_entries(self):
        # ``expected_type=list`` verifies the top-level container but not each
        # item's shape. A corrupted / hand-edited file that slips a bare
        # string, number, ``null``, or list into the array would otherwise
        # crash ``add_pending_registration``'s dedup check and the
        # ``admin_registrations`` route's iteration with AttributeError on
        # ``.get("email")``, and the crash handler serves the admin UI as an
        # empty 503. Matches the isinstance(dict) guard PR #144 added to
        # ``recent_listing_activity`` for the change-log JSONL.
        raw = [
            {"email": "keep@example.com"},
            "garbage",
            None,
            42,
            ["not", "a", "dict"],
            {"email": "also@example.com"},
        ]
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_pending_registrations()
        self.assertEqual(
            loaded,
            [{"email": "keep@example.com"}, {"email": "also@example.com"}],
        )

    def test_add_pending_registration_survives_non_dict_row_in_file(self):
        # Exercise the actual crash path: a stray non-dict row must not
        # AttributeError inside the dedup ``any(...)`` walk. Without the load
        # guard the whole call raises and the admin never sees the new row.
        with patch.object(
            self.service,
            "load_json_file",
            return_value=[
                {"email": "existing@example.com"},
                "corrupt",
                None,
            ],
        ), patch.object(self.service, "save_json_file") as save_json_mock:
            self.assertTrue(
                self.service.add_pending_registration({"email": "new@example.com"})
            )
        save_json_mock.assert_called_once_with(
            self.config.registration_file,
            [
                {"email": "existing@example.com"},
                {"email": "new@example.com"},
            ],
        )

    def test_get_pending_registrations_drops_non_string_email_field(self):
        # The row-level ``isinstance(dict)`` guard admits a dict whose
        # ``email`` field is a truthy non-string (an integer, a bool). Every
        # caller then reaches for ``(item.get("email") or "").lower()`` —
        # ``or ""`` only rescues falsy values, so ``5 or ""`` returns ``5``
        # and ``.lower()`` raises AttributeError, 503'ing the
        # /admin/registrations approve/reject POST via the crash handler.
        # Rows with a missing key or ``null`` value are unreachable but
        # harmless and stay in the list so an admin can still see them.
        raw = [
            {"email": "keep@example.com"},
            {"email": 12345, "name": "int-email"},
            {"email": True, "name": "bool-email"},
            {"email": ["a@b.com"], "name": "list-email"},
            {"email": None, "name": "null-email"},
            {"name": "missing-email"},
            {"email": "also@example.com"},
        ]
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_pending_registrations()
        self.assertEqual(
            loaded,
            [
                {"email": "keep@example.com"},
                {"email": None, "name": "null-email"},
                {"name": "missing-email"},
                {"email": "also@example.com"},
            ],
        )

    def test_add_pending_registration_survives_integer_email_row_in_file(self):
        # The concrete crash path: a stored row of ``{"email": 5}`` sails
        # past the ``(email or "")`` idiom (``5`` is truthy so ``or ""``
        # doesn't coerce it) and raises AttributeError inside ``.lower()``
        # inside the dedup ``any(...)`` walk. The email-field load guard
        # must drop the row so the walk sees only string-typed emails.
        with patch.object(
            self.service,
            "load_json_file",
            return_value=[
                {"email": "existing@example.com"},
                {"email": 5},
                {"email": True},
            ],
        ), patch.object(self.service, "save_json_file") as save_json_mock:
            self.assertTrue(
                self.service.add_pending_registration({"email": "new@example.com"})
            )
        save_json_mock.assert_called_once_with(
            self.config.registration_file,
            [
                {"email": "existing@example.com"},
                {"email": "new@example.com"},
            ],
        )

    def test_get_pending_lead_captures_drops_non_dict_entries(self):
        # Same isinstance(dict) filter as pending registrations — protects the
        # dedup / remove paths and the admin UI from a hand-edited lead
        # capture file that carries a stray non-dict row.
        raw = [
            {"email": "keep@example.com"},
            "garbage",
            None,
            {"email": "also@example.com"},
        ]
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_pending_lead_captures()
        self.assertEqual(
            loaded,
            [{"email": "keep@example.com"}, {"email": "also@example.com"}],
        )

    def test_add_pending_lead_capture_survives_non_dict_row_in_file(self):
        # Exercise the actual crash path: a non-dict row must not
        # AttributeError inside the dedup ``any(...)`` walk.
        with patch.object(
            self.service,
            "load_json_file",
            return_value=[
                {"email": "existing@example.com"},
                42,
            ],
        ), patch.object(self.service, "save_json_file") as save_json_mock:
            self.assertTrue(
                self.service.add_pending_lead_capture(
                    {"email": "new@example.com", "submitted_at": "2026-01-01"}
                )
            )
        save_json_mock.assert_called_once_with(
            self.config.lead_capture_file,
            [
                {"email": "existing@example.com"},
                {"email": "new@example.com", "submitted_at": "2026-01-01"},
            ],
        )

    def test_get_pending_lead_captures_drops_non_string_email_field(self):
        # Same email-field guard as ``get_pending_registrations``: a truthy
        # non-string ``email`` value sails past the ``or ""`` idiom in the
        # dedup / remove call sites and raises AttributeError inside
        # ``.lower()``.
        raw = [
            {"email": "keep@example.com", "submitted_at": "2026-01-01"},
            {"email": 12345, "submitted_at": "2026-01-02"},
            {"email": False, "submitted_at": "2026-01-03"},
            {"email": None, "submitted_at": "2026-01-04"},
            {"submitted_at": "2026-01-05"},
            {"email": "also@example.com", "submitted_at": "2026-01-06"},
        ]
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_pending_lead_captures()
        self.assertEqual(
            loaded,
            [
                {"email": "keep@example.com", "submitted_at": "2026-01-01"},
                {"email": None, "submitted_at": "2026-01-04"},
                {"submitted_at": "2026-01-05"},
                {"email": "also@example.com", "submitted_at": "2026-01-06"},
            ],
        )

    def test_add_pending_lead_capture_survives_integer_email_row_in_file(self):
        # Concrete crash path: a stored ``{"email": 5}`` row must not
        # AttributeError inside the dedup walk on ``5.lower()``. The
        # email-field load guard drops the row so the walk sees only
        # string-typed emails.
        with patch.object(
            self.service,
            "load_json_file",
            return_value=[
                {"email": "existing@example.com"},
                {"email": 5},
            ],
        ), patch.object(self.service, "save_json_file") as save_json_mock:
            self.assertTrue(
                self.service.add_pending_lead_capture(
                    {"email": "new@example.com", "submitted_at": "2026-01-01"}
                )
            )
        save_json_mock.assert_called_once_with(
            self.config.lead_capture_file,
            [
                {"email": "existing@example.com"},
                {"email": "new@example.com", "submitted_at": "2026-01-01"},
            ],
        )

    def test_get_renter_profiles_drops_non_dict_values(self):
        # ``expected_type=dict`` on load_json_file only verifies the top-level
        # container shape. A corrupted / hand-edited file that stores a
        # scalar or a list under an email key would otherwise reach the
        # ``renter_profile`` POST handler as ``profile["name"] = ...`` (which
        # TypeErrors on a string) or the ``ticket_routes._renter_email_default``
        # helper as ``profile.get(...)`` (which AttributeErrors on a list), and
        # the crash handler serves the page as an empty 503. Matches the
        # isinstance(dict) guards added for pending registrations, lead
        # captures, and tickets in PRs #146 / #147.
        raw = {
            "renter@example.com": {"name": "Renter R"},
            "corrupt-string@example.com": "not a dict",
            "corrupt-null@example.com": None,
            "corrupt-list@example.com": ["not", "a", "dict"],
            "renter2@example.com": {"name": "Renter Two"},
        }
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_renter_profiles()
        self.assertEqual(
            loaded,
            {
                "renter@example.com": {"name": "Renter R"},
                "renter2@example.com": {"name": "Renter Two"},
            },
        )

    def test_get_renter_contracts_drops_non_list_values_and_non_dict_items(self):
        # Same shape guard, one level deeper: ``expected_type=dict`` verifies
        # the outer email->contracts map but leaves the inner shape unchecked.
        # A hand-edited file that stores a scalar (instead of a list) under an
        # email key, or a list containing bare strings / nulls, would otherwise
        # crash ``admin_contracts`` (``setdefault(...).append`` on a non-list),
        # ``_backfill_contract_ids`` (``.get("id")`` on a non-dict), and the
        # CSV export (``.get(...)`` per row). The crash handler then serves
        # the admin UI as an empty 503.
        raw = {
            "renter@example.com": [
                {"id": "c1"},
                "not a dict",
                None,
                {"id": "c2"},
            ],
            "corrupt-scalar@example.com": "not a list",
            "corrupt-null@example.com": None,
            "renter2@example.com": [{"id": "c3"}],
        }
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_renter_contracts()
        self.assertEqual(
            loaded,
            {
                "renter@example.com": [{"id": "c1"}, {"id": "c2"}],
                "renter2@example.com": [{"id": "c3"}],
            },
        )

    def test_get_renter_profiles_normalizes_mixed_case_email_keys(self):
        # ``renter_profile`` POST and ``_renter_email_default`` both look
        # profiles up by a ``.lower()``-ed renter email (via
        # ``current_user_email``), so a legacy / hand-edited row keyed as
        # ``Foo@Bar.com`` is otherwise unreachable: the renter sees a blank
        # form on first visit, overwrites with new values, and the
        # mixed-case row stays in the file as dead weight. Verify keys come
        # back lowercased, and that mixed-case duplicates MERGE field-wise
        # under the same lowered key rather than letting the second entry
        # clobber the first outright (which would silently lose fields the
        # earlier row carried but the later one omitted). Mirrors
        # ``test_get_renter_contracts_normalizes_mixed_case_email_keys``.
        raw = {
            "Foo@Bar.com": {"name": "Original", "contact": "555-0100"},
            "foo@bar.com": {"name": "Updated"},
            "BAZ@Example.com": {"name": "Baz"},
            123: {"name": "ignored-non-string-key"},
            "junk@example.com": "not a dict",
        }
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_renter_profiles()
        self.assertEqual(set(loaded), {"foo@bar.com", "baz@example.com"})
        # Later row's ``name`` wins (dict.update semantics); the earlier
        # row's ``contact`` is preserved because the later row didn't carry
        # it.
        self.assertEqual(
            loaded["foo@bar.com"],
            {"name": "Updated", "contact": "555-0100"},
        )
        self.assertEqual(loaded["baz@example.com"], {"name": "Baz"})

    def test_get_renter_profiles_drops_empty_string_email_key(self):
        # Specific crash-adjacent scenario, not just hand-edited junk:
        # ``renter_profile`` POST looks the stored profile up by
        # ``current_user_email()``, which returns ``""`` for a legacy /
        # hand-written session whose ``user["email"]`` is a truthy non-string
        # (an int, a bool, a dict). ``_refresh_session_role`` (PR #175) keeps
        # the cached role on a storage failure, so such a session with a
        # cached ``renter`` role can still land in the POST handler and
        # persist ``profiles[""] = {name, contact, email_status_updates,
        # rcs_status_updates}``. On the next read, ANY other session whose
        # email also resolves to ``""`` would see that record as their own —
        # a cross-session data leak of profile fields. Dropping the empty
        # key on read makes it unreachable through legitimate lookups, and
        # the next legitimate ``save_renter_profiles`` call (which doesn't
        # include a ``""`` entry) cleans it off disk. Matches the
        # drop-empty-string pattern ``get_hidden_listing_ids`` already
        # applies.
        raw = {
            "renter@example.com": {"name": "Renter R"},
            "": {"name": "leaked"},
            "   ": {"name": "whitespace-only"},
            "renter2@example.com": {"name": "Renter Two"},
        }
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_renter_profiles()
        self.assertEqual(
            loaded,
            {
                "renter@example.com": {"name": "Renter R"},
                "renter2@example.com": {"name": "Renter Two"},
            },
        )

    def test_get_renter_profiles_does_not_mutate_input_rows(self):
        # The merge path writes a fresh dict into ``cleaned`` so that
        # subsequent calls (or callers that still hold a reference to the
        # raw payload via ``load_json_file``) see the original rows
        # unchanged. Without ``dict(profile)`` the first-seen row would be
        # mutated in place by a later ``.update``, which would corrupt an
        # in-memory cache or a shared mock fixture across repeated reads.
        raw = {
            "foo@bar.com": {"name": "Original", "contact": "555-0100"},
            "Foo@Bar.com": {"name": "Updated"},
        }
        snapshot_original = dict(raw["foo@bar.com"])
        with patch.object(self.service, "load_json_file", return_value=raw):
            self.service.get_renter_profiles()
        self.assertEqual(raw["foo@bar.com"], snapshot_original)

    def test_get_renter_contracts_normalizes_mixed_case_email_keys(self):
        # ``admin_contracts`` POST (add + delete) and ``_find_contract_for_email``
        # all look contracts up by a ``.lower()``-ed renter email, so a
        # legacy / hand-edited row keyed as ``Foo@Bar.com`` is otherwise
        # unreachable: the admin delete fails "Contract not found" even
        # though the row is right there, and the renter's own
        # ``contract_detail`` call misses their contracts entirely. Verify
        # keys come back lowercased, and that mixed-case duplicates are
        # merged under the same lowercased key rather than letting the
        # second entry clobber the first (which would silently lose the
        # earlier contracts).
        raw = {
            "Foo@Bar.com": [{"id": "c1"}, {"id": "c2"}],
            "foo@bar.com": [{"id": "c3"}],
            "BAZ@Example.com": [{"id": "c4"}],
            123: [{"id": "ignored-non-string-key"}],
        }
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_renter_contracts()
        self.assertEqual(set(loaded), {"foo@bar.com", "baz@example.com"})
        self.assertEqual(
            {c["id"] for c in loaded["foo@bar.com"]},
            {"c1", "c2", "c3"},
        )
        self.assertEqual(loaded["baz@example.com"], [{"id": "c4"}])

    def test_get_renter_contracts_drops_empty_string_email_key(self):
        # Mirrors ``test_get_renter_profiles_drops_empty_string_email_key``:
        # a hand-edited row keyed as ``""`` (or whitespace-only) is
        # otherwise reachable by any broken session whose
        # ``current_user_email()`` resolves to ``""`` — leaking one
        # session's contracts into the next. ``_refresh_session_role`` (PR
        # #175) keeps the cached ``renter`` role on a storage failure, so
        # such a session can still land on ``renter_dashboard`` /
        # ``_backfill_contract_ids`` and (if any contract needs an id
        # backfilled) write ``all_contracts[""] = …`` to disk. Dropping
        # the empty key on read makes those entries unreachable through
        # legitimate lookups and lets the next legitimate save (which
        # doesn't carry a ``""`` key) clean them off disk.
        raw = {
            "renter@example.com": [{"id": "c1"}],
            "": [{"id": "leaked"}],
            "   ": [{"id": "whitespace-only"}],
            "renter2@example.com": [{"id": "c2"}],
        }
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_renter_contracts()
        self.assertEqual(
            loaded,
            {
                "renter@example.com": [{"id": "c1"}],
                "renter2@example.com": [{"id": "c2"}],
            },
        )

    def test_get_renter_contracts_strips_whitespace_from_email_keys(self):
        # Mirrors the ``.strip()`` normalization ``get_renter_profiles``
        # applies: ``admin_contracts`` POST and ``_find_contract_for_email``
        # look contracts up with a stripped+lowered email, so a hand-edited
        # row keyed as ``" Alice@Example.com "`` is otherwise unreachable —
        # the admin delete says "Contract not found" and the renter sees no
        # contracts of their own. Rows that differ only in whitespace/case
        # merge under the same stripped+lowered key rather than letting the
        # later row clobber the earlier contracts (same merge-not-clobber
        # contract the mixed-case test enforces).
        raw = {
            " alice@example.com ": [{"id": "c1"}],
            "ALICE@example.com": [{"id": "c2"}],
            "\tbob@example.com\n": [{"id": "c3"}],
        }
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_renter_contracts()
        self.assertEqual(set(loaded), {"alice@example.com", "bob@example.com"})
        self.assertEqual(
            {c["id"] for c in loaded["alice@example.com"]},
            {"c1", "c2"},
        )
        self.assertEqual(loaded["bob@example.com"], [{"id": "c3"}])

    def test_get_user_roles_drops_non_string_keys_and_values(self):
        # ``expected_type=dict`` on load_json_file only verifies the top-level
        # container. A corrupted / hand-edited ``user_roles.json`` can still
        # slip a non-string key (an integer, ``null``) or a non-string value
        # (a nested dict, a list, a bool) into the mapping. Every downstream
        # caller — ``AuthService.all_user_roles`` calling ``email.lower()``,
        # ``admin_dashboard_combined`` iterating ``.items()``, the /admin/users
        # role tally — would otherwise AttributeError / TypeError on the
        # non-string and take out the admin UI via the crash handler's
        # empty 503. Matches the isinstance guards PRs #146 / #147 / #148
        # added for pending registrations, tickets, and renter profiles.
        raw = {
            "admin@example.com": "admin",
            "renter@example.com": "renter",
            "corrupt-value-dict@example.com": {"role": "admin"},
            "corrupt-value-list@example.com": ["admin"],
            "corrupt-value-null@example.com": None,
            "corrupt-value-bool@example.com": True,
            123: "admin",
            None: "renter",
        }
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_user_roles()
        self.assertEqual(
            loaded,
            {
                "admin@example.com": "admin",
                "renter@example.com": "renter",
            },
        )

    def test_get_user_roles_normalizes_mixed_case_email_keys(self):
        # ``set_user_role`` lowercases on write, so new entries always key
        # the file dict by a lowered email. But a legacy / hand-edited
        # ``user_roles.json`` can still carry a mixed-case key like
        # ``Alice@Example.com``. ``AuthService.get_user_role`` lowercases its
        # lookup email and then checks ``email in user_roles``, so the
        # stored mixed-case key never matched: Alice couldn't act as her
        # stored role even though ``/admin/users`` showed her as having one
        # (``all_user_roles`` lowercases on its own merge). Verify keys come
        # back lowercased, and that mixed-case duplicates MERGE under the
        # same lowered key (later entry wins) rather than letting the
        # mixed-case row sit unreachable forever. Mirrors
        # ``test_get_renter_profiles_normalizes_mixed_case_email_keys`` and
        # ``test_get_renter_contracts_normalizes_mixed_case_email_keys``.
        raw = {
            "Alice@Example.com": "admin",
            "alice@example.com": "renter",
            "BOB@Example.com": "high_admin",
            "revoked@example.com": "revoked",
            # Non-string key/value entries still get dropped first, so the
            # last-wins merge below never sees them as the surviving entry.
            123: "admin",
            "corrupt-value@example.com": {"role": "admin"},
        }
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_user_roles()
        self.assertEqual(
            loaded,
            {
                "alice@example.com": "renter",
                "bob@example.com": "high_admin",
                "revoked@example.com": "revoked",
            },
        )

    def test_get_user_roles_strips_whitespace_from_email_keys(self):
        # ``set_user_role`` lowercases but does NOT strip on write, so in
        # production a stored key never carries whitespace — but a legacy /
        # hand-edited ``user_roles.json`` row keyed as
        # ``" Alice@Example.com "`` is otherwise unreachable from
        # ``AuthService.get_user_role``, whose lookup email is
        # ``.strip().lower()``-ed by every call site (``current_user_email``,
        # the admin-form ``.strip().lower()``, the OAuth callback). The
        # mixed-case / whitespace row sits in the file as dead weight while
        # ``all_user_roles`` still surfaces it to ``/admin/users`` under the
        # leading-space key, so admins can SEE the role but no OAuth login
        # ever matches it. Rows that differ only in whitespace/case merge
        # under the same stripped+lowered key (last-wins), mirroring the
        # merge-not-clobber contract ``get_renter_profiles`` /
        # ``get_renter_contracts`` already enforce.
        raw = {
            " alice@example.com ": "admin",
            "ALICE@example.com": "renter",
            "\tbob@example.com\n": "high_admin",
        }
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_user_roles()
        self.assertEqual(
            loaded,
            {
                "alice@example.com": "renter",
                "bob@example.com": "high_admin",
            },
        )

    def test_get_user_roles_drops_empty_string_email_key(self):
        # Mirrors ``test_get_renter_profiles_drops_empty_string_email_key``
        # (PR #198) and ``test_get_renter_contracts_drops_empty_string_email_key``
        # (PR #199): a hand-edited ``""``- or whitespace-keyed role row
        # would otherwise be reachable by any broken session whose
        # ``current_user_email()`` resolves to ``""``. ``_refresh_session_role``
        # (PR #175) keeps the cached ``renter`` / ``admin`` role on a
        # storage failure, so such a session can still exercise call sites
        # that call ``AuthService.get_user_role`` directly or indirectly
        # (``admin_dashboard_combined`` / ``admin_users`` /
        # ``admin_registrations``) — if those lookups matched a ``""``-keyed
        # row with an arbitrary role, a corrupted / hand-edited file could
        # silently grant elevated privileges across any broken session.
        # Dropping ``""`` on read makes the row unreachable through
        # legitimate lookups, and the next legitimate write (``set_user_role``
        # / ``delete_user_role``) cleans it off disk because the saved map
        # doesn't carry the key.
        raw = {
            "admin@example.com": "admin",
            "": "high_admin",
            "   ": "admin",
            "renter@example.com": "renter",
        }
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_user_roles()
        self.assertEqual(
            loaded,
            {
                "admin@example.com": "admin",
                "renter@example.com": "renter",
            },
        )

    def test_get_hidden_listing_ids_drops_non_string_and_empty_entries(self):
        # ``expected_type=list`` verifies the outer container but not each
        # entry. A hand-edited / corrupted ``hidden_listings.json`` can slip
        # a ``null``, a bare number, a nested dict, or an empty string into
        # the array. The previous ``[str(item) for item in ids]`` turned
        # those into "None", "42", "{}" — junk strings that never match a
        # real property id but still sit in the hidden set forever (via
        # ``PropertyService.hidden_listing_ids`` wrapping the return value
        # in ``set(...)``). An empty string is worse: nothing legitimately
        # has id "", so it's noise, but if a property ever normalized to
        # id "" it would be silently hidden. Matches the isinstance guards
        # PRs #144-#153 added on the rest of the storage surface.
        raw = [
            "prop-1",
            None,
            42,
            {"nested": "dict"},
            "",
            "prop-2",
        ]
        with patch.object(self.service, "load_json_file", return_value=raw):
            loaded = self.service.get_hidden_listing_ids()
        self.assertEqual(loaded, ["prop-1", "prop-2"])

    def test_set_user_role_lowercases_email_and_saves(self):
        with patch.object(self.service, "get_user_roles", return_value={}), patch.object(
            self.service,
            "save_json_file",
        ) as save_json_mock:
            self.service.set_user_role("Admin@Example.com", "admin")

        save_json_mock.assert_called_once_with(
            self.config.user_roles_file,
            {"admin@example.com": "admin"},
        )

    def test_set_user_role_propagates_save_result(self):
        # ``save_json_file`` returns False on ENOSPC / EACCES / fsync error
        # (PR #201). The pre-fix shape discarded that bool and returned
        # ``None``, so the /admin/dashboard, /admin/users, and
        # /admin/registrations POSTs rendered "User added as X." /
        # "Role for X updated to Y." / silently proceeded to email the
        # user for a role write that never reached disk. Propagating the
        # bool lets the admin routes render a visible error instead.
        # Mirrors the surfaced-failure contract pinned by
        # ``test_remove_pending_registration_propagates_save_result``.
        with patch.object(self.service, "get_user_roles", return_value={}), patch.object(
            self.service, "save_json_file", return_value=True
        ):
            self.assertTrue(self.service.set_user_role("admin@example.com", "admin"))
        with patch.object(self.service, "get_user_roles", return_value={}), patch.object(
            self.service, "save_json_file", return_value=False
        ):
            self.assertFalse(self.service.set_user_role("admin@example.com", "admin"))

    def test_delete_user_role_returns_true_when_removed(self):
        with patch.object(self.service, "get_user_roles", return_value={"admin@example.com": "admin"}), patch.object(
            self.service,
            "save_json_file",
        ) as save_json_mock:
            removed = self.service.delete_user_role("admin@example.com")

        self.assertTrue(removed)
        save_json_mock.assert_called_once_with(self.config.user_roles_file, {"admin@example.com": "revoked"})

    def test_delete_user_role_returns_false_when_missing(self):
        # A truly unknown email (no file entry and not in any env role list)
        # must NOT accumulate a phantom tombstone. Previously the write
        # happened unconditionally, so every mistyped delete grew the
        # user_roles file with entries for emails that had no active role
        # to override.
        with patch.object(self.service, "get_user_roles", return_value={}), patch.object(
            self.service,
            "save_json_file",
        ) as save_json_mock:
            removed = self.service.delete_user_role("missing@example.com")

        self.assertFalse(removed)
        save_json_mock.assert_not_called()

    def test_delete_user_role_tombstones_env_only_user(self):
        # Deleting an admin listed only in the ADMIN_USERS env var used to
        # write the tombstone but return False (no file row pre-write), so
        # the /admin/users route showed the misleading "User not found"
        # message even though the tombstone had just cut off their env-var
        # access. The env-membership check now surfaces that as a real
        # deactivation.
        self.config.admin_users = ["env-admin@example.com"]
        with patch.object(self.service, "get_user_roles", return_value={}), patch.object(
            self.service,
            "save_json_file",
        ) as save_json_mock:
            removed = self.service.delete_user_role("env-admin@example.com")

        self.assertTrue(removed)
        save_json_mock.assert_called_once_with(
            self.config.user_roles_file, {"env-admin@example.com": "revoked"}
        )

    def test_delete_user_role_returns_false_when_already_revoked(self):
        # Idempotent delete: re-clicking "Deactivate" on an already-tombstoned
        # user shouldn't rewrite the file or claim a new deactivation.
        with patch.object(
            self.service,
            "get_user_roles",
            return_value={"gone@example.com": "revoked"},
        ), patch.object(self.service, "save_json_file") as save_json_mock:
            removed = self.service.delete_user_role("gone@example.com")

        self.assertFalse(removed)
        save_json_mock.assert_not_called()

    def test_save_json_file_returns_true_on_successful_write(self):
        # The bool contract added alongside the silent-save fix: callers that
        # need to know whether the payload is durably on disk (admin
        # notifications, role revocation) rely on True meaning "it's there"
        # and False meaning "the write failed, don't lie to the user".
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        path = Path(tmpdir.name) / "payload.json"
        self.assertTrue(self.service.save_json_file(path, {"ok": True}))
        self.assertTrue(path.exists())

    def test_save_json_file_returns_false_on_write_failure(self):
        # Previously ``save_json_file`` returned None and swallowed the
        # exception, so ENOSPC / EACCES / fsync errors silently blessed a
        # failed write as a success. Returning False lets callers surface the
        # failure instead of telling the user "we saved it" when nothing is
        # on disk.
        path_mock = Mock()
        path_mock.parent.mkdir.side_effect = PermissionError("read-only fs")
        with patch.object(self.service.logger, "error") as error_mock:
            self.assertFalse(self.service.save_json_file(path_mock, {"ok": True}))
        error_mock.assert_called_once()

    def test_add_pending_registration_returns_false_when_save_fails(self):
        # The silent-save fix made this a reachable "no" instead of a lie:
        # a disk-full / permission failure on the registrations file now
        # surfaces as a False return so the ``admin_register`` POST can skip
        # the "New Registration Request" admin email for a row the write
        # path lost. Mirrors the duplicate-email False already returned here.
        with patch.object(self.service, "get_pending_registrations", return_value=[]), patch.object(
            self.service, "save_json_file", return_value=False
        ):
            self.assertFalse(
                self.service.add_pending_registration({"email": "new@example.com"})
            )

    def test_add_pending_lead_capture_returns_false_when_save_fails(self):
        # Same silent-save fix as pending registrations: a failed write on
        # the lead-capture file now returns False so the caller can skip
        # notifying the admin about a lead that never reached disk.
        with patch.object(self.service, "get_pending_lead_captures", return_value=[]), patch.object(
            self.service, "save_json_file", return_value=False
        ):
            self.assertFalse(
                self.service.add_pending_lead_capture({"email": "new@example.com"})
            )

    def test_delete_user_role_returns_false_when_save_fails(self):
        # Role revocation is a security-adjacent op: when the tombstone
        # write fails, saying "User role revoked" leaves an ex-admin's
        # env-var access intact after the next restart, which is exactly
        # the gap the tombstone exists to close. False — misleading as
        # "User not found" in the admin UI, but strictly better than a
        # phantom success — is the surfaced-failure contract the silent-save
        # fix introduced.
        with patch.object(
            self.service, "get_user_roles", return_value={"admin@example.com": "admin"}
        ), patch.object(self.service, "save_json_file", return_value=False):
            self.assertFalse(self.service.delete_user_role("admin@example.com"))

    def test_save_renter_profiles_delegates_to_save_json_file(self):
        profiles = {"renter@example.com": {"name": "Jamie"}}
        with patch.object(self.service, "save_json_file") as save_json_mock:
            self.service.save_renter_profiles(profiles)

        save_json_mock.assert_called_once_with(self.config.renter_profile_file, profiles)

    def test_save_renter_profiles_propagates_save_json_bool(self):
        # Mirror the ``save_json_file`` -> ``_save`` -> ``create_ticket`` chain
        # the ticket service uses: when the underlying write fails,
        # ``save_renter_profiles`` must return False so the ``renter_profile``
        # POST surfaces the failure instead of lying "Profile updated." to the
        # renter.
        with patch.object(self.service, "save_json_file", return_value=False):
            self.assertFalse(
                self.service.save_renter_profiles({"renter@example.com": {"name": "Jamie"}})
            )
        with patch.object(self.service, "save_json_file", return_value=True):
            self.assertTrue(
                self.service.save_renter_profiles({"renter@example.com": {"name": "Jamie"}})
            )

    def test_save_renter_contracts_delegates_to_save_json_file(self):
        contracts = {"renter@example.com": [{"property_name": "Maple House"}]}
        with patch.object(self.service, "save_json_file") as save_json_mock:
            self.service.save_renter_contracts(contracts)

        save_json_mock.assert_called_once_with(self.config.contracts_file, contracts)

    def test_save_renter_contracts_propagates_save_json_bool(self):
        # ``admin_contracts`` relies on this bool to decide whether to render
        # "Contract added for <renter>." or clean up the orphan PDF; without
        # propagation, a disk-full event tells the admin the write succeeded
        # while leaving a signed PDF under ``private/contracts/`` that no
        # row references.
        contracts = {"renter@example.com": [{"property_name": "Maple House"}]}
        with patch.object(self.service, "save_json_file", return_value=False):
            self.assertFalse(self.service.save_renter_contracts(contracts))
        with patch.object(self.service, "save_json_file", return_value=True):
            self.assertTrue(self.service.save_renter_contracts(contracts))

    def test_concurrent_add_pending_registration_preserves_all_writes(self):
        """Lost-update race fix: load+save runs under the file lock.

        Without holding ``file_lock`` across get_pending_registrations() and
        save_json_file(), N concurrent submissions all load the pre-write
        list, then race each other's writes — empirically ~80% of entries
        get silently dropped (one run with N=50 kept only 8 on disk). The
        in-process Flask dev server threads each request, so this race is
        reachable on the live site, not a theoretical concern.
        """
        import threading
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        config = SimpleNamespace(
            registration_file=Path(tmpdir.name) / "registrations.json",
            user_roles_file=Path(tmpdir.name) / "roles.json",
            renter_profile_file=Path(tmpdir.name) / "profiles.json",
            contracts_file=Path(tmpdir.name) / "contracts.json",
            lead_capture_file=Path(tmpdir.name) / "lead_captures.json",
        )
        service = FileStorageService(config)

        N = 32
        barrier = threading.Barrier(N)
        successes: list[bool] = []
        successes_lock = threading.Lock()

        def worker(i: int) -> None:
            barrier.wait()
            ok = service.add_pending_registration({
                "email": f"user{i}@example.com",
                "name": f"User {i}",
                "reason": "race",
            })
            with successes_lock:
                successes.append(ok)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(N)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        stored = service.get_pending_registrations()
        self.assertEqual(sum(successes), N)
        self.assertEqual(len(stored), N)
        stored_emails = {item.get("email") for item in stored}
        self.assertEqual(
            stored_emails,
            {f"user{i}@example.com" for i in range(N)},
        )

    def test_atomic_serializes_concurrent_renter_contracts_updates(self):
        """Route-level read-modify-write under ``atomic()`` preserves all writes.

        ``admin_contracts`` (add/delete) and ``_backfill_contract_ids`` each
        do ``get_renter_contracts() -> mutate -> save_renter_contracts()``
        without holding the storage lock, so two concurrent admins racing
        on the contracts file silently dropped one side's update — same
        lost-update class commit e062313 fixed for tickets and pending
        registrations. The route handlers now wrap that sequence in
        ``with services.storage.atomic():``; this regression test verifies
        the lock is actually held end-to-end on the file backend.
        """
        import threading
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        config = SimpleNamespace(
            registration_file=Path(tmpdir.name) / "registrations.json",
            user_roles_file=Path(tmpdir.name) / "roles.json",
            renter_profile_file=Path(tmpdir.name) / "profiles.json",
            contracts_file=Path(tmpdir.name) / "contracts.json",
            lead_capture_file=Path(tmpdir.name) / "lead_captures.json",
        )
        service = FileStorageService(config)

        N = 32
        barrier = threading.Barrier(N)

        def worker(i: int) -> None:
            barrier.wait()
            # Mirror what admin_contracts add now does after the fix.
            with service.atomic():
                contracts = service.get_renter_contracts()
                contracts.setdefault(f"renter{i}@example.com", []).append(
                    {"id": f"c{i}", "property_name": f"P{i}"}
                )
                service.save_renter_contracts(contracts)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(N)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        stored = service.get_renter_contracts()
        self.assertEqual(len(stored), N)
        self.assertEqual(
            {email for email in stored},
            {f"renter{i}@example.com" for i in range(N)},
        )

    def test_atomic_serializes_concurrent_renter_profile_updates(self):
        """``renter_profile`` POST now wraps load+modify+save in ``atomic()``.

        Without the wrap, two renters POSTing to /renter/profile at the
        same time both load the global profiles dict, each modifies their
        own row, and the second save clobbers the first — even though
        they're editing different rows — because the file IS the dict.
        """
        import threading
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        config = SimpleNamespace(
            registration_file=Path(tmpdir.name) / "registrations.json",
            user_roles_file=Path(tmpdir.name) / "roles.json",
            renter_profile_file=Path(tmpdir.name) / "profiles.json",
            contracts_file=Path(tmpdir.name) / "contracts.json",
            lead_capture_file=Path(tmpdir.name) / "lead_captures.json",
        )
        service = FileStorageService(config)

        N = 32
        barrier = threading.Barrier(N)

        def worker(i: int) -> None:
            barrier.wait()
            # Mirror what renter_profile POST now does after the fix.
            with service.atomic():
                profiles = service.get_renter_profiles()
                profiles[f"renter{i}@example.com"] = {"name": f"Renter {i}"}
                service.save_renter_profiles(profiles)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(N)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        stored = service.get_renter_profiles()
        self.assertEqual(len(stored), N)
        self.assertEqual(
            set(stored),
            {f"renter{i}@example.com" for i in range(N)},
        )


class AppointmentServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.appointments_path = Path(self.tmpdir.name) / "appointments.txt"
        self.config = SimpleNamespace(property_appointments_file=self.appointments_path)
        self.service = AppointmentService(self.config)

    def test_load_returns_empty_when_file_missing(self):
        self.assertEqual(self.service.load(), {})

    def test_save_and_load_round_trip(self):
        self.service.save({"prop-1": {"2030-01-11", "2030-01-10"}, "prop-2": {"2030-02-01"}})
        loaded = self.service.load()
        self.assertEqual(loaded["prop-1"], {"2030-01-10", "2030-01-11"})
        self.assertEqual(loaded["prop-2"], {"2030-02-01"})
        # Dates should be persisted in sorted order on disk.
        on_disk = self.appointments_path.read_text(encoding="utf-8")
        self.assertIn("prop-1:2030-01-10,2030-01-11", on_disk)

    def test_save_is_atomic_no_temp_files_left_behind(self):
        self.service.save({"prop-1": {"2030-01-10"}})
        leftovers = [p for p in self.appointments_path.parent.iterdir() if p.name != "appointments.txt"]
        self.assertEqual(leftovers, [], f"Unexpected temp files: {leftovers}")

    def test_save_failure_preserves_existing_file(self):
        # First save establishes the original contents we want preserved.
        self.assertTrue(self.service.save({"prop-1": {"2030-01-10"}}))
        original = self.appointments_path.read_text(encoding="utf-8")

        # Force the os.replace step to fail; the original file must survive
        # untouched and no leftover temp file may remain. The write failure
        # surfaces as a ``False`` return (not a raised exception) matching
        # the sibling silent-save contracts on ``save_json_file`` et al —
        # ``book()`` relies on that bool to short-circuit the admin email
        # and the "booking confirmed" response so neither fires for a
        # booking that never persisted.
        with patch("somewheria_app.services.appointments.os.replace", side_effect=OSError("disk full")):
            self.assertFalse(self.service.save({"prop-1": {"2099-12-31"}}))

        self.assertEqual(self.appointments_path.read_text(encoding="utf-8"), original)
        leftovers = [p for p in self.appointments_path.parent.iterdir() if p.name != "appointments.txt"]
        self.assertEqual(leftovers, [], f"Temp file leaked after failed save: {leftovers}")

    def test_save_returns_true_on_success(self):
        # Bool contract parity with ``save_json_file`` / ``save_binary_file``:
        # the success path must return True so ``book()`` (and any future
        # caller) can distinguish durable writes from silent failures
        # without reaching for the filesystem.
        self.assertTrue(self.service.save({"prop-1": {"2030-05-01"}}))

    def test_save_returns_false_when_mkstemp_fails(self):
        # Exercises the pre-try outer path: a ``mkstemp`` failure (ENOSPC,
        # EACCES on the parent dir, quota exhaustion) used to re-raise
        # straight through ``book()`` and the unauthenticated
        # ``/property/<uuid>/schedule`` POST to the crash handler's empty
        # 503. The outer catch now logs the error and returns False so
        # ``book()`` can report the failure and the route can answer with a
        # JSON "try again" 503 instead of a blank response plus a crash
        # email per 10-minute fingerprint.
        with patch(
            "somewheria_app.services.appointments.tempfile.mkstemp",
            side_effect=OSError("disk full"),
        ):
            self.assertFalse(self.service.save({"prop-1": {"2030-05-01"}}))

    def test_book_returns_none_when_save_fails(self):
        # A save failure must come back as ``None`` — distinct from the
        # ``False`` that means "date already taken" — so the route can tell
        # the visitor to retry instead of claiming the date is booked. It
        # must still be falsy so a truthiness check suppresses the
        # "Viewing Appointment Request" admin email for a booking that
        # never reached disk.
        with patch.object(self.service, "save", return_value=False):
            self.assertIsNone(self.service.book("prop-1", "2030-05-01"))

    def test_book_returns_none_when_save_fails_without_raising(self):
        # Belt-and-suspenders against a regression that lets save()'s
        # exception propagate up through book() — a real ENOSPC on the
        # os.replace step must surface as a clean ``None`` (not an OSError)
        # so the unauthenticated schedule POST never reaches the crash
        # handler.
        with patch(
            "somewheria_app.services.appointments.os.replace",
            side_effect=OSError("disk full"),
        ):
            self.assertIsNone(self.service.book("prop-1", "2030-05-01"))

    def test_book_after_failed_save_does_not_report_date_taken(self):
        # The failed write must not leave the date looking booked: once the
        # disk recovers, the same request succeeds.
        with patch.object(self.service, "save", return_value=False):
            self.assertIsNone(self.service.book("prop-1", "2030-05-01"))
        self.assertTrue(self.service.book("prop-1", "2030-05-01"))

    def test_load_ignores_malformed_lines(self):
        self.appointments_path.write_text(
            "prop-1:2030-01-10,2030-01-11\nmalformed\nprop-2:2030-02-01\n",
            encoding="utf-8",
        )
        loaded = self.service.load()
        self.assertEqual(loaded["prop-1"], {"2030-01-10", "2030-01-11"})
        self.assertEqual(loaded["prop-2"], {"2030-02-01"})

    def test_book_persists_new_appointment(self):
        self.assertTrue(self.service.book("prop-1", "2030-05-01"))
        loaded = self.service.load()
        self.assertEqual(loaded["prop-1"], {"2030-05-01"})

    def test_book_rejects_double_booking(self):
        self.assertTrue(self.service.book("prop-1", "2030-05-01"))
        self.assertFalse(self.service.book("prop-1", "2030-05-01"))
        loaded = self.service.load()
        self.assertEqual(loaded["prop-1"], {"2030-05-01"})

    def test_book_accumulates_distinct_dates(self):
        self.assertTrue(self.service.book("prop-1", "2030-05-01"))
        self.assertTrue(self.service.book("prop-1", "2030-05-02"))
        self.assertTrue(self.service.book("prop-2", "2030-05-01"))
        loaded = self.service.load()
        self.assertEqual(loaded["prop-1"], {"2030-05-01", "2030-05-02"})
        self.assertEqual(loaded["prop-2"], {"2030-05-01"})

    def test_book_prunes_past_dates_across_properties(self):
        # Historical bookings have no reader, so book() drops them on write
        # instead of letting the file grow by one token per booking forever.
        today = datetime.date.today()
        past = (today - datetime.timedelta(days=3)).isoformat()
        older = (today - datetime.timedelta(days=400)).isoformat()
        future = (today + datetime.timedelta(days=5)).isoformat()
        new_date = (today + datetime.timedelta(days=7)).isoformat()
        self.appointments_path.write_text(
            f"prop-1:{past},{future}\nprop-2:{older}\n",
            encoding="utf-8",
        )
        self.assertTrue(self.service.book("prop-1", new_date))
        loaded = self.service.load()
        # prop-2 had only past dates, so its line disappears entirely.
        self.assertEqual(loaded, {"prop-1": {future, new_date}})

    def test_book_keeps_todays_date(self):
        today = datetime.date.today().isoformat()
        self.assertTrue(self.service.book("prop-1", today))
        self.assertEqual(self.service.load(), {"prop-1": {today}})
        self.assertFalse(self.service.book("prop-1", today))

    def test_upcoming_booked_dates_filters_past_and_junk(self):
        self.appointments_path.write_text(
            "prop-1:2030-01-09,2030-01-10,2030-01-12,garbage\nprop-2:2030-02-01\n",
            encoding="utf-8",
        )
        self.assertEqual(
            self.service.upcoming_booked_dates("prop-1", today=datetime.date(2030, 1, 10)),
            ["2030-01-10", "2030-01-12"],
        )
        self.assertEqual(
            self.service.upcoming_booked_dates("missing", today=datetime.date(2030, 1, 10)),
            [],
        )

    def test_load_skips_empty_property_id_line(self):
        # A line stored with an empty property id (``:2030-01-10``) would
        # otherwise land in the returned map under the "" key and get
        # re-written verbatim by the next save(). Skip it silently so a
        # hand-edited or corrupted file doesn't accumulate garbage entries.
        self.appointments_path.write_text(
            "prop-1:2030-01-10\n:2030-01-11\n",
            encoding="utf-8",
        )
        loaded = self.service.load()
        self.assertEqual(loaded, {"prop-1": {"2030-01-10"}})
        self.assertNotIn("", loaded)

    def test_load_merges_duplicate_property_id_lines(self):
        # A hand-edited / externally-appended appointments file can hold two
        # lines for the same property id. Prior behavior let the second line
        # clobber the first — silently dropping every booking on the earlier
        # line and rewriting the file with only the survivors on the next
        # save(). Merge them into one set so no booking is lost.
        self.appointments_path.write_text(
            "prop-1:2030-01-10\nprop-1:2030-01-11,2030-01-12\n",
            encoding="utf-8",
        )
        loaded = self.service.load()
        self.assertEqual(loaded, {"prop-1": {"2030-01-10", "2030-01-11", "2030-01-12"}})

    def test_load_strips_whitespace_from_date_tokens(self):
        # A file line like ``prop-1:2030-01-10, 2030-01-11 ,2030-01-12``
        # (extra spaces around comma separators) used to seed the in-memory
        # set with ``" 2030-01-11 "`` — a distinct string from the clean
        # ``"2030-01-11"`` that the route handler passes to book(). The
        # double-booking guard compares by exact match, so the second
        # booking would slip through and both entries would sit on the
        # same property/date. Strip each token at load so the set holds
        # only canonical values.
        self.appointments_path.write_text(
            "prop-1:2030-01-10, 2030-01-11 ,2030-01-12,\n",
            encoding="utf-8",
        )
        loaded = self.service.load()
        self.assertEqual(loaded, {"prop-1": {"2030-01-10", "2030-01-11", "2030-01-12"}})
        # book() must reject a second attempt for a whitespace-padded date
        # already in the file — otherwise the same date would be booked twice.
        self.assertFalse(self.service.book("prop-1", "2030-01-11"))

    def test_load_does_not_log_at_info_on_every_call(self):
        # load() is called on every /property/<uuid> page render; routine
        # traces must sit at DEBUG so real-user traffic doesn't dominate
        # application.log with no-signal messages. Regressions here would
        # re-introduce the log flood this cleanup addressed.
        self.appointments_path.write_text("prop-1:2030-01-10\n", encoding="utf-8")
        with patch.object(self.service.logger, "info") as info_mock:
            self.service.load()
            # Also cover the "missing file" branch — same rationale.
            self.appointments_path.unlink()
            self.service.load()
        info_mock.assert_not_called()

    def test_save_does_not_log_at_info_or_call_print_check_file(self):
        # save() is called from every booking; the successful path is
        # observable via os.replace(), and log_site_change / the notification
        # email in schedule_appointment already record the business event.
        # An INFO trace here (and the redundant print_check_file() call the
        # previous implementation made) is dead weight.
        with patch.object(self.service.logger, "info") as info_mock, patch.object(
            self.service, "print_check_file"
        ) as print_check_mock:
            self.service.save({"prop-1": {"2030-05-01"}})
        info_mock.assert_not_called()
        print_check_mock.assert_not_called()

    def test_load_does_not_raise_on_invalid_utf8_bytes(self):
        # A corrupted / partially-written / externally-modified appointments
        # file with stray invalid UTF-8 bytes must NOT raise UnicodeDecodeError
        # out of load(). The prior open() had no ``errors=`` parameter, so a
        # single bad byte anywhere in the file crashed load() and 503'd both
        # /property/<uuid> and /property/<uuid>/schedule-appointment (the
        # only two callers) via the crash handler's empty response.
        # ``errors="replace"`` mirrors the defensive shape ``notifications.read_logs``
        # and ``analytics.recent_listing_activity`` already apply to their
        # log-file reads.
        self.appointments_path.write_bytes(
            b"prop-1:2030-01-10\nprop-\xff-bad:2030-02-01\nprop-2:2030-03-01\xfe\n"
        )
        loaded = self.service.load()
        # Legitimate lines around the corrupted byte must still land in the
        # returned map; a stray U+FFFD in a date token is harmless because it
        # can never match a legitimate ISO date the request handler passes.
        self.assertEqual(loaded.get("prop-1"), {"2030-01-10"})
        self.assertIn("prop-2", loaded)


class PropertyServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.notifications = Mock()
        self.config = SimpleNamespace(
            api_base_url="https://api.example.com",
            upload_dir=Path(tempfile.gettempdir()),
        )
        self.service = PropertyService(self.config, self.notifications)

    def test_serialize_properties_converts_sets_to_lists(self):
        serialized = self.service.serialize_properties(
            [{"id": "prop-1", "amenities": {"Parking", "Laundry"}, "status": "Active"}]
        )

        self.assertCountEqual(serialized[0]["amenities"], ["Parking", "Laundry"])

    def test_property_count_returns_length_without_deep_copy(self):
        # property_count() is the cheap alternative to
        # ``len(get_cached_properties())`` — it must return the same length
        # without deep-copying the underlying cache entries, which would
        # otherwise allocate a fresh list and dict tree per admin dashboard
        # render just to compute a size.
        sentinel = {"id": "prop-1", "photos": ["data:image/jpeg;base64,AAAA"]}
        self.service.cache = [sentinel, {"id": "prop-2"}]

        self.assertEqual(self.service.property_count(), 2)
        # The exact object must still be inside the cache — property_count
        # must not have copied it.
        self.assertIs(self.service.cache[0], sentinel)

    def test_property_count_empty_cache(self):
        self.service.cache = []
        self.assertEqual(self.service.property_count(), 0)

    def test_normalize_property_applies_defaults(self):
        normalized = self.service.normalize_property({"name": "Maple House"}, "prop-1")

        self.assertEqual(normalized["id"], "prop-1")
        self.assertEqual(normalized["bedrooms"], "N/A")
        self.assertEqual(normalized["pets_allowed"], "Unknown")
        self.assertEqual(normalized["ada_accessible"], "Unknown")

    def test_normalize_property_converts_boolean_flags(self):
        normalized = self.service.normalize_property(
            {"name": "Maple House", "pets_allowed": True, "ada_accessible": False},
            "prop-1",
        )

        self.assertEqual(normalized["pets_allowed"], "Yes")
        self.assertEqual(normalized["ada_accessible"], "No")

    def test_normalize_property_converts_string_accessibility_flags(self):
        normalized = self.service.normalize_property({"accessible": "yes"}, "prop-1")

        self.assertEqual(normalized["ada_accessible"], "Yes")

    def test_normalize_property_rejects_unknown_accessibility_values(self):
        normalized = self.service.normalize_property({"accessible": "maybe"}, "prop-1")

        self.assertEqual(normalized["ada_accessible"], "Unknown")

    def test_normalize_property_uses_photo_as_thumbnail_when_missing(self):
        normalized = self.service.normalize_property({"photos": ["photo-1.jpg"]}, "prop-1")

        self.assertEqual(normalized["thumbnail"], "photo-1.jpg")

    def test_normalize_property_coerces_null_description_to_empty_string(self):
        # Upstream sometimes returns ``"description": null`` for partially
        # filled listings. Previously this crashed in the pets-inference branch
        # (``description.lower()`` on None) — fetch_property_record swallowed the
        # exception and the property silently dropped out of the listing.
        normalized = self.service.normalize_property(
            {"name": "Maple", "description": None}, "prop-1"
        )

        self.assertEqual(normalized["description"], "")
        self.assertEqual(normalized["blurb"], "")
        self.assertEqual(normalized["pets_allowed"], "Unknown")

    def test_normalize_property_coerces_non_string_description_to_empty_string(self):
        normalized = self.service.normalize_property(
            {"name": "Maple", "description": 42}, "prop-1"
        )

        self.assertEqual(normalized["description"], "")
        self.assertEqual(normalized["blurb"], "")

    def test_normalize_property_coerces_non_string_text_fields_to_defaults(self):
        # A truthy non-string under ``name`` / ``address`` / ``lease_length``
        # (a Lambda mis-serializing a joined record as a dict, a boolean flag
        # inserted during migration, a stray integer id) would otherwise sail
        # past the None-only ``_scalar_defaults`` loop and later crash
        # ``public_routes._property_meta_description`` with
        # ``AttributeError: 'int' object has no attribute 'strip'`` — 503'ing
        # the public /property/<uuid> page via the crash handler. Each text
        # field must fall back to its documented default.
        normalized = self.service.normalize_property(
            {
                "name": {"street": "x"},
                "address": 42,
                "lease_length": True,
            },
            "prop-1",
        )

        self.assertEqual(normalized["name"], "Property")
        self.assertEqual(normalized["address"], "N/A")
        self.assertEqual(normalized["lease_length"], "12 months")

    def test_normalize_property_keeps_numeric_rent_bedrooms(self):
        # Upstream legitimately returns rent/bedrooms as numbers; the
        # text-field coercion above must not touch them.
        normalized = self.service.normalize_property(
            {"name": "Maple", "rent": 1500, "bedrooms": 3}, "prop-1"
        )

        self.assertEqual(normalized["rent"], 1500)
        self.assertEqual(normalized["bedrooms"], 3)

    def test_normalize_property_coerces_null_included_amenities_to_empty_list(self):
        # Same upstream-shape bug as the description coercion above: a
        # ``"included_amenities": null`` payload made the pets-inference branch
        # iterate over None and raise TypeError, which fetch_property_record
        # swallowed as a generic failure so the property dropped silently from
        # the listing.
        normalized = self.service.normalize_property(
            {"name": "Maple", "included_amenities": None}, "prop-1"
        )

        self.assertEqual(normalized["included_amenities"], [])
        self.assertEqual(normalized["pets_allowed"], "Unknown")

    def test_normalize_property_coerces_null_included_utilities_fallback_to_empty_list(self):
        # When ``included_amenities`` is absent and the legacy
        # ``included_utilities`` key is None, setdefault propagates the None
        # — same crash, same disappear-from-listing symptom.
        normalized = self.service.normalize_property(
            {"name": "Maple", "included_utilities": None}, "prop-1"
        )

        self.assertEqual(normalized["included_amenities"], [])

    def test_normalize_property_infers_pets_from_description_when_amenities_null(self):
        # The null-amenities guard must not block the description fallback
        # for pet inference.
        normalized = self.service.normalize_property(
            {
                "name": "Maple",
                "included_amenities": None,
                "description": "Dog-friendly home; pet deposit required.",
            },
            "prop-1",
        )

        self.assertEqual(normalized["included_amenities"], [])
        self.assertEqual(normalized["pets_allowed"], "Yes")

    def test_normalize_property_coerces_non_list_included_amenities_to_empty_list(self):
        # A malformed upstream payload that returns a string (or any other
        # non-list) for included_amenities must not crash; the string would
        # iterate per-character and silently misclassify the pets flag.
        normalized = self.service.normalize_property(
            {"name": "Maple", "included_amenities": "Parking, Laundry"}, "prop-1"
        )

        self.assertEqual(normalized["included_amenities"], [])

    def test_normalize_property_coerces_null_scalars_to_defaults(self):
        # Same upstream-shape bug as the description / included_amenities
        # null fixes: a partially-filled listing can return ``{"name": null,
        # "address": null, "rent": null, ...}``. ``setdefault`` leaves None
        # in place, so templates / page titles render the literal "None".
        # The coercion path here must replace each scalar with its safe
        # default so the listing is presentable rather than ugly.
        normalized = self.service.normalize_property(
            {
                "name": None,
                "address": None,
                "rent": None,
                "deposit": None,
                "sqft": None,
                "bedrooms": None,
                "bathrooms": None,
                "lease_length": None,
                "thumbnail": None,
            },
            "prop-1",
        )

        self.assertEqual(normalized["name"], "Property")
        self.assertEqual(normalized["address"], "N/A")
        self.assertEqual(normalized["rent"], "N/A")
        self.assertEqual(normalized["deposit"], "N/A")
        self.assertEqual(normalized["sqft"], "N/A")
        self.assertEqual(normalized["bedrooms"], "N/A")
        self.assertEqual(normalized["bathrooms"], "N/A")
        self.assertEqual(normalized["lease_length"], "12 months")
        # Thumbnail falls back to the first photo, or "" when no photos exist.
        self.assertEqual(normalized["thumbnail"], "")

    def test_normalize_property_null_thumbnail_falls_back_to_first_photo(self):
        # If the upstream payload explicitly nulls ``thumbnail`` but does
        # ship a photo list, prefer the first photo over leaving None on the
        # record (which would render as <img src="None">).
        normalized = self.service.normalize_property(
            {"name": "Maple", "thumbnail": None, "photos": ["photo-1.jpg"]},
            "prop-1",
        )

        self.assertEqual(normalized["thumbnail"], "photo-1.jpg")

    def test_normalize_property_coerces_null_blurb_to_description(self):
        # blurb mirrors description on the listing card; a null upstream
        # value previously slipped through to the template and rendered as
        # the string "None".
        normalized = self.service.normalize_property(
            {"name": "Maple", "description": "Cozy duplex.", "blurb": None},
            "prop-1",
        )

        self.assertEqual(normalized["blurb"], "Cozy duplex.")

    def test_property_payload_from_form_merges_custom_amenities(self):
        form = DummyForm(
            values={
                "name": "Maple House",
                "pets_allowed": "Yes",
                "custom_amenities": "Garden, Storage ",
            },
            lists={"amenities": ["Parking", "Laundry"]},
        )

        payload = self.service.property_payload_from_form(form)

        self.assertEqual(payload["pets_allowed"], "Yes")
        # "Laundry" is an alias of the "Washer/Dryer" checkbox label and is
        # canonicalized at write time so edit-save round-trips can't stack
        # duplicate variants of the same amenity.
        self.assertEqual(payload["included_amenities"], ["Parking", "Washer/Dryer", "Garden", "Storage"])

    def test_normalize_property_drops_non_string_amenity_items(self):
        # Upstream can return a mixed amenity list for a partially-filled
        # listing (``[null, "Pool", 42]``) — the old ``str(item).strip()``
        # coerced each junk element to a literal ``"None"`` / ``"42"`` /
        # ``"{'a': 1}"`` badge rendered on the public property page. Dropping
        # non-strings here keeps the badge list limited to real amenity
        # labels, matching the drop-rather-than-coerce pattern storage
        # applies to malformed rows.
        normalized = self.service.normalize_property(
            {
                "name": "Maple",
                "included_amenities": [
                    None,
                    "Pool",
                    42,
                    True,
                    {"nested": "junk"},
                    "   ",
                    "Parking",
                ],
            },
            "prop-1",
        )

        self.assertEqual(normalized["included_amenities"], ["Pool", "Parking"])

    def test_set_listing_active_false_hides_and_logs(self):
        self.service.cache = [{"id": "prop-1"}]
        storage = Mock()
        self.service.storage = storage

        self.service.set_listing_active("prop-1", active=False, actor_email="admin@example.com")

        storage.set_listing_hidden.assert_called_once_with("prop-1", True)
        self.notifications.log_site_change.assert_called_once_with(
            "admin@example.com",
            "property_deactivated",
            {"property_id": "prop-1"},
        )

    def test_set_listing_active_true_unhides_and_logs(self):
        self.service.cache = [{"id": "prop-1"}]
        storage = Mock()
        self.service.storage = storage

        self.service.set_listing_active("prop-1", active=True, actor_email="admin@example.com")

        storage.set_listing_hidden.assert_called_once_with("prop-1", False)
        self.notifications.log_site_change.assert_called_once_with(
            "admin@example.com",
            "property_reactivated",
            {"property_id": "prop-1"},
        )

    def test_set_listing_active_missing_property_raises(self):
        self.service.cache = []
        self.service.storage = Mock()

        with self.assertRaises(KeyError):
            self.service.set_listing_active("ghost", active=False, actor_email="admin@example.com")

    def test_set_listing_active_surfaces_set_listing_hidden_failure(self):
        # ``set_listing_hidden`` returns False on ENOSPC / EACCES / fsync
        # error on the file backend (and a transaction error on the SQL
        # backend). The pre-fix shape discarded that bool and fell
        # through to ``log_site_change`` — admin clicks "Deactivate",
        # sees the expected redirect, and the audit log records a
        # deactivation, but the hidden-set write was lost and on the
        # next process restart the public /for-rent page keeps serving
        # the listing. Pin the surfaced failure here so the route's
        # generic ``except Exception`` catches the ``RuntimeError`` and
        # the admin sees "Operation failed. Please try again."
        # Mirrors ``test_admin_registrations_approve_surfaces_set_user_role_save_failure``
        # for the hide/show side of the admin listings UI.
        self.service.cache = [{"id": "prop-1"}]
        storage = Mock()
        storage.set_listing_hidden.return_value = False
        self.service.storage = storage

        with self.assertRaises(RuntimeError):
            self.service.set_listing_active(
                "prop-1", active=False, actor_email="admin@example.com"
            )

        storage.set_listing_hidden.assert_called_once_with("prop-1", True)
        # The audit entry must NOT fire when the hidden-set write was
        # lost — a retry after disk pressure clears emits exactly one
        # ``property_deactivated`` entry, not a duplicate.
        self.notifications.log_site_change.assert_not_called()

    def test_get_visible_properties_filters_hidden_ids(self):
        self.service.cache = [{"id": "prop-1"}, {"id": "prop-2"}]
        storage = Mock()
        storage.get_hidden_listing_ids.return_value = ["prop-1"]
        self.service.storage = storage

        visible = self.service.get_visible_properties()

        self.assertEqual([item["id"] for item in visible], ["prop-2"])

    def test_get_visible_properties_without_storage_returns_all(self):
        self.service.cache = [{"id": "prop-1"}, {"id": "prop-2"}]
        self.service.storage = None

        visible = self.service.get_visible_properties()

        self.assertEqual([item["id"] for item in visible], ["prop-1", "prop-2"])

    def test_delete_property_updates_cache_and_logs_change(self):
        self.service.cache = [{"id": "prop-1"}, {"id": "prop-2"}]
        response = Mock(status_code=204, text="")
        with patch("somewheria_app.services.properties.requests.delete", return_value=response) as delete_mock:
            self.service.delete_property("prop-1", "admin@example.com")

        self.assertEqual(self.service.cache, [{"id": "prop-2"}])
        delete_mock.assert_called_once()
        self.notifications.log_site_change.assert_called_once_with(
            "admin@example.com",
            "property_deleted",
            {"property_id": "prop-1"},
        )

    def _local_upload_dir(self):
        upload_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, upload_dir, ignore_errors=True)
        self.service.config.upload_dir = upload_dir
        return upload_dir

    def test_delete_property_removes_local_photo_copies(self):
        # upload_image keeps a static/uploads copy of every photo; deleting
        # the listing must not leave them publicly served.
        upload_dir = self._local_upload_dir()
        own = [upload_dir / "prop-1_0123456789abcdef.jpg", upload_dir / "prop-1_fedcba9876543210.png"]
        kept = [
            upload_dir / "prop-2_0123456789abcdef.jpg",  # another listing
            upload_dir / "prop-1_logo.jpg",  # not a generated name
            upload_dir / "prop-1_0123456789abcdef.txt",  # not an image extension
            upload_dir / "prop-1_0123456789abcdef_0123456789abcdef.jpg",  # listing "prop-1_0123456789abcdef"
        ]
        for path in own + kept:
            path.write_bytes(b"img")
        self.service.cache = [{"id": "prop-1"}]
        response = Mock(status_code=204, text="")
        with patch("somewheria_app.services.properties.requests.delete", return_value=response):
            self.service.delete_property("prop-1", "admin@example.com")

        for path in own:
            self.assertFalse(path.exists(), path.name)
        for path in kept:
            self.assertTrue(path.exists(), path.name)

    def test_delete_property_removes_local_photos_through_storage(self):
        upload_dir = self._local_upload_dir()
        photo = upload_dir / "prop-1_0123456789abcdef.jpg"
        photo.write_bytes(b"img")
        storage = Mock()
        self.service.storage = storage
        response = Mock(status_code=204, text="")
        with patch("somewheria_app.services.properties.requests.delete", return_value=response):
            self.service.delete_property("prop-1", "admin@example.com")

        storage.delete_file.assert_called_once_with(photo)

    def test_delete_property_keeps_local_photos_when_upstream_fails(self):
        upload_dir = self._local_upload_dir()
        photo = upload_dir / "prop-1_0123456789abcdef.jpg"
        photo.write_bytes(b"img")
        self.service.cache = [{"id": "prop-1"}]
        response = Mock(status_code=500, text="boom")
        with patch("somewheria_app.services.properties.requests.delete", return_value=response):
            with self.assertRaises(RuntimeError):
                self.service.delete_property("prop-1", "admin@example.com")

        self.assertTrue(photo.exists())

    def test_delete_property_tolerates_missing_upload_dir(self):
        upload_dir = self._local_upload_dir()
        self.service.config.upload_dir = upload_dir / "missing"
        response = Mock(status_code=204, text="")
        with patch("somewheria_app.services.properties.requests.delete", return_value=response):
            self.service.delete_property("prop-1", "admin@example.com")

        self.notifications.log_site_change.assert_called_once()

    def test_delete_property_raises_on_remote_error(self):
        self.service.cache = [{"id": "prop-1"}]
        response = Mock(status_code=500, text="boom")
        with patch("somewheria_app.services.properties.requests.delete", return_value=response):
            with self.assertRaises(RuntimeError):
                self.service.delete_property("prop-1", "admin@example.com")

    def test_delete_property_caps_remote_error_body_in_runtime_error(self):
        # An API Gateway / nginx 4xx can return a multi-KB HTML error page.
        # The RuntimeError string is caught by ``delete_listing`` and emailed
        # through ``log_and_notify_error`` as the ``exc`` string, so an
        # unbounded body would bloat the admin alert inbox (and the
        # application log). Match the ``save_edit`` HTTPError branch's cap
        # (admin_routes.py uses ``[:500]``) so the alert stays legible and
        # the 10-minute per-fingerprint cooldown bounds repetition without
        # the per-message size also being unbounded.
        self.service.cache = [{"id": "prop-1"}]
        huge_body = "x" * 10_000
        response = Mock(status_code=502, text=huge_body)
        with patch("somewheria_app.services.properties.requests.delete", return_value=response):
            with self.assertRaises(RuntimeError) as ctx:
                self.service.delete_property("prop-1", "admin@example.com")
        message = str(ctx.exception)
        # The status code must still be visible so the admin can triage.
        self.assertIn("502", message)
        # The body is included but capped.
        self.assertIn("xxx", message)
        # Overall message length is bounded: 500 chars of body plus the
        # small fixed prefix, well under the raw 10 000 the mock advertised.
        self.assertLess(len(message), 700)

    def test_delete_property_tolerates_none_remote_body(self):
        # A hand-constructed response mock can return ``None`` from
        # ``.text``; without the ``or ""`` guard the body slice would
        # TypeError and swallow the real status-code signal in a confusing
        # exception. The function should still raise RuntimeError with the
        # status code so the admin knows upstream rejected the delete.
        self.service.cache = [{"id": "prop-1"}]
        response = Mock(status_code=502, text=None)
        with patch("somewheria_app.services.properties.requests.delete", return_value=response):
            with self.assertRaises(RuntimeError) as ctx:
                self.service.delete_property("prop-1", "admin@example.com")
        self.assertIn("502", str(ctx.exception))

    def test_delete_property_clears_hidden_listing_tombstone(self):
        # Regression: an admin who deactivates (hides) a listing and then
        # deletes it upstream previously left the id in hidden_listings
        # forever. That set is materialized on every /for-rent render, and
        # if the upstream ever re-issues the same UUID the "new" listing
        # would be silently hidden from the public site.
        self.service.cache = [{"id": "prop-1"}]
        storage = Mock()
        self.service.storage = storage
        response = Mock(status_code=204, text="")
        with patch("somewheria_app.services.properties.requests.delete", return_value=response):
            self.service.delete_property("prop-1", "admin@example.com")

        storage.set_listing_hidden.assert_called_once_with("prop-1", False)

    def test_delete_property_surfaces_tombstone_clear_failure(self):
        # ``set_listing_hidden`` returns False on a storage write failure
        # (ENOSPC / EACCES / fsync error on the file backend; a
        # transaction error on the SQL backend). The upstream DELETE has
        # already committed and the in-memory cache has already been
        # rewritten by the time we reach the tombstone clear, so a
        # RuntimeError here would mislead the admin into retrying a
        # delete that did succeed. But a silently-lost tombstone-clear
        # is exactly the long-term hazard the clear exists to prevent
        # (a recycled upstream UUID silently hidden from the public
        # site), so the service must at least log + notify. Pin the
        # alert here so the behavior can't silently regress.
        self.service.cache = [{"id": "prop-1"}]
        storage = Mock()
        storage.set_listing_hidden.return_value = False
        self.service.storage = storage
        response = Mock(status_code=204, text="")
        with patch("somewheria_app.services.properties.requests.delete", return_value=response):
            self.service.delete_property("prop-1", "admin@example.com")

        # The admin alert must fire so a sustained disk-full / EACCES
        # event is visible, not silently papered over.
        self.notifications.log_and_notify_error.assert_called_once()
        subject = self.notifications.log_and_notify_error.call_args.args[0]
        self.assertIn("tombstone", subject.lower())
        # The main action (upstream DELETE) still succeeded, so
        # ``property_deleted`` must still be recorded — otherwise the
        # audit log would omit a delete that did happen.
        self.notifications.log_site_change.assert_called_once_with(
            "admin@example.com",
            "property_deleted",
            {"property_id": "prop-1"},
        )
        # And the cache must still reflect the delete.
        self.assertEqual(self.service.cache, [])

    def test_delete_property_without_storage_does_not_crash(self):
        # ``storage`` is optional on PropertyService — the cleanup call must
        # be guarded so a service configured without a storage backend still
        # deletes correctly.
        self.service.cache = [{"id": "prop-1"}]
        self.service.storage = None
        response = Mock(status_code=204, text="")
        with patch("somewheria_app.services.properties.requests.delete", return_value=response):
            self.service.delete_property("prop-1", "admin@example.com")

        self.assertEqual(self.service.cache, [])

    def test_delete_property_rejects_invalid_id_before_outbound_call(self):
        # A traversal-style id must be rejected at the boundary so a
        # malformed value can't be smuggled into the outbound DELETE URL.
        # KeyError matches the "not found" semantics the route handler maps
        # to a 404 response.
        self.service.cache = [{"id": "prop-1"}]
        with patch("somewheria_app.services.properties.requests.delete") as delete_mock:
            with self.assertRaises(KeyError):
                self.service.delete_property("../../etc/passwd", "admin@example.com")

        delete_mock.assert_not_called()
        # Cache must be untouched when validation fails.
        self.assertEqual(self.service.cache, [{"id": "prop-1"}])
        self.notifications.log_site_change.assert_not_called()

    def test_toggle_sale_updates_cache_and_status(self):
        self.service.cache = [{"id": "prop-1", "for_sale": False, "status": "Active"}]
        with patch("somewheria_app.services.properties.requests.put") as put_mock:
            self.service.toggle_sale("prop-1", "admin@example.com")

        self.assertTrue(self.service.cache[0]["for_sale"])
        self.assertEqual(self.service.cache[0]["status"], "For Sale")
        put_mock.assert_called_once()
        self.notifications.log_site_change.assert_called_once_with(
            "admin@example.com",
            "property_toggle_sale",
            {"property_id": "prop-1", "for_sale": True},
        )

    def test_toggle_sale_raises_when_property_missing(self):
        self.service.cache = []

        with self.assertRaises(KeyError):
            self.service.toggle_sale("missing", "admin@example.com")

    def _list_ids(self, payload):
        response = Mock()
        response.json.return_value = payload
        with patch("somewheria_app.services.properties.requests.get", return_value=response):
            return self.service._fetch_property_ids()

    def test_is_known_absent_false_before_any_listing(self):
        # Cold start: no listing yet, so direct-fetch fallbacks must stay on.
        self.assertFalse(self.service.is_known_absent("prop-1"))

    def test_is_known_absent_after_successful_listing(self):
        self._list_ids({"property_ids": ["prop-1", "prop-2"]})
        self.assertFalse(self.service.is_known_absent("prop-1"))
        self.assertTrue(self.service.is_known_absent("wp-login"))

    def test_is_known_absent_expires_after_trust_window(self):
        self._list_ids({"property_ids": ["prop-1"]})
        self.service._listed_ids_at -= self.service.LISTED_IDS_TRUST_SECONDS + 1
        self.assertFalse(self.service.is_known_absent("wp-login"))

    def test_is_known_absent_ignores_listing_without_property_ids_key(self):
        # An error envelope must not make every id look absent.
        self._list_ids({"message": "Internal server error"})
        self.assertFalse(self.service.is_known_absent("prop-1"))

    def test_is_known_absent_not_recorded_on_upstream_failure(self):
        with patch(
            "somewheria_app.services.properties.requests.get",
            side_effect=RuntimeError("down"),
        ):
            with self.assertRaises(Exception):
                self.service._fetch_property_ids()
        self.assertFalse(self.service.is_known_absent("prop-1"))

    def test_note_listed_id_marks_new_listing_present(self):
        self._list_ids({"property_ids": ["prop-1"]})
        self.service._note_listed_id("prop-new")
        self.assertFalse(self.service.is_known_absent("prop-new"))

    def test_fetch_live_property_name_returns_name(self):
        response = Mock()
        response.json.return_value = {"name": "Maple House"}
        with patch("somewheria_app.services.properties.requests.get", return_value=response):
            name = self.service.fetch_live_property_name("prop-1")

        self.assertEqual(name, "Maple House")

    def test_fetch_live_property_name_returns_none_on_error(self):
        with patch("somewheria_app.services.properties.requests.get", side_effect=RuntimeError("boom")):
            name = self.service.fetch_live_property_name("prop-1")

        self.assertIsNone(name)

    def test_fetch_live_property_name_returns_none_for_invalid_id(self):
        # A traversal-style id must be rejected at the boundary so the
        # outbound URL can never reach an unintended upstream path.
        with patch("somewheria_app.services.properties.requests.get") as get_mock:
            name = self.service.fetch_live_property_name("../../etc/passwd")

        self.assertIsNone(name)
        get_mock.assert_not_called()

    def test_fetch_live_property_name_returns_none_on_http_error_status(self):
        # A 404/5xx with a JSON error body must not be treated as a real
        # property name. Without raise_for_status() this would have leaked
        # through and the caller would have proceeded as if the property
        # existed.
        from requests import HTTPError

        response = Mock()
        response.raise_for_status.side_effect = HTTPError("404")
        response.json.return_value = {"name": "Should Be Ignored"}
        with patch("somewheria_app.services.properties.requests.get", return_value=response):
            name = self.service.fetch_live_property_name("prop-1")

        self.assertIsNone(name)

    def test_fetch_live_property_name_returns_none_when_name_missing(self):
        # Upstream answered 200 but the JSON has no usable name; we must
        # signal "not found" rather than fall back to a generic placeholder
        # that callers would treat as a successful lookup.
        response = Mock()
        response.json.return_value = {"address": "123 Main"}
        with patch("somewheria_app.services.properties.requests.get", return_value=response):
            name = self.service.fetch_live_property_name("prop-1")

        self.assertIsNone(name)

    def test_fetch_live_property_name_returns_none_when_payload_not_a_dict(self):
        response = Mock()
        response.json.return_value = ["unexpected", "list"]
        with patch("somewheria_app.services.properties.requests.get", return_value=response):
            name = self.service.fetch_live_property_name("prop-1")

        self.assertIsNone(name)

    def test_fetch_property_record_returns_none_on_http_error(self):
        # Upstream returns valid JSON but with a 5xx status code. Without
        # raise_for_status() the error body would be passed through as a
        # property record.
        from requests import HTTPError

        details_response = Mock()
        details_response.raise_for_status.side_effect = HTTPError("500")
        details_response.json.return_value = {"error": "boom"}

        with patch(
            "somewheria_app.services.properties.requests.get",
            return_value=details_response,
        ):
            self.assertIsNone(self.service.fetch_property_record("prop-1"))

    def test_fetch_property_record_skips_non_dict_payload(self):
        details_response = Mock()
        details_response.raise_for_status.return_value = None
        details_response.json.return_value = ["not", "a", "dict"]

        with patch(
            "somewheria_app.services.properties.requests.get",
            return_value=details_response,
        ):
            self.assertIsNone(self.service.fetch_property_record("prop-1"))

    def test_unwrap_details_prefers_record_matching_requested_id(self):
        payload = {"properties": [{"id": "other", "name": "B"}, {"id": "prop-1", "name": "A"}]}
        record = PropertyService._unwrap_details_payload(payload, "prop-1")
        self.assertEqual(record["name"], "A")

    def test_unwrap_details_falls_back_to_record_without_id(self):
        # Legacy envelopes whose records carry no id are still accepted.
        payload = {"properties": [{"name": "A"}]}
        record = PropertyService._unwrap_details_payload(payload, "prop-1")
        self.assertEqual(record, {"name": "A"})

    def test_unwrap_details_rejects_record_naming_a_different_id(self):
        # An envelope that only holds some other property's record must not
        # be returned as the requested one — normalize_property would stamp
        # the requested id onto property "other"'s details.
        payload = {"properties": [{"id": "other", "name": "B"}, "junk"]}
        self.assertIsNone(PropertyService._unwrap_details_payload(payload, "prop-1"))

    def test_unwrap_details_returns_bare_payload_unchanged(self):
        payload = {"id": "prop-1", "name": "A"}
        self.assertIs(PropertyService._unwrap_details_payload(payload, "prop-1"), payload)

    def test_fetch_property_record_skips_envelope_for_different_property(self):
        details_response = Mock()
        details_response.raise_for_status.return_value = None
        details_response.json.return_value = {
            "properties": [{"id": "prop-2", "name": "Someone else's house", "rent": 900}]
        }

        with patch(
            "somewheria_app.services.properties.requests.get",
            return_value=details_response,
        ) as get_mock:
            self.assertIsNone(self.service.fetch_property_record("prop-1"))
        # Bail before the photos / thumbnail calls for a record we won't use.
        self.assertEqual(get_mock.call_count, 1)


class NotificationServiceTestCase(unittest.TestCase):
    def setUp(self):
        self.analytics = Mock()
        self.config = SimpleNamespace(
            email_sender="sender@example.com",
            email_recipient="recipient@example.com",
            log_file=Path("application.log"),
            change_log_file=Path("site_changes.log"),
        )
        self.service = NotificationService(self.config, self.analytics)

    def test_send_email_returns_false_when_password_missing(self):
        with patch.object(self.service, "_email_password", return_value=""):
            result = self.service.send_email("Test Subject", "Hello world")

        self.assertFalse(result)

    def test_send_email_returns_true_on_success(self):
        smtp_instance = Mock()
        smtp_context = Mock()
        smtp_context.__enter__ = Mock(return_value=smtp_instance)
        smtp_context.__exit__ = Mock(return_value=None)

        with patch.object(self.service, "_email_password", return_value="app-pass"), patch(
            "somewheria_app.services.notifications.smtplib.SMTP", return_value=smtp_context
        ) as smtp_ctor:
            result = self.service.send_email("Test Subject", "Hello world")

        self.assertTrue(result)
        # The SMTP constructor MUST be called with a timeout so a slow / hung
        # Gmail relay cannot block the calling thread forever — crash-handler
        # emails run in daemon threads and would otherwise pile up.
        ctor_kwargs = smtp_ctor.call_args.kwargs
        ctor_args = smtp_ctor.call_args.args
        self.assertEqual(ctor_args[0], "smtp.gmail.com")
        self.assertEqual(ctor_args[1], 587)
        self.assertIn("timeout", ctor_kwargs)
        self.assertGreater(ctor_kwargs["timeout"], 0)
        smtp_instance.starttls.assert_called_once()
        smtp_instance.login.assert_called_once_with("sender@example.com", "app-pass")
        smtp_instance.send_message.assert_called_once()
        sent_message = smtp_instance.send_message.call_args.args[0]
        self.assertTrue(sent_message.is_multipart())
        html_part = sent_message.get_body(preferencelist=("html",))
        text_part = sent_message.get_body(preferencelist=("plain",))
        self.assertIsNotNone(html_part)
        self.assertIsNotNone(text_part)
        self.assertIn("Somewheria LLC", html_part.get_content())

    def test_send_email_returns_false_on_smtp_failure(self):
        smtp_instance = Mock()
        smtp_instance.send_message.side_effect = RuntimeError("smtp boom")
        smtp_context = Mock()
        smtp_context.__enter__ = Mock(return_value=smtp_instance)
        smtp_context.__exit__ = Mock(return_value=None)

        with patch.object(self.service, "_email_password", return_value="app-pass"), patch(
            "somewheria_app.services.notifications.smtplib.SMTP", return_value=smtp_context
        ):
            result = self.service.send_email("Test Subject", "Hello world")

        self.assertFalse(result)

    def test_send_email_sanitizes_newlines_in_subject(self):
        # ``EmailMessage`` raises ValueError when a header value carries a CR
        # or LF (its header-injection guard). Ticket titles ride into the
        # Subject verbatim, so a title with a stray newline used to turn
        # every downstream send into a swallowed failure. The sanitizer
        # collapses CR/LF/NUL to spaces so the send still goes out, and the
        # relay sees a single-line Subject.
        smtp_instance = Mock()
        smtp_context = Mock()
        smtp_context.__enter__ = Mock(return_value=smtp_instance)
        smtp_context.__exit__ = Mock(return_value=None)

        with patch.object(self.service, "_email_password", return_value="app-pass"), patch(
            "somewheria_app.services.notifications.smtplib.SMTP", return_value=smtp_context
        ):
            result = self.service.send_email(
                "New Repair Ticket: leak\r\nBcc: attacker@evil.com",
                "body",
            )

        self.assertTrue(result)
        smtp_instance.send_message.assert_called_once()
        sent_message = smtp_instance.send_message.call_args.args[0]
        subject = sent_message["Subject"]
        self.assertNotIn("\n", subject)
        self.assertNotIn("\r", subject)
        # The visible text is preserved so operators still see the title.
        self.assertIn("New Repair Ticket: leak", subject)
        self.assertIn("Bcc: attacker@evil.com", subject)

    def test_send_email_truncates_absurdly_long_subject(self):
        # A runaway subject (accidental paste, hostile POST) must not sail
        # through to the relay unbounded. Truncate at the sanitizer so both
        # the outbound header and the HTML preview stay a reasonable size.
        smtp_instance = Mock()
        smtp_context = Mock()
        smtp_context.__enter__ = Mock(return_value=smtp_instance)
        smtp_context.__exit__ = Mock(return_value=None)

        long_subject = "x" * 5000
        with patch.object(self.service, "_email_password", return_value="app-pass"), patch(
            "somewheria_app.services.notifications.smtplib.SMTP", return_value=smtp_context
        ):
            self.service.send_email(long_subject, "body")

        sent_message = smtp_instance.send_message.call_args.args[0]
        subject = sent_message["Subject"]
        # 200-char ceiling from _SUBJECT_MAX_LEN, so total <= 200.
        self.assertLessEqual(len(subject), 200)

    def test_html_email_body_formats_subject_and_lines(self):
        html_body = self.service._html_email_body(
            "Image Edited Notification",
            "The following image(s) have been edited:\nhttps://example.com/a.jpg",
        )

        self.assertIn("Image Edited Notification", html_body)
        self.assertIn("Somewheria LLC", html_body)
        self.assertIn("https://example.com/a.jpg", html_body)

    def test_log_and_notify_error_records_error_and_dispatches_async(self):
        # log_and_notify_error must NOT block the caller on SMTP delivery — a
        # slow Gmail relay would otherwise add up to SMTP_TIMEOUT_SECONDS (30 s)
        # of latency to whichever request thread triggered the error. Assert
        # the dispatch happens through send_email_async so the request-hot
        # callsites (admin_routes, auth_routes, public_routes, ticket_routes,
        # properties.upload_image) stay snappy.
        with patch.object(self.service, "send_email_async") as async_mock:
            self.service.log_and_notify_error("Save Error", "Something broke")

        self.analytics.record_error.assert_called_once()
        async_mock.assert_called_once_with("Save Error", "Something broke")

    def test_log_and_notify_error_delivery_matches_disable_background_threads(self):
        # Under DISABLE_BACKGROUND_THREADS=1 the async wrapper runs send_email
        # inline in the caller's thread. This preserves the invariant tests
        # rely on: mocking send_email is still enough to observe (or suppress)
        # error-notification email delivery.
        with patch.dict(os.environ, {"DISABLE_BACKGROUND_THREADS": "1"}), patch.object(
            self.service, "send_email"
        ) as send_email_mock:
            self.service.log_and_notify_error("Save Error", "Something broke")

        send_email_mock.assert_called_once_with("Save Error", "Something broke", to=None)

    def test_log_and_notify_error_suppresses_repeat_email_within_cooldown(self):
        # A sustained failure (Google OAuth outage, spam scan of the callback,
        # a repeatedly-failing property save) MUST NOT mail-bomb the admin
        # inbox or fan out a fresh 30s-timeout daemon thread per event. Only
        # the SMTP send is suppressed on repeats; analytics + console still
        # record every event so the incident is observable.
        with patch.object(self.service, "send_email_async") as async_mock:
            self.service.log_and_notify_error("Google OAuth Error", "invalid_grant")
            self.service.log_and_notify_error("Google OAuth Error", "invalid_grant again")
            self.service.log_and_notify_error("Google OAuth Error", "still broken")

        # Analytics + console record every event; only the email is throttled.
        self.assertEqual(self.analytics.record_error.call_count, 3)
        async_mock.assert_called_once_with("Google OAuth Error", "invalid_grant")

    def test_log_and_notify_error_different_subjects_send_independently(self):
        # Suppression is per-subject: an OAuth outage should not mask a
        # separate save-edit failure that happens moments later.
        with patch.object(self.service, "send_email_async") as async_mock:
            self.service.log_and_notify_error("Google OAuth Error", "boom")
            self.service.log_and_notify_error("Save Edit Error", "different boom")

        self.assertEqual(async_mock.call_count, 2)

    def test_log_and_notify_error_dispatches_again_after_cooldown_elapses(self):
        # Once the cooldown window passes, the next event dispatches again.
        # Advance ``time.monotonic`` past the cooldown rather than sleeping
        # so the test stays fast and deterministic.
        with patch.object(self.service, "send_email_async") as async_mock, patch(
            "somewheria_app.services.notifications.time.monotonic",
            side_effect=[0.0, 1.0, 10_000.0, 10_000.0],
        ):
            self.service.log_and_notify_error("Save Error", "first")
            self.service.log_and_notify_error("Save Error", "suppressed")
            self.service.log_and_notify_error("Save Error", "after cooldown")

        self.assertEqual(async_mock.call_count, 2)
        self.assertEqual(async_mock.call_args_list[0].args, ("Save Error", "first"))
        self.assertEqual(async_mock.call_args_list[1].args, ("Save Error", "after cooldown"))

    def test_log_and_notify_error_prunes_stale_dedup_entries(self):
        # A long-running process that trips many distinct subjects must not
        # grow the dedup map without bound — anything older than the cooldown
        # can no longer suppress a send and has no value. Prime the map with
        # a stale entry, then send a fresh event and assert the stale key
        # was evicted.
        stale_key = "Zillow Sync Failure"
        # A monotonic value in the deep past — guaranteed to be older than
        # any cooldown window we'd pick.
        self.service._error_email_last_sent[stale_key] = -10_000.0

        with patch.object(self.service, "send_email_async"):
            self.service.log_and_notify_error("Save Error", "fresh")

        self.assertNotIn(stale_key, self.service._error_email_last_sent)
        self.assertIn("Save Error", self.service._error_email_last_sent)

    def test_notify_image_edit_dispatches_async(self):
        # notify_image_edit MUST NOT block the caller on SMTP delivery — its
        # call sites (properties.upload_image + admin image_edit_notify) run
        # on the request thread and would otherwise inherit up to
        # SMTP_TIMEOUT_SECONDS (30 s) of Gmail-relay latency per upload.
        # Assert dispatch happens through send_email_async so the pattern
        # matches the other request-hot notification sites (PRs #136-#138).
        with patch.object(self.service, "send_email_async") as async_mock:
            self.service.notify_image_edit(["https://example.com/a.jpg", "https://example.com/b.jpg"])

        async_mock.assert_called_once()
        self.assertEqual(async_mock.call_args[0][0], "Image Edited Notification")
        self.assertIn("https://example.com/a.jpg", async_mock.call_args[0][1])

    def test_notify_image_edit_delivery_matches_disable_background_threads(self):
        # Under DISABLE_BACKGROUND_THREADS=1 the async wrapper runs send_email
        # inline in the caller's thread, so mocking send_email is still enough
        # to observe (or suppress) image-edit notifications — the invariant
        # that other tests (e.g. properties.upload_image) rely on.
        with patch.dict(os.environ, {"DISABLE_BACKGROUND_THREADS": "1"}), patch.object(
            self.service, "send_email"
        ) as send_email_mock:
            self.service.notify_image_edit(["https://example.com/a.jpg"])

        send_email_mock.assert_called_once()
        self.assertEqual(send_email_mock.call_args[0][0], "Image Edited Notification")
        self.assertIn("https://example.com/a.jpg", send_email_mock.call_args[0][1])

    def test_send_email_async_runs_inline_when_threads_disabled(self):
        # DISABLE_BACKGROUND_THREADS=1 forces the wrapper to run send_email in
        # the caller's thread so tests can assert against the delivery attempt
        # directly (matches ticket-email + zillow-publish dispatch pattern).
        with patch.dict(os.environ, {"DISABLE_BACKGROUND_THREADS": "1"}), patch.object(
            self.service, "send_email"
        ) as send_email_mock:
            self.service.send_email_async("Subject", "Body", to="a@b.com")

        send_email_mock.assert_called_once_with("Subject", "Body", to="a@b.com")

    def test_send_email_async_swallows_inline_failures(self):
        # A raise from send_email must NOT propagate to the caller — the
        # wrapper's whole point is fire-and-forget dispatch. Same contract as
        # TicketService._enqueue_email.
        with patch.dict(os.environ, {"DISABLE_BACKGROUND_THREADS": "1"}), patch.object(
            self.service, "send_email", side_effect=RuntimeError("boom")
        ):
            # Must not raise.
            self.service.send_email_async("Subject", "Body")

    def test_send_email_async_dispatches_to_daemon_thread(self):
        # With backgrounding enabled the wrapper must return without waiting
        # on send_email, so a slow SMTP relay can't stall the request thread.
        with patch.dict(os.environ, {}, clear=False):
            # Ensure the env hatch is OFF for this test regardless of parent.
            os.environ.pop("DISABLE_BACKGROUND_THREADS", None)
            try:
                with patch(
                    "somewheria_app.services.notifications.threading.Thread"
                ) as thread_ctor:
                    thread_instance = Mock()
                    thread_ctor.return_value = thread_instance
                    self.service.send_email_async("S", "B")
            finally:
                os.environ["DISABLE_BACKGROUND_THREADS"] = "1"

        thread_ctor.assert_called_once()
        kwargs = thread_ctor.call_args.kwargs
        self.assertTrue(kwargs.get("daemon"))
        thread_instance.start.assert_called_once()

    def test_send_email_async_swallows_thread_start_failure(self):
        # A ``RuntimeError: can't start new thread`` at the OS thread limit
        # (or a ``MemoryError`` allocating the stack) during the thread
        # bootstrap must NOT propagate — the wrapper is fire-and-forget and
        # is called from inside every error-handling catch block on the site
        # (``log_and_notify_error`` from ``save_edit`` / ``google_callback``
        # / ``upload_image`` / ``delete_listing`` / ``toggle_sale`` /
        # ``toggle_active``). A raise would double-fault into the global
        # crash handler's empty 503 and lose the clean error page the
        # caller was trying to render. Mirror ``_enqueue_email``'s
        # fire-and-forget guarantee at the enqueue site.
        os.environ.pop("DISABLE_BACKGROUND_THREADS", None)
        try:
            with patch(
                "somewheria_app.services.notifications.threading.Thread"
            ) as thread_ctor:
                thread_instance = Mock()
                thread_instance.start.side_effect = RuntimeError("can't start new thread")
                thread_ctor.return_value = thread_instance
                # Must not raise.
                self.service.send_email_async("Subject", "Body")
        finally:
            os.environ["DISABLE_BACKGROUND_THREADS"] = "1"

    def test_send_email_async_swallows_thread_construction_failure(self):
        # Mirror the above for the case where ``threading.Thread(...)``
        # itself raises (realistic: ``MemoryError`` allocating the stack).
        # The worker body's own try/except never runs, so the enqueue site
        # is the only place that can catch this.
        os.environ.pop("DISABLE_BACKGROUND_THREADS", None)
        try:
            with patch(
                "somewheria_app.services.notifications.threading.Thread",
                side_effect=RuntimeError("thread construction failed"),
            ):
                # Must not raise.
                self.service.send_email_async("Subject", "Body")
        finally:
            os.environ["DISABLE_BACKGROUND_THREADS"] = "1"

    def test_log_site_change_writes_json_line(self):
        handle = mock_open()
        with patch.object(Path, "open", handle):
            self.service.log_site_change("admin@example.com", "property_updated", {"property_id": "prop-1"})

        written = "".join(call.args[0] for call in handle().write.call_args_list)
        self.assertIn('"user": "admin@example.com"', written)
        self.assertIn('"action": "property_updated"', written)
        self.assertIn('"property_id": "prop-1"', written)

    def test_read_logs_returns_empty_list_when_log_file_missing(self):
        with patch.object(Path, "exists", return_value=False):
            entries = self.service.read_logs()

        self.assertEqual(entries, [])

    def test_read_logs_parses_pipe_and_legacy_formats(self):
        log_text = (
            "2026-03-23 18:47:42|INFO|http|GET /admin/status -> 200 in 23.55ms\n"
            "2026-03-23:WARN:Legacy warning line\n"
        )
        with patch.object(Path, "exists", return_value=True), patch.object(
            Path,
            "open",
            mock_open(read_data=log_text),
        ):
            entries = self.service.read_logs()

        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["level"], "WARNING")
        self.assertIn("Legacy warning line", entries[0]["message"])
        self.assertEqual(entries[1]["level"], "INFO")
        self.assertIn("[http] GET /admin/status -> 200", entries[1]["message"])

    def test_read_logs_parses_json_lines_with_request_id(self):
        log_text = (
            '{"timestamp": "2026-07-06T18:47:42", "level": "ERROR", '
            '"component": "http", "request_id": "a1b2c3d4", '
            '"message": "GET /for-rent -> 500"}\n'
            '{"timestamp": "2026-07-06T18:47:43", "level": "INFO", '
            '"component": "app", "request_id": "-", "message": "started"}\n'
        )
        with patch.object(Path, "exists", return_value=True), patch.object(
            Path, "open", mock_open(read_data=log_text)
        ):
            entries = self.service.read_logs()

        self.assertEqual(len(entries), 2)
        # Newest-first ordering.
        self.assertEqual(entries[1]["level"], "ERROR")
        self.assertEqual(entries[1]["request_id"], "a1b2c3d4")
        self.assertIn("[http] GET /for-rent -> 500", entries[1]["message"])
        self.assertEqual(entries[0]["request_id"], "-")

    def test_read_logs_caps_returned_entries_to_500(self):
        # A log file with more than 500 entries should still return only the
        # last 500, in newest-first order. The implementation streams the
        # file through a bounded deque so memory does not grow with the
        # number of historical lines.
        log_text = "".join(
            f"2026-03-23 18:47:{i % 60:02d}|INFO|http|line {i}\n"
            for i in range(700)
        )
        with patch.object(Path, "exists", return_value=True), patch.object(
            Path,
            "open",
            mock_open(read_data=log_text),
        ):
            entries = self.service.read_logs()

        self.assertEqual(len(entries), 500)
        # Newest entry first.
        self.assertIn("line 699", entries[0]["message"])
        # Oldest retained entry is index 200 (700 - 500).
        self.assertIn("line 200", entries[-1]["message"])

    def test_read_logs_skips_non_string_fields_in_json_rows(self):
        # A corrupted / hand-edited JSON log row where ``message`` is ``null``
        # (or a bare number) used to crash the viewer at
        # ``ansi_escape.sub("", message)`` with ``TypeError`` when
        # ``component`` was absent (the intervening f-string couldn't coerce
        # it first), taking the /logs page out via the crash handler's 503.
        # Every field should now coerce safely to a string so the row still
        # renders.
        log_text = (
            '{"timestamp": "2026-07-06T18:47:42", "level": "INFO", '
            '"request_id": "abc12345", "message": null}\n'
            '{"timestamp": "2026-07-06T18:47:43", "level": "INFO", '
            '"request_id": "def67890", "message": 42}\n'
            '{"timestamp": 123, "level": 7, "request_id": null, '
            '"message": "ok"}\n'
        )
        with patch.object(Path, "exists", return_value=True), patch.object(
            Path, "open", mock_open(read_data=log_text)
        ):
            entries = self.service.read_logs()

        self.assertEqual(len(entries), 3)
        # Newest-first ordering.
        self.assertEqual(entries[2]["message"], "")
        self.assertEqual(entries[2]["request_id"], "abc12345")
        self.assertEqual(entries[1]["message"], "42")
        self.assertEqual(entries[1]["request_id"], "def67890")
        # Non-string request_id falls back to "-"; non-string level/timestamp
        # coerce to their str() form so the row still renders.
        self.assertEqual(entries[0]["request_id"], "-")
        self.assertEqual(entries[0]["level"], "7")
        self.assertEqual(entries[0]["timestamp"], "123")
        self.assertEqual(entries[0]["message"], "ok")


class PropertyWritePathTestCase(unittest.TestCase):
    def setUp(self):
        self.notifications = Mock()
        self.config = SimpleNamespace(
            api_base_url="https://api.example.com",
            upload_dir=Path(tempfile.gettempdir()),
        )
        self.service = PropertyService(self.config, self.notifications)

    def test_property_payload_from_form_includes_sqft(self):
        form = DummyForm(values={"name": "Maple", "sqft": "1200"})

        payload = self.service.property_payload_from_form(form)

        self.assertEqual(payload["sqft"], "1200")

    def test_update_property_forwards_sqft_to_upstream(self):
        current = {
            "id": "prop-1",
            "name": "Maple",
            "address": "123 Main",
            "rent": "1000",
            "deposit": "1000",
            "sqft": "900",
            "bedrooms": "2",
            "bathrooms": "1",
            "lease_length": "12 months",
            "pets_allowed": "No",
            "blurb": "Old",
            "description": "Old description",
        }
        form = DummyForm(values={"sqft": "1500"})

        with patch.object(self.service, "get_property", return_value=current), patch(
            "somewheria_app.services.properties.requests.put"
        ) as put_mock, patch.object(self.service, "trigger_background_refresh"):
            self.service.update_property("prop-1", form, "admin@example.com")

        self.assertEqual(put_mock.call_args.kwargs["json"]["sqft"], "1500")

    def test_update_property_raises_when_upstream_rejects(self):
        current = {"id": "prop-1", "name": "Maple"}
        form = DummyForm(values={"name": "Updated"})
        response = Mock()
        response.raise_for_status.side_effect = RuntimeError("upstream 500")

        with patch.object(self.service, "get_property", return_value=current), patch(
            "somewheria_app.services.properties.requests.put",
            return_value=response,
        ), patch.object(self.service, "trigger_background_refresh") as trigger_mock:
            with self.assertRaises(RuntimeError):
                self.service.update_property("prop-1", form, "admin@example.com")

        # The upstream rejected, so we must NOT log the change or kick a refresh.
        self.notifications.log_site_change.assert_not_called()
        trigger_mock.assert_not_called()

    def test_toggle_sale_does_not_update_cache_when_upstream_fails(self):
        self.service.cache = [{"id": "prop-1", "for_sale": False, "status": "Active"}]
        response = Mock()
        response.raise_for_status.side_effect = RuntimeError("upstream 500")

        with patch(
            "somewheria_app.services.properties.requests.put",
            return_value=response,
        ):
            with self.assertRaises(RuntimeError):
                self.service.toggle_sale("prop-1", "admin@example.com")

        self.assertFalse(self.service.cache[0]["for_sale"])
        self.assertEqual(self.service.cache[0]["status"], "Active")
        self.notifications.log_site_change.assert_not_called()

    def test_safe_json_returns_default_on_http_error_status(self):
        response = Mock()
        response.raise_for_status.side_effect = RuntimeError("404")
        with patch(
            "somewheria_app.services.properties.requests.get",
            return_value=response,
        ):
            payload = self.service._safe_json("https://example.com/data", ["fallback"])

        self.assertEqual(payload, ["fallback"])

    def test_safe_json_returns_default_when_type_does_not_match(self):
        # Caller asked for a list but the API answered with an object. The
        # default must be returned so downstream iteration doesn't quietly
        # walk the dict's keys.
        response = Mock()
        response.json.return_value = {"oops": "object"}
        with patch(
            "somewheria_app.services.properties.requests.get",
            return_value=response,
        ):
            payload = self.service._safe_json(
                "https://example.com/photos", ["fallback"], expected_type=list
            )

        self.assertEqual(payload, ["fallback"])

    def test_safe_json_returns_payload_when_type_matches(self):
        response = Mock()
        response.json.return_value = ["a", "b"]
        with patch(
            "somewheria_app.services.properties.requests.get",
            return_value=response,
        ):
            payload = self.service._safe_json(
                "https://example.com/photos", [], expected_type=list
            )

        self.assertEqual(payload, ["a", "b"])

    def test_fetch_property_record_skips_invalid_property_id(self):
        # Defense in depth: even if upstream somehow returned a malformed
        # id, we must not relay it into an outbound URL.
        with patch("somewheria_app.services.properties.requests.get") as get_mock:
            result = self.service.fetch_property_record("../etc")

        self.assertIsNone(result)
        get_mock.assert_not_called()

    def test_property_id_boundary_rejects_trailing_newline(self):
        # ``^...$`` + ``.match`` accepted "prop-1\n" because ``$`` matches
        # before a trailing newline. Every outbound-URL boundary must reject
        # it before any HTTP call or filesystem write happens.
        from somewheria_app.services.properties import is_valid_property_id

        self.assertTrue(is_valid_property_id("prop-1"))
        for bad in ("prop-1\n", "prop-1\r\n", "\nprop-1", "", None, 42, "a" * 65):
            self.assertFalse(is_valid_property_id(bad), repr(bad))

        with patch("somewheria_app.services.properties.requests.get") as get_mock:
            self.assertIsNone(self.service.fetch_property_record("prop-1\n"))
            self.assertIsNone(self.service.fetch_live_property_name("prop-1\n"))
        get_mock.assert_not_called()

        with patch("somewheria_app.services.properties.requests.delete") as delete_mock:
            with self.assertRaises(KeyError):
                self.service.delete_property("prop-1\n", "admin@example.com")
        delete_mock.assert_not_called()

        uploaded = Mock()
        uploaded.filename = "photo.png"
        with self.assertRaises(UploadValidationError):
            self.service.upload_image("prop-1\n", uploaded, "http://x/", "admin@example.com")
        uploaded.stream.read.assert_not_called()

    def test_fetch_property_record_ignores_non_string_photo_urls(self):
        details_response = Mock()
        details_response.json.return_value = {"name": "House"}
        photos_response = Mock()
        # A misbehaving upstream returns a list with non-string entries.
        # Those must be skipped instead of crashing the image pipeline.
        photos_response.json.return_value = [42, None, "https://example.com/p.jpg"]
        thumb_response = Mock()
        thumb_response.json.return_value = "https://example.com/thumb.jpg"

        responses = {
            f"{self.service.config.api_base_url}/properties/prop-1/details": details_response,
            f"{self.service.config.api_base_url}/properties/prop-1/photos": photos_response,
            f"{self.service.config.api_base_url}/properties/prop-1/thumbnail": thumb_response,
        }

        def fake_get(url, *args, **kwargs):
            return responses[url]

        with patch("somewheria_app.services.properties.requests.get", side_effect=fake_get) as get_mock:
            record = self.service.fetch_property_record("prop-1")

        # Photos are kept as S3 URLs (loaded by the browser directly), not
        # downloaded/base64-encoded here — only the three metadata endpoints
        # are fetched (never the photo URLs themselves), and non-string
        # entries are dropped.
        fetched = {call.args[0] for call in get_mock.call_args_list}
        self.assertEqual(fetched, set(responses))
        self.assertIsNotNone(record)
        self.assertEqual(record["photos"], ["https://example.com/p.jpg"])


class AnalyticsPruningTestCase(unittest.TestCase):
    def test_prune_drops_buckets_outside_window(self):
        from somewheria_app.services.analytics import AnalyticsTracker

        tracker = AnalyticsTracker(analytics_days=3)
        tracker.site_visits["2024-01-01"] = 5  # well outside the 3-day window
        tracker.unique_users["2024-01-01"] = {"old@example.com"}
        tracker.logins["2024-01-01"] = 1
        tracker.errors["2024-01-01"] = 2

        # Today happens to be 2026-05-01 in this test environment but the
        # prune logic uses whatever string we pass in, so this is independent
        # of wall-clock time.
        tracker._prune_old_buckets("2030-01-10")

        self.assertNotIn("2024-01-01", tracker.site_visits)
        self.assertNotIn("2024-01-01", tracker.unique_users)
        self.assertNotIn("2024-01-01", tracker.logins)
        self.assertNotIn("2024-01-01", tracker.errors)

    def test_prune_keeps_recent_days(self):
        from somewheria_app.services.analytics import AnalyticsTracker

        tracker = AnalyticsTracker(analytics_days=7)
        tracker.site_visits["2030-01-08"] = 4  # 2 days before "today"
        tracker.site_visits["2030-01-10"] = 1  # the test "today"

        tracker._prune_old_buckets("2030-01-10")

        self.assertEqual(tracker.site_visits["2030-01-08"], 4)
        self.assertEqual(tracker.site_visits["2030-01-10"], 1)

    def test_concurrent_prune_does_not_race(self):
        """Many threads pruning simultaneously must not raise.

        Without the lock guarding ``_prune_old_buckets``, two threads can race
        such that one's list-comprehension snapshot of ``bucket.keys()`` is
        invalidated by another's ``del``, raising RuntimeError ("dictionary
        changed size during iteration") or KeyError. The fix wraps the
        read-modify-write under ``_lock``.
        """
        import sys
        import threading
        from somewheria_app.services.analytics import AnalyticsTracker

        tracker = AnalyticsTracker(analytics_days=3)
        for i in range(500):
            day = f"2024-01-{(i % 28) + 1:02d}"
            tracker.site_visits[day] = i
            tracker.unique_users[day].add(f"user-{i}@example.com")
            tracker.logins[day] = i
            tracker.errors[day] = i

        errors: list[BaseException] = []
        barrier = threading.Barrier(16)
        # Tighten the GC switch interval so threads actually contend.
        original_interval = sys.getswitchinterval()
        sys.setswitchinterval(0.00001)

        def worker():
            try:
                barrier.wait()
                with tracker._lock:
                    tracker._prune_old_buckets("2030-01-10")
            except BaseException as exc:  # noqa: BLE001 - test must surface any
                errors.append(exc)

        try:
            threads = [threading.Thread(target=worker) for _ in range(16)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            sys.setswitchinterval(original_interval)

        self.assertEqual(errors, [])
        # All historical buckets should be gone; the dict-level dispatch must
        # have completed cleanly across every thread.
        self.assertEqual(len(tracker.site_visits), 0)
        self.assertEqual(len(tracker.unique_users), 0)
        self.assertEqual(len(tracker.logins), 0)
        self.assertEqual(len(tracker.errors), 0)


class DashboardDataDayBoundaryTestCase(unittest.TestCase):
    """`dashboard_data` reads the current date once. The old code called
    ``date.today()`` for ``today`` and then again inside the ``days`` list
    comprehension; a request that happened to straddle midnight between those
    two reads had ``metrics["site_visits"]`` bucketed under yesterday while
    the chart's rightmost day labeled today, so the same request rendered
    inconsistent numbers for the metric card and the chart."""

    def test_today_matches_last_day_across_midnight(self):
        import somewheria_app.services.analytics as analytics_module
        from somewheria_app.services.analytics import AnalyticsTracker

        real_datetime_module = analytics_module.datetime
        # Advance the "clock" by one day on the second read. Under the old
        # implementation the metrics bucket read the day-1 value while the
        # chart's rightmost label was day-2 — visibly inconsistent.
        returned = [
            real_datetime_module.date(2026, 7, 4),
            real_datetime_module.date(2026, 7, 5),
        ]

        class _AdvancingDate(real_datetime_module.date):
            @classmethod
            def today(cls):
                return returned.pop(0) if returned else real_datetime_module.date(2026, 7, 5)

        tracker = AnalyticsTracker(analytics_days=3)
        # Seed both possible "today" buckets so we can prove which one won.
        tracker.site_visits["2026-07-04"] = 42
        tracker.site_visits["2026-07-05"] = 7

        fake_module = SimpleNamespace(
            date=_AdvancingDate,
            datetime=real_datetime_module.datetime,
            timedelta=real_datetime_module.timedelta,
            timezone=real_datetime_module.timezone,
        )
        with patch.object(analytics_module, "datetime", fake_module):
            metrics, chart_data = tracker.dashboard_data(property_count=0)

        # ``today`` was read exactly once — so ``days[-1]`` and the bucket the
        # ``site_visits`` metric read from must agree. Without the fix the
        # metric would be 7 (from the second ``date.today()`` call) while the
        # chart's last label would still read "2026-07-04" — or vice versa.
        self.assertEqual(chart_data["days"][-1], "2026-07-04")
        self.assertEqual(metrics["site_visits"], 42)


class RecentListingActivityTestCase(unittest.TestCase):
    """`recent_listing_activity` buckets entries by the UTC ``YYYY-MM`` prefix
    of the change-log timestamp (`utcnow_iso()` writes Z-suffixed UTC). Labels
    must also come from UTC so a fresh entry logged just after the UTC month
    rolls over still lands in the current-window buckets when the server's
    local calendar hasn't rolled yet — otherwise the current month's data is
    silently dropped from the admin chart."""

    def _tracker(self, tmpdir: Path):
        from somewheria_app.services.analytics import AnalyticsTracker

        change_log = tmpdir / "site_changes.log"
        config = SimpleNamespace(change_log_file=change_log)
        return AnalyticsTracker(analytics_days=7, config=config), change_log

    def test_labels_use_utc_not_local_time(self):
        # Simulate a server whose local calendar reads 2026-06-30 while
        # UTC has already rolled over to 2026-07-01. Under the old code,
        # ``date.today()`` returned the local date, labels ended at
        # "2026-06", and any entry timestamped with the current UTC month
        # ("2026-07-...Z") fell outside the label set and was silently
        # dropped from the admin chart.
        import somewheria_app.services.analytics as analytics_module

        real_datetime_module = analytics_module.datetime

        class _FrozenDate(real_datetime_module.date):
            @classmethod
            def today(cls):
                # Local calendar still reads the previous UTC month.
                return real_datetime_module.date(2026, 6, 30)

        class _FrozenDatetime(real_datetime_module.datetime):
            @classmethod
            def now(cls, tz=None):
                # UTC has already rolled over to the next month.
                return real_datetime_module.datetime(
                    2026, 7, 1, 6, 30, 0,
                    tzinfo=tz or real_datetime_module.timezone.utc,
                )

        with tempfile.TemporaryDirectory() as td:
            tracker, change_log = self._tracker(Path(td))
            change_log.write_text(
                '{"timestamp": "2026-07-01T06:31:00Z", "action": "property_created", "extra": {}}\n'
                '{"timestamp": "2026-06-30T23:59:00Z", "action": "property_created", "extra": {}}\n',
                encoding="utf-8",
            )

            fake_module = SimpleNamespace(
                date=_FrozenDate,
                datetime=_FrozenDatetime,
                timedelta=real_datetime_module.timedelta,
                timezone=real_datetime_module.timezone,
            )
            with patch.object(analytics_module, "datetime", fake_module):
                result = tracker.recent_listing_activity(months=3)

        # Current-window labels must include the current UTC month.
        self.assertIn("2026-07", result["months"])
        self.assertIn("2026-06", result["months"])
        # And the UTC-July entry must be counted, not silently dropped.
        july_idx = result["months"].index("2026-07")
        june_idx = result["months"].index("2026-06")
        self.assertEqual(result["created"][july_idx], 1)
        self.assertEqual(result["created"][june_idx], 1)

    def test_survives_non_dict_json_lines_in_change_log(self):
        # A row that parses as valid JSON but is not a dict (a bare number,
        # string, list, or ``null``) used to crash the whole function with
        # AttributeError on ``entry.get("action")`` — which the admin
        # dashboard call site then served as a 503. The writer only ever
        # emits dict rows, so this can only happen via a corrupted / hand-
        # edited / externally-appended log, but a single bad line must not
        # take out /admin/dashboard for everyone.
        import json as _json

        with tempfile.TemporaryDirectory() as td:
            tracker, change_log = self._tracker(Path(td))
            today_iso = (
                datetime.datetime.now(datetime.timezone.utc)
                .date()
                .isoformat()
            )
            rows = [
                "42",
                '"just a string"',
                "null",
                "[1, 2, 3]",
                # A dict with a non-string timestamp shouldn't crash either.
                _json.dumps({"timestamp": 12345, "action": "property_created"}),
                _json.dumps(
                    {
                        "timestamp": f"{today_iso}T00:00:00Z",
                        "action": "property_created",
                        "extra": {},
                    }
                ),
            ]
            change_log.write_text("\n".join(rows) + "\n", encoding="utf-8")
            result = tracker.recent_listing_activity(months=1)
        # The one valid ``property_created`` row still lands in this month's
        # bucket; the malformed rows are silently skipped rather than crashing.
        self.assertEqual(sum(result["created"]), 1)
        self.assertEqual(sum(result["deleted"]), 0)


class RateLimiterTestCase(unittest.TestCase):
    def _make_limiter(self):
        from somewheria_app.services.security import _RateLimiter

        return _RateLimiter()

    def test_check_allows_until_limit_then_blocks_within_window(self):
        limiter = self._make_limiter()

        self.assertTrue(limiter.check("k", limit=2, window_seconds=60))
        self.assertTrue(limiter.check("k", limit=2, window_seconds=60))
        self.assertFalse(limiter.check("k", limit=2, window_seconds=60))

    def test_unseen_key_lookup_does_not_create_entry(self):
        limiter = self._make_limiter()

        # Reading the internal map must not auto-create empty buckets — the
        # earlier ``defaultdict(deque)`` implementation leaked one entry per
        # unique (endpoint, IP) pair seen.
        self.assertEqual(len(limiter._hits), 0)
        _ = limiter._hits.get("never-seen")
        self.assertEqual(len(limiter._hits), 0)

    def test_blocked_request_does_not_extend_bucket(self):
        limiter = self._make_limiter()

        self.assertTrue(limiter.check("k", limit=1, window_seconds=60))
        self.assertFalse(limiter.check("k", limit=1, window_seconds=60))

        # A blocked check must not append a new timestamp; otherwise a flood
        # of denied requests would keep extending the window indefinitely.
        self.assertEqual(len(limiter._hits["k"]), 1)

    def test_sweep_drops_stale_keys_only(self):
        limiter = self._make_limiter()
        limiter.check("active", limit=5, window_seconds=60)
        limiter.check("stale", limit=5, window_seconds=60)

        # Backdate the "stale" key's only timestamp past the TTL.
        limiter._hits["stale"][-1] = (
            limiter._hits["active"][-1] - limiter._STALE_KEY_TTL_SECONDS - 10
        )

        with limiter._lock:
            limiter._sweep_stale_keys(limiter._hits["active"][-1])

        self.assertIn("active", limiter._hits)
        self.assertNotIn("stale", limiter._hits)

    def test_sweep_runs_periodically_during_check(self):
        limiter = self._make_limiter()
        old = time.monotonic() - limiter._STALE_KEY_TTL_SECONDS - 100
        limiter._hits["stale"] = deque([old])

        # Drive enough check() calls on a *different* key to trigger one
        # full sweep cycle without refreshing the stale bucket.
        for _ in range(limiter._SWEEP_INTERVAL_CALLS):
            limiter.check("active", limit=10**9, window_seconds=60)

        self.assertNotIn("stale", limiter._hits)
        self.assertIn("active", limiter._hits)


class ClientIpResolutionTestCase(unittest.TestCase):
    """`_client_ip` keys the rate limiter. If it honors a client-supplied
    ``X-Forwarded-For`` without a trusted-proxy guard, an attacker can rotate
    the header per request to gain a fresh bucket and bypass throttles."""

    def _build_app(self, trusted_proxy_count=0):
        from flask import Flask
        from werkzeug.middleware.proxy_fix import ProxyFix

        app = Flask(__name__)
        app.secret_key = "test"
        if trusted_proxy_count > 0:
            app.wsgi_app = ProxyFix(
                app.wsgi_app,
                x_for=trusted_proxy_count,
                x_proto=trusted_proxy_count,
                x_host=trusted_proxy_count,
            )
        return app

    def _resolve(self, app, environ_overrides=None, headers=None):
        from somewheria_app.services.security import _client_ip

        overrides = {"REMOTE_ADDR": "10.0.0.1"}
        if environ_overrides:
            overrides.update(environ_overrides)
        with app.test_request_context(
            "/", environ_overrides=overrides, headers=headers or {}
        ):
            return _client_ip()

    def test_default_ignores_x_forwarded_for(self):
        app = self._build_app(trusted_proxy_count=0)
        ip = self._resolve(
            app,
            headers={"X-Forwarded-For": "1.2.3.4, 5.6.7.8"},
        )
        # Header is attacker-controlled when no proxy is declared; we
        # MUST fall back to the actual TCP peer.
        self.assertEqual(ip, "10.0.0.1")

    def test_default_uses_remote_addr_when_no_header(self):
        app = self._build_app(trusted_proxy_count=0)
        ip = self._resolve(app)
        self.assertEqual(ip, "10.0.0.1")

    def test_default_handles_missing_remote_addr(self):
        app = self._build_app(trusted_proxy_count=0)
        ip = self._resolve(app, environ_overrides={"REMOTE_ADDR": None})
        # Werkzeug stores None as missing; _client_ip falls back to the
        # explicit sentinel so the bucket key is never empty.
        self.assertEqual(ip, "0.0.0.0")

    def test_default_does_not_let_spoofed_header_split_buckets(self):
        app = self._build_app(trusted_proxy_count=0)
        first = self._resolve(app, headers={"X-Forwarded-For": "1.1.1.1"})
        second = self._resolve(app, headers={"X-Forwarded-For": "2.2.2.2"})
        # An attacker rotating XFF from a single TCP peer must hit the
        # same limiter bucket — otherwise the rate limit is bypassable.
        self.assertEqual(first, second)
        self.assertEqual(first, "10.0.0.1")

    def _resolve_via_wsgi(self, app, headers=None, remote_addr="10.0.0.99"):
        # ProxyFix runs at WSGI middleware layer, so test_request_context
        # bypasses it. Drive the test client instead — it executes the
        # full middleware chain before the view runs.
        from somewheria_app.services.security import _client_ip

        captured = {}

        @app.route("/__client_ip__")
        def _capture():
            captured["ip"] = _client_ip()
            return "ok"

        client = app.test_client()
        client.get(
            "/__client_ip__",
            headers=headers or {},
            environ_overrides={"REMOTE_ADDR": remote_addr},
        )
        return captured["ip"]

    def test_with_trusted_proxy_extracts_real_client_from_xff(self):
        # Operator declared ONE trusted proxy in front of the app.
        # ProxyFix strips the rightmost hop and exposes the original
        # client IP as remote_addr; _client_ip should surface that.
        app = self._build_app(trusted_proxy_count=1)
        ip = self._resolve_via_wsgi(
            app,
            headers={"X-Forwarded-For": "203.0.113.5"},
        )
        self.assertEqual(ip, "203.0.113.5")

    def test_with_trusted_proxy_falls_back_when_header_missing(self):
        app = self._build_app(trusted_proxy_count=1)
        ip = self._resolve_via_wsgi(app)
        # No header means we still see the proxy IP — not great, but the
        # expected behavior; the operator's job is to ensure the proxy
        # always sets X-Forwarded-For.
        self.assertEqual(ip, "10.0.0.99")


class TrustedProxyConfigTestCase(unittest.TestCase):
    """``TRUSTED_PROXY_COUNT`` parsing must fail closed: any non-numeric or
    negative value reverts to 0 (ignore X-Forwarded-For) rather than
    enabling proxy trust with an undefined hop count."""

    def _load_count(self, raw):
        import os
        from importlib import reload

        import somewheria_app.config as cfg

        previous = os.environ.get("TRUSTED_PROXY_COUNT")
        if raw is None:
            os.environ.pop("TRUSTED_PROXY_COUNT", None)
        else:
            os.environ["TRUSTED_PROXY_COUNT"] = raw
        try:
            reload(cfg)
            return cfg.AppConfig().trusted_proxy_count
        finally:
            if previous is None:
                os.environ.pop("TRUSTED_PROXY_COUNT", None)
            else:
                os.environ["TRUSTED_PROXY_COUNT"] = previous
            reload(cfg)

    def test_unset_defaults_to_zero(self):
        self.assertEqual(self._load_count(None), 0)

    def test_blank_defaults_to_zero(self):
        self.assertEqual(self._load_count("   "), 0)

    def test_non_numeric_defaults_to_zero(self):
        self.assertEqual(self._load_count("nginx"), 0)

    def test_negative_defaults_to_zero(self):
        self.assertEqual(self._load_count("-1"), 0)

    def test_valid_integer_parses(self):
        self.assertEqual(self._load_count("2"), 2)


class CacheRefreshIntervalConfigTestCase(unittest.TestCase):
    """``CACHE_REFRESH_INTERVAL`` must tolerate malformed env values the same
    way ``TRUSTED_PROXY_COUNT`` does: the app has to boot even when an
    operator typos the number, rather than raising ValueError inside the
    dataclass ``default_factory`` and crashing at startup."""

    def _load_interval(self, raw):
        import os
        from importlib import reload

        import somewheria_app.config as cfg

        previous = os.environ.get("CACHE_REFRESH_INTERVAL")
        if raw is None:
            os.environ.pop("CACHE_REFRESH_INTERVAL", None)
        else:
            os.environ["CACHE_REFRESH_INTERVAL"] = raw
        try:
            reload(cfg)
            return cfg.AppConfig().cache_refresh_interval
        finally:
            if previous is None:
                os.environ.pop("CACHE_REFRESH_INTERVAL", None)
            else:
                os.environ["CACHE_REFRESH_INTERVAL"] = previous
            reload(cfg)

    def test_unset_defaults_to_sixty(self):
        self.assertEqual(self._load_interval(None), 60)

    def test_blank_defaults_to_sixty(self):
        self.assertEqual(self._load_interval("   "), 60)

    def test_non_numeric_defaults_to_sixty(self):
        # Before the fix, ``int("sixty")`` raised ValueError inside the
        # dataclass default_factory and prevented ``create_app()`` from
        # succeeding — the whole process failed to boot on a mistyped env.
        self.assertEqual(self._load_interval("sixty"), 60)

    def test_negative_defaults_to_sixty(self):
        # ``_int_env`` treats negatives as invalid so the polling loop
        # (and admin status card) never see a nonsense window.
        self.assertEqual(self._load_interval("-5"), 60)

    def test_valid_integer_parses(self):
        self.assertEqual(self._load_interval("120"), 120)


class SecretKeyConfigTestCase(unittest.TestCase):
    """``SECRET_KEY`` must fall back to a random per-process key whenever the
    env var is missing OR blank. ``os.getenv("SECRET_KEY", default)`` alone
    only returns the default when the variable is UNSET — a ``SECRET_KEY=``
    line in .env (or an ``export SECRET_KEY=``) leaves it set to ``""``,
    which Flask would then accept and use to HMAC-sign session cookies with
    no key material. Fail closed at construction so an empty configuration
    can never silently produce insecure sessions.
    """

    def _load_secret_key(self, raw):
        import os
        from importlib import reload

        import somewheria_app.config as cfg

        previous = os.environ.get("SECRET_KEY")
        if raw is None:
            os.environ.pop("SECRET_KEY", None)
        else:
            os.environ["SECRET_KEY"] = raw
        try:
            reload(cfg)
            return cfg.AppConfig().secret_key
        finally:
            if previous is None:
                os.environ.pop("SECRET_KEY", None)
            else:
                os.environ["SECRET_KEY"] = previous
            reload(cfg)

    def test_unset_generates_random_key(self):
        key = self._load_secret_key(None)
        self.assertIsInstance(key, str)
        # ``secrets.token_hex(32)`` returns 64 hex chars.
        self.assertEqual(len(key), 64)

    def test_empty_string_generates_random_key(self):
        # The critical case: ``SECRET_KEY=`` in .env sets the var to "",
        # which ``os.getenv("SECRET_KEY", default)`` would return as-is.
        # A random fallback is used instead so Flask never signs sessions
        # with an empty HMAC key.
        key = self._load_secret_key("")
        self.assertIsInstance(key, str)
        self.assertNotEqual(key, "")
        self.assertEqual(len(key), 64)

    def test_blank_string_generates_random_key(self):
        # An operator setting ``SECRET_KEY=   `` (whitespace) is either a
        # typo or a placeholder; treat it the same as unset.
        key = self._load_secret_key("   ")
        self.assertIsInstance(key, str)
        self.assertNotEqual(key.strip(), "")
        self.assertEqual(len(key), 64)

    def test_configured_value_is_used_verbatim(self):
        key = self._load_secret_key("my-configured-secret-key")
        self.assertEqual(key, "my-configured-secret-key")

    def test_random_fallback_differs_per_process(self):
        # Each construction with no ``SECRET_KEY`` set gets a fresh random
        # value — leaving the fallback deterministic across processes would
        # defeat the whole point of the guard.
        first = self._load_secret_key(None)
        second = self._load_secret_key(None)
        self.assertNotEqual(first, second)


class CsrfTokenExtractionTestCase(unittest.TestCase):
    """``_extract_submitted_token`` must always return a string so the
    ``secrets.compare_digest`` check in ``_csrf_before_request`` can never
    raise TypeError on a malformed body — that would surface as a 500 instead
    of the intended 400."""

    def _build_app(self):
        from flask import Flask

        app = Flask(__name__)
        app.secret_key = "test"
        return app

    def _extract(self, app, **request_kwargs):
        from somewheria_app.services.security import _extract_submitted_token

        with app.test_request_context(**request_kwargs):
            return _extract_submitted_token()

    def test_returns_string_for_header(self):
        app = self._build_app()
        token = self._extract(app, method="POST", headers={"X-CSRF-Token": "abc"})
        self.assertEqual(token, "abc")

    def test_returns_empty_when_nothing_submitted(self):
        app = self._build_app()
        self.assertEqual(self._extract(app, method="POST"), "")

    def test_coerces_non_string_json_token_to_empty(self):
        app = self._build_app()
        # JSON body where _csrf_token is a list — passing this to
        # secrets.compare_digest would raise TypeError. The extractor must
        # treat it as missing instead.
        for bogus in ([1, 2, 3], {"nested": "x"}, 42, None):
            token = self._extract(
                app,
                method="POST",
                json={"_csrf_token": bogus},
            )
            self.assertEqual(token, "", f"non-string token {bogus!r} should coerce to ''")
            self.assertIsInstance(token, str)

    def test_accepts_string_json_token(self):
        app = self._build_app()
        token = self._extract(
            app,
            method="POST",
            json={"_csrf_token": "json-token"},
        )
        self.assertEqual(token, "json-token")


class CsrfBeforeRequestSessionShapeTestCase(unittest.TestCase):
    """``_csrf_before_request`` must tolerate a non-string stored
    ``_csrf_token`` without 500'ing.

    ``_get_or_create_csrf_token`` only ever writes a string, so in normal
    operation ``session[CSRF_SESSION_KEY]`` IS a string. But a legacy
    session issued by a different build — or a hand-written test harness
    that bypassed the writer — can carry a truthy non-string value under
    this key. ``not expected`` only catches falsy shapes; a truthy
    non-string sails past it and ``secrets.compare_digest`` then raises
    TypeError, propagating through this ``before_request`` hook into the
    global crash handler's empty 503. The guard must fall through to the
    clean "CSRF token missing or invalid" 400 instead.
    """

    def _build_app(self):
        from flask import Flask

        from somewheria_app.services.security import _csrf_before_request

        app = Flask(__name__)
        app.secret_key = "test"
        app.before_request(_csrf_before_request)

        @app.post("/sink")
        def _sink():  # pragma: no cover - never reached while CSRF rejects
            return "ok"

        return app

    def test_non_string_session_token_rejected_cleanly(self):
        # Every one of these would raise TypeError inside
        # ``secrets.compare_digest`` without the isinstance guard, taking
        # the request down the empty-503 crash path. With the guard, the
        # request should get a 400 "CSRF token missing or invalid." the
        # same way a missing-token request would.
        for bogus in (42, 3.14, True, ["a", "b"], {"nested": "x"}, b"bytes"):
            app = self._build_app()
            client = app.test_client()
            with client.session_transaction() as sess:
                sess["_csrf_token"] = bogus
            response = client.post(
                "/sink",
                headers={"X-CSRF-Token": "irrelevant-submitted-value"},
            )
            self.assertEqual(
                response.status_code, 400,
                f"non-string session token {bogus!r} should 400, got {response.status_code}",
            )

    def test_string_session_token_still_accepted(self):
        # Regression guard: the isinstance coercion must not break the
        # normal happy path where the stored value IS a string and matches
        # the submitted one.
        app = self._build_app()
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["_csrf_token"] = "valid-stored-token"
        response = client.post(
            "/sink",
            headers={"X-CSRF-Token": "valid-stored-token"},
        )
        self.assertEqual(response.status_code, 200)

    def test_non_ascii_submitted_token_rejected_cleanly(self):
        # ``secrets.compare_digest`` on two ``str`` arguments raises
        # ``TypeError: comparing strings with non-ASCII characters is not
        # supported`` when either operand contains a non-ASCII codepoint.
        # The stored CSRF token is always ASCII (``secrets.token_urlsafe``),
        # but ``submitted`` comes from a client-controlled header/form/JSON
        # value — and Flask lets a non-ASCII value flow past the
        # ``isinstance(str)`` check in ``_extract_submitted_token`` just fine.
        # Without a bytes-based comparison the TypeError propagates out of
        # ``_csrf_before_request`` and 500s every mutating request a
        # malformed client makes; the fix compares bytes and falls through
        # to the clean 400 instead.
        for bogus in (
            "ñó-not-ascii",
            "привет",
            "Ã±bc",
            "token-\x80-latin1",
        ):
            app = self._build_app()
            client = app.test_client()
            with client.session_transaction() as sess:
                sess["_csrf_token"] = "valid-stored-token"
            response = client.post("/sink", headers={"X-CSRF-Token": bogus})
            self.assertEqual(
                response.status_code, 400,
                f"non-ASCII submitted token {bogus!r} should 400, got {response.status_code}",
            )

    def test_non_ascii_submitted_token_in_form_rejected_cleanly(self):
        # Same guard, exercised via the form-field extractor path. A form
        # POST with a non-ASCII ``_csrf_token`` field was the second way
        # an attacker could trip the ``compare_digest`` TypeError on a
        # mutating request.
        app = self._build_app()
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["_csrf_token"] = "valid-stored-token"
        response = client.post(
            "/sink",
            data={"_csrf_token": "ñó-not-ascii"},
        )
        self.assertEqual(response.status_code, 400)

    def test_non_ascii_submitted_token_in_json_rejected_cleanly(self):
        # Same guard, exercised via the JSON body extractor path. A JSON
        # POST with a non-ASCII ``_csrf_token`` value was the third way
        # an attacker could trip the ``compare_digest`` TypeError.
        app = self._build_app()
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["_csrf_token"] = "valid-stored-token"
        response = client.post(
            "/sink",
            json={"_csrf_token": "ñó-not-ascii"},
        )
        self.assertEqual(response.status_code, 400)


class TourUrlSanitizationTestCase(unittest.TestCase):
    def test_blank_property_includes_tour_url(self):
        from somewheria_app.services.properties import BLANK_PROPERTY

        self.assertIn("tour_url", BLANK_PROPERTY)
        self.assertEqual(BLANK_PROPERTY["tour_url"], "")

    def test_sanitize_accepts_https_url(self):
        from somewheria_app.services.properties import sanitize_tour_url

        self.assertEqual(
            sanitize_tour_url("https://my.matterport.com/show/?m=abc"),
            "https://my.matterport.com/show/?m=abc",
        )

    def test_sanitize_rejects_javascript_scheme(self):
        from somewheria_app.services.properties import sanitize_tour_url

        for hostile in (
            "javascript:alert(1)",
            "JavaScript:alert(1)",
            "  javascript:alert(1)  ",
            "data:text/html,<script>alert(1)</script>",
            "vbscript:msgbox(1)",
            "file:///etc/passwd",
            "",
            "   ",
            "not a url",
            "/relative/path",
            None,
            123,
        ):
            self.assertEqual(sanitize_tour_url(hostile), "")

    def test_sanitize_rejects_userinfo_in_authority(self):
        from somewheria_app.services.properties import sanitize_tour_url

        for hostile in (
            "https://user:pass@evil.com/show",
            "https://user@evil.com/show",
            "http://admin:hunter2@matterport.com/show",
        ):
            self.assertEqual(sanitize_tour_url(hostile), "")

    def test_sanitize_rejects_control_characters(self):
        from somewheria_app.services.properties import sanitize_tour_url

        for hostile in (
            "https://example.com\n/show",
            "https://example.com\r\n/show",
            "https://example.com\t/show",
            "https://example.com\x00.evil.com/show",
            "https://example.com\x1f/show",
            "https://example.com\x7f/show",
        ):
            self.assertEqual(sanitize_tour_url(hostile), "")

    def test_sanitize_rejects_backslashes(self):
        from somewheria_app.services.properties import sanitize_tour_url

        for hostile in (
            "https://evil.com\\@target.com/show",
            "https://example.com/\\evil/show",
            "https:\\\\example.com/show",
        ):
            self.assertEqual(sanitize_tour_url(hostile), "")

    def test_property_payload_from_form_includes_sanitized_tour_url(self):
        notifications = Mock()
        config = SimpleNamespace(
            api_base_url="https://api.example.com",
            upload_dir=Path(tempfile.gettempdir()),
        )
        service = PropertyService(config, notifications)
        form = DummyForm(values={"tour_url": "https://kuula.co/share/abc"})

        payload = service.property_payload_from_form(form)

        self.assertEqual(payload["tour_url"], "https://kuula.co/share/abc")

    def test_property_payload_drops_javascript_tour_url(self):
        notifications = Mock()
        config = SimpleNamespace(
            api_base_url="https://api.example.com",
            upload_dir=Path(tempfile.gettempdir()),
        )
        service = PropertyService(config, notifications)
        form = DummyForm(values={"tour_url": "javascript:alert(1)"})

        payload = service.property_payload_from_form(form)

        self.assertEqual(payload["tour_url"], "")

    def test_update_property_forwards_sanitized_tour_url_to_upstream(self):
        notifications = Mock()
        config = SimpleNamespace(
            api_base_url="https://api.example.com",
            upload_dir=Path(tempfile.gettempdir()),
        )
        service = PropertyService(config, notifications)
        current = {"id": "prop-1", "name": "Maple", "tour_url": ""}
        form = DummyForm(values={"tour_url": "https://my.matterport.com/show/?m=xyz"})

        with patch.object(service, "get_property", return_value=current), patch(
            "somewheria_app.services.properties.requests.put"
        ) as put_mock, patch.object(service, "trigger_background_refresh"):
            service.update_property("prop-1", form, "admin@example.com")

        self.assertEqual(
            put_mock.call_args.kwargs["json"]["tour_url"],
            "https://my.matterport.com/show/?m=xyz",
        )

    def test_update_property_drops_hostile_tour_url(self):
        notifications = Mock()
        config = SimpleNamespace(
            api_base_url="https://api.example.com",
            upload_dir=Path(tempfile.gettempdir()),
        )
        service = PropertyService(config, notifications)
        current = {"id": "prop-1", "name": "Maple", "tour_url": ""}
        form = DummyForm(values={"tour_url": "javascript:alert(1)"})

        with patch.object(service, "get_property", return_value=current), patch(
            "somewheria_app.services.properties.requests.put"
        ) as put_mock, patch.object(service, "trigger_background_refresh"):
            service.update_property("prop-1", form, "admin@example.com")

        self.assertEqual(put_mock.call_args.kwargs["json"]["tour_url"], "")


class ZillowPublisherTestCase(unittest.TestCase):
    def setUp(self):
        from somewheria_app.services.zillow import ZillowPublisher

        self.notifications = Mock()
        self.config = SimpleNamespace()
        # Wipe any inherited env so the unconfigured cases are deterministic.
        self._env_patch = patch.dict(
            "os.environ",
            {"ZILLOW_API_BASE_URL": "", "ZILLOW_API_TOKEN": "", "ZILLOW_FEED_KEY": ""},
            clear=False,
        )
        self._env_patch.start()
        self.publisher = ZillowPublisher(self.config, self.notifications)

    def tearDown(self):
        self._env_patch.stop()

    def test_publish_create_without_credentials_logs_and_returns(self):
        # No env vars set: every method must return without raising and
        # without spawning a worker.
        self.publisher.publish_create({"id": "prop-1"})
        self.publisher.publish_update({"id": "prop-1"})
        self.publisher.publish_delete("prop-1")
        self.publisher.publish_for_sale_toggle("prop-1", True)
        self.assertFalse(self.publisher.credentials_configured())
        self.assertEqual(self.publisher.success_count, 0)
        self.assertEqual(self.publisher.failure_count, 0)
        self.notifications.log_and_notify_error.assert_not_called()

    def test_property_service_mutations_succeed_without_zillow_env(self):
        # End-to-end assertion: with no Zillow env vars, every PropertyService
        # mutation still completes successfully and the publisher records no
        # failures (publishes are skipped at the boundary).
        from somewheria_app.services.zillow import ZillowPublisher

        zillow = ZillowPublisher(SimpleNamespace(), Mock())
        config = SimpleNamespace(
            api_base_url="https://api.example.com",
            upload_dir=Path(tempfile.gettempdir()),
        )
        service = PropertyService(config, Mock(), zillow=zillow)
        service.cache = [{"id": "prop-1", "for_sale": False, "status": "Active"}]

        with patch("somewheria_app.services.properties.requests.delete", return_value=Mock(status_code=204, text="")):
            service.delete_property("prop-1", "admin@example.com")
        service.cache = [{"id": "prop-2", "for_sale": False, "status": "Active"}]
        with patch("somewheria_app.services.properties.requests.put", return_value=Mock(status_code=200)):
            service.toggle_sale("prop-2", "admin@example.com")

        self.assertEqual(zillow.failure_count, 0)
        self.assertEqual(zillow.success_count, 0)

    def test_perform_publish_logs_when_configured(self):
        with patch.dict(
            "os.environ",
            {
                "ZILLOW_API_BASE_URL": "https://zillow.example.com",
                "ZILLOW_API_TOKEN": "token",
                "ZILLOW_FEED_KEY": "feed",
            },
        ):
            self.assertTrue(self.publisher.credentials_configured())
            # Direct call (not via the worker) avoids thread-timing flakes.
            self.publisher._perform_publish("create", "prop-1", {})
            self.publisher._record_success("create", "prop-1")
        self.assertEqual(self.publisher.success_count, 1)

    def test_retry_worker_notifies_after_max_attempts(self):
        # Force _perform_publish to fail and verify the admin alert fires
        # exactly once after MAX_ATTEMPTS attempts. Backoff is patched out so
        # the test doesn't actually wait 1+4+16 seconds.
        with patch.dict(
            "os.environ",
            {
                "ZILLOW_API_BASE_URL": "https://zillow.example.com",
                "ZILLOW_API_TOKEN": "token",
                "ZILLOW_FEED_KEY": "feed",
            },
        ), patch.object(self.publisher, "_perform_publish", side_effect=RuntimeError("nope")) as perform, patch(
            "somewheria_app.services.zillow.time.sleep", return_value=None
        ) as sleep_mock:
            self.publisher._retry_worker("create", "prop-1", {})
        self.assertEqual(self.publisher.failure_count, 1)
        self.notifications.log_and_notify_error.assert_called_once()
        # Four attempts (initial + one per backoff) and three waits that
        # consume the full ``_RETRY_BACKOFF_SECONDS`` schedule in order.
        # The pre-fix shape capped at three attempts with two waits and
        # left the 16s backoff as dead code, so the real retry window was
        # 1+4=5s rather than the advertised 1+4+16=21s.
        from somewheria_app.services.zillow import (
            _MAX_ATTEMPTS,
            _RETRY_BACKOFF_SECONDS,
        )

        self.assertEqual(perform.call_count, _MAX_ATTEMPTS)
        self.assertEqual(_MAX_ATTEMPTS, len(_RETRY_BACKOFF_SECONDS) + 1)
        self.assertEqual(
            [call.args[0] for call in sleep_mock.call_args_list],
            list(_RETRY_BACKOFF_SECONDS),
        )

    def test_status_snapshot_shape(self):
        snapshot = self.publisher.status_snapshot()
        self.assertIn("configured", snapshot)
        self.assertIn("success_count", snapshot)
        self.assertIn("failure_count", snapshot)
        self.assertIn("recent_errors", snapshot)

    def test_publish_runs_inline_when_background_threads_disabled(self):
        # DISABLE_BACKGROUND_THREADS=1 mirrors the JIRA mirror's hatch:
        # publishes execute inline (no daemon thread, no backoff sleeps) so
        # tests stay deterministic and side effects are observable the
        # moment the call returns. Without this a routing test that
        # exercises a create/update/delete path with Zillow creds present
        # spawns a thread that outlives the test and races teardown.
        with patch.dict(
            "os.environ",
            {
                "ZILLOW_API_BASE_URL": "https://zillow.example.com",
                "ZILLOW_API_TOKEN": "token",
                "ZILLOW_FEED_KEY": "feed",
                "DISABLE_BACKGROUND_THREADS": "1",
            },
        ), patch.object(self.publisher, "_perform_publish") as perform:
            self.publisher.publish_create({"id": "prop-1"})
            perform.assert_called_once_with("create", "prop-1", {"property": {"id": "prop-1"}})
        # Success recorded synchronously — no thread involved.
        self.assertEqual(self.publisher.success_count, 1)
        self.assertEqual(self.publisher.failure_count, 0)

    def test_inline_publish_records_failure_and_notifies_on_error(self):
        # Same hatch, but the (stubbed) publish raises. The inline path must
        # still record the failure on the status snapshot and route the
        # admin alert through NotificationService — matching the async
        # path's contract so an operator sees the outage either way.
        with patch.dict(
            "os.environ",
            {
                "ZILLOW_API_BASE_URL": "https://zillow.example.com",
                "ZILLOW_API_TOKEN": "token",
                "ZILLOW_FEED_KEY": "feed",
                "DISABLE_BACKGROUND_THREADS": "1",
            },
        ), patch.object(
            self.publisher, "_perform_publish", side_effect=RuntimeError("boom")
        ):
            self.publisher.publish_update({"id": "prop-2"})
        self.assertEqual(self.publisher.failure_count, 1)
        self.assertEqual(self.publisher.success_count, 0)
        self.notifications.log_and_notify_error.assert_called_once()
        # The recent-errors ring buffer captured the failure for the
        # admin-status page.
        snapshot = self.publisher.status_snapshot()
        self.assertEqual(len(snapshot["recent_errors"]), 1)
        self.assertEqual(snapshot["recent_errors"][0]["action"], "update")
        self.assertEqual(snapshot["recent_errors"][0]["property_id"], "prop-2")

    def test_inline_publish_skipped_when_credentials_missing(self):
        # Even with the DISABLE_BACKGROUND_THREADS hatch on, missing
        # credentials must short-circuit before touching _perform_publish —
        # otherwise a partially-configured environment would fabricate
        # "success" for a call that was never made.
        with patch.dict(
            "os.environ",
            {
                "ZILLOW_API_BASE_URL": "",
                "ZILLOW_API_TOKEN": "",
                "ZILLOW_FEED_KEY": "",
                "DISABLE_BACKGROUND_THREADS": "1",
            },
        ), patch.object(self.publisher, "_perform_publish") as perform:
            self.publisher.publish_delete("prop-3")
            perform.assert_not_called()
        self.assertEqual(self.publisher.success_count, 0)
        self.assertEqual(self.publisher.failure_count, 0)

    def test_enqueue_swallows_thread_start_failure(self):
        # ``threading.Thread(...).start()`` can raise ``RuntimeError: can't
        # start new thread`` under OS thread-limit pressure, or ``MemoryError``
        # allocating the stack. The retry worker's own try/except never
        # runs in that case because the worker never starts, so a raise
        # here would propagate straight through ``publish_create`` —
        # violating the class docstring's "non-raising at the boundary"
        # contract and the module-header guarantee that "Zillow sync
        # failures must NEVER block an admin operation". Mirrors the
        # catch-and-log shape PR #220/#221/#222/#223/#225 established at
        # every other thread-start site in the services layer.
        #
        # Explicitly drop DISABLE_BACKGROUND_THREADS so _enqueue reaches
        # the threaded branch; the test base otherwise sets it to "1" and
        # the inline path would never touch threading.Thread.
        prev_disable = os.environ.pop("DISABLE_BACKGROUND_THREADS", None)
        try:
            with patch.dict(
                "os.environ",
                {
                    "ZILLOW_API_BASE_URL": "https://zillow.example.com",
                    "ZILLOW_API_TOKEN": "token",
                    "ZILLOW_FEED_KEY": "feed",
                },
            ), patch(
                "somewheria_app.services.zillow.threading.Thread"
            ) as thread_ctor:
                thread_instance = Mock()
                thread_instance.start.side_effect = RuntimeError("can't start new thread")
                thread_ctor.return_value = thread_instance
                # Must not raise even though the worker's .start() blew up.
                self.publisher.publish_create({"id": "prop-9"})
        finally:
            if prev_disable is not None:
                os.environ["DISABLE_BACKGROUND_THREADS"] = prev_disable
        # The failure is recorded for the admin status page so an operator
        # can see the OS-pressure event instead of it disappearing silently.
        self.assertEqual(self.publisher.failure_count, 1)
        self.assertEqual(self.publisher.success_count, 0)
        snapshot = self.publisher.status_snapshot()
        self.assertEqual(len(snapshot["recent_errors"]), 1)
        self.assertEqual(snapshot["recent_errors"][0]["action"], "create")
        self.assertEqual(snapshot["recent_errors"][0]["property_id"], "prop-9")
        self.assertIn("thread bootstrap failed", snapshot["recent_errors"][0]["error"])

    def test_enqueue_swallows_thread_construction_failure(self):
        # Belt-and-suspenders: the ``threading.Thread(...)`` constructor
        # itself can raise before ``.start()`` is even reached (e.g.
        # MemoryError allocating the Thread object). The guard must catch
        # that too — otherwise the raise skips past the .start() try/except
        # and propagates up through publish_update to the caller.
        prev_disable = os.environ.pop("DISABLE_BACKGROUND_THREADS", None)
        try:
            with patch.dict(
                "os.environ",
                {
                    "ZILLOW_API_BASE_URL": "https://zillow.example.com",
                    "ZILLOW_API_TOKEN": "token",
                    "ZILLOW_FEED_KEY": "feed",
                },
            ), patch(
                "somewheria_app.services.zillow.threading.Thread",
                side_effect=RuntimeError("thread construction failed"),
            ):
                # Must not raise.
                self.publisher.publish_update({"id": "prop-10"})
        finally:
            if prev_disable is not None:
                os.environ["DISABLE_BACKGROUND_THREADS"] = prev_disable
        self.assertEqual(self.publisher.failure_count, 1)
        self.assertEqual(self.publisher.success_count, 0)


class TicketsNowIsoTestCase(unittest.TestCase):
    """Lock the on-disk timestamp format for tickets.

    Ticket payloads persisted to ``tickets.json`` (and the SQLite mirror) use
    ``_now_iso`` for ``created_at`` / ``updated_at`` / per-note ``at``.
    Existing fixtures and admin CSV exports assume the
    ``YYYY-MM-DDTHH:MM:SSZ`` shape — second precision, trailing ``Z``, no
    offset. Changing this would silently break downstream consumers, so we
    pin the format here.
    """

    def test_now_iso_is_seconds_precision_utc_z(self):
        import datetime as _dt
        from somewheria_app.services.tickets import _now_iso

        value = _now_iso()
        # Length is 20: "YYYY-MM-DDTHH:MM:SSZ".
        self.assertEqual(len(value), 20)
        self.assertTrue(value.endswith("Z"))
        # Parsing strips the trailing Z and yields a naive datetime equal to
        # the current UTC second.
        parsed = _dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        now_utc = _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None, microsecond=0)
        # Allow a couple of seconds of slack to avoid flakiness if the clock
        # ticks between the two reads.
        delta = abs((parsed - now_utc).total_seconds())
        self.assertLessEqual(delta, 2)


class TimeUtilTestCase(unittest.TestCase):
    """Lock the shared UTC timestamp helper.

    Everything that writes a wire-format timestamp (tickets, the JSONL change
    log, contract metadata, lead-capture submissions, …) routes through
    ``utcnow_iso``. The ``YYYY-MM-DDTHH:MM:SSZ`` shape is part of the contract
    AnalyticsTracker.recent_listing_activity relies on (it slices ``ts[:7]``
    for the month bucket).
    """

    def test_utcnow_iso_is_seconds_precision_utc_z(self):
        import datetime as _dt
        from somewheria_app.services.timeutil import utcnow_iso

        value = utcnow_iso()
        self.assertEqual(len(value), 20)
        self.assertTrue(value.endswith("Z"))
        parsed = _dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        now_utc = _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None, microsecond=0)
        self.assertLessEqual(abs((parsed - now_utc).total_seconds()), 2)

    def test_tickets_now_iso_routes_through_shared_helper(self):
        # The previous bug split timestamp generation across two helpers; if
        # tickets ever re-introduces its own implementation, this guard fails
        # loud so the change-log/recent_listing_activity bucket logic doesn't
        # silently regress.
        from somewheria_app.services import tickets, timeutil

        self.assertIs(tickets._now_iso, timeutil.utcnow_iso)


class NotificationsChangeLogConcurrencyTestCase(unittest.TestCase):
    def test_concurrent_log_site_change_writes_intact_json_lines(self):
        # Concurrent appends to change_log_file must produce whole JSONL rows,
        # not interleaved partial writes. POSIX guarantees an O_APPEND single
        # write() is atomic only up to PIPE_BUF (~4KB); a large payload
        # (e.g. properties_cache_updated with many changed properties) racing
        # a small ticket_created write can otherwise mid-line-splice into an
        # unparseable row, which analytics.recent_listing_activity silently
        # drops. The lock added in this commit is what keeps the log intact.
        import json as _json
        import threading

        with tempfile.TemporaryDirectory() as td:
            change_log = Path(td) / "site_changes.log"
            config = SimpleNamespace(change_log_file=change_log)
            service = NotificationService(config, Mock())

            big_extra = {"payload": "x" * 8000}  # pushes each line past PIPE_BUF
            small_extra = {"id": "t1"}
            threads = []
            for _ in range(20):
                threads.append(
                    threading.Thread(
                        target=service.log_site_change,
                        args=("a@example.com", "properties_cache_updated", big_extra),
                    )
                )
                threads.append(
                    threading.Thread(
                        target=service.log_site_change,
                        args=("b@example.com", "ticket_created", small_extra),
                    )
                )
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            lines = change_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 40)
            # Every line must parse as JSON with the expected action set —
            # any interleave would raise ValueError here or misroute the row.
            for line in lines:
                entry = _json.loads(line)
                self.assertIn(
                    entry["action"], ("properties_cache_updated", "ticket_created")
                )


class NotificationsChangeLogTimestampTestCase(unittest.TestCase):
    def test_log_site_change_writes_utc_z_timestamp(self):
        # Naive local-time isoformat() looks UTC-shaped but isn't, so
        # AnalyticsTracker.recent_listing_activity buckets entries by the
        # wrong calendar month when the server's local date and UTC date
        # straddle midnight. The change-log writer must emit Z-suffixed UTC.
        import json as _json

        config = SimpleNamespace(change_log_file=Path("/tmp/test_change_log.log"))
        analytics = Mock()
        service = NotificationService(config, analytics)
        handle = mock_open()
        with patch.object(Path, "open", handle):
            service.log_site_change("admin@example.com", "property_created", {"id": "p1"})

        written = "".join(call.args[0] for call in handle().write.call_args_list).strip()
        entry = _json.loads(written)
        self.assertTrue(
            entry["timestamp"].endswith("Z"),
            f"timestamp not Z-suffixed UTC: {entry['timestamp']!r}",
        )
        # ``ts[:7]`` is the YYYY-MM slice recent_listing_activity uses.
        self.assertRegex(entry["timestamp"][:7], r"^\d{4}-\d{2}$")


class JsonFormatterUtcTimestampTestCase(unittest.TestCase):
    """Lock the application.log timestamp wire format to UTC with ``Z`` suffix.

    The ``/logs`` viewer and every other on-disk timestamp (change log,
    tickets, contracts, lead captures) use UTC via ``utcnow_iso()``. The
    JSON log formatter defaulted to ``logging.Formatter.formatTime``, which
    emits server-local time — correlating the two across time zones (or a
    DST transition) silently misaligned entries. The formatter now sets
    ``converter = time.gmtime`` and suffixes ``Z``.
    """

    def test_json_formatter_emits_utc_z_timestamp(self):
        import json as _json
        import logging as _logging
        import re as _re
        import time as _time

        from somewheria_app.services.console import JsonFormatter

        formatter = JsonFormatter()
        # Pick a known epoch value whose UTC and local renderings diverge
        # unless ``converter`` is explicitly ``time.gmtime``. 2026-07-01
        # 00:00:00 UTC — any server at a non-zero offset would otherwise
        # render a different hour/day.
        fixed_epoch = 1782864000  # 2026-07-01T00:00:00Z (calendar.timegm)
        record = _logging.LogRecord(
            name="somewheria.console",
            level=_logging.INFO,
            pathname=__file__,
            lineno=0,
            msg="hello",
            args=None,
            exc_info=None,
        )
        record.created = fixed_epoch
        record.msecs = 0.0
        record.component = "test"
        record.request_id = "-"

        line = formatter.format(record)
        entry = _json.loads(line)
        self.assertEqual(entry["timestamp"], "2026-07-01T00:00:00Z")
        self.assertTrue(
            entry["timestamp"].endswith("Z"),
            f"timestamp not Z-suffixed UTC: {entry['timestamp']!r}",
        )
        # Exact shape: YYYY-MM-DDTHH:MM:SSZ, no microseconds.
        self.assertRegex(
            entry["timestamp"], _re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        )
        # Independent sanity check against time.gmtime so the test fails if a
        # future refactor silently reverts to local time on a UTC build box.
        gm = _time.gmtime(fixed_epoch)
        expected = _time.strftime("%Y-%m-%dT%H:%M:%SZ", gm)
        self.assertEqual(entry["timestamp"], expected)


class SingleLineTestCase(unittest.TestCase):
    def test_collapses_every_unicode_line_break_and_whitespace_run(self):
        self.assertEqual(single_line("  a\r\nb\tc\u2028d\u2029e\x85f\x0bg  ", 50), "a b c d e f g")

    def test_truncates_after_collapsing_and_restrips(self):
        self.assertEqual(single_line("ab   cd", 3), "ab")
        self.assertEqual(single_line("\n\n\nabc", 2), "ab")

    def test_non_string_becomes_empty(self):
        for value in (None, 42, True, ["a"], {"a": 1}):
            with self.subTest(value=value):
                self.assertEqual(single_line(value, 10), "")


class EmailValidationTestCase(unittest.TestCase):
    def test_accepts_typical_addresses(self):
        for value in (
            "user@example.com",
            "first.last@example.co.uk",
            "user+tag@sub.example.com",
            "a@b.co",
            "USER@EXAMPLE.COM",
            "hyphen-name@domain-with-hyphen.io",
            "name_1@example.museum",
        ):
            self.assertTrue(is_valid_email(value), value)

    def test_rejects_obvious_junk(self):
        for value in (
            "",
            "@",
            "a@",
            "@b.com",
            "a@b",                # no TLD
            "a@b.",               # trailing dot
            "a@.b",               # leading dot in domain
            "a@b..c",             # consecutive dots
            "user @example.com",  # space in local
            "user@exa mple.com",  # space in domain
            "user@@example.com",  # multiple @
            "not-an-email",
            "user@-example.com",  # label starts with hyphen
            "user@example-.com",  # label ends with hyphen
        ):
            self.assertFalse(is_valid_email(value), value)

    def test_rejects_invalid_local_part_dots(self):
        # RFC 5321 / 5322 model the local part as a dot-atom: one or more
        # atoms separated by single dots, no empty atoms. Every real SMTP
        # server rejects the shapes below, and accepting them here made an
        # admin-approved ``.alice@example.com`` unmatchable against the
        # ``alice@example.com`` Google would actually return at login.
        for value in (
            ".alice@example.com",   # leading dot in local
            "alice.@example.com",   # trailing dot in local
            "a..b@example.com",     # consecutive dots in local
            ".@example.com",        # only-dot local
            "a...b@example.com",    # runs of dots
        ):
            self.assertFalse(is_valid_email(value), value)

    def test_rejects_non_strings(self):
        self.assertFalse(is_valid_email(None))
        self.assertFalse(is_valid_email(12345))
        self.assertFalse(is_valid_email(["a@b.com"]))
        self.assertFalse(is_valid_email({"email": "a@b.com"}))

    def test_rejects_oversized_strings(self):
        long_local = "a" * 255
        self.assertFalse(is_valid_email(f"{long_local}@example.com"))

    def test_rejects_oversized_local_part(self):
        # RFC 5321 caps the local part at 64 chars regardless of the total
        # length. A 65-char local part with a short domain is well under
        # the 254-byte total-length limit but real SMTP relays refuse it
        # with 501-too-long — accepting it here just means the admin
        # approval and Google-login match paths both dead-end at delivery.
        self.assertFalse(is_valid_email("a" * 65 + "@example.com"))
        # Exactly 64 chars is still legal per the standard, so it must
        # continue to pass — the boundary is inclusive.
        self.assertTrue(is_valid_email("a" * 64 + "@example.com"))

    def test_rejects_trailing_cr_lf(self):
        # Python's ``$`` anchor matches just before a trailing ``\n`` at the
        # end of the string even without ``re.MULTILINE``, so a bare
        # ``_EMAIL_REGEX.match(...)`` would accept ``"alice@example.com\n"``
        # as valid — contradicting the function's documented contract to
        # reject values that contain whitespace, and leaving a CRLF-
        # injection vector open for any future caller that forgets to
        # ``.strip()`` the value before passing it to ``send_email``'s
        # ``To:`` header. Every variant that smuggles a CR, LF, or CRLF
        # past the regex via the end-of-string anchor must now fail.
        for value in (
            "alice@example.com\n",
            "alice@example.com\r",
            "alice@example.com\r\n",
            "alice@example.com\nBcc: attacker@example.net",
        ):
            self.assertFalse(is_valid_email(value), value)


class TicketSetEmailUpdatesTestCase(unittest.TestCase):
    """Guard the no-op short-circuit in ``TicketService.set_email_updates``.

    The route is idempotent from the user's point of view: clicking the
    toggle to the value it's already at shouldn't bump ``updated_at``
    (jumping the ticket to the top of the "recently updated" list for
    nothing) or append a spurious ``ticket_email_updates_toggled`` entry
    to ``site_changes.log`` that inflates the audit trail with noise.
    """

    def setUp(self):
        from somewheria_app.services.tickets import TicketService

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tickets_path = Path(self.tmp.name) / "tickets.json"
        self.tickets_path.write_text(
            '[{"id": "t1", "email_updates": true, "updated_at": "2020-01-01T00:00:00Z"}]',
            encoding="utf-8",
        )
        self.config = SimpleNamespace(tickets_file=self.tickets_path)
        self.storage = FileStorageService(self.config)
        self.notifications = MagicMock()
        self.service = TicketService(self.config, self.storage, self.notifications)

    def test_no_op_when_value_unchanged_preserves_updated_at(self):
        result = self.service.set_email_updates("t1", enabled=True, actor_email="a@example.com")
        self.assertIsNotNone(result)
        self.assertEqual(result["updated_at"], "2020-01-01T00:00:00Z")
        # No change-log entry when nothing actually changed.
        self.notifications.log_site_change.assert_not_called()

    def test_change_bumps_updated_at_and_logs(self):
        result = self.service.set_email_updates("t1", enabled=False, actor_email="a@example.com")
        self.assertIsNotNone(result)
        self.assertFalse(result["email_updates"])
        self.assertNotEqual(result["updated_at"], "2020-01-01T00:00:00Z")
        self.notifications.log_site_change.assert_called_once()
        args = self.notifications.log_site_change.call_args
        self.assertEqual(args[0][1], "ticket_email_updates_toggled")
        self.assertEqual(args[0][2], {"ticket_id": "t1", "enabled": False})

    def test_missing_ticket_returns_none(self):
        self.assertIsNone(
            self.service.set_email_updates("nope", enabled=True, actor_email="a@example.com")
        )
        self.notifications.log_site_change.assert_not_called()


class TicketLoadNonDictRowGuardTestCase(unittest.TestCase):
    """Regression: a stray non-dict row in tickets.json must not crash the
    ticket service.

    Everything the service writes back through ``_save`` is a dict, but a
    corrupted / hand-edited tickets.json can slip in a bare string, number,
    ``null``, or list. Every read path (``list_tickets``, ``get_ticket``,
    ``summary``, ``status_counts``, ``find_by_jira_key``) reaches into each
    entry with ``.get(...)``, which would AttributeError on a non-dict and
    take out the admin dashboard / renter dashboard / ticket routes via the
    crash handler's empty 503. Matches the isinstance(dict) guard added for
    pending registrations / lead captures in PR #146 and for the change-log
    JSONL in PR #144.
    """

    def setUp(self):
        from somewheria_app.services.tickets import TicketService

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tickets_path = Path(self.tmp.name) / "tickets.json"
        # Interleave valid ticket dicts with malformed rows the writer would
        # never emit — a bare string, a bare number, ``null``, and a list.
        self.tickets_path.write_text(
            '['
            '{"id": "t1", "status": "open", "priority": "urgent", '
            '"jira_key": "OPS-1", "submitted_by": "renter@example.com"},'
            '"garbage",'
            'null,'
            '42,'
            '["not", "a", "dict"],'
            '{"id": "t2", "status": "resolved", "priority": "normal", '
            '"submitted_by": "other@example.com"}'
            ']',
            encoding="utf-8",
        )
        self.config = SimpleNamespace(tickets_file=self.tickets_path)
        self.storage = FileStorageService(self.config)
        self.notifications = MagicMock()
        self.service = TicketService(self.config, self.storage, self.notifications)

    def test_list_tickets_skips_non_dict_rows(self):
        tickets = self.service.list_tickets()
        self.assertEqual({t["id"] for t in tickets}, {"t1", "t2"})

    def test_list_tickets_submitter_filter_skips_non_dict_rows(self):
        tickets = self.service.list_tickets(submitter="renter@example.com")
        self.assertEqual([t["id"] for t in tickets], ["t1"])

    def test_get_ticket_skips_non_dict_rows(self):
        # A ``for ticket in self._load(): ticket.get("id")`` walk that hit a
        # non-dict before finding the target would AttributeError. The guard
        # must let ``get_ticket`` reach the real row.
        self.assertEqual(self.service.get_ticket("t2")["status"], "resolved")

    def test_summary_and_status_counts_ignore_non_dict_rows(self):
        summary = self.service.summary()
        # Only the two real dicts count toward totals.
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["open"], 1)
        self.assertEqual(summary["urgent"], 1)
        counts = self.service.status_counts()
        # Every allowed status key is zero-filled; only "open" and
        # "resolved" carry the real dicts.
        self.assertEqual(counts["open"], 1)
        self.assertEqual(counts["resolved"], 1)
        self.assertEqual(counts["in_progress"], 0)

    def test_find_by_jira_key_skips_non_dict_rows(self):
        self.assertEqual(self.service.find_by_jira_key("OPS-1")["id"], "t1")


class TicketListEmptySubmitterFiltersTestCase(unittest.TestCase):
    """Regression: ``list_tickets(submitter="")`` must not fall through to a
    no-filter return that leaks every ticket in the system.

    ``renter_dashboard`` / ``ticket_list_mine`` call ``list_tickets`` with
    ``current_user_email()``, which returns ``""`` when the session's stored
    ``user["email"]`` is a non-string (a legacy / hand-written session that
    bypassed the OAuth validation). The cached role would normally be
    refreshed to "guest" and the ``@renter_required`` / ``@login_required``
    gates would block — but PR #175 made ``_refresh_session_role`` keep the
    cached role on a transient storage failure, so such a session can still
    land on these routes with ``renter`` cached. The old ``if submitter:``
    turned the empty filter into "no filter at all" and the caller saw every
    ticket; the ``is not None`` guard keeps the per-user boundary intact.
    """

    def setUp(self):
        from somewheria_app.services.tickets import TicketService

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tickets_path = Path(self.tmp.name) / "tickets.json"
        # Two tickets filed by different real renters; neither should surface
        # to a caller that passes an empty submitter.
        self.tickets_path.write_text(
            '['
            '{"id": "t1", "status": "open", "priority": "normal", '
            '"submitted_by": "renter-a@example.com"},'
            '{"id": "t2", "status": "resolved", "priority": "high", '
            '"submitted_by": "renter-b@example.com"}'
            ']',
            encoding="utf-8",
        )
        self.config = SimpleNamespace(tickets_file=self.tickets_path)
        self.storage = FileStorageService(self.config)
        self.notifications = MagicMock()
        self.service = TicketService(self.config, self.storage, self.notifications)

    def test_empty_submitter_filter_returns_no_rows(self):
        # Before the fix, this returned both tickets — one caller with a
        # corrupted session would see every other renter's tickets.
        self.assertEqual(self.service.list_tickets(submitter=""), [])

    def test_none_submitter_still_returns_all_rows(self):
        # ``admin_ticket_list`` passes no submitter kwarg (defaulting to
        # ``None``); that path MUST keep the full view.
        tickets = self.service.list_tickets()
        self.assertEqual({t["id"] for t in tickets}, {"t1", "t2"})


class TicketNonStringFieldGuardTestCase(unittest.TestCase):
    """Regression: a dict-shaped ticket row whose fields hold non-string
    values (a corrupted / hand-edited tickets.json that put an integer under
    ``submitted_by`` / ``updated_at``, or a non-list under ``notes``) must
    not crash any of the read paths or the ``add_note`` write path.

    The row-level ``isinstance(dict)`` filter added in PR #147 handled bare
    non-dict entries; this test class covers the next layer down —
    per-field non-string values inside an otherwise valid dict — matching
    the same defensive shape ``_contract_str_field`` uses in
    ``admin_routes.py`` (PR #158).
    """

    def setUp(self):
        from somewheria_app.services.tickets import TicketService

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tickets_path = Path(self.tmp.name) / "tickets.json"
        # Every row is a valid dict, but its per-field types are hostile:
        # non-string ``submitted_by``, non-string ``updated_at`` /
        # ``created_at``, a non-list ``notes`` value.
        self.tickets_path.write_text(
            '['
            '{"id": "t1", "status": "open", "priority": "normal", '
            '"submitted_by": 123, "updated_at": 20240101, '
            '"created_at": null, "notes": "not-a-list"},'
            '{"id": "t2", "status": "open", "priority": "normal", '
            '"submitted_by": "renter@example.com", '
            '"updated_at": "2024-01-01T00:00:00Z", '
            '"notes": []}'
            ']',
            encoding="utf-8",
        )
        self.config = SimpleNamespace(tickets_file=self.tickets_path)
        self.storage = FileStorageService(self.config)
        self.notifications = MagicMock()
        self.service = TicketService(self.config, self.storage, self.notifications)

    def test_list_tickets_sort_survives_non_string_timestamps(self):
        # Without the guard, sort raises ``TypeError: '<' not supported
        # between 'int' and 'str'`` — mixing the int ``20240101`` from t1
        # with the string ``"2024-01-01T00:00:00Z"`` from t2 — and takes
        # out /admin/tickets / /renter-dashboard via the crash handler.
        tickets = self.service.list_tickets()
        self.assertEqual({t["id"] for t in tickets}, {"t1", "t2"})

    def test_list_tickets_submitter_filter_survives_non_string_submitted_by(self):
        # Without the guard, ``(t.get("submitted_by") or "").lower()``
        # raises ``AttributeError: 'int' object has no attribute 'lower'``
        # on t1 (submitted_by=123). The filter must reach t2 without
        # crashing on the earlier row.
        tickets = self.service.list_tickets(submitter="renter@example.com")
        self.assertEqual([t["id"] for t in tickets], ["t2"])

    def test_add_note_survives_non_list_notes_field(self):
        # Without the guard, ``ticket.setdefault("notes", []).append(...)``
        # returns the stored string ``"not-a-list"`` and ``.append`` on it
        # raises ``AttributeError: 'str' object has no attribute 'append'``,
        # 503'ing the ticket-note POST via the crash handler.
        result = self.service.add_note("t1", "hello", "actor@example.com")
        self.assertIsNotNone(result)
        self.assertIsInstance(result["notes"], list)
        self.assertEqual(len(result["notes"]), 1)
        self.assertEqual(result["notes"][0]["text"], "hello")

    def test_maybe_email_submitter_survives_non_string_submitted_by(self):
        # ``_maybe_email_submitter`` did ``(ticket.get("submitted_by") or
        # "").strip()`` — the int ``123`` on t1 was truthy so ``.strip()``
        # ran on the raw int and raised AttributeError. The route that
        # called this (create_ticket / update_ticket / add_note) then 503'd.
        # After the guard, a non-string is treated as no submitter and the
        # method returns silently without calling ``send_email``.
        ticket = {
            "id": "tX",
            "email_updates": True,
            "submitted_by": 42,
            "submitter_name": "X",
        }
        self.service._maybe_email_submitter(ticket, subject="s", body="b")
        self.notifications.send_email.assert_not_called()


class TicketCreateSurfacesSaveFailureTestCase(unittest.TestCase):
    """Regression: a silent ``_save`` failure must not reach the submitter as
    a "we received your repair ticket" confirmation.

    ``FileStorageService.save_json_file`` returns ``False`` on a durable-write
    failure (ENOSPC / EACCES / fsync error). Before this guard ``_save``
    discarded that bool, so ``create_ticket`` returned the in-memory ticket
    object and the route fired the admin notification plus the submitter's
    confirmation email as if the row had been persisted — a reference id the
    next process restart would serve a ticket list without. Mirrors the
    surfaced-failure contract PRs #171 / #172 / #175 / #201 applied at the
    other write boundaries.
    """

    def setUp(self):
        from somewheria_app.services.tickets import TicketService

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = SimpleNamespace(tickets_file=Path(self.tmp.name) / "tickets.json")
        self.storage = FileStorageService(self.config)
        self.notifications = MagicMock()
        self.service = TicketService(self.config, self.storage, self.notifications)

    def _payload(self):
        return {
            "title": "Leaky faucet",
            "description": "Kitchen sink drips overnight.",
            "category": "plumbing",
            "priority": "normal",
            "submitter_name": "Renter",
            "contact": "",
            "property_id": "",
            "property_name": "",
            "email_updates": False,
        }

    def test_create_ticket_raises_value_error_when_save_fails(self):
        with patch.object(self.storage, "save_json_file", return_value=False):
            with self.assertRaises(ValueError):
                self.service.create_ticket(self._payload(), "renter@example.com")
        # No admin notification, no submitter confirmation, no change-log
        # entry for a ticket that never persisted.
        self.notifications.send_email.assert_not_called()
        self.notifications.log_site_change.assert_not_called()

    def test_create_ticket_succeeds_when_save_returns_true(self):
        # Baseline: the ValueError is only raised on a save FAILURE. A normal
        # save still returns the new ticket dict and fires the admin
        # notification + change-log entry, matching the pre-fix happy path.
        ticket = self.service.create_ticket(self._payload(), "renter@example.com")
        self.assertIn("id", ticket)
        self.assertEqual(ticket["title"], "Leaky faucet")
        self.notifications.log_site_change.assert_called_once()

    def test_create_ticket_keeps_valid_property_id(self):
        payload = self._payload()
        payload.update(property_id="prop-1_A", property_name="Maple House")
        ticket = self.service.create_ticket(payload, "renter@example.com")
        self.assertEqual(ticket["property_id"], "prop-1_A")
        self.assertEqual(ticket["property_name"], "Maple House")

    def test_create_ticket_drops_malformed_property_id(self):
        # The unauthenticated form POST controls property_id. Junk ids must
        # not be persisted, and an over-long id must not be silently
        # truncated into a different (possibly real) id.
        for bad in ("<script>", "prop\n1", "a/b", "x" * 65, "prop 1", 42, ["p"]):
            with self.subTest(bad=bad):
                payload = self._payload()
                payload.update(property_id=bad, property_name="Ghost")
                ticket = self.service.create_ticket(payload, "renter@example.com")
                self.assertEqual(ticket["property_id"], "")
                self.assertEqual(ticket["property_name"], "")
                stored = self.service.get_ticket(ticket["id"])
                self.assertEqual(stored["property_id"], "")

    def test_create_ticket_flattens_newlines_in_single_line_fields(self):
        # title / submitter_name / contact are interpolated into the
        # line-oriented admin email body, and the title becomes the JIRA
        # summary (which rejects newlines). A crafted POST must not be able
        # to forge extra "Key: value" lines there.
        payload = self._payload()
        payload.update(
            title="Leak\r\nPriority: emergency",
            submitter_name="Bob\nContact: attacker@example.com",
            contact="555\u2028Property: Other",
        )
        ticket = self.service.create_ticket(payload, "renter@example.com")
        self.assertEqual(ticket["title"], "Leak Priority: emergency")
        self.assertEqual(ticket["submitter_name"], "Bob Contact: attacker@example.com")
        self.assertEqual(ticket["contact"], "555 Property: Other")

    def test_create_ticket_rejects_whitespace_only_title(self):
        payload = self._payload()
        payload.update(title="\n\t \r\n")
        with self.assertRaises(ValueError):
            self.service.create_ticket(payload, "renter@example.com")


class TicketAddNoteSurfacesSaveFailureTestCase(unittest.TestCase):
    """Regression: a silent ``_save`` failure inside ``add_note`` must not
    fire the heads-up notification email or append a ``ticket_note_added``
    change-log row.

    ``FileStorageService.save_json_file`` returns ``False`` on a durable-
    write failure (ENOSPC / EACCES / fsync error). Before this guard
    ``add_note`` discarded that bool: the note was appended to the in-memory
    row, ``_maybe_email_submitter`` / ``_enqueue_email`` fired a heads-up to
    the ticket's counterparty, the change log gained a ``ticket_note_added``
    entry, and the route redirected the author to the detail page — where
    the missing note would be immediately visible on the next request,
    because nothing reached disk. The email and the change-log row,
    however, could not be unsent. Mirrors the surfaced-failure contract
    PRs #202 (``create_ticket``) and #204 (``add_photo``) applied to the
    sibling write paths on this service.
    """

    def setUp(self):
        from somewheria_app.services.tickets import TicketService

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tickets_path = Path(self.tmp.name) / "tickets.json"
        # One pre-existing ticket so ``add_note`` reaches the save path.
        # ``email_updates`` on + a valid ``submitted_by`` would normally
        # trigger an outbound email from ``_maybe_email_submitter`` once
        # the note persists; we assert below that the save-failure branch
        # short-circuits before that email fans out.
        self.tickets_path.write_text(
            '[{"id": "t1", "status": "open", "priority": "normal", '
            '"submitted_by": "renter@example.com", '
            '"email_updates": true, "title": "Leaky faucet", '
            '"submitter_name": "Renter", '
            '"notes": [], "created_at": "2024-01-01T00:00:00Z", '
            '"updated_at": "2024-01-01T00:00:00Z"}]',
            encoding="utf-8",
        )
        self.config = SimpleNamespace(tickets_file=self.tickets_path)
        self.storage = FileStorageService(self.config)
        self.notifications = MagicMock()
        self.service = TicketService(self.config, self.storage, self.notifications)

    def test_add_note_raises_value_error_when_save_fails(self):
        with patch.object(self.storage, "save_json_file", return_value=False):
            with self.assertRaises(ValueError):
                # Admin leaves a note on the renter's ticket; the email
                # heads-up would normally go to ``renter@example.com``.
                self.service.add_note("t1", "please schedule", "admin@example.com")
        # No email heads-up for a note that never persisted, and no
        # change-log entry for a mutation that never happened.
        self.notifications.send_email.assert_not_called()
        self.notifications.log_site_change.assert_not_called()

    def test_add_note_still_rejects_empty_text_with_value_error(self):
        # Baseline: the pre-existing ValueError on empty text is unchanged,
        # so the ``ticket_add_note`` route's existing ``except ValueError:
        # pass`` branch keeps absorbing those without touching the save
        # path at all (``save_json_file`` is never called).
        with patch.object(self.storage, "save_json_file") as save:
            with self.assertRaises(ValueError):
                self.service.add_note("t1", "   ", "admin@example.com")
            save.assert_not_called()

    def test_add_note_succeeds_when_save_returns_true(self):
        # Happy path: with ``_save`` returning True (the default against a
        # real tempdir), ``add_note`` returns the updated ticket, the note
        # lands on disk, and the heads-up email / change-log entry fire
        # as before.
        ticket = self.service.add_note("t1", "on it", "admin@example.com")
        self.assertIsNotNone(ticket)
        self.assertEqual(ticket["notes"][-1]["text"], "on it")
        self.notifications.log_site_change.assert_called_once()


class TicketUpdateSurfacesSaveFailureTestCase(unittest.TestCase):
    """Regression: a silent ``_save`` failure inside ``update_ticket`` must
    not reach the submitter as a "status changed to <x>" email or append a
    ``ticket_updated`` change-log row.

    ``FileStorageService.save_json_file`` returns ``False`` on a durable-
    write failure (ENOSPC / EACCES / fsync error). Before this guard
    ``update_ticket`` discarded that bool: the mutation was applied to the
    in-memory row, ``_maybe_email_submitter`` fired a status-change heads-up
    to the submitter, ``notifications.log_site_change`` appended a
    ``ticket_updated`` entry, and the route redirected the admin to the
    detail page — where the pre-update status would be immediately visible
    on the next request because nothing reached disk. The email and the
    change-log row, however, could not be unsent. Mirrors the surfaced-
    failure contract PRs #202 (``create_ticket``), #204 (``add_photo``),
    and #207 (``add_note``) applied to the sibling write paths on this
    service.
    """

    def setUp(self):
        from somewheria_app.services.tickets import TicketService

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tickets_path = Path(self.tmp.name) / "tickets.json"
        # One pre-existing ticket so ``update_ticket`` reaches the save path.
        # ``email_updates`` on + a valid ``submitted_by`` would normally
        # trigger an outbound email from ``_maybe_email_submitter`` once the
        # mutation persists; we assert below that the save-failure branch
        # short-circuits before that email fans out.
        self.tickets_path.write_text(
            '[{"id": "t1", "status": "open", "priority": "normal", '
            '"submitted_by": "renter@example.com", '
            '"email_updates": true, "title": "Leaky faucet", '
            '"submitter_name": "Renter", '
            '"notes": [], "assigned_to": "", '
            '"created_at": "2024-01-01T00:00:00Z", '
            '"updated_at": "2024-01-01T00:00:00Z"}]',
            encoding="utf-8",
        )
        self.config = SimpleNamespace(tickets_file=self.tickets_path)
        self.storage = FileStorageService(self.config)
        self.notifications = MagicMock()
        self.service = TicketService(self.config, self.storage, self.notifications)

    def test_update_ticket_raises_value_error_when_save_fails(self):
        with patch.object(self.storage, "save_json_file", return_value=False):
            with self.assertRaises(ValueError):
                # Admin moves the ticket to in_progress; the email heads-up
                # would normally go to ``renter@example.com``.
                self.service.update_ticket(
                    "t1", {"status": "in_progress"}, "admin@example.com"
                )
        # No submitter heads-up for a status change that never persisted,
        # and no change-log entry for a mutation that never happened.
        self.notifications.send_email.assert_not_called()
        self.notifications.log_site_change.assert_not_called()

    def test_update_ticket_no_op_skips_save_and_returns_target(self):
        # Baseline: a POST with the ticket's current field values hits
        # neither the save path nor the side-effect fan-out. No save ->
        # no ``save_json_file`` call -> no ValueError even in a disk-full
        # world, matching the pre-fix no-op semantics.
        with patch.object(self.storage, "save_json_file") as save:
            result = self.service.update_ticket(
                "t1", {"status": "open"}, "admin@example.com"
            )
            save.assert_not_called()
        self.assertIsNotNone(result)
        self.notifications.send_email.assert_not_called()
        self.notifications.log_site_change.assert_not_called()

    def test_update_ticket_succeeds_when_save_returns_true(self):
        # Happy path: with ``_save`` returning True (the default against a
        # real tempdir), ``update_ticket`` returns the updated ticket, the
        # status lands on disk, and the submitter heads-up email + change-
        # log entry fire as before.
        ticket = self.service.update_ticket(
            "t1", {"status": "in_progress"}, "admin@example.com"
        )
        self.assertIsNotNone(ticket)
        self.assertEqual(ticket["status"], "in_progress")
        self.notifications.log_site_change.assert_called_once()

    def test_update_ticket_flattens_newlines_in_assignee(self):
        # The assignee lands in the renter's "Assigned to: ..." update email;
        # an embedded newline must not forge a second "Status: ..." line.
        with patch.object(self.service, "_enqueue_email") as enqueue:
            ticket = self.service.update_ticket(
                "t1",
                {"assigned_to": "Bob\r\nStatus: closed"},
                "admin@example.com",
            )
        self.assertEqual(ticket["assigned_to"], "bob status: closed")
        enqueue.assert_called_once()
        body = enqueue.call_args.args[1]
        self.assertIn("Assigned to: bob status: closed", body)
        self.assertNotIn("\nStatus: closed", body)

    def test_update_ticket_non_string_assignee_becomes_unassigned(self):
        ticket = self.service.update_ticket(
            "t1", {"assigned_to": 42}, "admin@example.com"
        )
        self.assertEqual(ticket["assigned_to"], "")


class TicketSetEmailUpdatesSurfacesSaveFailureTestCase(unittest.TestCase):
    """Regression: a silent ``_save`` failure inside ``set_email_updates`` must
    not append a ``ticket_email_updates_toggled`` change-log row.

    ``FileStorageService.save_json_file`` returns ``False`` on a durable-
    write failure (ENOSPC / EACCES / fsync error). Before this guard
    ``set_email_updates`` discarded that bool: the toggle was flipped on
    the in-memory row, ``notifications.log_site_change`` appended a
    ``ticket_email_updates_toggled`` entry, and the route redirected the
    user to the detail page — where the pre-toggle value would be
    immediately visible on the next request because nothing reached disk.
    The audit-log row, however, could not be unsent, and a reviewer walking
    the change log would see a mutation that never happened. Mirrors the
    surfaced-failure contract PRs #202 (``create_ticket``), #204
    (``add_photo``), #207 (``add_note``), and #208 (``update_ticket``)
    applied to the sibling write paths on this service.
    """

    def setUp(self):
        from somewheria_app.services.tickets import TicketService

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tickets_path = Path(self.tmp.name) / "tickets.json"
        # One pre-existing ticket so ``set_email_updates`` reaches the save
        # path when the toggle flips from on to off.
        self.tickets_path.write_text(
            '[{"id": "t1", "status": "open", "priority": "normal", '
            '"submitted_by": "renter@example.com", '
            '"email_updates": true, "title": "Leaky faucet", '
            '"submitter_name": "Renter", '
            '"notes": [], "created_at": "2024-01-01T00:00:00Z", '
            '"updated_at": "2024-01-01T00:00:00Z"}]',
            encoding="utf-8",
        )
        self.config = SimpleNamespace(tickets_file=self.tickets_path)
        self.storage = FileStorageService(self.config)
        self.notifications = MagicMock()
        self.service = TicketService(self.config, self.storage, self.notifications)

    def test_set_email_updates_raises_value_error_when_save_fails(self):
        with patch.object(self.storage, "save_json_file", return_value=False):
            with self.assertRaises(ValueError):
                # Flip the pre-existing ``True`` to ``False`` so the method
                # reaches the save path (a no-op POST would short-circuit
                # before ``_save`` ran at all).
                self.service.set_email_updates(
                    "t1", enabled=False, actor_email="renter@example.com"
                )
        # No change-log entry for a toggle that never persisted.
        self.notifications.log_site_change.assert_not_called()

    def test_set_email_updates_no_op_skips_save_and_returns_target(self):
        # Baseline: a POST with the ticket's current value hits neither the
        # save path nor the change-log side effect, so no ValueError even
        # in a disk-full world. Matches the pre-fix no-op semantics the
        # ``TicketSetEmailUpdatesTestCase`` suite already locks in.
        with patch.object(self.storage, "save_json_file") as save:
            result = self.service.set_email_updates(
                "t1", enabled=True, actor_email="renter@example.com"
            )
            save.assert_not_called()
        self.assertIsNotNone(result)
        self.notifications.log_site_change.assert_not_called()

    def test_set_email_updates_succeeds_when_save_returns_true(self):
        # Happy path: with ``_save`` returning True (the default against a
        # real tempdir), ``set_email_updates`` returns the updated ticket,
        # the preference lands on disk, and the change-log entry fires as
        # before.
        ticket = self.service.set_email_updates(
            "t1", enabled=False, actor_email="renter@example.com"
        )
        self.assertIsNotNone(ticket)
        self.assertFalse(ticket["email_updates"])
        self.notifications.log_site_change.assert_called_once()


class TicketServiceSavePropagatesBoolTestCase(unittest.TestCase):
    """``TicketService._save`` must return the ``save_json_file`` bool so
    callers can distinguish a durable write from a silent failure.

    Prior to this contract ``_save`` returned ``None`` unconditionally, which
    let every write side-effect downstream (admin email, submitter
    confirmation, change-log entry, JIRA mirror enqueue) run as if the write
    had succeeded. Matches the shape ``FileStorageService.save_json_file``
    already exposes.
    """

    def setUp(self):
        from somewheria_app.services.tickets import TicketService

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = SimpleNamespace(tickets_file=Path(self.tmp.name) / "tickets.json")
        self.storage = FileStorageService(self.config)
        self.service = TicketService(self.config, self.storage, MagicMock())

    def test_save_returns_true_on_successful_write(self):
        self.assertTrue(self.service._save([{"id": "t1"}]))
        self.assertTrue(self.config.tickets_file.exists())

    def test_save_returns_false_when_storage_fails(self):
        with patch.object(self.storage, "save_json_file", return_value=False):
            self.assertFalse(self.service._save([{"id": "t1"}]))


class JiraCreateWithRetriesSchedulesEveryBackoffTestCase(unittest.TestCase):
    """``TicketService._jira_create_with_retries`` must consume every entry in
    ``_jira_backoffs`` as a between-attempt wait.

    The pre-fix shape iterated the backoff tuple directly, which capped the
    retry window at 1+4=5s and left the final 16s wait as dead code — a
    transient JIRA blip whose recovery exceeded five seconds would log a
    one-shot ``Giving up`` entry and leave the ticket un-mirrored instead of
    riding out the extra 16-second wait that the "max ~21s" contract on the
    schedule was designed to provide. The fix adds a trailing attempt so N
    backoffs produce N+1 attempts and the full 1+4+16=21s window is actually
    reachable. Mirrors the equivalent regression test on the sibling
    ``ZillowPublisher._retry_worker``.
    """

    def setUp(self):
        from somewheria_app.services.tickets import TicketService

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = SimpleNamespace(tickets_file=Path(self.tmp.name) / "tickets.json")
        self.storage = FileStorageService(self.config)
        self.notifications = MagicMock()
        self.jira = MagicMock()
        self.service = TicketService(
            self.config, self.storage, self.notifications, jira=self.jira
        )

    def test_runs_four_attempts_and_sleeps_full_schedule(self):
        with patch.object(
            self.service,
            "_attempt_jira_create_once",
            side_effect=RuntimeError("down"),
        ) as attempt, patch(
            "somewheria_app.services.tickets.time.sleep", return_value=None
        ) as sleep_mock:
            self.service._jira_create_with_retries("ticket-id")
        self.assertEqual(attempt.call_count, len(self.service._jira_backoffs) + 1)
        self.assertEqual(
            [call.args[0] for call in sleep_mock.call_args_list],
            list(self.service._jira_backoffs),
        )

    def test_stops_early_on_success(self):
        # First attempt succeeds -> no sleeps, no further attempts.
        with patch.object(
            self.service, "_attempt_jira_create_once", return_value="OPS-1"
        ) as attempt, patch(
            "somewheria_app.services.tickets.time.sleep", return_value=None
        ) as sleep_mock:
            self.service._jira_create_with_retries("ticket-id")
        self.assertEqual(attempt.call_count, 1)
        sleep_mock.assert_not_called()

    def test_recovers_mid_retry_sleeps_only_before_the_successful_attempt(self):
        # Fail twice, then succeed: expect two sleeps (backoffs 0 and 1) and
        # no sleep after the successful attempt.
        results = [RuntimeError("boom"), RuntimeError("boom"), "OPS-7"]

        def _side_effect(_ticket_id):
            value = results.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

        with patch.object(
            self.service, "_attempt_jira_create_once", side_effect=_side_effect
        ) as attempt, patch(
            "somewheria_app.services.tickets.time.sleep", return_value=None
        ) as sleep_mock:
            self.service._jira_create_with_retries("ticket-id")
        self.assertEqual(attempt.call_count, 3)
        self.assertEqual(
            [call.args[0] for call in sleep_mock.call_args_list],
            list(self.service._jira_backoffs[:2]),
        )


class JiraCreateOncePersistenceFailureTestCase(unittest.TestCase):
    """Regression: ``_attempt_jira_create_once`` must surface a silent
    ``_save`` failure after the external JIRA issue has already been created.

    ``FileStorageService.save_json_file`` returns ``False`` on a durable-
    write failure (ENOSPC / EACCES / fsync error on the file backend; a
    transaction error on the SQL backend — now a bool per PR #201). Before
    this guard the pre-fix shape discarded that bool: ``self.jira.create_issue``
    had already committed the JIRA mirror externally, the local ``jira_key``
    write silently dropped on the floor, and the surrounding retry loop in
    ``_jira_create_with_retries`` saw the truthy return value and treated
    the attempt as a success. Downstream consequences:

    * ``find_by_jira_key`` can no longer route inbound JIRA webhooks to the
      local ticket (no ``jira_key`` row to match on).
    * The admin UI can't deep-link to JIRA for that ticket.
    * A later ``_enqueue_jira_create`` on the same ticket (admin re-trigger
      / restart replay) silently creates a *second* JIRA mirror because the
      local row still looks un-mirrored.

    The fix: when ``_save`` returns ``False`` after a successful
    ``create_issue``, log the orphan at ``ERROR`` level with both the JIRA
    key and the local ticket id so operators can repair the mapping by
    hand. The exception is NOT raised — raising would propagate up through
    ``_jira_create_with_retries``, which catches ``Exception`` and would
    call ``self.jira.create_issue`` again on the next attempt, creating a
    duplicate JIRA mirror on every retry. Returning the key preserves the
    "one JIRA create per enqueue" contract while still telling the operator
    something went wrong. Mirrors the surfaced-failure contract PRs #202 /
    #204 / #207 / #208 / #212 applied to the sibling TicketService write
    paths — this write path was the last unguarded one.
    """

    def setUp(self):
        from somewheria_app.services.tickets import TicketService

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tickets_path = Path(self.tmp.name) / "tickets.json"
        self.config = SimpleNamespace(tickets_file=self.tickets_path)
        self.storage = FileStorageService(self.config)
        self.notifications = MagicMock()
        self.jira = MagicMock()
        self.jira.create_issue.return_value = "OPS-42"
        self.service = TicketService(
            self.config, self.storage, self.notifications, jira=self.jira
        )
        # Seed a persisted ticket so ``get_ticket`` + the atomic re-read both
        # find a match before the save attempt fires.
        self.storage.save_json_file(
            self.tickets_path,
            [
                {
                    "id": "ticket-1",
                    "title": "Leaky faucet",
                    "status": "open",
                    "created_at": "2024-01-01T00:00:00+00:00",
                }
            ],
        )

    def test_returns_key_and_logs_error_when_save_fails(self):
        with patch.object(
            self.service, "_save", return_value=False
        ) as save_mock, patch.object(self.service, "logger") as logger_mock:
            result = self.service._attempt_jira_create_once("ticket-1")

        # The external JIRA mirror exists, so the retry loop must NOT see a
        # falsy return (that would also trip a duplicate ``create_issue`` on
        # the next attempt). Return the key the external call produced.
        self.assertEqual(result, "OPS-42")
        self.jira.create_issue.assert_called_once()
        save_mock.assert_called_once()
        # The orphan must surface at ERROR level with both identifiers so
        # operators can restore the mapping by hand.
        logger_mock.error.assert_called_once()
        error_args = logger_mock.error.call_args.args
        self.assertIn("OPS-42", error_args)
        self.assertIn("ticket-1", error_args)

    def test_does_not_raise_when_save_fails(self):
        # Must not raise: ``_jira_create_with_retries`` catches ``Exception``
        # and would call ``self.jira.create_issue`` again on the next attempt.
        with patch.object(self.service, "_save", return_value=False), patch.object(
            self.service, "logger"
        ):
            # Should not raise.
            self.service._attempt_jira_create_once("ticket-1")

    def test_retry_loop_sees_truthy_key_and_stops_on_persistence_failure(self):
        # End-to-end: when ``_save`` fails after a successful ``create_issue``,
        # the retry loop must not call ``create_issue`` a second time (which
        # would create a duplicate JIRA mirror).
        with patch.object(self.service, "_save", return_value=False), patch.object(
            self.service, "logger"
        ), patch("somewheria_app.services.tickets.time.sleep", return_value=None):
            self.service._jira_create_with_retries("ticket-1")
        self.assertEqual(self.jira.create_issue.call_count, 1)

    def test_happy_path_does_not_log_error(self):
        # Baseline: a real durable save completes, so ``_save`` returns True,
        # ``jira_key`` is persisted, and no ERROR is emitted.
        with patch.object(self.service, "logger") as logger_mock:
            result = self.service._attempt_jira_create_once("ticket-1")
        self.assertEqual(result, "OPS-42")
        logger_mock.error.assert_not_called()
        # And the persisted row now carries the jira_key.
        reloaded = self.service.get_ticket("ticket-1")
        self.assertEqual(reloaded["jira_key"], "OPS-42")


class TriggerBackgroundRefreshThreadStartFailureTestCase(unittest.TestCase):
    """Regression: ``trigger_background_refresh`` must reset its coalesce
    flag AND swallow the exception when the thread bootstrap raises.

    ``trigger_background_refresh`` sets ``_background_refresh_active = True``
    before constructing/starting the worker thread. The flag is only ever
    reset back to ``False`` inside ``_refresh_with_change_log``'s outer
    ``finally`` block — if ``threading.Thread(...)`` or ``thread.start()``
    raises (realistic cases: ``RuntimeError: can't start new thread`` at
    the OS thread limit under sustained load, ``MemoryError`` allocating
    the stack), the worker body never runs and that ``finally`` never
    fires. Without the flag reset it stays wedged ``True`` for the
    lifetime of the process: every subsequent trigger (admin mutations,
    the public ``/for-rent-refresh.json`` endpoint) coalesces into a
    no-op, and recovery requires a full process restart.

    The exception must ALSO be swallowed rather than re-raised. Callers
    ``create_property`` / ``update_property`` / ``upload_image`` all invoke
    this AFTER the upstream write has already succeeded, so a raise would
    propagate back through ``save_edit`` / ``upload_image`` and render
    "Failed to save changes. Please try again." for a mutation that DID
    land upstream — then the admin's retry reads a still-unrefreshed cache
    and gets "Property not found", 404. Matches the catch-and-log shape the
    sibling thread-bootstrap sites (``NotificationService.send_email_async``,
    ``TicketService._enqueue_email`` / ``_enqueue_jira_create``, and
    ``_send_crash_email_async``) all use, which the 4 "mirrors PR #220"
    comments across the codebase already describe this method as using.
    """

    def setUp(self):
        self.notifications = Mock()
        self.config = SimpleNamespace(
            api_base_url="https://api.example.com",
            upload_dir=Path(tempfile.gettempdir()),
        )
        self.service = PropertyService(self.config, self.notifications)

    def test_flag_cleared_when_thread_start_raises(self):
        # Pop the test-only ``DISABLE_BACKGROUND_THREADS`` hatch so this test
        # exercises the real threading.Thread bootstrap path. With the hatch
        # set, ``trigger_background_refresh`` runs ``_refresh_with_change_log``
        # inline instead and never touches ``threading.Thread``. Mirrors
        # ``TicketEnqueueThreadBootstrapTestCase``'s same env-pop pattern.
        os.environ.pop("DISABLE_BACKGROUND_THREADS", None)
        try:
            with patch(
                "somewheria_app.services.properties.threading.Thread"
            ) as thread_cls:
                thread_instance = MagicMock()
                thread_instance.start.side_effect = RuntimeError("can't start new thread")
                thread_cls.return_value = thread_instance
                # The caller must NOT see the RuntimeError — the upstream
                # mutation that triggered this has already succeeded, so a
                # raise would render a misleading "save failed" to the admin.
                self.service.trigger_background_refresh("admin@example.com")

            # The flag must be reset so the next trigger can take another shot.
            self.assertFalse(self.service._background_refresh_active)
        finally:
            os.environ["DISABLE_BACKGROUND_THREADS"] = "1"

    def test_flag_cleared_when_thread_construction_raises(self):
        # See ``test_flag_cleared_when_thread_start_raises`` for the env-pop
        # rationale.
        os.environ.pop("DISABLE_BACKGROUND_THREADS", None)
        try:
            with patch(
                "somewheria_app.services.properties.threading.Thread",
                side_effect=RuntimeError("thread construction failed"),
            ):
                # Swallowed — see ``test_flag_cleared_when_thread_start_raises``.
                self.service.trigger_background_refresh("admin@example.com")

            self.assertFalse(self.service._background_refresh_active)
        finally:
            os.environ["DISABLE_BACKGROUND_THREADS"] = "1"

    def test_followup_trigger_still_fires_after_start_failure(self):
        # End-to-end: a failed bootstrap must not permanently disable the
        # coalesce path. A second call should proceed to construct and
        # start a thread.
        # See ``test_flag_cleared_when_thread_start_raises`` for the env-pop
        # rationale.
        os.environ.pop("DISABLE_BACKGROUND_THREADS", None)
        try:
            with patch(
                "somewheria_app.services.properties.threading.Thread"
            ) as thread_cls:
                failing_thread = MagicMock()
                failing_thread.start.side_effect = RuntimeError("can't start new thread")
                good_thread = MagicMock()
                thread_cls.side_effect = [failing_thread, good_thread]
                # First attempt: swallowed.
                self.service.trigger_background_refresh("admin@example.com")
                # Second attempt proceeds and calls start() on the second Thread.
                self.service.trigger_background_refresh("admin@example.com")

            self.assertEqual(thread_cls.call_count, 2)
            good_thread.start.assert_called_once()
        finally:
            os.environ["DISABLE_BACKGROUND_THREADS"] = "1"


class TicketEnqueueThreadBootstrapTestCase(unittest.TestCase):
    """Regression: ``_enqueue_email`` and ``_enqueue_jira_create`` must swallow
    a failure of the thread bootstrap itself.

    Both wrappers are fire-and-forget — the worker body has its own
    try/except, but the worker body never runs when
    ``threading.Thread(...)`` or ``.start()`` raises (realistic cases:
    ``RuntimeError: can't start new thread`` at the OS thread limit under
    sustained load, ``MemoryError`` allocating the stack). The enqueue site
    is the only place that can catch that. Without the guard, a bootstrap
    failure propagates through ``create_ticket`` / ``add_note`` AFTER the
    ticket or note has already been persisted, 503'ing the request via the
    global crash handler even though the submission IS on disk and visible
    on the next page load — and for JIRA, the module's own contract says
    "JIRA being down MUST NOT block ticket creation". Mirrors PR #221
    (``NotificationService.send_email_async``) and PR #220
    (``trigger_background_refresh``).
    """

    def setUp(self):
        from somewheria_app.services.tickets import TicketService

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = SimpleNamespace(tickets_file=Path(self.tmp.name) / "tickets.json")
        self.storage = FileStorageService(self.config)
        self.notifications = MagicMock()
        self.jira = MagicMock()
        self.service = TicketService(
            self.config, self.storage, self.notifications, jira=self.jira
        )

    def test_enqueue_email_swallows_thread_start_failure(self):
        os.environ.pop("DISABLE_BACKGROUND_THREADS", None)
        try:
            with patch(
                "somewheria_app.services.tickets.threading.Thread"
            ) as thread_ctor:
                thread_instance = Mock()
                thread_instance.start.side_effect = RuntimeError("can't start new thread")
                thread_ctor.return_value = thread_instance
                # Must not raise.
                self.service._enqueue_email("Subject", "Body")
        finally:
            os.environ["DISABLE_BACKGROUND_THREADS"] = "1"

    def test_enqueue_email_swallows_thread_construction_failure(self):
        os.environ.pop("DISABLE_BACKGROUND_THREADS", None)
        try:
            with patch(
                "somewheria_app.services.tickets.threading.Thread",
                side_effect=RuntimeError("thread construction failed"),
            ):
                # Must not raise.
                self.service._enqueue_email("Subject", "Body")
        finally:
            os.environ["DISABLE_BACKGROUND_THREADS"] = "1"

    def test_enqueue_jira_create_swallows_thread_start_failure(self):
        os.environ.pop("DISABLE_BACKGROUND_THREADS", None)
        try:
            with patch(
                "somewheria_app.services.tickets.threading.Thread"
            ) as thread_ctor:
                thread_instance = Mock()
                thread_instance.start.side_effect = RuntimeError("can't start new thread")
                thread_ctor.return_value = thread_instance
                # Must not raise.
                self.service._enqueue_jira_create("ticket-abcdef12")
        finally:
            os.environ["DISABLE_BACKGROUND_THREADS"] = "1"

    def test_enqueue_jira_create_swallows_thread_construction_failure(self):
        os.environ.pop("DISABLE_BACKGROUND_THREADS", None)
        try:
            with patch(
                "somewheria_app.services.tickets.threading.Thread",
                side_effect=RuntimeError("thread construction failed"),
            ):
                # Must not raise.
                self.service._enqueue_jira_create("ticket-abcdef12")
        finally:
            os.environ["DISABLE_BACKGROUND_THREADS"] = "1"


class TicketPhotoMetadataStrippingTestCase(unittest.TestCase):
    """``TicketService.add_photo`` must not publish camera metadata.

    Ticket photos are served unauthenticated from ``static/uploads/tickets``
    and are usually phone shots taken inside the renter's home, so a
    byte-for-byte write leaked EXIF GPS coordinates to anyone holding the
    URL. ``_reencode_ticket_photo`` rebuilds the image from pixels only.
    """

    @staticmethod
    def _exif_with_gps(orientation=None):
        from PIL import Image

        exif = Image.Exif()
        exif[0x010F] = "PhoneMakerCo"  # Make
        exif[0x8825] = {1: "N", 2: (45.0, 30.0, 0.0)}  # GPS IFD
        if orientation is not None:
            exif[0x0112] = orientation
        return exif

    def _encode(self, fmt, **kwargs):
        from io import BytesIO

        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (40, 20), "red").save(buf, format=fmt, **kwargs)
        return buf.getvalue()

    def test_strips_exif_and_gps_from_still_formats(self):
        from io import BytesIO

        from PIL import Image, PngImagePlugin

        from somewheria_app.services.tickets import _reencode_ticket_photo

        png_info = PngImagePlugin.PngInfo()
        png_info.add_text("Comment", "home-address-here")
        cases = [
            ("jpg", "JPEG", {"exif": self._exif_with_gps()}),
            ("webp", "WEBP", {"exif": self._exif_with_gps()}),
            ("png", "PNG", {"exif": self._exif_with_gps(), "pnginfo": png_info}),
        ]
        for ext, fmt, kwargs in cases:
            with self.subTest(ext=ext):
                raw = self._encode(fmt, **kwargs)
                self.assertIn(b"PhoneMakerCo", raw)  # sanity: fixture carries EXIF
                out = _reencode_ticket_photo(raw, ext)
                self.assertNotIn(b"PhoneMakerCo", out)
                self.assertNotIn(b"home-address-here", out)
                with Image.open(BytesIO(out)) as image:
                    self.assertEqual(image.format, fmt)
                    self.assertEqual(dict(image.getexif()), {})
                    self.assertNotIn(0x8825, image.getexif().get_ifd(0x8825) or {})

    def test_bakes_in_exif_orientation(self):
        from io import BytesIO

        from PIL import Image

        from somewheria_app.services.tickets import _reencode_ticket_photo

        # Orientation 6 = rotate 90° CW on display; the stored 40x20 raster
        # must come out 20x40 once the tag is gone.
        raw = self._encode("JPEG", exif=self._exif_with_gps(orientation=6))
        with Image.open(BytesIO(_reencode_ticket_photo(raw, "jpg"))) as image:
            self.assertEqual(image.size, (20, 40))

    def test_output_format_follows_extension(self):
        from io import BytesIO

        from PIL import Image

        from somewheria_app.services.tickets import _reencode_ticket_photo

        buf = BytesIO()
        Image.new("RGBA", (8, 8), (0, 0, 255, 128)).save(buf, format="PNG")
        with Image.open(BytesIO(_reencode_ticket_photo(buf.getvalue(), "jpeg"))) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(image.mode, "RGB")

    def test_animated_gif_keeps_frames_and_drops_comment(self):
        from io import BytesIO

        from PIL import Image

        from somewheria_app.services.tickets import _reencode_ticket_photo

        frames = [Image.new("RGB", (10, 10), c) for c in ("red", "green", "blue")]
        buf = BytesIO()
        frames[0].save(
            buf, format="GIF", save_all=True, append_images=frames[1:],
            duration=50, loop=0, comment=b"hidden-comment",
        )
        out = _reencode_ticket_photo(buf.getvalue(), "gif")
        self.assertNotIn(b"hidden-comment", out)
        with Image.open(BytesIO(out)) as image:
            self.assertEqual(image.n_frames, 3)

    def test_rejects_animation_whose_total_pixels_exceed_cap(self):
        from io import BytesIO

        from PIL import Image

        from somewheria_app.services.tickets import _reencode_ticket_photo

        frames = [Image.new("RGB", (4000, 4000), c) for c in ("red", "green")]
        buf = BytesIO()
        frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:])
        with self.assertRaises(UploadValidationError):
            _reencode_ticket_photo(buf.getvalue(), "gif")

    def test_add_photo_writes_stripped_bytes_to_disk(self):
        from io import BytesIO

        from somewheria_app.services.tickets import TicketService

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config = SimpleNamespace(ticket_upload_dir=tmp_path / "tickets")
            storage = MagicMock()
            storage.atomic.return_value.__enter__ = Mock(return_value=None)
            storage.atomic.return_value.__exit__ = Mock(return_value=False)
            written = {}

            def _save_binary(path, data):
                written["data"] = data
                return True

            storage.save_binary_file.side_effect = _save_binary
            service = TicketService(config, storage, MagicMock())
            service._load = Mock(return_value=[{"id": "abc123", "photos": []}])
            service._save = Mock(return_value=True)

            upload = SimpleNamespace(
                filename="leak.jpg",
                stream=BytesIO(self._encode("JPEG", exif=self._exif_with_gps())),
            )
            result = service.add_photo("abc123", upload, "renter@example.com")

        self.assertIsNotNone(result)
        self.assertIn("data", written)
        self.assertNotIn(b"PhoneMakerCo", written["data"])


if __name__ == "__main__":
    unittest.main()
