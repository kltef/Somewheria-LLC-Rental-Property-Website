"""SQLite-backed storage service.

Mirrors the public API of ``FileStorageService`` so it can be swapped in via
the ``USE_SQLITE_STORAGE`` feature flag without touching any callers. The
flag is OFF by default and runtime behavior is unchanged unless explicitly
opted in.

Only the methods actually used elsewhere in the app are reimplemented here.
``load_json_file`` / ``save_json_file`` are also provided so that
``TicketService`` (which calls them directly with ``config.tickets_file``)
keeps working when handed a ``SqlStorageService``. The path argument is used
as a routing key — ``config.tickets_file`` routes to the ``tickets`` table.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import threading
from pathlib import Path

from .console import get_console_logger
from .database import Database, dumps, loads


class SqlStorageService:
    def __init__(self, config) -> None:
        self.config = config
        self.logger = get_console_logger("storage-sql")
        self.db = Database(config.sqlite_file)
        # Re-entrant lock backing :meth:`atomic`. Individual writes already
        # go through ``db.transaction()``, but a route-level
        # read-modify-write sequence spans multiple transactions — two
        # concurrent admins both load the pre-write snapshot and race each
        # other's saves, silently dropping one of the updates. Holding this
        # lock around the route block (via ``with storage.atomic():``)
        # serializes those sequences in this process, mirroring the
        # guarantee :class:`FileStorageService` gets from ``file_lock``.
        # Per-process is sufficient for the single-worker deployment model
        # documented in ``services/storage.py``.
        self._atomic_lock = threading.RLock()

    @contextlib.contextmanager
    def atomic(self):
        """Serialize a multi-step read-modify-write across writers.

        SQL writes already go through ``db.transaction()``, but a load+save
        sequence in a route handler still races concurrent callers because
        each call opens its own transaction. Holding ``self._atomic_lock``
        across the block makes the whole sequence a single critical
        section, exactly like ``FileStorageService.atomic()`` does on the
        file backend.
        """
        with self._atomic_lock:
            yield

    # ---------------------------------------------------------------- helpers

    def _safe_loads(self, text, *, source: str):
        """Deserialize a JSON column value, returning ``None`` on decode failure.

        The write paths only ever store valid JSON, so in normal operation this
        is a no-op — but a hand-edited row / a partial INSERT / on-disk
        corruption can leave malformed JSON in a ``payload`` / ``profile`` /
        ``contract`` column. A bare ``json.loads`` would raise
        ``JSONDecodeError`` up through the caller and take out the admin
        dashboard, renter dashboard, or ticket routes via the crash handler's
        empty 503. Callers pair this with the existing ``isinstance(dict)``
        filter so a ``None`` return simply drops the row, matching the
        already-shipped defensive shape for non-dict-but-valid JSON.
        Mirrors the ``json.loads`` try/except ``analytics.recent_listing_activity``
        already applies to the JSONL change log, and closes the same gap on
        the file backend's ``load_json_file`` (which wraps its own decode in
        a try/except and returns the caller's default on failure).
        """
        try:
            return loads(text)
        except (ValueError, TypeError) as exc:
            self.logger.warning("Skipping malformed JSON row in %s: %s", source, exc)
            return None

    # (config attribute name, routing key). ``getattr`` with a ``None``
    # default means a config missing one of these attributes reports an
    # unknown path (falls back to the caller's default / no-op) rather
    # than raising AttributeError halfway through the check — matching
    # the contract exercised by ``PathShimUnknownPathTestCase``.
    _PATH_KEY_ATTRS = (
        ("registration_file", "pending_registrations"),
        ("user_roles_file", "user_roles"),
        ("renter_profile_file", "renter_profiles"),
        ("contracts_file", "renter_contracts"),
        ("tickets_file", "tickets"),
        ("lead_capture_file", "lead_captures"),
        ("hidden_listings_file", "hidden_listings"),
    )

    def _path_key(self, path: Path) -> str:
        path = Path(path)
        for attr, key in self._PATH_KEY_ATTRS:
            configured = getattr(self.config, attr, None)
            if configured is not None and path == configured:
                return key
        return ""

    # ---------------- Generic JSON shim used by TicketService et al --------

    def load_json_file(self, path, default, *, expected_type=None):
        key = self._path_key(path)
        if not key:
            self.logger.warning("Unknown storage path %s; returning default", path)
            return default
        try:
            if key == "tickets":
                return self._load_tickets()
            if key == "user_roles":
                return self.get_user_roles()
            if key == "pending_registrations":
                return self.get_pending_registrations()
            if key == "renter_profiles":
                return self.get_renter_profiles()
            if key == "renter_contracts":
                return self.get_renter_contracts()
            if key == "lead_captures":
                return self.get_pending_lead_captures()
            if key == "hidden_listings":
                return self.get_hidden_listing_ids()
        except Exception as exc:  # pragma: no cover - defensive
            self.logger.error("Failed to load %s from sqlite: %s", path, exc)
        return default

    def save_json_file(self, path, data) -> bool:
        # API parity with FileStorageService.save_json_file: True on a
        # durable write, False on an unknown path or a sqlite failure. The
        # file-backend returning None here while sqlite also returned None
        # masked the same silent-save bug on both backends.
        key = self._path_key(path)
        if not key:
            self.logger.warning("Unknown storage path %s; ignoring write", path)
            return False
        try:
            if key == "tickets":
                self._save_tickets(data)
            elif key == "user_roles":
                self._replace_user_roles(data)
            elif key == "pending_registrations":
                self._replace_pending_registrations(data)
            elif key == "renter_profiles":
                self.save_renter_profiles(data)
            elif key == "renter_contracts":
                self.save_renter_contracts(data)
            elif key == "lead_captures":
                self._replace_pending_lead_captures(data)
            elif key == "hidden_listings":
                self._replace_hidden_listings(data)
            return True
        except Exception as exc:  # pragma: no cover - defensive
            self.logger.error("Failed to save %s to sqlite: %s", path, exc)
            return False

    # ----------------------------------------------------- pending_registrations

    @staticmethod
    def _has_valid_email_field(item: dict) -> bool:
        # See ``FileStorageService._has_valid_email_field``. Kept on this
        # class rather than importing from the file backend so the sqlite
        # path has no runtime dependency on the file-backend module.
        email = item.get("email")
        return email is None or isinstance(email, str)

    def get_pending_registrations(self) -> list[dict]:
        with self.db.read() as conn:
            rows = conn.execute("SELECT payload FROM pending_registrations").fetchall()
        # Filter out any row whose stored ``payload`` doesn't deserialize to
        # a dict. ``add_pending_registration`` / ``_replace_pending_registrations``
        # only ever write dicts, so in normal operation this is a no-op — but a
        # hand-edited row could hold anything, and every downstream caller
        # (dedup, admin_registrations render, remove) calls ``.get("email")``
        # on each item, which would AttributeError and 503 the admin UI via
        # the crash handler. Matches the FileStorageService guard added
        # alongside this change. ``_safe_loads`` also swallows malformed JSON
        # so an on-disk-corrupted row can't take the caller down with a
        # ``JSONDecodeError`` before the dict filter even runs. The
        # ``_has_valid_email_field`` guard drops rows whose ``email`` value
        # is a truthy non-string — the ``or ""`` idiom in the callers only
        # rescues falsy values, so ``{"email": 5}`` would otherwise still
        # crash ``.lower()`` inside the dedup / remove / admin lookups.
        return [
            payload
            for payload in (self._safe_loads(row["payload"], source="pending_registrations") for row in rows)
            if isinstance(payload, dict) and self._has_valid_email_field(payload)
        ]

    def add_pending_registration(self, registration: dict) -> bool:
        # API parity with ``FileStorageService.add_pending_registration``:
        # True when the row was newly stored, False when the email is
        # missing / already pending, OR when a sqlite failure (locked DB,
        # disk full, I/O error) prevented a durable write. The pre-fix
        # shape let the transaction exception propagate straight through
        # the anonymous ``/register`` POST to the crash handler's empty
        # 503 — the submitter got no actionable feedback and the admin
        # got a stack-trace email instead of the normal "new registration"
        # notice. The file backend already swallows every exception
        # inside ``save_json_file`` and returns ``False``, so this leaves
        # the SQL backend as the only path that 503'd on a storage-layer
        # failure for this method. Returning ``False`` lets ``register``
        # fall through to the same success template without firing the
        # admin email — mirroring what the file backend does today and
        # keeping the submitter response snappy. Matches the catch-and-log
        # shape ``remove_pending_registration`` (PR #206) /
        # ``set_user_role`` (PR #209) / ``delete_user_role`` (PR #211) /
        # ``save_renter_profiles`` / ``save_renter_contracts`` already
        # apply on this class.
        email = (registration.get("email") or "").strip().lower()
        if not email:
            return False
        try:
            with self.db.transaction() as conn:
                existing = conn.execute(
                    "SELECT 1 FROM pending_registrations WHERE email = ?", (email,)
                ).fetchone()
                if existing:
                    return False
                conn.execute(
                    "INSERT INTO pending_registrations(email, payload) VALUES (?, ?)",
                    (email, dumps(registration)),
                )
            return True
        except Exception as exc:
            self.logger.error(
                "Failed to add pending_registration to sqlite: %s", exc
            )
            return False

    def remove_pending_registration(self, email: str) -> bool:
        # API parity with ``FileStorageService.remove_pending_registration``:
        # True on a durable delete, False on a sqlite failure (locked DB,
        # disk full, corruption). The pre-fix shape let a transaction error
        # propagate up through the admin approve/reject route to the crash
        # handler's empty 503, while the file backend quietly discarded
        # ``save_json_file``'s bool and rendered success — same lie, two
        # different symptoms. ``admin_registrations`` now uses this bool to
        # suppress the user-visible "Registration Approved" / "Rejected"
        # email so a retry after the failure doesn't send it twice.
        email = (email or "").strip().lower()
        try:
            with self.db.transaction() as conn:
                conn.execute("DELETE FROM pending_registrations WHERE email = ?", (email,))
            return True
        except Exception as exc:
            self.logger.error("Failed to remove pending_registration from sqlite: %s", exc)
            return False

    def _replace_pending_registrations(self, data: list[dict]) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM pending_registrations")
            for item in data or []:
                email = (item.get("email") or "").strip().lower()
                if not email:
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO pending_registrations(email, payload) VALUES (?, ?)",
                    (email, dumps(item)),
                )

    # ------------------------------------------------------------- user_roles

    def get_user_roles(self) -> dict:
        with self.db.read() as conn:
            rows = conn.execute("SELECT email, role FROM user_roles").fetchall()
        # Drop rows whose email or role column isn't a string. The write path
        # only stores strings, and SQLite's TEXT affinity coerces numeric
        # inserts to text, so in normal operation this is a no-op — but a
        # hand-inserted BLOB (which TEXT affinity leaves as bytes) or a
        # raw-SQL edit could slip a non-string through. Every downstream
        # caller (``AuthService.get_user_role`` / ``all_user_roles`` calling
        # ``email.lower()``, ``admin_dashboard_combined`` iterating ``.items()``
        # and comparing ``role != "revoked"``, the /admin/users role tally)
        # would otherwise AttributeError / TypeError on the non-string and
        # take out the admin UI via the crash handler's empty 503. Matches
        # the isinstance guard PR #152 added on the file backend.
        #
        # Normalize email keys to lowercase. ``set_user_role`` /
        # ``_replace_user_roles`` already lowercase on write, so in normal
        # operation this is a no-op — but the ``email TEXT PRIMARY KEY``
        # schema uses the default BINARY collation, so a raw-SQL insert can
        # co-habit ``Alice@Example.com`` alongside ``alice@example.com``
        # without conflict. ``AuthService.get_user_role`` then lowercases its
        # lookup key and does ``email in user_roles`` — a stored mixed-case
        # key is never reachable, yet ``all_user_roles`` still surfaces the
        # row (its own merge lowercases on read), confusing admins who see
        # the role but can't log in as that user. Later entries win per
        # lowered key, mirroring PR #188's merge-not-clobber contract on
        # ``get_renter_contracts`` and PR #189's on ``get_renter_profiles``.
        #
        # ``.strip()`` the normalized key and drop rows whose key normalizes
        # to the empty string, matching the file-backend treatment and the
        # equivalent guards on ``get_renter_profiles`` / ``get_renter_contracts``.
        # A raw-SQL row keyed as ``" alice@example.com "`` is otherwise
        # unreachable from the ``AuthService.get_user_role`` lookup (whose
        # lower()-only key carries no whitespace) while still surfacing
        # through ``all_user_roles`` to ``/admin/users`` — admins see the
        # role but no OAuth login matches it. A ``""`` key is the more
        # pointed hazard: it closes the same cross-session leak path that
        # PRs #198 / #199 fixed for profiles and contracts. A broken
        # session whose ``current_user_email()`` resolves to ``""``
        # (``_refresh_session_role`` keeps the cached role on a storage
        # failure per PR #175) can still exercise admin / renter call sites
        # that reach for ``get_user_role`` and would otherwise match an
        # arbitrarily-elevated ``""``-keyed row.
        cleaned: dict = {}
        for row in rows:
            email = row["email"]
            role = row["role"]
            if not isinstance(email, str) or not isinstance(role, str):
                continue
            normalized = email.lower().strip()
            if not normalized:
                continue
            cleaned[normalized] = role
        return cleaned

    def set_user_role(self, email: str, role: str) -> bool:
        # Return a ``bool`` so admin role writes stop lying to the admin UI
        # when the transaction fails (disk-full, locked db, I/O error). The
        # pre-fix shape returned ``None`` and let the exception propagate
        # straight through the admin routes to the crash handler's empty
        # 503 — the write never persisted AND the admin got no actionable
        # feedback. Returning ``False`` matches the file backend's new
        # contract and lets the /admin/dashboard, /admin/users, and
        # /admin/registrations POSTs render a visible error instead. A
        # ``True`` return means the row is committed (SQLite's ``COMMIT``
        # succeeded); ``False`` means ``db.transaction()`` rolled back and
        # the row is NOT on disk. Sibling ``delete_user_role`` already
        # returns ``bool`` on the file backend, so this also closes a
        # cross-backend signature mismatch on the ``set_`` side.
        email = (email or "").lower()
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO user_roles(email, role) VALUES (?, ?)",
                    (email, role),
                )
            return True
        except Exception as exc:
            self.logger.error("Failed to set user_role for %s in sqlite: %s", email, exc)
            return False

    def delete_user_role(self, email: str) -> bool:
        email = (email or "").lower()
        # See FileStorageService.delete_user_role: an env-only admin used to
        # get tombstoned but the caller was told "User not found"; a genuinely
        # unknown email used to leave a phantom tombstone behind. Both are
        # fixed by treating env membership as "known" and skipping the write
        # for truly unknown users.
        env_known = (
            email in (getattr(self.config, "authorized_users", None) or [])
            or email in (getattr(self.config, "admin_users", None) or [])
            or email in (getattr(self.config, "high_admin_users", None) or [])
        )
        # API parity with the file backend's bool contract: catch a
        # ``db.transaction()`` failure (locked db, disk full, I/O error) and
        # return ``False`` instead of letting the exception propagate straight
        # through /admin/dashboard + /admin/users to the crash handler's empty
        # 503. The pre-fix shape left the SQL backend as the only path that
        # 503'd on a storage-layer failure — ``set_user_role`` (same table,
        # sibling method) and ``remove_pending_registration`` already wrap
        # their transaction in try/except and return ``False``, and the file
        # backend's ``delete_user_role`` returns the ``save_json_file`` bool
        # which already swallows every exception. The admin routes already
        # branch on the ``False`` return and render "User not found." —
        # misleading on its own, but strictly better than a bare 503 and
        # matching the surfaced-failure contract PR #209 established for
        # ``set_user_role``.
        try:
            with self.db.transaction() as conn:
                row = conn.execute("SELECT role FROM user_roles WHERE email = ?", (email,)).fetchone()
                previous = row["role"] if row else None
                if previous is None and not env_known:
                    return False
                if previous == "revoked":
                    return False
                conn.execute(
                    "INSERT OR REPLACE INTO user_roles(email, role) VALUES (?, ?)",
                    (email, "revoked"),
                )
            return True
        except Exception as exc:
            self.logger.error(
                "Failed to delete user_role for %s in sqlite: %s", email, exc
            )
            return False

    def _replace_user_roles(self, data: dict) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM user_roles")
            for email, role in (data or {}).items():
                conn.execute(
                    "INSERT OR REPLACE INTO user_roles(email, role) VALUES (?, ?)",
                    (str(email).lower(), str(role)),
                )

    # -------------------------------------------------------- renter_profiles

    def get_renter_profiles(self) -> dict:
        with self.db.read() as conn:
            rows = conn.execute("SELECT email, profile FROM renter_profiles").fetchall()
        # Drop rows whose ``profile`` column doesn't deserialize to a dict.
        # The write path only stores dicts, so in normal operation this is a
        # no-op — but a hand-edited row could hold anything, and every
        # downstream caller (the ``renter_profile`` POST mutating
        # ``profile["name"]``, ``ticket_routes._renter_email_default``
        # calling ``.get("email_status_updates", True)``) would otherwise
        # TypeError / AttributeError and take out the page via the crash
        # handler's 503. Matches the guard the FileStorageService counterpart
        # applies and the same-shape guards on the tickets / lead-captures
        # tables landed in PRs #146 / #147.
        #
        # Normalize email keys to lowercase. ``save_renter_profiles`` /
        # ``renter_profile`` POST already write with ``.lower()``, so in
        # normal operation this is a no-op — but a raw-SQL insert or a
        # pre-normalization migration row could carry a mixed-case
        # ``Foo@Bar.com`` that the ``renter_profile`` route's lowered-email
        # lookup then misses: the renter sees a blank form, overwrites with
        # new values, and the mixed-case row sits in the table as dead weight
        # from then on. Mixed-case duplicates merge field-wise (later row
        # wins per shared key) rather than letting the later row clobber the
        # earlier fields outright. Mirrors the file-backend guard and PR
        # #188's merge-not-clobber contract for ``get_renter_contracts``.
        #
        # Drop rows whose email key normalizes to the empty string. See the
        # file-backend counterpart for the full scenario: ``renter_profile``
        # POST on a broken session (``current_user_email()`` returns ``""``
        # when the stored session email is a non-string, and PR #175 keeps
        # the cached ``renter`` role on a storage failure so such a session
        # can still reach the POST) can persist ``profiles[""] = {...}``, and
        # the next broken session reads it as their own — leaking name /
        # contact / notification preferences across callers. Dropping ``""``
        # on read makes the row unreachable through legitimate lookups, and
        # the next legitimate ``save_renter_profiles`` call (``DELETE FROM
        # renter_profiles`` + fresh inserts) cleans it off the table.
        out: dict = {}
        for row in rows:
            email = row["email"]
            if not isinstance(email, str):
                continue
            profile = self._safe_loads(row["profile"], source="renter_profiles")
            if not isinstance(profile, dict):
                continue
            normalized = email.lower().strip()
            if not normalized:
                continue
            if normalized in out:
                out[normalized] = {**out[normalized], **profile}
            else:
                out[normalized] = dict(profile)
        return out

    def save_renter_profiles(self, profiles: dict) -> bool:
        # API parity with ``FileStorageService.save_renter_profiles``: True on
        # a durable write, False on a sqlite failure (locked DB, disk full,
        # corruption). ``renter_profile`` POST uses this bool to decide
        # whether to render "Profile updated." or surface the failure. The
        # pre-fix shape raised through the caller on the SQL backend while
        # the file backend silently swallowed the error — same semantics on
        # both backends is what the ``save_json_file`` bool contract
        # (PR #201) was added to enforce elsewhere.
        try:
            with self.db.transaction() as conn:
                conn.execute("DELETE FROM renter_profiles")
                for email, profile in (profiles or {}).items():
                    conn.execute(
                        "INSERT OR REPLACE INTO renter_profiles(email, profile) VALUES (?, ?)",
                        (str(email).lower(), dumps(profile)),
                    )
            return True
        except Exception as exc:
            self.logger.error("Failed to save renter_profiles to sqlite: %s", exc)
            return False

    # ------------------------------------------------------- renter_contracts

    def get_renter_contracts(self) -> dict:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT email, idx, contract FROM renter_contracts ORDER BY email, idx"
            ).fetchall()
        # Drop rows whose ``contract`` column doesn't deserialize to a dict.
        # The write path only stores dicts, so in normal operation this is a
        # no-op — but a hand-edited row could hold anything, and every
        # downstream caller (``admin_contracts`` doing ``.append``,
        # ``_backfill_contract_ids`` iterating with ``.get("id")``, the CSV
        # export walking ``.get(...)`` per row) would otherwise crash and
        # take out the admin UI via the crash handler's 503. Matches the
        # FileStorageService counterpart and the guards PRs #146 / #147
        # added for tickets and lead captures.
        #
        # Normalize email keys to lowercase. ``save_renter_contracts`` /
        # ``admin_contracts`` POST already write with ``.lower()``, so in
        # normal operation this is a no-op — but a raw-SQL insert or a
        # pre-normalization row could carry a mixed-case ``Foo@Bar.com``
        # that the admin UI's lowered-email lookup then misses, failing
        # every delete / renter-side lookup with "Contract not found".
        # Mirrors the file-backend guard; see its docstring.
        #
        # Also ``.strip()`` the normalized key and drop entries that
        # normalize to the empty string, matching the file-backend
        # treatment and the equivalent guards on ``get_renter_profiles``:
        # a whitespace-wrapped email in a raw-SQL insert is unreachable
        # from the admin UI (the lookups strip+lower), and a ``""`` key
        # would otherwise be reachable by any broken session whose
        # ``current_user_email()`` resolves to ``""`` — leaking one such
        # session's contracts to the next.
        out: dict[str, list] = {}
        for row in rows:
            email = row["email"]
            if not isinstance(email, str):
                continue
            normalized = email.lower().strip()
            if not normalized:
                continue
            contract = self._safe_loads(row["contract"], source="renter_contracts")
            if isinstance(contract, dict):
                out.setdefault(normalized, []).append(contract)
        return out

    def save_renter_contracts(self, contracts: dict) -> bool:
        # API parity with ``FileStorageService.save_renter_contracts``: True
        # on a durable write, False on a sqlite failure. ``admin_contracts``
        # uses this bool to decide whether to render "Contract added for
        # <renter>." or surface the failure and clean up the orphan PDF
        # the add path has already written to ``private/contracts/``. See
        # ``save_renter_profiles`` above for the same rationale.
        try:
            with self.db.transaction() as conn:
                conn.execute("DELETE FROM renter_contracts")
                for email, items in (contracts or {}).items():
                    email_lc = str(email).lower()
                    for idx, contract in enumerate(items or []):
                        conn.execute(
                            "INSERT INTO renter_contracts(email, idx, contract) VALUES (?, ?, ?)",
                            (email_lc, idx, dumps(contract)),
                        )
            return True
        except Exception as exc:
            self.logger.error("Failed to save renter_contracts to sqlite: %s", exc)
            return False

    # ---------------------------------------------------------------- tickets

    def _load_tickets(self) -> list[dict]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT payload FROM tickets ORDER BY COALESCE(updated_at, created_at) DESC"
            ).fetchall()
        # Filter out any payload that doesn't deserialize to a dict. The
        # write path (``_save_tickets``) only stores dicts, so in normal
        # operation this is a no-op — but a hand-edited row could hold
        # anything, and every downstream caller in ``TicketService`` calls
        # ``.get(...)`` on each entry, which would AttributeError and 503
        # the ticket / dashboard routes via the crash handler. Matches the
        # same guard ``TicketService._load`` applies for the file backend.
        # ``_safe_loads`` also swallows malformed JSON so a corrupted
        # ``payload`` column can't take the caller down before the dict
        # filter runs.
        return [
            payload
            for payload in (self._safe_loads(row["payload"], source="tickets") for row in rows)
            if isinstance(payload, dict)
        ]

    def _save_tickets(self, tickets: list[dict]) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM tickets")
            for ticket in tickets or []:
                tid = ticket.get("id")
                if not tid:
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO tickets(id, payload, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        str(tid),
                        dumps(ticket),
                        ticket.get("created_at"),
                        ticket.get("updated_at"),
                    ),
                )

    # ----------------------------------------------------------- lead_captures

    def get_pending_lead_captures(self) -> list[dict]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT payload FROM lead_captures ORDER BY email"
            ).fetchall()
        # Same isinstance(dict) guard as ``get_pending_registrations`` — a
        # payload column corrupted to non-object JSON would otherwise crash
        # the dedup check in ``add_pending_lead_capture`` and the filter in
        # ``remove_pending_lead_capture`` with AttributeError. ``_safe_loads``
        # also swallows malformed JSON so a truncated / corrupted row can't
        # take the caller down before the dict filter runs. The
        # ``_has_valid_email_field`` guard closes the truthy-non-string gap
        # (an integer email like ``5`` sails past the ``or ""`` idiom in the
        # dedup / remove callers and crashes ``.lower()``).
        return [
            payload
            for payload in (self._safe_loads(row["payload"], source="lead_captures") for row in rows)
            if isinstance(payload, dict) and self._has_valid_email_field(payload)
        ]

    def add_pending_lead_capture(self, lead: dict) -> bool:
        # Mirror FileStorageService: de-duplicate by email so a repeated
        # submission doesn't bloat the table or flood the admin UI. Returns
        # True when newly inserted, False on duplicate or missing email — the
        # caller relies on the bool to skip the "new lead" admin email when
        # the address is already pending.
        target_email = (lead.get("email") or "").strip().lower()
        if not target_email:
            return False
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT 1 FROM lead_captures WHERE email = ?", (target_email,)
            ).fetchone()
            if existing is not None:
                return False
            conn.execute(
                "INSERT INTO lead_captures(email, payload) VALUES (?, ?)",
                (target_email, dumps(lead)),
            )
        return True

    def remove_pending_lead_capture(self, email: str) -> None:
        email_lc = (email or "").strip().lower()
        if not email_lc:
            return
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM lead_captures WHERE email = ?", (email_lc,))

    def _replace_pending_lead_captures(self, data: list[dict]) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM lead_captures")
            for item in data or []:
                email = (item.get("email") or "").strip().lower()
                if not email:
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO lead_captures(email, payload) VALUES (?, ?)",
                    (email, dumps(item)),
                )

    # --------------------------------------------------------- hidden listings

    def get_hidden_listing_ids(self) -> list[str]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT property_id FROM hidden_listings ORDER BY property_id"
            ).fetchall()
        # Drop rows whose property_id isn't a non-empty string. The write path
        # coerces to ``str(property_id)`` before insert, so in normal operation
        # this is a no-op — but a hand-inserted NULL (SQLite doesn't enforce
        # NOT NULL on a TEXT PRIMARY KEY) or a BLOB coerced through TEXT
        # affinity could slip a non-string in. Downstream callers
        # (``PropertyService.hidden_listing_ids`` wrapping in ``set(...)`` for
        # membership checks against ``str(item.get("id"))``) treat every entry
        # as a string; a stray ``None`` would sit in the set without ever
        # matching a real property id, and an empty string would silently hide
        # every property whose id round-trips to ``""``. Matches the isinstance
        # guard PRs #152 / #153 added on user_roles.
        return [
            row["property_id"]
            for row in rows
            if isinstance(row["property_id"], str) and row["property_id"]
        ]

    def set_listing_hidden(self, property_id: str, hidden: bool) -> bool:
        # API parity with the file backend's new ``bool`` contract. A
        # ``True`` return means the row is committed (SQLite's ``COMMIT``
        # succeeded); ``False`` means ``db.transaction()`` rolled back
        # and the hidden-set change is NOT on disk. Lets
        # ``PropertyService.set_listing_active`` / ``delete_property``
        # gate their ``property_deactivated`` / ``property_reactivated``
        # audit entry and success redirect on an actual commit instead
        # of lying to the admin UI on a transaction error. Matches the
        # catch-and-log shape ``set_user_role`` already applies (PR
        # #209).
        property_id = str(property_id)
        try:
            with self.db.transaction() as conn:
                if hidden:
                    conn.execute(
                        "INSERT OR REPLACE INTO hidden_listings(property_id) VALUES (?)",
                        (property_id,),
                    )
                else:
                    conn.execute(
                        "DELETE FROM hidden_listings WHERE property_id = ?", (property_id,)
                    )
            return True
        except Exception as exc:
            self.logger.error(
                "Failed to set hidden_listing for %s in sqlite: %s", property_id, exc
            )
            return False

    def _replace_hidden_listings(self, data: list) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM hidden_listings")
            for property_id in data or []:
                conn.execute(
                    "INSERT OR REPLACE INTO hidden_listings(property_id) VALUES (?)",
                    (str(property_id),),
                )

    # ------------------------------------------------------ listing thumbnails

    def get_thumbnail_choices(self) -> dict[str, str]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT property_id, photo_url FROM property_thumbnails"
            ).fetchall()
        return {
            row["property_id"]: row["photo_url"]
            for row in rows
            if isinstance(row["photo_url"], str) and row["photo_url"]
        }

    def set_thumbnail_choice(self, property_id: str, photo_url: str) -> bool:
        try:
            with self.db.transaction() as conn:
                if photo_url:
                    conn.execute(
                        "INSERT OR REPLACE INTO property_thumbnails(property_id, photo_url) "
                        "VALUES (?, ?)",
                        (str(property_id), photo_url),
                    )
                else:
                    conn.execute(
                        "DELETE FROM property_thumbnails WHERE property_id = ?",
                        (str(property_id),),
                    )
            return True
        except Exception as exc:
            self.logger.error(
                "Failed to set thumbnail for %s in sqlite: %s", property_id, exc
            )
            return False

    # --------------------------------------------------------------- binaries
    #
    # Binary attachments (signed-contract PDFs at
    # ``private/contracts/<uuid>.pdf`` and ticket photos at
    # ``static/uploads/tickets/<ticket_id>/``) are URL-addressed from inside
    # ticket / contract JSON payloads, so they continue to live on disk even
    # when ``USE_SQLITE_STORAGE=1``. These mirror the implementation in
    # ``FileStorageService`` (atomic temp-file + os.replace + fsync) so the
    # request handlers don't need to know which backend is wired up.

    def save_binary_file(self, path, data: bytes) -> bool:
        """Persist ``data`` to ``path`` atomically. Returns True on success."""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
            )
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            return True
        except Exception as exc:
            self.logger.error("Failed to save binary file %s: %s", path, exc)
            return False

    def load_binary_file(self, path) -> bytes | None:
        try:
            if not path.exists():
                return None
            with path.open("rb") as handle:
                return handle.read()
        except Exception as exc:
            self.logger.error("Failed to load binary file %s: %s", path, exc)
            return None

    def delete_file(self, path) -> bool:
        try:
            if path.exists():
                os.unlink(path)
                return True
        except Exception as exc:
            self.logger.error("Failed to delete file %s: %s", path, exc)
        return False
