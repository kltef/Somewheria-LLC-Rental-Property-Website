"""Repair-ticket service.

Tickets are stored as a JSON list via FileStorageService. Each ticket is a
dict with stable keys; see ``_blank_ticket`` for the canonical shape.

The service is intentionally small and synchronous — it mirrors the
``appointments`` / ``storage`` style used elsewhere in the app.
"""

from __future__ import annotations

import os
import secrets
import threading
import time
import uuid
from io import BytesIO
from typing import Iterable

from PIL import Image, ImageOps

from .console import get_console_logger
from .properties import (
    ALLOWED_IMAGE_EXTENSIONS,
    MAX_IMAGE_BYTES,
    MAX_IMAGE_PIXELS,
    UploadValidationError,
    _ensure_safe_image_dimensions,
    is_valid_property_id,
)
from .timeutil import utcnow_iso
from .validation import is_valid_email, single_line


# Extension -> Pillow encoder for re-encoding ticket photos. Keyed on the
# (already allow-listed) upload extension rather than the sniffed
# ``Image.format`` so the bytes written to disk always match the suffix the
# static handler derives the Content-Type from.
_TICKET_PHOTO_FORMATS = {
    "jpg": "JPEG",
    "jpeg": "JPEG",
    "png": "PNG",
    "gif": "GIF",
    "webp": "WEBP",
}


def _reencode_ticket_photo(raw: bytes, ext: str) -> bytes:
    """Decode ``raw`` and re-encode it with every metadata block dropped.

    Ticket photos are served straight out of ``static/uploads/tickets/``
    with no auth check, and they are overwhelmingly taken on a renter's
    phone *inside their home* — so the camera's EXIF block routinely
    carries GPS coordinates (plus device make/model/serial and capture
    time). Writing the upload byte-for-byte, as ``add_photo`` used to,
    published all of that to anyone holding the URL. Listing photos never
    had this problem because ``PropertyService.upload_image`` re-encodes
    through Pillow; this gives ticket photos the same treatment.

    The image is rebuilt from pixel data only (``info`` cleared, no
    ``exif=`` / ``icc_profile=`` / ``pnginfo=`` passed to ``save``), so
    EXIF, XMP, IPTC, PNG text chunks and GIF comments are all discarded.
    ``exif_transpose`` bakes the EXIF orientation into the pixels first so
    portrait phone shots don't come out sideways once the orientation tag
    is gone. Animated GIF/WebP keep their frames.

    Raises ``UploadValidationError`` if Pillow can't decode / re-encode.
    """
    fmt = _TICKET_PHOTO_FORMATS.get(ext)
    if fmt is None:
        raise UploadValidationError("Unsupported image type.")
    try:
        with Image.open(BytesIO(raw)) as source:
            _ensure_safe_image_dimensions(source)
            animated = bool(getattr(source, "is_animated", False)) and fmt in ("GIF", "WEBP")
            if animated:
                # Every frame is decoded to a full RGBA raster, so bound the
                # *total* pixel count — the per-frame dimension guard alone
                # would let a 16 MB GIF of thousands of near-empty delta
                # frames expand into gigabytes of RGBA buffers.
                width, height = source.size
                if source.n_frames * width * height > MAX_IMAGE_PIXELS:
                    raise UploadValidationError(
                        "Animated image is too large. Please upload a still photo."
                    )
                frames = []
                durations = []
                for index in range(source.n_frames):
                    source.seek(index)
                    frame = source.convert("RGBA")
                    frame.info = {}
                    frames.append(frame)
                    durations.append(source.info.get("duration", 100))
                out = BytesIO()
                frames[0].save(
                    out,
                    format=fmt,
                    save_all=True,
                    append_images=frames[1:],
                    duration=durations,
                    loop=source.info.get("loop", 0),
                )
                return out.getvalue()

            image = ImageOps.exif_transpose(source)
            if fmt == "JPEG":
                target_mode = image.mode if image.mode in ("RGB", "L") else "RGB"
            elif fmt == "WEBP":
                target_mode = image.mode if image.mode in ("RGB", "RGBA") else "RGBA"
            elif fmt == "PNG":
                target_mode = image.mode if image.mode in ("1", "L", "LA", "P", "RGB", "RGBA") else "RGBA"
            else:  # GIF
                target_mode = image.mode if image.mode in ("1", "L", "P") else "RGB"
            # ``convert`` always returns a fresh image, but carry over
            # nothing from ``info`` regardless — that dict is where Pillow
            # stashes exif / icc_profile / xmp / comment for re-save.
            clean = image.convert(target_mode)
            clean.info = {}
            out = BytesIO()
            save_kwargs = {"quality": 90} if fmt in ("JPEG", "WEBP") else {}
            clean.save(out, format=fmt, **save_kwargs)
            return out.getvalue()
    except UploadValidationError:
        raise
    except Exception as exc:
        raise UploadValidationError("File is not a valid image.") from exc


MAX_TICKET_PHOTOS = 5


ALLOWED_STATUSES: tuple[str, ...] = (
    "open",
    "in_progress",
    "awaiting_parts",
    "resolved",
    "closed",
)

ALLOWED_PRIORITIES: tuple[str, ...] = ("low", "normal", "high", "urgent")

ALLOWED_CATEGORIES: tuple[str, ...] = (
    "plumbing",
    "electrical",
    "appliance",
    "hvac",
    "structural",
    "pest",
    "other",
)

# Active statuses count as "open" for dashboard summaries.
OPEN_STATUSES: frozenset[str] = frozenset({"open", "in_progress", "awaiting_parts"})


MAX_TITLE_LEN = 120
MAX_DESCRIPTION_LEN = 4000
MAX_NOTE_LEN = 2000
MAX_CONTACT_LEN = 200
MAX_NAME_LEN = 120


# Thin alias for backwards compatibility — call sites inside this module
# already use ``_now_iso``; the implementation lives in services.timeutil
# so notifications/log entries and contract/lead timestamps stay on the
# same UTC wire format.
_now_iso = utcnow_iso


class TicketService:
    def __init__(self, config, storage, notifications, jira=None) -> None:
        self.config = config
        self.storage = storage
        self.notifications = notifications
        # ``jira`` is optional so existing tests that construct TicketService
        # directly (without a JiraClient) continue to pass.
        self.jira = jira
        self.logger = get_console_logger("tickets")
        # Retry backoffs (seconds). 1s/4s/16s between four total attempts
        # (initial try + one retry per backoff) caps the per-ticket retry
        # window at ~21s, entirely off the request thread so JIRA being
        # slow never blocks the ticket-creation response. The pre-fix shape
        # iterated the tuple as attempts (three attempts, two waits), so
        # the final ``16`` sat as dead code and the real retry window was
        # 1+4=5s — a transient JIRA blip whose recovery exceeded five
        # seconds would give up and leave the ticket un-mirrored instead
        # of riding out the 16-second wait the schedule was designed to
        # provide. Mirrors the equivalent fix in ``services/zillow.py``.
        self._jira_backoffs = (1, 4, 16)

    # ------------------------------------------------------------------ I/O

    def _load(self) -> list[dict]:
        data = self.storage.load_json_file(self.config.tickets_file, [])
        if not isinstance(data, list):
            return []
        # Drop non-dict rows defensively. Everything the service writes back
        # is a dict, but a hand-edited tickets.json / a corrupted SQLite
        # ``tickets.payload`` column can slip a bare string, number, ``null``,
        # or list into the list. Every downstream caller (``list_tickets``,
        # ``get_ticket``, ``summary``, ``status_counts``, ``update_ticket``,
        # ``add_note``, ``add_photo``, ``set_email_updates``,
        # ``find_by_jira_key``, ``_attempt_jira_create_once``) reaches into
        # each entry with ``.get(...)``, which would AttributeError on a
        # non-dict and take out the admin dashboard / renter dashboard /
        # ticket routes via the crash handler's empty 503. Matches the
        # isinstance(dict) guard added for pending registrations / lead
        # captures in PR #146 and for the change-log JSONL in PR #144.
        return [item for item in data if isinstance(item, dict)]

    @staticmethod
    def _string_field(ticket: dict, key: str) -> str:
        """Return ``ticket[key]`` as a string, or ``""`` if absent / non-string.

        The row-level ``isinstance(dict)`` guard in ``_load`` filters non-dict
        entries, but a hand-edited / externally-migrated row that is a valid
        dict can still carry a non-string under any given field — an integer
        timestamp under ``updated_at`` / ``created_at``, an int under
        ``submitted_by``, a JSON ``null`` under ``status``. Callers that
        reached for ``.lower()`` / ``.strip()`` directly (``list_tickets``
        submitter filter, ``_maybe_email_submitter`` recipient normalization)
        or that sorted by these values would AttributeError / TypeError and
        take out the admin ticket list / renter dashboard / ticket detail via
        the crash handler's empty 503. Mirrors ``_contract_str_field`` in
        ``admin_routes.py`` (PR #158) and the isinstance guards PRs #144-#159
        applied elsewhere.
        """
        value = ticket.get(key)
        return value if isinstance(value, str) else ""

    def _save(self, tickets: list[dict]) -> bool:
        # Propagate the ``save_json_file`` bool so callers can distinguish a
        # durable write from a silent failure (ENOSPC / EACCES / fsync error
        # on the file backend; a sqlite transaction error on the SQL backend).
        # Discarding the return — the pre-#201 shape — let ``create_ticket``
        # email the admin inbox and the submitter their "we received your
        # ticket" confirmation for a row that never reached disk; the next
        # process restart would then serve a ticket list that didn't include
        # the one the submitter was told was filed. Mirrors the surfaced-
        # failure contract PRs #171 (add_pending_registration) / #172
        # (add_pending_lead_capture) / #175 (delete_user_role) applied to
        # the other write paths that fan out notification side effects after
        # the save.
        return self.storage.save_json_file(self.config.tickets_file, tickets)

    # ---------------------------------------------------------------- query

    def list_tickets(
        self,
        *,
        submitter: str | None = None,
        statuses: Iterable[str] | None = None,
    ) -> list[dict]:
        tickets = self._load()
        # ``is not None`` — not ``if submitter:`` — so an empty-string filter
        # fails closed instead of silently returning every ticket. The
        # ``renter_dashboard`` / ``ticket_list_mine`` call sites pass
        # ``current_user_email()``, which returns ``""`` when the session's
        # stored ``user["email"]`` is a non-string (a legacy / hand-written
        # session that bypassed the OAuth validation). The cached session role
        # would normally be refreshed to "guest" and the ``@renter_required``
        # / ``@login_required`` gates would block the request — but PR #175
        # made ``_refresh_session_role`` keep the cached role on a storage
        # failure, so a transient outage can land such a session on these
        # routes with the cached ``renter`` role intact. The old
        # ``if submitter:`` turned the empty filter into "no filter at all"
        # and showed EVERY ticket in the system to that session — admins',
        # other renters', the lot. Treating ``""`` as a real filter value
        # returns no rows (production tickets always carry a non-empty
        # ``submitted_by``) and keeps the data boundary intact. ``None``
        # (the default) still means "no filter" so the admin list keeps its
        # full view.
        if submitter is not None:
            submitter_lc = submitter.lower()
            # ``_string_field`` guards against a hand-edited row whose
            # ``submitted_by`` is a non-string (e.g. an integer) — the old
            # ``(t.get("submitted_by") or "").lower()`` would AttributeError
            # on ``.lower()`` and 503 the renter dashboard / admin ticket
            # list via the crash handler.
            tickets = [
                t for t in tickets
                if self._string_field(t, "submitted_by").lower() == submitter_lc
            ]
        if statuses:
            status_set = {s for s in statuses if s in ALLOWED_STATUSES}
            if status_set:
                tickets = [t for t in tickets if t.get("status") in status_set]
        # Most recently updated first. Coerce the sort keys through
        # ``_string_field`` so a corrupted row that stored an integer
        # timestamp under ``updated_at`` / ``created_at`` doesn't mix types
        # with the string values on other tickets and raise TypeError
        # ("'<' not supported between 'int' and 'str'") inside ``sort``.
        tickets.sort(
            key=lambda t: self._string_field(t, "updated_at")
            or self._string_field(t, "created_at"),
            reverse=True,
        )
        return tickets

    def get_ticket(self, ticket_id: str) -> dict | None:
        if not ticket_id:
            return None
        for ticket in self._load():
            if ticket.get("id") == ticket_id:
                return ticket
        return None

    def summary(self) -> dict:
        tickets = self._load()
        total = len(tickets)
        open_count = sum(1 for t in tickets if t.get("status") in OPEN_STATUSES)
        urgent_count = sum(
            1 for t in tickets
            if t.get("status") in OPEN_STATUSES and t.get("priority") == "urgent"
        )
        return {"total": total, "open": open_count, "urgent": urgent_count}

    def status_counts(self) -> dict:
        """Return ``{status: count}`` for every ALLOWED_STATUSES bucket.

        Always returns a key per allowed status (zero-filled) so the chart
        on the admin dashboard renders consistent slices regardless of
        whether any tickets currently sit in a given status.
        """
        tickets = self._load()
        counts = {status: 0 for status in ALLOWED_STATUSES}
        for ticket in tickets:
            status = ticket.get("status")
            if status in counts:
                counts[status] += 1
        return counts

    # --------------------------------------------------------------- mutate

    def create_ticket(self, payload: dict, submitter_email: str) -> dict:
        title = single_line(payload.get("title"), MAX_TITLE_LEN)
        description = (payload.get("description") or "").strip()[:MAX_DESCRIPTION_LEN]
        if not title or not description:
            raise ValueError("Title and description are required.")

        category = (payload.get("category") or "other").strip().lower()
        if category not in ALLOWED_CATEGORIES:
            category = "other"

        priority = (payload.get("priority") or "normal").strip().lower()
        if priority not in ALLOWED_PRIORITIES:
            priority = "normal"

        submitter_name = single_line(payload.get("submitter_name"), MAX_NAME_LEN)
        contact = single_line(payload.get("contact"), MAX_CONTACT_LEN)
        # The property picker is optional and the POST is unauthenticated, so
        # ``property_id`` is attacker-controlled. Only keep it when it has the
        # same shape as a real upstream id (``is_valid_property_id``); anything
        # else — markup, CR/LF, a >64-char string the old ``[:64]`` slice
        # silently truncated into a *different* id — is dropped and the ticket
        # is stored as "property not specified" rather than pinned to a junk
        # id. The name is dropped with it: it was looked up by that id, so it
        # can't describe a property we refused to record.
        raw_property_id = payload.get("property_id")
        raw_property_id = raw_property_id.strip() if isinstance(raw_property_id, str) else ""
        if raw_property_id and is_valid_property_id(raw_property_id):
            property_id = raw_property_id
            raw_name = payload.get("property_name")
            property_name = (raw_name if isinstance(raw_name, str) else "").strip()[:MAX_NAME_LEN]
        else:
            property_id = ""
            property_name = ""
        # Opt-in to email updates. Default to True when the submitter has an
        # email we can actually reach; otherwise default to False.
        email_updates = bool(payload.get("email_updates")) if "email_updates" in payload else bool(submitter_email)

        now = _now_iso()
        ticket = {
            "id": uuid.uuid4().hex,
            "created_at": now,
            "updated_at": now,
            "submitted_by": (submitter_email or "").strip().lower()[:254],
            "submitter_name": submitter_name,
            "contact": contact,
            "property_id": property_id,
            "property_name": property_name,
            "category": category,
            "priority": priority,
            "title": title,
            "description": description,
            "status": "open",
            "assigned_to": "",
            "email_updates": email_updates,
            "notes": [],
        }

        # Hold the storage lock across load+append+save so a second
        # ``create_ticket`` racing this one cannot load the same pre-append
        # list, then save back over our just-saved row — a plain load/save
        # pair on the file backend silently loses one ticket per collision.
        #
        # Surface a failed save as a ValueError BEFORE firing the admin /
        # submitter notification emails. ``_save`` now returns False on a
        # silent write failure (ENOSPC / EACCES / fsync error on the file
        # backend; a transaction error on the SQL backend); without this
        # check the function would still return ``ticket`` and the caller
        # would email the submitter "we received your repair ticket" with a
        # reference id that nobody can ever look up — the same lie the
        # ``save_json_file`` bool contract (PR #201) was added to eliminate
        # at the storage boundary. ``ticket_new_submit`` already catches
        # ValueError and re-renders the form with the error, so a disk-full
        # event now tells the user to retry instead of pretending it worked.
        with self.storage.atomic():
            tickets = self._load()
            tickets.append(ticket)
            if not self._save(tickets):
                raise ValueError(
                    "Could not save your ticket right now. Please try again."
                )

        # Notify the internal admin inbox. Dispatched off the request thread
        # so a slow/unreachable SMTP relay can't stall the caller for up to
        # ``SMTP_TIMEOUT_SECONDS`` (30s) — matching how the JIRA mirror
        # already runs in a daemon thread below.
        self._enqueue_email(
            f"New Repair Ticket: {title}",
            (
                f"Ticket ID: {ticket['id']}\n"
                f"Submitted by: {submitter_name or submitter_email or 'anonymous'}\n"
                f"Contact: {contact or '(none)'}\n"
                f"Property: {property_name or '(not specified)'}\n"
                f"Category: {category}\n"
                f"Priority: {priority}\n\n"
                f"{description}"
            ),
        )

        # Confirmation email to the renter so they know we got it.
        self._maybe_email_submitter(
            ticket,
            subject=f"We received your repair ticket: {title}",
            body=(
                f"Hi {submitter_name or 'there'},\n\n"
                f"Thanks for reporting this — we've received your repair ticket.\n\n"
                f"Reference: {ticket['id'][:8]}\n"
                f"Severity: {priority}\n"
                f"Category: {category}\n"
                f"{('Property: ' + property_name) if property_name else ''}\n\n"
                f"What you submitted:\n{description}\n\n"
                f"You'll get email updates as the ticket progresses. "
                f"You can turn those off anytime from the ticket page."
            ),
        )

        try:
            self.notifications.log_site_change(
                submitter_email or "anonymous",
                "ticket_created",
                {"ticket_id": ticket["id"], "priority": priority, "category": category},
            )
        except Exception:
            pass

        # Fire JIRA mirror creation off the request thread. JIRA being down
        # (timeouts, 5xx, auth errors) MUST NOT block ticket creation —
        # ``_enqueue_jira_create`` returns immediately.
        if self.jira is not None:
            self._enqueue_jira_create(ticket["id"])

        return ticket

    # ------------------------------------------------------- email dispatch

    def _enqueue_email(self, subject: str, body: str, to: str | None = None) -> None:
        """Send an email off the request thread.

        SMTP has a 30 s socket timeout, so a slow Gmail relay could otherwise
        stall the caller by that much per send — a ticket-creation request
        that fires an internal notice plus a submitter confirmation could
        block for up to a minute. All email sends from this service are
        fire-and-forget (callers don't rely on the return value; delivery
        failures are already logged inside ``NotificationService.send_email``),
        so dispatching from a daemon thread preserves semantics while
        removing the latency from the request path.

        Honours ``DISABLE_BACKGROUND_THREADS=1`` so test runs stay
        synchronous and can assert against mocked ``send_email`` calls.
        """
        if os.getenv("DISABLE_BACKGROUND_THREADS") == "1":
            try:
                self.notifications.send_email(subject, body, to=to)
            except Exception as exc:
                self.logger.warning("Inline email send failed for %r: %s", subject, exc)
            return

        def _worker() -> None:
            try:
                self.notifications.send_email(subject, body, to=to)
            except Exception as exc:
                self.logger.warning("Background email send failed for %r: %s", subject, exc)

        # Catch a failure of the thread bootstrap itself — realistic cases:
        # ``RuntimeError: can't start new thread`` at the OS thread limit
        # under sustained load, ``MemoryError`` allocating the stack. The
        # worker body's own try/except never runs in that case because the
        # worker never starts, so a raise here would propagate straight
        # through the callers — ``create_ticket`` (admin inbox notification,
        # fired AFTER the ticket is already persisted) and ``add_note``
        # (renter-reply heads-up to staff, fired AFTER the note is already
        # persisted) — 503'ing the request via the global crash handler
        # even though the submission IS on disk and visible on the next
        # page load. Mirrors the catch-and-log shape PR #221 established
        # for ``NotificationService.send_email_async`` and PR #220 for
        # ``trigger_background_refresh``. The lost email send is strictly
        # better than the misleading 503 — the failure is logged for
        # triage, and the request thread is the only place that can catch
        # a bootstrap failure.
        try:
            threading.Thread(
                target=_worker,
                name="ticket-email",
                daemon=True,
            ).start()
        except Exception as exc:
            self.logger.warning(
                "Could not dispatch ticket email worker for %r: %s", subject, exc
            )

    # --------------------------------------------------------------- JIRA

    def _enqueue_jira_create(self, ticket_id: str) -> None:
        """Create a JIRA mirror in a daemon thread with bounded retries.

        Honours the same DISABLE_BACKGROUND_THREADS env hatch the rest of
        the app uses so test runs stay synchronous and predictable.
        """
        if os.getenv("DISABLE_BACKGROUND_THREADS") == "1":
            # Run inline so tests can assert against jira_key directly. Still
            # wrapped in try/except so a failing JIRA never raises into the
            # caller (matching production semantics).
            try:
                self._attempt_jira_create_once(ticket_id)
            except Exception as exc:
                self.logger.warning("Inline JIRA create failed for %s: %s", ticket_id, exc)
            return

        # Catch a failure of the thread bootstrap itself — realistic cases:
        # ``RuntimeError: can't start new thread`` at the OS thread limit
        # under sustained load, ``MemoryError`` allocating the stack. The
        # retry-loop's own try/except never runs in that case because the
        # worker never starts, so a raise here would propagate straight
        # through ``create_ticket`` AFTER the local ticket is already
        # persisted — 503'ing ticket submission for the renter even though
        # the ticket IS on disk, and (per the module's own contract above)
        # "JIRA being down MUST NOT block ticket creation". Mirrors the
        # catch-and-log shape PR #221 established for
        # ``NotificationService.send_email_async`` and PR #220 for
        # ``trigger_background_refresh``. The lost mirror attempt is
        # strictly better than the misleading 503 — the failure is logged
        # for triage, and the ticket is still visible in the admin UI so
        # staff can re-trigger the mirror later.
        try:
            thread = threading.Thread(
                target=self._jira_create_with_retries,
                args=(ticket_id,),
                name=f"jira-create-{ticket_id[:8]}",
                daemon=True,
            )
            thread.start()
        except Exception as exc:
            self.logger.warning(
                "Could not dispatch JIRA create worker for %s: %s", ticket_id, exc
            )

    def _jira_create_with_retries(self, ticket_id: str) -> None:
        last_exc: Exception | None = None
        # ``len(backoffs) + 1`` attempts so every entry in ``_jira_backoffs``
        # is actually used as a wait between attempts (0 waits precede the
        # first attempt; the i-th backoff precedes the (i+1)-th retry). The
        # pre-fix loop iterated the tuple directly, which capped the retry
        # window at 1+4=5s and left the final 16s backoff unreachable.
        total_attempts = len(self._jira_backoffs) + 1
        for attempt in range(1, total_attempts + 1):
            try:
                key = self._attempt_jira_create_once(ticket_id)
                if key:
                    return  # success path; nothing more to do
                # is_configured() returned False -> no point retrying.
                return
            except Exception as exc:
                last_exc = exc
                self.logger.warning(
                    "JIRA create attempt %d/%d failed for %s: %s",
                    attempt, total_attempts, ticket_id, exc,
                )
                if attempt <= len(self._jira_backoffs):
                    time.sleep(self._jira_backoffs[attempt - 1])
        self.logger.error(
            "Giving up creating JIRA mirror for %s after %d attempts: %s",
            ticket_id, total_attempts, last_exc,
        )

    def _attempt_jira_create_once(self, ticket_id: str) -> str | None:
        """One JIRA create attempt. Persists ``jira_key`` on success."""
        ticket = self.get_ticket(ticket_id)
        if not ticket:
            return None
        key = self.jira.create_issue(ticket)
        if not key:
            return None
        # Persist the JIRA key onto the ticket so the admin UI can deep-link
        # and the webhook can map JIRA events back to the local ticket.
        saved = False
        with self.storage.atomic():
            tickets = self._load()
            for stored in tickets:
                if stored.get("id") == ticket_id:
                    stored["jira_key"] = key
                    stored["updated_at"] = _now_iso()
                    saved = self._save(tickets)
                    break
        if not saved:
            # The JIRA mirror already exists externally. A silent ``_save``
            # drop (ENOSPC / EACCES / fsync error on the file backend; a
            # transaction error on the SQL backend — now surfaced by the
            # ``save_json_file`` bool contract from PR #201) must NOT
            # propagate as an exception: ``_jira_create_with_retries`` would
            # catch it and call ``self.jira.create_issue`` again, creating a
            # duplicate mirror on the JIRA side on every subsequent attempt.
            # Instead, log the orphan loudly so operators can repair the
            # jira_key mapping by hand. Without the mapping,
            # ``find_by_jira_key`` can't route inbound JIRA webhooks back to
            # the local ticket and a later ``_enqueue_jira_create`` on the
            # same ticket (admin re-trigger / restart) would silently create
            # a second JIRA issue. Returning ``key`` keeps the retry loop
            # from firing another ``create_issue`` for this call.
            self.logger.error(
                "JIRA mirror %s created for ticket %s but jira_key persistence "
                "failed; manual repair required to restore webhook mapping",
                key, ticket_id,
            )
        return key

    def find_by_jira_key(self, jira_key: str) -> dict | None:
        if not jira_key:
            return None
        for ticket in self._load():
            if ticket.get("jira_key") == jira_key:
                return ticket
        return None

    def set_email_updates(self, ticket_id: str, enabled: bool, actor_email: str) -> dict | None:
        # Skip the write and change-log entry when the value already matches.
        # A no-op POST otherwise bumps ``updated_at`` (jumping the ticket to
        # the top of the "recently updated" list for nothing) and appends a
        # spurious ``ticket_email_updates_toggled`` row that inflates the
        # site-change history with noise a reviewer has to skip past.
        # Same shape ``update_ticket`` already uses: only persist when
        # something actually changed.
        target: dict | None = None
        changed = False
        with self.storage.atomic():
            tickets = self._load()
            for ticket in tickets:
                if ticket.get("id") != ticket_id:
                    continue
                target = ticket
                new_value = bool(enabled)
                if ticket.get("email_updates") != new_value:
                    ticket["email_updates"] = new_value
                    ticket["updated_at"] = _now_iso()
                    # Surface a failed save as a ValueError BEFORE emitting the
                    # ``ticket_email_updates_toggled`` change-log entry. ``_save``
                    # returns False on a silent write failure (ENOSPC / EACCES /
                    # fsync error on the file backend; a transaction error on
                    # the SQL backend); the pre-fix shape discarded that bool
                    # and let the audit log record a toggle that never reached
                    # disk. On the next request ``_load`` would read the pre-
                    # toggle value back from disk, so the renter's "email
                    # updates" preference silently reverted while
                    # ``site_changes.log`` claimed it had flipped — the exact
                    # lie the ``save_json_file`` bool contract (PR #201) was
                    # added to prevent. ``ticket_toggle_email`` already catches
                    # ValueError (via the added guard there) and silently
                    # redirects back to the detail page, where the still-
                    # unchanged toggle is immediately visible. Mirrors the
                    # surfaced-failure contract PRs #202 (``create_ticket``),
                    # #204 (``add_photo``), #207 (``add_note``), and #208
                    # (``update_ticket``) applied to the sibling write paths
                    # on this service.
                    if not self._save(tickets):
                        raise ValueError(
                            "Could not save email-updates preference right now. "
                            "Please try again."
                        )
                    changed = True
                break
        if target is None:
            return None
        if changed:
            try:
                self.notifications.log_site_change(
                    actor_email or "unknown",
                    "ticket_email_updates_toggled",
                    {"ticket_id": ticket_id, "enabled": bool(enabled)},
                )
            except Exception:
                pass
        return target

    # Send the email when ``email_updates`` is on AND we actually have a
    # reachable submitter address. The NotificationService itself will no-op
    # gracefully when no password is configured, so this is safe in tests.
    def _maybe_email_submitter(self, ticket: dict, *, subject: str, body: str) -> None:
        if not ticket.get("email_updates"):
            return
        # ``_string_field`` avoids ``.strip()`` on a non-string that a
        # corrupted / hand-edited tickets row could put under
        # ``submitted_by`` — the old ``(ticket.get("submitted_by") or "")``
        # returned the raw value when it was a non-falsy non-string (e.g.
        # an integer), then ``.strip()`` raised AttributeError inside a
        # code path called from ``create_ticket`` / ``update_ticket`` /
        # ``add_note`` and 503'd the enclosing route via the crash handler.
        recipient = self._string_field(ticket, "submitted_by").strip()
        if not is_valid_email(recipient):
            return
        # Fire-and-forget: dispatched off the request thread so a slow SMTP
        # relay can't stall the caller. See ``_enqueue_email``.
        self._enqueue_email(subject, body, to=recipient)

    def update_ticket(
        self,
        ticket_id: str,
        updates: dict,
        actor_email: str,
    ) -> dict | None:
        # Hold the storage lock only across load+modify+save. Side-effect
        # notifications (email + change log) run outside the lock so a slow
        # SMTP send can't stall other ticket operations.
        target: dict | None = None
        changed: dict = {}
        with self.storage.atomic():
            tickets = self._load()
            for ticket in tickets:
                if ticket.get("id") != ticket_id:
                    continue
                target = ticket

                if "status" in updates:
                    status = (updates.get("status") or "").strip().lower()
                    if status in ALLOWED_STATUSES and status != ticket.get("status"):
                        ticket["status"] = status
                        changed["status"] = status

                if "priority" in updates:
                    priority = (updates.get("priority") or "").strip().lower()
                    if priority in ALLOWED_PRIORITIES and priority != ticket.get("priority"):
                        ticket["priority"] = priority
                        changed["priority"] = priority

                if "assigned_to" in updates:
                    # ``single_line`` like every other single-line ticket
                    # field (title, submitter_name, contact — PR #249). The
                    # assignee is interpolated into the line-oriented
                    # "Assigned to: ..." update email sent to the renter, so
                    # an embedded CR/LF (a value pasted from a spreadsheet
                    # cell or a hand-rolled POST) would otherwise forge extra
                    # "Status: ..." -looking lines in that email. Non-strings
                    # collapse to "" (unassigned) instead of AttributeError-ing
                    # on ``.strip()`` for a non-form caller.
                    assignee = single_line(updates.get("assigned_to"), 254).lower()
                    if assignee != ticket.get("assigned_to"):
                        ticket["assigned_to"] = assignee
                        changed["assigned_to"] = assignee

                if changed:
                    ticket["updated_at"] = _now_iso()
                    # Surface a failed save as a ValueError BEFORE firing the
                    # submitter heads-up email + change-log entry. ``_save``
                    # returns False on a silent write failure (ENOSPC / EACCES
                    # / fsync error on the file backend; a transaction error
                    # on the SQL backend); the pre-fix shape discarded that
                    # bool and let the enclosing route redirect, email the
                    # submitter "Status: resolved" for a status change the
                    # next process restart would serve the ticket without,
                    # and append a ``ticket_updated`` row to the change log
                    # describing a mutation that never happened. Mirrors the
                    # surfaced-failure contract PRs #202 (``create_ticket``),
                    # #204 (``add_photo``), and #207 (``add_note``) applied
                    # to the sibling write paths on this service.
                    if not self._save(tickets):
                        raise ValueError(
                            "Could not save ticket update right now. Please try again."
                        )
                break

        if target is None:
            return None
        if not changed:
            return target

        # Email the submitter a summary of what changed.
        ticket = target
        friendly_bits = []
        if "status" in changed:
            friendly_bits.append(f"Status: {changed['status'].replace('_', ' ')}")
        if "priority" in changed:
            friendly_bits.append(f"Severity: {changed['priority']}")
        if "assigned_to" in changed:
            friendly_bits.append(
                f"Assigned to: {changed['assigned_to'] or '(unassigned)'}"
            )
        self._maybe_email_submitter(
            ticket,
            subject=f"Repair ticket update: {ticket.get('title', '')}",
            body=(
                f"Hi {ticket.get('submitter_name') or 'there'},\n\n"
                f"There's an update on your repair ticket (reference {ticket_id[:8]}):\n\n"
                + "\n".join(friendly_bits)
                + "\n\nYou can view the full ticket in the Somewheria portal."
            ),
        )

        try:
            self.notifications.log_site_change(
                actor_email or "unknown",
                "ticket_updated",
                {"ticket_id": ticket_id, **changed},
            )
        except Exception:
            pass
        return ticket

    def add_photo(self, ticket_id: str, uploaded_file, actor_email: str) -> dict | None:
        """Validate ``uploaded_file`` (same checks as listing-photo uploads:
        size cap, allowed extension, decompression-bomb dimensions) and write
        it under ``static/uploads/tickets/<ticket_id>/<random>.<ext>``.

        Raises UploadValidationError on any validation failure (caller maps
        to a user-facing message). Returns the updated ticket on success or
        None when the ticket id doesn't exist.
        """
        if not uploaded_file or not getattr(uploaded_file, "filename", ""):
            raise UploadValidationError("No file selected.")

        original_name = uploaded_file.filename
        if "." not in original_name:
            raise UploadValidationError("Unsupported file name.")
        ext = original_name.rsplit(".", 1)[1].lower()
        if ext not in ALLOWED_IMAGE_EXTENSIONS:
            raise UploadValidationError("Unsupported image type.")

        raw = uploaded_file.stream.read(MAX_IMAGE_BYTES + 1)
        if not raw:
            raise UploadValidationError("Empty upload.")
        if len(raw) > MAX_IMAGE_BYTES:
            raise UploadValidationError("Image exceeds maximum allowed size.")
        try:
            with Image.open(BytesIO(raw)) as probe:
                _ensure_safe_image_dimensions(probe)
                probe.verify()
        except UploadValidationError:
            raise
        except Exception as exc:
            raise UploadValidationError("File is not a valid image.") from exc
        # Strip EXIF/GPS and other metadata before anything touches disk —
        # see ``_reencode_ticket_photo``.
        raw = _reencode_ticket_photo(raw, ext)

        # Hold the storage lock across the load → limit check → binary
        # save → tickets save sequence so two concurrent uploads to the
        # same ticket cannot both pass the MAX_TICKET_PHOTOS check on a
        # stale count, nor race each other's tickets.json save (which on
        # the file backend silently drops one upload's metadata).
        relative_url: str | None = None
        target_snapshot: dict | None = None
        with self.storage.atomic():
            tickets = self._load()
            target = None
            for ticket in tickets:
                if ticket.get("id") == ticket_id:
                    target = ticket
                    break
            if target is None:
                return None

            existing_photos = target.get("photos") or []
            if not isinstance(existing_photos, list):
                existing_photos = []
            if len(existing_photos) >= MAX_TICKET_PHOTOS:
                raise UploadValidationError(
                    f"Each ticket is limited to {MAX_TICKET_PHOTOS} photos."
                )

            # ticket_id is a uuid4 hex string from create_ticket(); guard anyway
            # so a hand-edited tickets.json can't smuggle path separators.
            safe_ticket_id = "".join(c for c in ticket_id if c.isalnum())[:64]
            if not safe_ticket_id:
                raise UploadValidationError("Invalid ticket id.")

            ticket_dir = (self.config.ticket_upload_dir / safe_ticket_id).resolve()
            upload_root = self.config.ticket_upload_dir.resolve()
            try:
                ticket_dir.relative_to(upload_root)
            except ValueError as exc:
                raise UploadValidationError("Invalid destination path.") from exc

            new_filename = f"{secrets.token_hex(8)}.{ext}"
            save_path = (ticket_dir / new_filename).resolve()
            try:
                save_path.relative_to(upload_root)
            except ValueError as exc:
                raise UploadValidationError("Invalid destination path.") from exc

            ok = self.storage.save_binary_file(save_path, raw)
            if not ok:
                raise UploadValidationError("Failed to save photo.")

            # Persist a relative URL so templates can render it as <img src=...>.
            relative_url = f"/static/uploads/tickets/{safe_ticket_id}/{new_filename}"
            existing_photos.append({"url": relative_url, "uploaded_at": _now_iso()})
            target["photos"] = existing_photos
            target["updated_at"] = _now_iso()
            # ``_save`` returns False on a silent write failure (ENOSPC /
            # EACCES / fsync error on the file backend; a sqlite transaction
            # error on the SQL backend) — it does NOT raise, because
            # ``save_json_file`` catches every exception internally and
            # returns a bool (PR #201). The pre-#202 shape here wrapped the
            # call in ``try/except Exception`` and treated the except branch
            # as the failure path, which meant a real disk-full event ran
            # straight through: the photo stayed on disk under
            # ``static/uploads/tickets/<id>/``, the route rendered the ticket
            # detail page with the photo thumbnail, and on the next process
            # restart ``tickets.json`` didn't carry the row's updated
            # ``photos`` list — the exact silent-save lie PRs #202 / #203
            # closed on sibling write paths. Mirror #202's shape here: check
            # the bool, clean up the orphaned image so repeated save failures
            # don't grow the upload dir unboundedly, and surface a visible
            # upload error that ``ticket_new_submit`` already renders back
            # to the user.
            if not self._save(tickets):
                try:
                    self.storage.delete_file(save_path)
                except Exception:
                    self.logger.warning(
                        "Failed to clean up orphaned ticket photo %s", save_path
                    )
                self.logger.error(
                    "Failed to persist ticket photo update for ticket %s", ticket_id
                )
                raise UploadValidationError("Failed to record photo on ticket.")
            target_snapshot = target

        try:
            self.notifications.log_site_change(
                (actor_email or "unknown").lower(),
                "ticket_photo_added",
                {"ticket_id": ticket_id, "url": relative_url},
            )
        except Exception:
            pass
        return target_snapshot

    def add_note(self, ticket_id: str, text: str, actor_email: str) -> dict | None:
        text = (text or "").strip()[:MAX_NOTE_LEN]
        if not text:
            raise ValueError("Note cannot be empty.")
        # Hold the lock across load+append+save so two concurrent notes on
        # the same ticket can't both load the pre-append note list and
        # then race each other's saves, dropping one of the notes.
        target: dict | None = None
        actor = (actor_email or "unknown").lower()
        with self.storage.atomic():
            tickets = self._load()
            for ticket in tickets:
                if ticket.get("id") != ticket_id:
                    continue
                # ``setdefault`` returns the stored value when the key
                # exists — so a corrupted / hand-edited row that put a
                # non-list under ``notes`` (a string, an int, ``null``)
                # would surface here and ``.append`` on that non-list
                # would raise AttributeError, 503'ing the ticket-note
                # POST via the crash handler. Reset to an empty list
                # before appending; the same isinstance(list) shape the
                # ``add_photo`` path already applies to ``photos``.
                notes = ticket.get("notes")
                if not isinstance(notes, list):
                    notes = []
                    ticket["notes"] = notes
                notes.append({
                    "at": _now_iso(),
                    "by": actor,
                    "text": text,
                })
                ticket["updated_at"] = _now_iso()
                # Surface a failed save as a ValueError BEFORE firing the
                # heads-up notification email + change-log entry. ``_save``
                # returns False on a silent write failure (ENOSPC / EACCES /
                # fsync error on the file backend; a transaction error on
                # the SQL backend); the pre-fix shape discarded that bool
                # and let the enclosing route redirect, email the submitter
                # "a new note has been added to your ticket" (or notify the
                # internal inbox of a renter reply), and append a
                # ``ticket_note_added`` row to the change log — all for a
                # note the next process restart would serve a ticket
                # without. ``ticket_add_note`` already catches ValueError
                # (today for empty notes) and silently redirects to the
                # detail page, where the missing note is immediately
                # visible — a soft failure, strictly better than the pre-
                # fix lie. Mirrors the surfaced-failure contract PRs #202
                # (``create_ticket``) and #204 (``add_photo``) applied to
                # the sibling write paths on this service.
                if not self._save(tickets):
                    raise ValueError(
                        "Could not save your note right now. Please try again."
                    )
                target = ticket
                break
        if target is None:
            return None

        ticket = target
        # ``_string_field`` guards against a non-string ``submitted_by`` a
        # hand-edited row could carry; the old ``.lower()`` on the raw value
        # would AttributeError and 503 the note-add POST via the crash
        # handler.
        submitter = self._string_field(ticket, "submitted_by").lower()
        if actor != submitter:
            # Note from someone other than the submitter (typically admin);
            # send a heads-up email if the submitter opted in.
            self._maybe_email_submitter(
                ticket,
                subject=f"New note on your repair ticket: {ticket.get('title', '')}",
                body=(
                    f"Hi {ticket.get('submitter_name') or 'there'},\n\n"
                    f"{actor} added a note to your repair ticket (reference {ticket_id[:8]}):\n\n"
                    f"{text}\n\n"
                    f"Reply from the ticket page in the Somewheria portal."
                ),
            )
        else:
            # Note from the submitter — notify the internal inbox so staff
            # see a renter reply even if they're not watching the dashboard.
            # Dispatched off the request thread; see ``_enqueue_email``.
            self._enqueue_email(
                f"Renter note on ticket: {ticket.get('title', '')}",
                (
                    f"Ticket: {ticket_id[:8]}\n"
                    f"From: {ticket.get('submitter_name') or submitter or 'renter'}\n\n"
                    f"{text}"
                ),
            )

        try:
            self.notifications.log_site_change(
                actor,
                "ticket_note_added",
                {"ticket_id": ticket_id},
            )
        except Exception:
            pass
        return ticket
