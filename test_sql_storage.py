"""End-to-end tests for ``SqlStorageService``.

These exercise the SQLite-backed storage backend that activates when
``USE_SQLITE_STORAGE=1``. The scaffold landed without test coverage and
subsequently fell behind ``FileStorageService`` (it was missing lead-capture
and binary-file methods). These tests pin both the schema and the public
API parity so the feature flag is safe to flip in production.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from somewheria_app.services.sql_storage import SqlStorageService


def _make_config(base: Path) -> SimpleNamespace:
    return SimpleNamespace(
        registration_file=base / "pending_registrations.json",
        user_roles_file=base / "user_roles.json",
        renter_profile_file=base / "renter_profiles.json",
        contracts_file=base / "renter_contracts.json",
        tickets_file=base / "tickets.json",
        lead_capture_file=base / "pending_lead_captures.json",
        # ``SqlStorageService._path_key`` compares the incoming path against
        # every configured storage file, including the hidden-listings JSON,
        # so this attribute has to be present for the unknown-path shim tests
        # to even reach their assertion. Adding a new storage bucket without
        # extending this fixture broke CI on main; keep every file the shim
        # references listed here.
        hidden_listings_file=base / "hidden_listings.json",
        sqlite_file=base / "test.sqlite3",
    )


class SqlStorageBaseTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.config = _make_config(self.base)
        self.storage = SqlStorageService(self.config)


class UserRolesTestCase(SqlStorageBaseTestCase):
    def test_set_and_get_role(self):
        self.storage.set_user_role("Admin@Example.com", "admin")
        roles = self.storage.get_user_roles()
        self.assertEqual(roles, {"admin@example.com": "admin"})

    def test_set_user_role_returns_true_on_commit(self):
        # API parity with the file backend's new bool contract: a durable
        # write returns True so the admin routes can gate the "User added
        # as X." / "Role updated to Y." success banner on an actual
        # commit instead of lying.
        self.assertTrue(self.storage.set_user_role("Admin@Example.com", "admin"))

    def test_set_user_role_returns_false_on_sqlite_error(self):
        # A ``db.transaction()`` that raises (locked db, I/O error) used
        # to propagate straight through the admin routes to the crash
        # handler's empty 503 — the write never persisted AND the admin
        # got no actionable feedback. Returning ``False`` matches the
        # file backend's new ``bool`` contract and lets the admin UI
        # render a visible error instead. Mirrors the catch-and-log
        # shape ``save_renter_contracts`` / ``save_renter_profiles``
        # already apply on the SQL backend.
        import unittest.mock as mock

        class _Boom(Exception):
            pass

        with mock.patch.object(
            self.storage.db, "transaction", side_effect=_Boom("locked")
        ):
            self.assertFalse(self.storage.set_user_role("admin@example.com", "admin"))

    def test_delete_user_role_records_tombstone(self):
        self.storage.set_user_role("user@example.com", "renter")
        existed = self.storage.delete_user_role("user@example.com")
        self.assertTrue(existed)
        # Tombstone "revoked" must persist so env-var fallbacks can't silently
        # restore access. The role isn't removed outright.
        self.assertEqual(
            self.storage.get_user_roles(), {"user@example.com": "revoked"}
        )

    def test_delete_user_role_returns_false_when_absent(self):
        existed = self.storage.delete_user_role("ghost@example.com")
        self.assertFalse(existed)
        # A truly unknown email must NOT leave a phantom tombstone: the
        # user_roles table stays empty so the file doesn't grow every time
        # an admin mistypes a delete target.
        self.assertEqual(self.storage.get_user_roles(), {})

    def test_delete_user_role_tombstones_env_only_user(self):
        # An admin listed only in ADMIN_USERS used to be tombstoned but the
        # route was told "User not found" because no pre-write file row
        # existed. Env membership now counts as "known", so the route sees
        # the deactivation reflected accurately.
        self.config.admin_users = ["env-admin@example.com"]
        existed = self.storage.delete_user_role("env-admin@example.com")
        self.assertTrue(existed)
        self.assertEqual(
            self.storage.get_user_roles(), {"env-admin@example.com": "revoked"}
        )

    def test_delete_user_role_returns_false_when_already_revoked(self):
        self.storage.set_user_role("user@example.com", "renter")
        self.assertTrue(self.storage.delete_user_role("user@example.com"))
        # Second delete: already tombstoned, so no new deactivation to report.
        self.assertFalse(self.storage.delete_user_role("user@example.com"))
        self.assertEqual(
            self.storage.get_user_roles(), {"user@example.com": "revoked"}
        )

    def test_delete_user_role_returns_false_on_sqlite_error(self):
        # API parity with ``set_user_role`` (same table, sibling method) and
        # with ``FileStorageService.delete_user_role``'s bool contract: a
        # ``db.transaction()`` failure (locked db, disk full, I/O error) used
        # to propagate straight through /admin/dashboard + /admin/users to
        # the crash handler's empty 503, leaving the admin with no actionable
        # feedback. Returning ``False`` lets the route fall through to the
        # existing "User not found." branch — misleading on its own, but
        # strictly better than a bare 503, and the storage logger still
        # records the underlying error for post-mortem triage.
        import unittest.mock as mock

        self.storage.set_user_role("user@example.com", "renter")

        class _Boom(Exception):
            pass

        with mock.patch.object(
            self.storage.db, "transaction", side_effect=_Boom("locked")
        ):
            self.assertFalse(self.storage.delete_user_role("user@example.com"))

    def test_get_user_roles_drops_non_string_email_or_role(self):
        # SQLite's TEXT affinity coerces numeric inserts to text, but a raw
        # BLOB inserted into a TEXT column round-trips back as ``bytes`` — a
        # hand-inserted BLOB (or a raw-SQL edit slipping some other type in
        # via a schema tweak) would otherwise reach ``AuthService.get_user_role``,
        # whose ``email.lower()`` crashes on non-strings and takes out the
        # admin UI via the crash handler's empty 503. Matches the isinstance
        # guard PR #152 added on the file backend.
        self.storage.set_user_role("keep@example.com", "admin")
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO user_roles(email, role) VALUES (?, ?)",
                (b"blob-email@example.com", "renter"),
            )
            conn.execute(
                "INSERT INTO user_roles(email, role) VALUES (?, ?)",
                ("blob-role@example.com", b"renter"),
            )
        self.assertEqual(
            self.storage.get_user_roles(), {"keep@example.com": "admin"}
        )

    def test_get_user_roles_normalizes_mixed_case_email_keys(self):
        # ``set_user_role`` / ``_replace_user_roles`` lowercase on write, but
        # the ``email TEXT PRIMARY KEY`` schema uses the default BINARY
        # collation, so a raw-SQL insert can co-habit ``Alice@Example.com``
        # alongside ``alice@example.com`` without conflict.
        # ``AuthService.get_user_role`` lowercases its lookup email and then
        # checks ``email in user_roles`` — a stored mixed-case key was never
        # reachable, even though ``/admin/users`` kept surfacing the row (via
        # ``all_user_roles``'s own lower-on-read merge). Verify keys come back
        # lowercased, and that mixed-case duplicates MERGE under the same
        # lowered key (later entry wins) rather than remaining as dead
        # unreachable rows. Mirrors the file-backend normalization added in
        # this change.
        self.storage.set_user_role("alice@example.com", "renter")
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO user_roles(email, role) VALUES (?, ?)",
                ("Alice@Example.com", "admin"),
            )
            conn.execute(
                "INSERT INTO user_roles(email, role) VALUES (?, ?)",
                ("BOB@Example.com", "high_admin"),
            )
            conn.execute(
                "INSERT INTO user_roles(email, role) VALUES (?, ?)",
                ("REVOKED@Example.com", "revoked"),
            )
        loaded = self.storage.get_user_roles()
        self.assertEqual(
            loaded,
            {
                # alice: both lowered + mixed-case present; later-written
                # row (admin via raw INSERT) wins per lowered key.
                "alice@example.com": "admin",
                "bob@example.com": "high_admin",
                "revoked@example.com": "revoked",
            },
        )

    def test_get_user_roles_strips_whitespace_from_email_keys(self):
        # ``set_user_role`` lowercases but does NOT strip on write, so in
        # production a stored row never carries whitespace — but a raw-SQL
        # insert / pre-normalization migration can still carry a key like
        # ``" alice@example.com "`` that ``AuthService.get_user_role`` can
        # never reach (its lookup email is ``.strip().lower()``-ed by every
        # call site). The row sits in the table while ``all_user_roles``
        # still surfaces it to ``/admin/users`` under the leading-space key —
        # admins can SEE the role but no OAuth login matches it. Rows that
        # differ only in whitespace/case merge under the same stripped+lowered
        # key (last-wins), mirroring the file-backend guard and the
        # ``get_renter_profiles`` / ``get_renter_contracts`` contract.
        self.storage.set_user_role("alice@example.com", "renter")
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO user_roles(email, role) VALUES (?, ?)",
                (" alice@example.com ", "admin"),
            )
            conn.execute(
                "INSERT INTO user_roles(email, role) VALUES (?, ?)",
                ("\tbob@example.com\n", "high_admin"),
            )
        loaded = self.storage.get_user_roles()
        self.assertEqual(
            loaded,
            {
                # alice: lowered + whitespace-wrapped; the raw-SQL row was
                # written after the set_user_role call, so per last-wins
                # under the same stripped+lowered key it carries ``admin``.
                "alice@example.com": "admin",
                "bob@example.com": "high_admin",
            },
        )

    def test_get_user_roles_drops_empty_string_email_key(self):
        # Mirrors ``test_get_renter_profiles_drops_empty_string_email_key``
        # and ``test_get_renter_contracts_drops_empty_string_email_key``:
        # a raw-SQL row keyed as ``""`` (or whitespace-only) would otherwise
        # be reachable by any broken session whose ``current_user_email()``
        # resolves to ``""``. ``_refresh_session_role`` keeps the cached
        # role on a storage failure (PR #175), so such a session can still
        # exercise ``admin_dashboard_combined`` / ``admin_users`` /
        # ``admin_registrations`` call sites that reach for
        # ``AuthService.get_user_role``. Without the drop, a tampered
        # ``""``-keyed role row could silently grant elevated privileges to
        # any broken session. The next legitimate write cleans the row off
        # disk because the saved map doesn't carry the key.
        self.storage.set_user_role("admin@example.com", "admin")
        self.storage.set_user_role("renter@example.com", "renter")
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO user_roles(email, role) VALUES (?, ?)",
                ("", "high_admin"),
            )
            conn.execute(
                "INSERT INTO user_roles(email, role) VALUES (?, ?)",
                ("   ", "admin"),
            )
        loaded = self.storage.get_user_roles()
        self.assertEqual(
            loaded,
            {
                "admin@example.com": "admin",
                "renter@example.com": "renter",
            },
        )


class PendingRegistrationsTestCase(SqlStorageBaseTestCase):
    def test_add_and_get(self):
        self.storage.add_pending_registration(
            {"email": "Alice@Example.com", "name": "Alice"}
        )
        rows = self.storage.get_pending_registrations()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["email"], "Alice@Example.com")
        self.assertEqual(rows[0]["name"], "Alice")

    def test_remove_pending_registration(self):
        self.storage.add_pending_registration({"email": "a@example.com"})
        self.storage.add_pending_registration({"email": "b@example.com"})
        self.assertTrue(self.storage.remove_pending_registration("A@Example.com"))
        rows = self.storage.get_pending_registrations()
        self.assertEqual({r["email"] for r in rows}, {"b@example.com"})

    def test_remove_pending_registration_returns_false_on_sqlite_failure(self):
        # API parity with ``FileStorageService.remove_pending_registration``:
        # the admin approve/reject route uses this bool to suppress the
        # user-visible "Registration Approved" / "Rejected" email when the
        # removal didn't actually persist. The pre-fix shape let the
        # transaction exception propagate up to the crash handler's empty
        # 503, which still sent no email but also lost the admin's error
        # context — False lets ``admin_registrations`` render a visible
        # retry prompt instead.
        self.storage.add_pending_registration({"email": "a@example.com"})
        with patch.object(self.storage.db, "transaction", side_effect=RuntimeError("db locked")):
            self.assertFalse(self.storage.remove_pending_registration("a@example.com"))
        # The row is still there — the failure didn't partially succeed.
        rows = self.storage.get_pending_registrations()
        self.assertEqual({r["email"] for r in rows}, {"a@example.com"})

    def test_add_pending_registration_dedupes_and_reports_new(self):
        self.assertTrue(
            self.storage.add_pending_registration({"email": "Dup@Example.com", "name": "First"})
        )
        self.assertFalse(
            self.storage.add_pending_registration({"email": "dup@example.com", "name": "Second"})
        )
        rows = self.storage.get_pending_registrations()
        self.assertEqual(len(rows), 1)
        # The original payload is preserved; the duplicate does not overwrite it.
        self.assertEqual(rows[0]["name"], "First")

    def test_add_pending_registration_returns_false_on_sqlite_failure(self):
        # API parity with ``FileStorageService.add_pending_registration``:
        # a transaction exception used to propagate up through the
        # anonymous ``/register`` POST to the crash handler's empty 503.
        # Returning ``False`` lets the ``register`` route fall through to
        # the same success template without firing the admin email,
        # matching what the file backend's silent-save-failure path
        # already does. Mirrors the catch-and-log shape
        # ``remove_pending_registration`` applies for the same table.
        with patch.object(
            self.storage.db, "transaction", side_effect=RuntimeError("db locked")
        ):
            self.assertFalse(
                self.storage.add_pending_registration(
                    {"email": "boom@example.com", "name": "Boom"}
                )
            )
        # The failure was not silently partial: no row leaked through.
        self.assertEqual(self.storage.get_pending_registrations(), [])

    def test_get_pending_registrations_drops_non_dict_payloads(self):
        # A payload column that deserializes to something other than a dict
        # (e.g. hand-edited row storing ``"null"``, ``"42"``, or a JSON array)
        # must not crash the admin UI when it iterates ``.get("email")`` on
        # each entry. Matches the isinstance(dict) guard on the file backend
        # and the same-shape guard PR #144 added to ``recent_listing_activity``.
        self.storage.add_pending_registration({"email": "keep@example.com"})
        # Bypass the service so we can insert a deliberately malformed payload
        # into the underlying table without the API path rejecting it.
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO pending_registrations(email, payload) VALUES (?, ?)",
                ("garbage@example.com", '"not a dict"'),
            )
            conn.execute(
                "INSERT INTO pending_registrations(email, payload) VALUES (?, ?)",
                ("null@example.com", "null"),
            )
        rows = self.storage.get_pending_registrations()
        self.assertEqual(rows, [{"email": "keep@example.com"}])

    def test_get_pending_registrations_drops_malformed_json_payloads(self):
        # A payload column corrupted to text that isn't valid JSON at all
        # (a truncated INSERT, on-disk corruption, someone hand-editing the
        # DB with a text editor) must not raise ``JSONDecodeError`` out to
        # the crash handler's empty 503. The non-dict guard alone leaves
        # this gap because ``json.loads`` runs before ``isinstance`` — that
        # is what ``_safe_loads`` closes. Mirrors the try/except that
        # ``analytics.recent_listing_activity`` already applies to the
        # JSONL change log.
        self.storage.add_pending_registration({"email": "keep@example.com"})
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO pending_registrations(email, payload) VALUES (?, ?)",
                ("truncated@example.com", '{"email": "trunca'),
            )
            conn.execute(
                "INSERT INTO pending_registrations(email, payload) VALUES (?, ?)",
                ("text@example.com", "not-json-at-all"),
            )
        rows = self.storage.get_pending_registrations()
        self.assertEqual(rows, [{"email": "keep@example.com"}])

    def test_get_pending_registrations_drops_non_string_email_field(self):
        # The payload deserializes to a dict, but its ``email`` field is a
        # truthy non-string (an integer, a bool). Every caller then reaches
        # for ``(item.get("email") or "").lower()`` — the ``or ""`` idiom
        # only rescues falsy values, so a hand-edited row like
        # ``{"email": 5}`` sails past it and raises AttributeError inside
        # ``.lower()``, 503'ing the /admin/registrations approve/reject POST
        # via the crash handler. Mirrors the same-shape guard on the file
        # backend added in this change.
        self.storage.add_pending_registration({"email": "keep@example.com"})
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO pending_registrations(email, payload) VALUES (?, ?)",
                ("int@example.com", '{"email": 12345}'),
            )
            conn.execute(
                "INSERT INTO pending_registrations(email, payload) VALUES (?, ?)",
                ("bool@example.com", '{"email": true}'),
            )
            conn.execute(
                "INSERT INTO pending_registrations(email, payload) VALUES (?, ?)",
                ("list@example.com", '{"email": ["a@b.com"]}'),
            )
            # A missing key or ``null`` email is unreachable but harmless —
            # keep both so the admin can still see and hand-repair them.
            conn.execute(
                "INSERT INTO pending_registrations(email, payload) VALUES (?, ?)",
                ("nullv@example.com", '{"email": null, "name": "N"}'),
            )
            conn.execute(
                "INSERT INTO pending_registrations(email, payload) VALUES (?, ?)",
                ("miss@example.com", '{"name": "M"}'),
            )
        rows = self.storage.get_pending_registrations()
        self.assertIn({"email": "keep@example.com"}, rows)
        self.assertIn({"email": None, "name": "N"}, rows)
        self.assertIn({"name": "M"}, rows)
        # Non-string-email rows dropped.
        emails = [r.get("email") for r in rows]
        self.assertNotIn(12345, emails)
        self.assertNotIn(True, emails)
        self.assertNotIn(["a@b.com"], emails)


class RenterProfilesTestCase(SqlStorageBaseTestCase):
    def test_save_and_get(self):
        result = self.storage.save_renter_profiles(
            {"renter@example.com": {"name": "Renter R"}}
        )
        # ``save_renter_profiles`` returns a bool matching the ``save_json_file``
        # contract (PR #201): True on a durable write so the ``renter_profile``
        # route only renders "Profile updated." when the row reached disk.
        self.assertTrue(result)
        profiles = self.storage.get_renter_profiles()
        self.assertEqual(profiles, {"renter@example.com": {"name": "Renter R"}})

    def test_save_returns_false_on_sqlite_failure(self):
        # Parity with ``FileStorageService.save_renter_profiles`` (which
        # propagates ``save_json_file``'s bool): a transaction error on the
        # SQL backend must surface as False, not raise. ``renter_profile``
        # POST uses the bool to suppress the misleading "Profile updated."
        # banner when the write was lost.
        from unittest.mock import patch
        with patch.object(
            self.storage.db, "transaction", side_effect=RuntimeError("locked")
        ):
            self.assertFalse(
                self.storage.save_renter_profiles(
                    {"renter@example.com": {"name": "Renter R"}}
                )
            )

    def test_get_renter_profiles_drops_non_dict_payloads(self):
        # A ``profile`` column that deserializes to something other than a
        # dict (a hand-edited row storing ``"null"``, a JSON array, or a
        # scalar) must not crash the ``renter_profile`` route or the
        # ``_renter_email_default`` helper, both of which call ``.get(...)``
        # / mutate keys on each value. Matches the FileStorageService guard
        # and the same-shape guard on the tickets / lead-captures tables
        # landed in PRs #146 / #147.
        self.storage.save_renter_profiles(
            {"keep@example.com": {"name": "Renter R"}}
        )
        # Bypass the service so we can insert deliberately malformed payloads
        # into the underlying table.
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO renter_profiles(email, profile) VALUES (?, ?)",
                ("garbage@example.com", '"not a dict"'),
            )
            conn.execute(
                "INSERT INTO renter_profiles(email, profile) VALUES (?, ?)",
                ("null@example.com", "null"),
            )
            conn.execute(
                "INSERT INTO renter_profiles(email, profile) VALUES (?, ?)",
                ("list@example.com", "[1, 2, 3]"),
            )
        profiles = self.storage.get_renter_profiles()
        self.assertEqual(profiles, {"keep@example.com": {"name": "Renter R"}})

    def test_get_renter_profiles_normalizes_mixed_case_email_keys(self):
        # ``save_renter_profiles`` already lowercases on write, so in normal
        # operation keys come back lowercase already. A raw-SQL insert /
        # pre-normalization migration row can still carry a mixed-case
        # ``Foo@Bar.com`` that the renter-profile route's lowered-email
        # lookup then misses — the renter sees a blank form, overwrites with
        # new values, and the mixed-case row sits in the table as dead
        # weight. Verify keys come back lowercased, and that mixed-case
        # duplicates MERGE field-wise under the same lowered key rather than
        # letting the later row clobber the earlier fields outright. Mirrors
        # ``test_get_renter_contracts_normalizes_mixed_case_email_keys``.
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO renter_profiles(email, profile) VALUES (?, ?)",
                ("Foo@Bar.com", '{"name": "Original", "contact": "555-0100"}'),
            )
            conn.execute(
                "INSERT INTO renter_profiles(email, profile) VALUES (?, ?)",
                ("foo@bar.com", '{"name": "Updated"}'),
            )
            conn.execute(
                "INSERT INTO renter_profiles(email, profile) VALUES (?, ?)",
                ("BAZ@Example.com", '{"name": "Baz"}'),
            )
        out = self.storage.get_renter_profiles()
        self.assertEqual(set(out), {"foo@bar.com", "baz@example.com"})
        # Later-row ``name`` wins; earlier-row ``contact`` survives because
        # the later row didn't carry that field (dict.update semantics).
        self.assertEqual(
            out["foo@bar.com"],
            {"name": "Updated", "contact": "555-0100"},
        )
        self.assertEqual(out["baz@example.com"], {"name": "Baz"})

    def test_get_renter_profiles_drops_empty_string_email_key(self):
        # Mirrors the file-backend test. A ``renter_profile`` POST on a
        # broken session (``current_user_email()`` returns ``""`` when the
        # stored session email is a non-string, and PR #175 keeps the cached
        # ``renter`` role on a storage failure so such a session can still
        # reach the POST) can persist ``profiles[""] = {...}``, and the next
        # broken session would read that same ``""``-keyed profile as their
        # own. The read-side filter drops the row so it's unreachable through
        # legitimate lookups; the next ``save_renter_profiles`` call cleans
        # the table (``DELETE FROM renter_profiles`` + fresh inserts).
        self.storage.save_renter_profiles(
            {"keep@example.com": {"name": "Renter R"}}
        )
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO renter_profiles(email, profile) VALUES (?, ?)",
                ("", '{"name": "leaked"}'),
            )
            conn.execute(
                "INSERT INTO renter_profiles(email, profile) VALUES (?, ?)",
                ("   ", '{"name": "whitespace-only"}'),
            )
        profiles = self.storage.get_renter_profiles()
        self.assertEqual(profiles, {"keep@example.com": {"name": "Renter R"}})

    def test_get_renter_profiles_drops_malformed_json_payloads(self):
        # A ``profile`` column containing text that isn't valid JSON at all
        # (a truncated INSERT, on-disk corruption) must not raise
        # ``JSONDecodeError`` out to the crash handler's empty 503 — the
        # ``renter_profile`` route and ``_renter_email_default`` both iterate
        # the returned mapping. ``_safe_loads`` swallows the decode error and
        # drops the row, matching the try/except ``load_json_file`` applies
        # on the file backend.
        self.storage.save_renter_profiles(
            {"keep@example.com": {"name": "Renter R"}}
        )
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO renter_profiles(email, profile) VALUES (?, ?)",
                ("truncated@example.com", '{"name":'),
            )
            conn.execute(
                "INSERT INTO renter_profiles(email, profile) VALUES (?, ?)",
                ("garbage@example.com", "not-json-at-all"),
            )
        profiles = self.storage.get_renter_profiles()
        self.assertEqual(profiles, {"keep@example.com": {"name": "Renter R"}})


class RenterContractsTestCase(SqlStorageBaseTestCase):
    def test_save_and_get_preserves_order(self):
        contracts = {
            "renter@example.com": [
                {"contract_id": "a"},
                {"contract_id": "b"},
                {"contract_id": "c"},
            ]
        }
        result = self.storage.save_renter_contracts(contracts)
        # ``save_renter_contracts`` returns a bool matching the
        # ``save_json_file`` contract (PR #201): True on a durable write so
        # ``admin_contracts`` only renders "Contract added…" when the row
        # reached disk (and skips the PDF orphan-cleanup branch).
        self.assertTrue(result)
        out = self.storage.get_renter_contracts()
        self.assertEqual(
            [c["contract_id"] for c in out["renter@example.com"]],
            ["a", "b", "c"],
        )

    def test_save_returns_false_on_sqlite_failure(self):
        # Parity with ``FileStorageService.save_renter_contracts``: a
        # transaction error on the SQL backend must surface as False, not
        # raise. ``admin_contracts`` uses the bool to clean up the orphan
        # PDF when the row save fails.
        from unittest.mock import patch
        with patch.object(
            self.storage.db, "transaction", side_effect=RuntimeError("locked")
        ):
            self.assertFalse(
                self.storage.save_renter_contracts(
                    {"renter@example.com": [{"id": "c1"}]}
                )
            )

    def test_get_renter_contracts_drops_non_dict_payloads(self):
        # A ``contract`` column that deserializes to something other than a
        # dict (a hand-edited row storing ``"null"``, a JSON array, or a
        # scalar) must not crash the admin contracts UI, the CSV export, or
        # ``_backfill_contract_ids`` — all iterate with ``.get(...)`` per
        # entry. Matches the FileStorageService guard and the same-shape
        # guards on the tickets / lead-captures tables landed in PRs #146 /
        # #147.
        self.storage.save_renter_contracts(
            {"renter@example.com": [{"id": "c1"}]}
        )
        # Bypass the service so we can insert deliberately malformed
        # contract rows straight into the underlying table.
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("renter@example.com", 1, '"not a dict"'),
            )
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("renter@example.com", 2, "null"),
            )
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("renter@example.com", 3, "[1, 2, 3]"),
            )
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("other@example.com", 0, '"junk"'),
            )
        out = self.storage.get_renter_contracts()
        # Only the well-formed contract survives; ``other@example.com`` has no
        # dict rows and shouldn't appear at all so downstream lookups don't
        # accidentally see an empty renter entry.
        self.assertEqual(out, {"renter@example.com": [{"id": "c1"}]})

    def test_get_renter_contracts_drops_malformed_json_payloads(self):
        # A ``contract`` column corrupted to invalid JSON must not take out
        # ``admin_contracts`` / the CSV export / ``_backfill_contract_ids``
        # via the crash handler. ``_safe_loads`` drops the row instead of
        # raising ``JSONDecodeError``.
        self.storage.save_renter_contracts(
            {"renter@example.com": [{"id": "c1"}]}
        )
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("renter@example.com", 1, '{"id": "c2"'),  # truncated
            )
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("other@example.com", 0, "not json"),
            )
        out = self.storage.get_renter_contracts()
        self.assertEqual(out, {"renter@example.com": [{"id": "c1"}]})

    def test_get_renter_contracts_normalizes_mixed_case_email_keys(self):
        # Every write path (``save_renter_contracts`` /
        # ``admin_contracts`` POST) lowercases the email before storing, so
        # in normal operation keys come back lowercase already. A raw-SQL
        # insert or a pre-normalization migration row can still carry a
        # mixed-case ``Foo@Bar.com`` that the admin UI's lowered-email
        # lookup then misses (``admin_contracts`` delete returns "Contract
        # not found", ``_find_contract_for_email`` fails to surface the
        # renter's own contracts). Verify keys come back lowercased and
        # that mixed-case duplicates merge under the same lowered key
        # rather than letting the later row clobber the earlier contracts.
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("Foo@Bar.com", 0, '{"id": "c1"}'),
            )
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("Foo@Bar.com", 1, '{"id": "c2"}'),
            )
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("foo@bar.com", 0, '{"id": "c3"}'),
            )
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("BAZ@Example.com", 0, '{"id": "c4"}'),
            )
        out = self.storage.get_renter_contracts()
        self.assertEqual(set(out), {"foo@bar.com", "baz@example.com"})
        self.assertEqual(
            {c["id"] for c in out["foo@bar.com"]},
            {"c1", "c2", "c3"},
        )
        self.assertEqual(out["baz@example.com"], [{"id": "c4"}])

    def test_get_renter_contracts_drops_empty_string_email_key(self):
        # Mirrors the file-backend's drop-empty-string guard: a raw-SQL
        # row keyed as ``""`` (or whitespace-only) is otherwise reachable
        # by any broken session whose ``current_user_email()`` resolves
        # to ``""`` — leaking one session's contracts to the next.
        # ``_backfill_contract_ids`` writes ``all_contracts[email] = …``
        # when ``email`` is ``""`` and a contract id is backfilled, so
        # this path is reachable in production from a broken-session
        # dashboard hit; dropping the empty key on read makes it
        # unreachable through legitimate lookups and lets the next
        # legitimate save (which doesn't carry the key) clean it off.
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("renter@example.com", 0, '{"id": "c1"}'),
            )
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("", 0, '{"id": "leaked"}'),
            )
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("   ", 0, '{"id": "whitespace-only"}'),
            )
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("renter2@example.com", 0, '{"id": "c2"}'),
            )
        out = self.storage.get_renter_contracts()
        self.assertEqual(
            out,
            {
                "renter@example.com": [{"id": "c1"}],
                "renter2@example.com": [{"id": "c2"}],
            },
        )

    def test_get_renter_contracts_strips_whitespace_from_email_keys(self):
        # Mirrors the file-backend's ``.strip()`` normalization: a
        # raw-SQL / pre-normalization row keyed as ``" Alice@Example.com "``
        # (with whitespace) is otherwise unreachable from the admin UI
        # (its lookups strip+lower before the dict comparison), so the
        # admin delete fails "Contract not found" while the row sits
        # in the table forever. Rows differing only in whitespace/case
        # merge under the same stripped+lowered key.
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                (" alice@example.com ", 0, '{"id": "c1"}'),
            )
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("ALICE@example.com", 0, '{"id": "c2"}'),
            )
            conn.execute(
                "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                ("\tbob@example.com\n", 0, '{"id": "c3"}'),
            )
        out = self.storage.get_renter_contracts()
        self.assertEqual(set(out), {"alice@example.com", "bob@example.com"})
        self.assertEqual(
            {c["id"] for c in out["alice@example.com"]},
            {"c1", "c2"},
        )
        self.assertEqual(out["bob@example.com"], [{"id": "c3"}])


class TicketsTestCase(SqlStorageBaseTestCase):
    def test_save_and_load_via_path_shim(self):
        # TicketService calls load_json_file / save_json_file directly with
        # config.tickets_file. The shim must route to the tickets table.
        tickets = [
            {"id": "t1", "title": "leak", "created_at": "2026-01-01"},
            {"id": "t2", "title": "lock", "created_at": "2026-01-02"},
        ]
        self.storage.save_json_file(self.config.tickets_file, tickets)
        loaded = self.storage.load_json_file(self.config.tickets_file, [])
        self.assertEqual(sorted(t["id"] for t in loaded), ["t1", "t2"])

    def test_load_tickets_drops_non_dict_payloads(self):
        # A payload column that deserializes to something other than a dict
        # (a hand-edited row storing ``"null"``, ``"42"``, or a JSON array)
        # must not crash TicketService callers when they iterate
        # ``.get(...)`` on each ticket. Matches the isinstance(dict) guard
        # ``TicketService._load`` applies for the file backend and the same
        # shape guard added for pending registrations in PR #146.
        self.storage.save_json_file(
            self.config.tickets_file,
            [{"id": "t1", "title": "leak", "created_at": "2026-01-01"}],
        )
        # Bypass the service so we can insert a deliberately malformed payload
        # straight into the underlying table.
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO tickets(id, payload, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                ("bad-string", '"not a dict"', "2026-01-02", None),
            )
            conn.execute(
                "INSERT INTO tickets(id, payload, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                ("bad-null", "null", "2026-01-03", None),
            )
            conn.execute(
                "INSERT INTO tickets(id, payload, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                ("bad-list", "[1, 2, 3]", "2026-01-04", None),
            )
        loaded = self.storage.load_json_file(self.config.tickets_file, [])
        self.assertEqual([t["id"] for t in loaded], ["t1"])

    def test_load_tickets_drops_malformed_json_payloads(self):
        # A tickets ``payload`` column corrupted to invalid JSON must not
        # take out the admin dashboard, renter tickets list, or the ticket
        # detail route via the crash handler. ``_safe_loads`` drops the row.
        self.storage.save_json_file(
            self.config.tickets_file,
            [{"id": "t1", "title": "leak", "created_at": "2026-01-01"}],
        )
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO tickets(id, payload, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                ("bad-truncated", '{"id":"x"', "2026-01-02", None),
            )
            conn.execute(
                "INSERT INTO tickets(id, payload, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                ("bad-text", "totally not json", "2026-01-03", None),
            )
        loaded = self.storage.load_json_file(self.config.tickets_file, [])
        self.assertEqual([t["id"] for t in loaded], ["t1"])


class LeadCapturesTestCase(SqlStorageBaseTestCase):
    """Regression coverage for the lead-capture flow under SQLite."""

    def test_add_pending_lead_capture(self):
        added = self.storage.add_pending_lead_capture(
            {"email": "lead@example.com", "submitted_at": "2026-01-01"}
        )
        self.assertTrue(added)
        leads = self.storage.get_pending_lead_captures()
        self.assertEqual(len(leads), 1)
        self.assertEqual(leads[0]["email"], "lead@example.com")
        self.assertEqual(leads[0]["submitted_at"], "2026-01-01")

    def test_add_pending_lead_capture_dedupes_existing_email(self):
        # Mirror FileStorageService: repeated submissions don't bloat storage,
        # and the second insert must report False so the public route can
        # suppress the admin notification email on duplicates.
        first = self.storage.add_pending_lead_capture(
            {"email": "dup@example.com", "submitted_at": "2026-01-01"}
        )
        second = self.storage.add_pending_lead_capture(
            {"email": "dup@example.com", "submitted_at": "2026-02-02"}
        )
        self.assertTrue(first)
        self.assertFalse(second)
        leads = self.storage.get_pending_lead_captures()
        self.assertEqual(len(leads), 1)
        self.assertEqual(leads[0]["submitted_at"], "2026-01-01")

    def test_add_pending_lead_capture_dedupe_is_case_insensitive(self):
        self.storage.add_pending_lead_capture({"email": "Mixed@Example.com"})
        self.storage.add_pending_lead_capture({"email": "mixed@example.com"})
        self.assertEqual(len(self.storage.get_pending_lead_captures()), 1)

    def test_add_pending_lead_capture_ignores_missing_email(self):
        self.storage.add_pending_lead_capture({"submitted_at": "2026-01-01"})
        self.assertEqual(self.storage.get_pending_lead_captures(), [])

    def test_remove_pending_lead_capture(self):
        self.storage.add_pending_lead_capture({"email": "keep@example.com"})
        self.storage.add_pending_lead_capture({"email": "drop@example.com"})
        self.storage.remove_pending_lead_capture("DROP@Example.com")
        leads = self.storage.get_pending_lead_captures()
        self.assertEqual({lead["email"] for lead in leads}, {"keep@example.com"})

    def test_get_pending_lead_captures_drops_non_dict_payloads(self):
        # Same isinstance(dict) guard as pending registrations: a payload
        # column corrupted to a non-object JSON value must not crash the
        # dedup/remove paths with AttributeError on ``.get("email")``.
        self.storage.add_pending_lead_capture({"email": "keep@example.com"})
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO lead_captures(email, payload) VALUES (?, ?)",
                ("garbage@example.com", '"not a dict"'),
            )
        leads = self.storage.get_pending_lead_captures()
        self.assertEqual(leads, [{"email": "keep@example.com"}])

    def test_get_pending_lead_captures_drops_malformed_json_payloads(self):
        # A lead-captures ``payload`` column corrupted to invalid JSON must
        # not take out the admin lead-review UI or the public
        # ``add_pending_lead_capture`` dedup walk (which reloads the whole
        # table) with a ``JSONDecodeError``. ``_safe_loads`` drops the row.
        self.storage.add_pending_lead_capture({"email": "keep@example.com"})
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO lead_captures(email, payload) VALUES (?, ?)",
                ("truncated@example.com", '{"email":"trunc'),
            )
            conn.execute(
                "INSERT INTO lead_captures(email, payload) VALUES (?, ?)",
                ("text@example.com", "no json here"),
            )
        leads = self.storage.get_pending_lead_captures()
        self.assertEqual(leads, [{"email": "keep@example.com"}])

    def test_get_pending_lead_captures_drops_non_string_email_field(self):
        # Same non-string email-field guard as pending registrations. A
        # dict payload whose ``email`` value is a truthy non-string (an
        # integer, a bool) crashes ``add_pending_lead_capture``'s dedup
        # walk with AttributeError on ``.lower()``.
        self.storage.add_pending_lead_capture({"email": "keep@example.com"})
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT INTO lead_captures(email, payload) VALUES (?, ?)",
                ("int@example.com", '{"email": 9}'),
            )
            conn.execute(
                "INSERT INTO lead_captures(email, payload) VALUES (?, ?)",
                ("bool@example.com", '{"email": false}'),
            )
        leads = self.storage.get_pending_lead_captures()
        self.assertEqual(leads, [{"email": "keep@example.com"}])

    def test_remove_pending_lead_capture_no_op_on_empty_email(self):
        self.storage.add_pending_lead_capture({"email": "keep@example.com"})
        self.storage.remove_pending_lead_capture("")
        self.assertEqual(len(self.storage.get_pending_lead_captures()), 1)

    def test_load_via_path_shim(self):
        # Public callers go through the shim with config.lead_capture_file.
        self.storage.add_pending_lead_capture({"email": "lead@example.com"})
        loaded = self.storage.load_json_file(self.config.lead_capture_file, [])
        self.assertEqual([lead["email"] for lead in loaded], ["lead@example.com"])

    def test_save_via_path_shim_replaces_table(self):
        self.storage.add_pending_lead_capture({"email": "old@example.com"})
        self.storage.save_json_file(
            self.config.lead_capture_file,
            [{"email": "new@example.com", "submitted_at": "2026-03-03"}],
        )
        loaded = self.storage.get_pending_lead_captures()
        self.assertEqual([lead["email"] for lead in loaded], ["new@example.com"])


class BinaryFileTestCase(SqlStorageBaseTestCase):
    """Binary attachments stay on disk even under SQLite storage."""

    def test_save_load_round_trip(self):
        path = self.base / "uploads" / "contracts" / "abc.pdf"
        ok = self.storage.save_binary_file(path, b"%PDF-1.4 fake")
        self.assertTrue(ok)
        self.assertEqual(self.storage.load_binary_file(path), b"%PDF-1.4 fake")

    def test_save_creates_parent_directories(self):
        # The contracts/tickets upload directories are pre-created at startup
        # by AppConfig.ensure_directories, but each ticket gets its own
        # subdirectory at upload time. mkdir(parents=True) is required.
        path = self.base / "uploads" / "tickets" / "abc123" / "photo.jpg"
        ok = self.storage.save_binary_file(path, b"\xff\xd8\xff\xe0")
        self.assertTrue(ok)
        self.assertTrue(path.exists())

    def test_load_missing_returns_none(self):
        self.assertIsNone(self.storage.load_binary_file(self.base / "nope.bin"))

    def test_delete_file_removes_existing(self):
        path = self.base / "delete_me.bin"
        self.storage.save_binary_file(path, b"data")
        self.assertTrue(self.storage.delete_file(path))
        self.assertFalse(path.exists())

    def test_delete_file_returns_false_when_absent(self):
        self.assertFalse(self.storage.delete_file(self.base / "ghost.bin"))


class HiddenListingsTestCase(SqlStorageBaseTestCase):
    """The hidden-listings bucket landed without SQL-backend tests. Cover the
    round-trip, the toggle semantics, and the path-shim wiring so future
    additions to ``_path_key`` can't regress the shim silently again."""

    def test_set_listing_hidden_round_trip(self):
        self.storage.set_listing_hidden("prop-1", True)
        self.assertEqual(self.storage.get_hidden_listing_ids(), ["prop-1"])

    def test_set_listing_hidden_is_idempotent(self):
        self.storage.set_listing_hidden("prop-1", True)
        self.storage.set_listing_hidden("prop-1", True)
        self.assertEqual(self.storage.get_hidden_listing_ids(), ["prop-1"])

    def test_set_listing_hidden_false_removes_row(self):
        self.storage.set_listing_hidden("prop-1", True)
        self.storage.set_listing_hidden("prop-1", False)
        self.assertEqual(self.storage.get_hidden_listing_ids(), [])

    def test_get_hidden_listing_ids_sorted(self):
        for pid in ("c", "a", "b"):
            self.storage.set_listing_hidden(pid, True)
        self.assertEqual(self.storage.get_hidden_listing_ids(), ["a", "b", "c"])

    def test_load_via_path_shim(self):
        self.storage.set_listing_hidden("prop-1", True)
        loaded = self.storage.load_json_file(self.config.hidden_listings_file, [])
        self.assertEqual(loaded, ["prop-1"])

    def test_save_via_path_shim_replaces_table(self):
        self.storage.set_listing_hidden("stale", True)
        self.storage.save_json_file(
            self.config.hidden_listings_file, ["fresh-1", "fresh-2"]
        )
        self.assertEqual(
            self.storage.get_hidden_listing_ids(), ["fresh-1", "fresh-2"]
        )

    def test_set_listing_hidden_returns_true_on_commit(self):
        # API parity with the file backend's new bool contract: a
        # durable write returns True so
        # ``PropertyService.set_listing_active`` / ``delete_property``
        # can gate ``property_deactivated`` / ``property_reactivated`` /
        # the tombstone-clear alert on an actual commit instead of
        # lying to the admin UI on a transaction error.
        self.assertTrue(self.storage.set_listing_hidden("prop-1", True))
        self.assertTrue(self.storage.set_listing_hidden("prop-1", False))

    def test_set_listing_hidden_returns_false_on_sqlite_error(self):
        # A ``db.transaction()`` that raises (locked db, I/O error)
        # used to propagate straight through
        # ``PropertyService.set_listing_active`` to the crash handler's
        # empty 503 — the write never persisted AND the admin got no
        # actionable feedback. Returning ``False`` matches the file
        # backend's new ``bool`` contract and lets the admin UI render
        # "Operation failed. Please try again." via the route's
        # generic ``except Exception``. Mirrors the catch-and-log
        # shape ``set_user_role`` already applies (PR #209).
        import unittest.mock as mock

        class _Boom(Exception):
            pass

        with mock.patch.object(
            self.storage.db, "transaction", side_effect=_Boom("locked")
        ):
            self.assertFalse(self.storage.set_listing_hidden("prop-1", True))

    def test_get_hidden_listing_ids_drops_non_string_and_empty_rows(self):
        # ``set_listing_hidden`` and ``_replace_hidden_listings`` both coerce
        # to ``str(...)`` before insert, so the write path never produces
        # non-strings — but SQLite doesn't enforce NOT NULL on a TEXT
        # PRIMARY KEY, so a hand-inserted NULL (or a BLOB slipping through
        # TEXT affinity) can land in ``property_id``. Downstream
        # ``PropertyService.hidden_listing_ids`` wraps the return in
        # ``set(...)`` and compares against ``str(item.get("id"))`` per
        # property: a stray ``None`` never matches anything and just wastes
        # a slot in the set, and an empty string would silently hide every
        # property whose id round-trips to "". Match the isinstance guards
        # PRs #152 / #153 added on user_roles. Insert the bad rows via raw
        # SQL because the public API refuses them.
        self.storage.set_listing_hidden("prop-1", True)
        with self.storage.db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO hidden_listings(property_id) VALUES (?)",
                (None,),
            )
            conn.execute(
                "INSERT OR IGNORE INTO hidden_listings(property_id) VALUES (?)",
                ("",),
            )
        self.storage.set_listing_hidden("prop-2", True)
        self.assertEqual(
            self.storage.get_hidden_listing_ids(), ["prop-1", "prop-2"]
        )


class PathShimUnknownPathTestCase(SqlStorageBaseTestCase):
    """An unrecognised path must NOT silently corrupt or crash."""

    def test_unknown_load_returns_default(self):
        out = self.storage.load_json_file(self.base / "unknown.json", [])
        self.assertEqual(out, [])

    def test_unknown_save_is_a_no_op(self):
        # Must not raise; the warning is logged but the request flow continues.
        self.storage.save_json_file(self.base / "unknown.json", [{"x": 1}])

    def test_save_json_file_propagates_renter_profiles_bool(self):
        # ``save_renter_profiles`` catches sqlite failures internally and
        # returns False. The pre-fix shim called it but discarded the bool
        # and returned True from the outer ``return True``, re-opening the
        # silent-save lie elsewhere closed by PRs #201 / #203 / #209 / #213.
        # On a durable write the shim returns True; on a storage failure it
        # returns False — matching the file backend's ``save_json_file``
        # contract.
        self.assertTrue(
            self.storage.save_json_file(
                self.config.renter_profile_file,
                {"alice@example.com": {"name": "Alice"}},
            )
        )
        with patch.object(self.storage, "save_renter_profiles", return_value=False):
            self.assertFalse(
                self.storage.save_json_file(
                    self.config.renter_profile_file,
                    {"alice@example.com": {"name": "Alice"}},
                )
            )

    def test_save_json_file_propagates_renter_contracts_bool(self):
        # Same surfaced-failure contract as ``renter_profiles`` above: the
        # inner method's False must not be laundered into a True by the
        # shim. Mirrors the regression test above.
        self.assertTrue(
            self.storage.save_json_file(
                self.config.contracts_file,
                {"alice@example.com": [{"id": "c1", "property_name": "P1"}]},
            )
        )
        with patch.object(self.storage, "save_renter_contracts", return_value=False):
            self.assertFalse(
                self.storage.save_json_file(
                    self.config.contracts_file,
                    {"alice@example.com": [{"id": "c1", "property_name": "P1"}]},
                )
            )

    def test_missing_config_attribute_is_treated_as_unknown_path(self):
        # If a config forgets one of the known file attributes (e.g. an
        # older AppConfig deployed against a newer sql_storage), the path
        # shim must fall through to the "unknown path" branch rather than
        # raising AttributeError halfway through the checks. That would
        # abort load/save for every path — including the ones the config
        # DID configure correctly.
        #
        # ``_make_config`` deliberately sets every attribute the shim knows
        # about (other tests in this file route through them), so drop one
        # here to reconstruct the older-config shape this test is about.
        del self.config.hidden_listings_file
        self.assertFalse(hasattr(self.config, "hidden_listings_file"))
        self.assertEqual(self.storage.load_json_file(self.base / "unknown.json", []), [])
        self.storage.save_json_file(self.base / "unknown.json", [{"x": 1}])
        # A path that IS configured must still route correctly.
        self.storage.set_user_role("still-works@example.com", "renter")
        self.assertEqual(
            self.storage.get_user_roles(),
            {"still-works@example.com": "renter"},
        )


class AtomicTestCase(SqlStorageBaseTestCase):
    """``atomic()`` must serialize route-level read-modify-write sequences.

    Individual SQL writes already run inside ``db.transaction()``, but a
    load+save in a route handler spans two transactions and races
    concurrent writers — exactly the lost-update class commit e062313
    fixed for the JSON backend. The SQL backend's ``atomic()`` used to
    be a no-op; it now acquires a process-wide RLock so the same
    ``with storage.atomic():`` wrap fixes both backends.
    """

    def test_atomic_serializes_renter_contracts_updates(self):
        import threading

        N = 16
        barrier = threading.Barrier(N)

        def worker(i: int) -> None:
            barrier.wait()
            with self.storage.atomic():
                contracts = self.storage.get_renter_contracts()
                contracts.setdefault(f"renter{i}@example.com", []).append(
                    {"id": f"c{i}", "property_name": f"P{i}"}
                )
                self.storage.save_renter_contracts(contracts)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(N)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        stored = self.storage.get_renter_contracts()
        self.assertEqual(len(stored), N)
        self.assertEqual(
            set(stored),
            {f"renter{i}@example.com" for i in range(N)},
        )

    def test_atomic_is_reentrant(self):
        # FileStorageService.atomic() is re-entrant because file_lock is an
        # RLock; the SQL backend must match so a nested ``with atomic():``
        # block (e.g. a helper that itself calls atomic()) doesn't deadlock.
        with self.storage.atomic():
            with self.storage.atomic():
                self.storage.set_user_role("nested@example.com", "renter")
        self.assertEqual(
            self.storage.get_user_roles(), {"nested@example.com": "renter"}
        )


class _ProxyConn:
    """Pass-through wrapper so tests can intercept ``conn.execute(sql)``
    calls without touching the real ``sqlite3.Connection`` C object (whose
    attributes are read-only). Routed through ``__getattr__`` so everything
    the ``db.transaction()`` context manager touches other than ``execute``
    — notably ``close`` — reaches the underlying connection unchanged."""

    def __init__(self, inner, raise_on):
        self._inner = inner
        self._raise_on = raise_on

    def execute(self, sql, *a, **kw):
        exc = self._raise_on.get(sql)
        if exc is not None:
            raise exc
        return self._inner.execute(sql, *a, **kw)

    def __getattr__(self, name):
        return getattr(self._inner, name)


class TransactionRollbackTestCase(SqlStorageBaseTestCase):
    """``Database.transaction()`` must preserve the original exception.

    The context manager runs ``conn.execute("ROLLBACK")`` on any error inside
    the ``with`` block. If that ROLLBACK itself raises — which happens when
    ``BEGIN`` never ran, the connection was closed by a lower-level error,
    or the DB file went away mid-transaction — the pre-fix shape let the
    rollback exception replace the original one. The log entry on every
    ``SqlStorageService`` write (``Failed to set user_role for X in sqlite:
    cannot rollback - no transaction is active``) then described the
    cleanup failure instead of the real disk / lock / I/O error that
    actually broke the transaction.
    """

    def test_rollback_failure_does_not_mask_original(self):
        # The yielded conn is a proxy whose ``execute("ROLLBACK")`` raises
        # a sentinel _RollbackBoom. The body raises a different sentinel
        # _Original. Only _Original must escape the context manager —
        # otherwise the caller's log entry describes the cleanup failure
        # instead of the real transaction error.
        class _Original(Exception):
            pass

        class _RollbackBoom(Exception):
            pass

        from unittest import mock

        real_connect = self.storage.db._connect

        def _patched_connect():
            inner = real_connect()
            return _ProxyConn(inner, {"ROLLBACK": _RollbackBoom("rollback failed")})

        with mock.patch.object(self.storage.db, "_connect", side_effect=_patched_connect):
            with self.assertRaises(_Original):
                with self.storage.db.transaction() as _conn:
                    raise _Original("real failure")

    def test_rollback_failure_is_swallowed_in_sql_write_path(self):
        # The SqlStorageService write methods catch Exception around their
        # ``with db.transaction() as conn:`` block and log + return False
        # (surfaced-save-failure contract from PRs #201/#209). When a
        # user's write raises AND the rollback also raises, the outer
        # catch must still fire — i.e. the rollback's own exception does
        # not slip past the inner guard and become a second, uncaught
        # error that 503s the admin route via the crash handler.
        from unittest import mock

        real_connect = self.storage.db._connect

        def _patched_connect():
            inner = real_connect()
            return _ProxyConn(
                inner,
                {
                    # Primary failure inside the write body.
                    "INSERT OR REPLACE INTO user_roles(email, role) VALUES (?, ?)":
                        RuntimeError("primary failure"),
                    # Secondary rollback failure.
                    "ROLLBACK": RuntimeError("secondary rollback failure"),
                },
            )

        with mock.patch.object(self.storage.db, "_connect", side_effect=_patched_connect):
            # Must return False rather than propagate the rollback error —
            # callers (admin routes) render a visible retry prompt on a
            # False return, and would 503 the page on any raise here.
            self.assertFalse(
                self.storage.set_user_role("victim@example.com", "admin")
            )


if __name__ == "__main__":
    unittest.main()
