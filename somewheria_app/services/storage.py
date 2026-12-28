import contextlib
import json
import os
import tempfile
import threading

from .console import get_console_logger


class FileStorageService:
    def __init__(self, config) -> None:
        self.config = config
        # Re-entrant so callers can wrap a load+modify+save sequence in
        # ``with storage.atomic():`` and still call ``load_json_file`` /
        # ``save_json_file`` (which each acquire the lock) inside the block.
        # Without atomic load+save, two threads doing read-modify-write on the
        # same file silently lose one update — verified: 50 concurrent
        # ``add_pending_registration`` calls under the old plain Lock kept
        # only ~8 entries on disk.
        self.file_lock = threading.RLock()
        self.logger = get_console_logger("storage")

    @contextlib.contextmanager
    def atomic(self):
        """Hold the storage lock across a multi-step read-modify-write.

        SqlStorageService exposes the same context manager (as a no-op,
        since its writes already go through real transactions) so callers
        can rely on this API without branching on the backend.
        """
        with self.file_lock:
            yield

    def load_json_file(self, path, default, *, expected_type: type | tuple[type, ...] | None = None):
        try:
            with self.file_lock:
                if path.exists():
                    with path.open("r", encoding="utf-8") as handle:
                        loaded = json.load(handle)
                    # If the caller declared an expected shape, fall back to
                    # the default when the file's contents don't match. Without
                    # this, a corrupted or hand-edited file holding a dict
                    # where a list is expected would crash callers that do
                    # ``.append`` or list-iteration on the return value.
                    if expected_type is not None and not isinstance(loaded, expected_type):
                        self.logger.warning(
                            "Unexpected JSON shape in %s (got %s); using default",
                            path,
                            type(loaded).__name__,
                        )
                        return default
                    return loaded
        except Exception as exc:
            self.logger.error("Failed to load %s: %s", path, exc)
        return default

    def save_json_file(self, path, data) -> bool:
        # Returns True when the payload is durably on disk, False when the
        # write failed (ENOSPC / EACCES / fsync error / a crash inside
        # os.replace). Previously the function returned ``None`` and
        # swallowed every exception, so a disk-full event lost the write
        # silently while every caller — ``add_pending_registration``
        # returning ``True``, ``delete_user_role`` tombstoning a role,
        # ``TicketService._save`` persisting a new ticket — kept behaving as
        # if the save had succeeded: the admin inbox got the "new
        # registration" email, the submitter saw the confirmation page, the
        # revoked ex-admin was told their access was gone, but nothing was
        # on disk and the next process restart served the pre-write state.
        # Returning a bool lets callers that care (admin notifications,
        # role-revocation UI) surface the failure instead of lying to the
        # user. Sibling ``save_binary_file`` already returns a bool with
        # the same contract.
        try:
            with self.file_lock:
                path.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(
                    prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
                )
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        json.dump(data, handle, indent=2)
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
            self.logger.error("Failed to save %s: %s", path, exc)
            return False

    @staticmethod
    def _has_valid_email_field(item: dict) -> bool:
        # ``email`` is optional (a row with a missing / ``null`` field is
        # unreachable but harmless — every ``.lower()`` site is guarded by
        # ``(item.get("email") or "")`` which turns ``None`` into ``""``).
        # A truthy non-string, however — an integer email like ``5`` or a
        # bool from a corrupted / hand-edited file — sails past that
        # ``or ""`` idiom (``5 or ""`` is ``5``, not ``""``) and raises
        # ``AttributeError: 'int' object has no attribute 'lower'`` inside
        # ``add_pending_registration`` dedup, ``remove_pending_registration``
        # filter, and the ``admin_registrations`` route's approve/reject
        # match. Drop those rows here so every caller sees only
        # ``None``-or-string emails. Same defensive shape ``get_user_roles``
        # already applies to its key/value pair (PR #152).
        email = item.get("email")
        return email is None or isinstance(email, str)

    def get_pending_registrations(self) -> list[dict]:
        raw = self.load_json_file(self.config.registration_file, [], expected_type=list)
        # Drop non-dict entries defensively. ``expected_type=list`` only
        # verifies the top-level container; a corrupted / hand-edited file
        # can still slip a bare string, number, ``null``, or list into the
        # array. Every downstream caller (``add_pending_registration`` dedup,
        # ``remove_pending_registration`` filter, the ``admin_registrations``
        # route iteration, the admin template render) calls ``.get("email")``
        # on each item, which would AttributeError and take out the admin
        # UI via the crash handler's 503. Mirrors the isinstance(dict) guard
        # ``recent_listing_activity`` added in PR #144 for the change log.
        # ``_has_valid_email_field`` closes the same gap on the value side —
        # see its docstring.
        return [
            item for item in raw
            if isinstance(item, dict) and self._has_valid_email_field(item)
        ]

    def add_pending_registration(self, registration: dict) -> bool:
        """Append a pending registration, skipping duplicate emails.

        Returns True when a new row was stored, False when the email is
        missing/blank or an entry for the same email already existed.
        De-duplicating here (rather than only in the route) keeps a repeated
        submission from bloating the file or triggering a second admin
        notification, mirroring the SQL backend's identical contract.

        Rejecting missing-email entries matches ``SqlStorageService`` —
        without the guard, a bug in a future caller (or a hand-crafted POST
        slipping past the route-level ``is_valid_email`` check) could pile
        anonymous rows into the JSON file forever, and the admin page would
        show entries no one can ever approve.

        The load+save runs under ``self.file_lock`` so two concurrent
        submissions cannot both load the pre-write list and then race each
        other's saves (which would silently drop one entry).
        """
        target_email = (registration.get("email") or "").strip().lower()
        if not target_email:
            return False
        with self.file_lock:
            registrations = self.get_pending_registrations()
            if any(
                (item.get("email") or "").lower() == target_email for item in registrations
            ):
                return False
            registrations.append(registration)
            # Propagate the save result instead of blindly returning True.
            # When the underlying write fails (ENOSPC, EACCES, fsync error),
            # the in-memory list carries the new row but nothing is on disk;
            # the ``admin_register`` POST uses this return value to decide
            # whether to fire the "New Registration Request" admin email, and
            # emailing an admin about a request that was lost before it hit
            # the pending-registrations file is exactly the lie the bool
            # contract on ``save_json_file`` was added to prevent.
            return self.save_json_file(self.config.registration_file, registrations)

    def remove_pending_registration(self, email: str) -> bool:
        target = (email or "").lower()
        with self.file_lock:
            # ``(item.get("email") or "")`` — not ``item.get("email", "")`` —
            # because ``.get`` returns the stored value (even ``None``) when
            # the key is present, so a corrupted / hand-edited row of
            # ``{"email": null, ...}`` would otherwise crash the comparison
            # with ``AttributeError: 'NoneType' object has no attribute
            # 'lower'`` and take out /admin/registrations approve/reject via
            # the crash handler's empty 503. Same idiom
            # ``add_pending_registration`` already uses on the dedup path.
            registrations = [
                item for item in self.get_pending_registrations()
                if (item.get("email") or "").lower() != target
            ]
            # Propagate ``save_json_file``'s bool so the /admin/registrations
            # approve/reject route can distinguish a durable removal from a
            # silent failure (ENOSPC / EACCES / fsync error). The pre-fix
            # shape discarded the return and let the admin flow keep going:
            # the "Registration Approved" / "Registration Rejected" email
            # fired to the user, the audit log recorded the decision, but
            # the pending row was still on disk — on the next process restart
            # the row returned and the admin, seeing it listed again, would
            # re-approve / re-reject, resending the user-visible email a
            # second time for a decision the user already received. Mirrors
            # the surfaced-failure contract PRs #201 / #203 applied to
            # ``save_json_file`` and ``save_renter_profiles``/``_contracts``.
            return self.save_json_file(self.config.registration_file, registrations)

    def get_user_roles(self) -> dict:
        raw = self.load_json_file(self.config.user_roles_file, {}, expected_type=dict)
        # Drop entries whose email key or role value isn't a string.
        # ``expected_type=dict`` only verifies the top-level container; a
        # corrupted / hand-edited file can still slip a non-string key (an
        # integer, ``null``) or a non-string value (a nested dict, list, or
        # bool) into the mapping. Every downstream caller (``AuthService.
        # all_user_roles`` calling ``email.lower()``, ``admin_dashboard_combined``
        # iterating ``.items()`` and comparing ``role != "revoked"``, the
        # /admin/users role tally) would otherwise AttributeError / TypeError
        # on the non-string and take out the admin UI via the crash handler's
        # empty 503. Mirrors the isinstance guards PRs #146 / #147 / #148
        # added for pending registrations, tickets, and renter profiles.
        #
        # Normalize email keys to lowercase. ``set_user_role`` already
        # lowercases on write, so in normal operation this is a no-op — but a
        # legacy / hand-edited file can carry a mixed-case key like
        # ``Alice@Example.com`` that was never reachable: ``AuthService.
        # get_user_role`` lowercases the lookup email and then checks ``email
        # in user_roles``, so a stored mixed-case key never matched the
        # lowered lookup. The legacy row sat in the file forever, still
        # surfaced on ``/admin/users`` (via ``all_user_roles`` which lowers
        # on its own merge), confusing admins who could see the role but
        # couldn't act on it with that account. Later entries win per
        # lowered key, mirroring PR #188's merge-not-clobber contract for
        # ``get_renter_contracts`` and PR #189's for ``get_renter_profiles``.
        #
        # ``.strip()`` on the normalized key AND drop rows whose key
        # normalizes to the empty string, mirroring the same treatment
        # ``get_renter_profiles`` (PR #198) and ``get_renter_contracts``
        # (PR #199) apply. A hand-edited row keyed as ``" alice@example.com "``
        # is otherwise unreachable from ``AuthService.get_user_role``, whose
        # ``email.lower()`` lookup key carries no whitespace: the mixed-case
        # row sits in the file as dead weight while ``all_user_roles`` still
        # surfaces it to ``/admin/users`` under the leading-space key — an
        # admin can SEE the role but no OAuth login can ever match it. The
        # empty-string key closes the same cross-session leak path PRs #198 /
        # #199 fixed for profiles and contracts: a legacy / hand-edited row
        # keyed as ``""`` would be reachable from any broken session whose
        # ``current_user_email()`` resolves to ``""`` (``_refresh_session_role``
        # per PR #175 keeps the cached ``renter`` / ``admin`` role on a
        # storage failure, so such a session can still exercise call sites
        # like ``admin_registrations`` / ``admin_users`` /
        # ``admin_dashboard_combined`` that reach for ``get_user_role``).
        # Dropping ``""`` on read makes the row unreachable through
        # legitimate lookups, and the next legitimate ``set_user_role`` /
        # ``delete_user_role`` call (which doesn't carry the key) cleans it
        # off disk.
        cleaned: dict = {}
        for email, role in raw.items():
            if not isinstance(email, str) or not isinstance(role, str):
                continue
            normalized = email.lower().strip()
            if not normalized:
                continue
            cleaned[normalized] = role
        return cleaned

    def set_user_role(self, email: str, role: str) -> bool:
        # Propagate ``save_json_file``'s bool so admin role writes stop
        # lying to the admin UI when the underlying write fails (ENOSPC /
        # EACCES / fsync error). The pre-fix shape discarded the return
        # and let every caller — the /admin/dashboard add + update forms,
        # the /admin/users update form, the /admin/registrations approve
        # action — render "User added as X." / "Role for X updated to Y."
        # / silently proceed to email the user, for a role write that
        # never reached disk. On the next process restart the role was
        # gone, the ex-approved user could not log in, and the audit log
        # recorded a role grant that never happened. Mirrors the surfaced-
        # failure contract PRs #201 / #203 / #206 applied to
        # ``save_json_file`` / ``save_renter_profiles`` / ``save_renter_contracts``
        # / ``remove_pending_registration``, and the ``bool`` already
        # returned by sibling ``delete_user_role``.
        with self.file_lock:
            roles = self.get_user_roles()
            roles[email.lower()] = role
            return self.save_json_file(self.config.user_roles_file, roles)

    def delete_user_role(self, email: str) -> bool:
        email = email.lower()
        # A user is "known" if they have a non-revoked file entry OR appear in
        # any of the env-var role lists. Deleting an env-only admin previously
        # wrote a tombstone but returned False (no file entry existed pre-write),
        # so the /admin/users and /admin/dashboard routes showed the misleading
        # "User not found" message even though the tombstone had just revoked
        # the env-var access. A truly unknown email (not in file, not in env)
        # now leaves the file untouched instead of accumulating a phantom
        # tombstone that has no active role to override.
        env_known = (
            email in (getattr(self.config, "authorized_users", None) or [])
            or email in (getattr(self.config, "admin_users", None) or [])
            or email in (getattr(self.config, "high_admin_users", None) or [])
        )
        with self.file_lock:
            roles = self.get_user_roles()
            previous = roles.get(email)
            if previous is None and not env_known:
                return False
            if previous == "revoked":
                return False
            # Store a tombstone ("revoked") instead of removing the key outright
            # so that env-var fallbacks in AuthService.get_user_role cannot
            # silently restore a deleted user's access on their next login.
            roles[email] = "revoked"
            # Propagate the save result instead of blindly returning True.
            # Role revocation is a security-adjacent operation: telling the
            # admin "User role revoked" when the tombstone never reached disk
            # leaves an ex-admin's env-var role still live after the next
            # restart, which is precisely the gap this tombstone exists to
            # close. Returning False on a save failure makes the admin UI
            # fall through to "User not found" — misleading on its own, but
            # strictly better than lying about a revocation that never
            # happened, and the error is already logged in ``save_json_file``
            # for post-mortem triage.
            return self.save_json_file(self.config.user_roles_file, roles)

    def get_renter_profiles(self) -> dict:
        raw = self.load_json_file(self.config.renter_profile_file, {}, expected_type=dict)
        # Drop non-dict profile values defensively. ``expected_type=dict`` only
        # verifies the top-level container; a corrupted / hand-edited file can
        # still slip a bare string, number, ``null``, or list under an email
        # key. Every downstream caller (``renter_profile`` route mutating
        # ``profile["name"]``, ``ticket_routes._renter_email_default`` calling
        # ``.get("email_status_updates", True)``) would otherwise TypeError /
        # AttributeError and take out the page via the crash handler's 503.
        # Mirrors the isinstance(dict) guard PRs #146 / #147 added for pending
        # registrations, lead captures, and tickets.
        #
        # Normalize email keys to lowercase so a hand-edited row keyed as
        # ``Foo@Bar.com`` is reachable from the renter profile route
        # (``current_user_email`` lowercases before the dict lookup) and from
        # ``ticket_routes._renter_email_default`` (same lower()). Every write
        # path already lowercases, so in normal operation this is a no-op —
        # but a legacy / hand-edited file can still carry mixed-case entries,
        # and without normalization the renter's own profile edits miss the
        # existing row, overwrite with a blank default, and leave the
        # mixed-case row sitting in the file forever as dead weight.
        # Mixed-case duplicates are merged field-wise (later row wins per
        # shared key) rather than letting the second entry clobber the first,
        # mirroring PR #188's merge-not-clobber contract for
        # ``get_renter_contracts``.
        #
        # Drop entries whose key normalizes to the empty string. ``renter_profile``
        # POST looks the stored profile up by ``current_user_email()``, which
        # returns ``""`` for a legacy / hand-written session whose ``user["email"]``
        # is a non-string value (an int, a bool, a dict). ``_refresh_session_role``
        # (PR #175) keeps the cached role on a storage failure, so such a session
        # with a cached ``renter`` role can still reach the POST and persist
        # ``profiles[""] = {...}`` — and the next broken session hitting the
        # same route would read that same ``""``-keyed profile as their own,
        # leaking name / contact / notification preferences across callers.
        # Dropping ``""`` on read makes the ``""`` entry unreachable through
        # legitimate lookups, and the next legitimate save (which doesn't
        # include a ``""`` key) cleans it off disk. Matches the drop-empty-string
        # pattern ``get_hidden_listing_ids`` already applies.
        cleaned: dict = {}
        for email, profile in raw.items():
            if not isinstance(email, str) or not isinstance(profile, dict):
                continue
            normalized = email.lower().strip()
            if not normalized:
                continue
            if normalized in cleaned:
                cleaned[normalized] = {**cleaned[normalized], **profile}
            else:
                cleaned[normalized] = dict(profile)
        return cleaned

    def save_renter_profiles(self, profiles: dict) -> bool:
        # Propagate ``save_json_file``'s bool so callers can distinguish a
        # durable write from a silent failure (ENOSPC / EACCES / fsync error).
        # Discarding the return — the pre-fix shape — let ``renter_profile``
        # POST render "Profile updated." for a payload that never reached
        # disk, and the next process restart served the pre-write state.
        # Mirrors the surfaced-failure contract PRs #171 / #175 / #201 / #202
        # applied to the other write paths.
        return self.save_json_file(self.config.renter_profile_file, profiles)

    def get_pending_lead_captures(self) -> list[dict]:
        raw = self.load_json_file(self.config.lead_capture_file, [], expected_type=list)
        # Same isinstance(dict) guard as ``get_pending_registrations``. Without
        # it, a stray non-dict row (corrupted or hand-edited file) crashes the
        # dedup check in ``add_pending_lead_capture`` and the filter in
        # ``remove_pending_lead_capture`` with AttributeError. The
        # ``_has_valid_email_field`` guard closes the same gap on the value
        # side — a truthy non-string ``email`` (an integer, a bool) sails past
        # the ``or ""`` idiom in those same call sites.
        return [
            item for item in raw
            if isinstance(item, dict) and self._has_valid_email_field(item)
        ]

    def add_pending_lead_capture(self, lead: dict) -> bool:
        # Returns True when the lead was newly persisted, False when the
        # email is missing/blank or it was rejected as a duplicate. The
        # caller uses the return value to decide whether to fire the
        # "new lead" admin email — without that gate a repeated submission
        # of an already-pending address spams the inbox. Rejecting
        # missing-email entries matches ``SqlStorageService`` so behavior
        # is identical whether the JSON file or the SQLite backend is
        # active (the storage layer is feature-flagged via USE_SQLITE_STORAGE).
        # Load+save runs under the file lock so two concurrent submissions
        # can't both pass the dedup check and then race each other's saves.
        target_email = (lead.get("email") or "").strip().lower()
        if not target_email:
            return False
        with self.file_lock:
            leads = self.get_pending_lead_captures()
            # De-duplicate by email so a repeated submission doesn't bloat the file
            # or give the requester a way to flood the admin UI.
            # ``(item.get("email") or "")`` — see ``remove_pending_registration``:
            # a stored ``{"email": null}`` row would otherwise crash the dedup
            # walk with AttributeError on ``None.lower()``.
            if any((item.get("email") or "").lower() == target_email for item in leads):
                return False
            leads.append(lead)
            # See ``add_pending_registration``: propagate the save result so
            # a disk-full / permission failure can't trick the caller into
            # firing the "new lead" admin email for a row that never
            # persisted.
            return self.save_json_file(self.config.lead_capture_file, leads)

    def remove_pending_lead_capture(self, email: str) -> None:
        target = (email or "").lower()
        with self.file_lock:
            # ``(item.get("email") or "")`` — see ``remove_pending_registration``:
            # a stored ``{"email": null}`` row would otherwise crash the filter
            # with AttributeError on ``None.lower()`` and swallow the admin
            # response via the crash handler's empty 503.
            leads = [
                item for item in self.get_pending_lead_captures()
                if (item.get("email") or "").lower() != target
            ]
            self.save_json_file(self.config.lead_capture_file, leads)

    # ---------------------------------------------------- hidden listings
    #
    # Property data lives upstream, but the upstream table has no
    # active/inactive column — "deactivated" (hidden from the public site,
    # kept on the books) is state this site owns, so it persists here like
    # the other JSON-backed state.

    def get_hidden_listing_ids(self) -> list[str]:
        ids = self.load_json_file(self.config.hidden_listings_file, [], expected_type=list)
        # Drop entries that aren't non-empty strings. ``expected_type=list``
        # only verifies the top-level container; a corrupted / hand-edited
        # file can still slip a ``null``, a bare number, a nested dict, or
        # an empty string into the array. A bare ``[str(item) for item in
        # ids]`` would turn those into "None", "42", "{}" — junk strings
        # that never match a real property id but still sit in the hidden
        # set forever (or, worse, an empty string that silently hides every
        # property whose id round-trips to ""). Matches the isinstance
        # guards PRs #144-#153 added on the change log, tickets, user
        # roles, pending registrations, lead captures, and profiles.
        return [item for item in ids if isinstance(item, str) and item]

    def set_listing_hidden(self, property_id: str, hidden: bool) -> bool:
        # Propagate ``save_json_file``'s bool so admin deactivate /
        # reactivate / delete writes stop lying to the admin UI when the
        # underlying write fails (ENOSPC / EACCES / fsync error). The
        # pre-fix shape discarded the return and let callers in
        # ``PropertyService.set_listing_active`` and ``delete_property``
        # emit ``property_deactivated`` / ``property_reactivated`` /
        # ``property_deleted`` audit entries and render a success redirect
        # for a hidden-listing write that never reached disk. On the next
        # process restart the hidden set was gone, the public /for-rent
        # page served a listing the admin had just "hidden", and the audit
        # log recorded a hide/show that never happened. Mirrors the
        # surfaced-failure contract PRs #201 / #203 / #206 / #209 applied
        # to ``save_json_file`` / ``save_renter_profiles`` /
        # ``save_renter_contracts`` / ``remove_pending_registration`` /
        # ``set_user_role``.
        property_id = str(property_id)
        with self.file_lock:
            ids = self.get_hidden_listing_ids()
            if hidden:
                if property_id not in ids:
                    ids.append(property_id)
            else:
                ids = [item for item in ids if item != property_id]
            return self.save_json_file(self.config.hidden_listings_file, ids)

    def get_thumbnail_choices(self) -> dict[str, str]:
        raw = self.load_json_file(self.config.thumbnails_file, {}, expected_type=dict)
        return {key: value for key, value in raw.items() if isinstance(value, str) and value}

    def set_thumbnail_choice(self, property_id: str, photo_url: str) -> bool:
        """Store the chosen thumbnail; an empty ``photo_url`` clears it."""
        with self.file_lock:
            choices = self.get_thumbnail_choices()
            if photo_url:
                choices[str(property_id)] = photo_url
            else:
                choices.pop(str(property_id), None)
            return self.save_json_file(self.config.thumbnails_file, choices)

    def get_renter_contracts(self) -> dict:
        raw = self.load_json_file(self.config.contracts_file, {}, expected_type=dict)
        # Drop non-list values and non-dict contract items defensively.
        # ``expected_type=dict`` only verifies the top-level container; a
        # corrupted / hand-edited file can still slip a scalar or a list of
        # non-dict entries under an email key. Every downstream caller
        # (``admin_contracts`` doing ``setdefault(...).append(...)``,
        # ``_backfill_contract_ids`` iterating with ``.get("id")``, the CSV
        # export walking ``.get(...)`` per row) would otherwise crash and
        # take out the admin UI via the crash handler's 503. Matches the
        # isinstance(dict) guard PRs #146 / #147 added for pending
        # registrations, lead captures, and tickets.
        #
        # Normalize email keys to lowercase so a hand-edited row keyed as
        # ``Foo@Bar.com`` is reachable from the admin UI. ``admin_contracts``
        # POST (add + delete) lowercases ``renter_email`` before the dict
        # lookup, so a mixed-case stored key otherwise fails every delete
        # with "Contract not found" even though the row is right there, and
        # the renter-side ``contract_detail`` / ``_find_contract_for_email``
        # calls (which also pass a lowered email) miss the renter's own
        # contracts. Mixed-case duplicates — a direct consequence of a
        # legacy / hand-edited file, since every write path already
        # lowercases — are merged under the same lowercased key rather than
        # letting the second entry clobber the first.
        #
        # ``.strip()`` on the normalized key AND drop empty normalized keys,
        # mirroring the same treatment ``get_renter_profiles`` applies. A
        # hand-edited row keyed as ``" alice@example.com "`` is otherwise
        # unreachable: ``admin_contracts`` POST and ``_find_contract_for_email``
        # look contracts up with a stripped+lowered email, so the whitespace
        # key never matches and the delete fails "Contract not found" while
        # the row sits in the file as dead weight. The empty-string key
        # closes the same cross-session leak path PR #198 fixed for
        # profiles: ``_backfill_contract_ids`` reads/writes
        # ``all_contracts[email]`` with ``email = current_user_email()``,
        # which returns ``""`` for a broken session whose stored
        # ``user["email"]`` is a non-string (``_refresh_session_role`` keeps
        # a cached ``renter`` role on a storage failure, so such a session
        # can still reach the dashboard). Dropping ``""`` on read makes the
        # row unreachable and the next legitimate save (which doesn't carry
        # the key) cleans it off disk.
        cleaned: dict = {}
        for email, contracts in raw.items():
            if not isinstance(email, str) or not isinstance(contracts, list):
                continue
            normalized = email.lower().strip()
            if not normalized:
                continue
            valid = [item for item in contracts if isinstance(item, dict)]
            if normalized in cleaned:
                cleaned[normalized].extend(valid)
            else:
                cleaned[normalized] = valid
        return cleaned

    def save_renter_contracts(self, contracts: dict) -> bool:
        # Propagate ``save_json_file``'s bool so ``admin_contracts`` can
        # distinguish a durable write from a silent failure (ENOSPC / EACCES /
        # fsync error). Discarding the return — the pre-fix shape — let the
        # add path render "Contract added for <renter>." for a row that never
        # reached disk, orphaning the already-saved contract PDF under
        # ``private/contracts/`` forever. Same lie the bool contract on
        # ``save_json_file`` (PR #201) was added to prevent at the storage
        # boundary; mirrors the surfaced-failure contract PR #202 applied to
        # ``TicketService.create_ticket``.
        return self.save_json_file(self.config.contracts_file, contracts)

    # --- Binary file persistence (contract PDFs, ticket photos) ---
    #
    # These mirror the JSON helpers: writes go via tempfile + os.replace so a
    # crash mid-write can't leave a half-written file on disk. The single
    # in-process lock serializes all storage I/O — fine for a single-worker
    # deployment, would need to move to a real DB for multi-worker.

    def save_binary_file(self, path, data: bytes) -> bool:
        """Persist ``data`` to ``path`` atomically. Returns True on success."""
        try:
            with self.file_lock:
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
            with self.file_lock:
                if not path.exists():
                    return None
                with path.open("rb") as handle:
                    return handle.read()
        except Exception as exc:
            self.logger.error("Failed to load binary file %s: %s", path, exc)
            return None

    def delete_file(self, path) -> bool:
        try:
            with self.file_lock:
                if path.exists():
                    os.unlink(path)
                    return True
        except Exception as exc:
            self.logger.error("Failed to delete file %s: %s", path, exc)
        return False
