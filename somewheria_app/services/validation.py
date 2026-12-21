"""Lightweight input validators shared across services and routes.

Kept deliberately small: just the rules we want to enforce at the
public boundary (registration form, lead capture, ticket email
recipients). Anything more involved should live with the service it
belongs to.
"""

from __future__ import annotations

import re


# Practical email regex. Not the full RFC 5321 grammar — that's both
# too permissive (allows quoted-strings and IP literals nobody actually
# uses) and surprisingly hard to express — but covers the everyday
# "local@domain.tld" shape we want to accept and rejects the obvious
# junk the previous "@ in value" check let through ("@", "a@", "@b",
# "a@b", "a b@c.com"). RFC 5321 caps the total length at 254 bytes.
#
# The local part is modeled as an RFC 5322 dot-atom: one or more atoms
# separated by single dots. Writing it as a single ``[...]+`` class
# (as an earlier revision did) silently accepted a leading dot
# (``.alice@…``), a trailing dot (``alice.@…``), and consecutive dots
# (``a..b@…``) — all forbidden by the standard and rejected by real
# SMTP servers, and worse a case-preserving mismatch: an admin approves
# ``.alice@example.com`` from the pending list, but a Google login for
# that account returns ``alice@example.com``, so the freshly-approved
# role key never matches the login and the user can never sign in.
_EMAIL_REGEX = re.compile(
    r"^[A-Za-z0-9!#$%&'*+\-/=?^_`{|}~]+"
    r"(?:\.[A-Za-z0-9!#$%&'*+\-/=?^_`{|}~]+)*"
    r"@"
    r"[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)+$"
)


def is_valid_email(value) -> bool:
    """Return True when ``value`` is a plausible deliverable email address.

    Rejects non-strings, anything outside the RFC 5321 length bounds,
    values containing whitespace, and values that don't fit the
    standard ``local@domain.tld`` shape. The previous check (just
    ``"@" in value``) accepted ``"@"`` and ``"a@b"`` — exactly the
    sort of junk that pollutes the lead-capture and pending-registration
    JSON files and triggers wasted SMTP attempts.
    """
    if not isinstance(value, str):
        return False
    if len(value) < 3 or len(value) > 254:
        return False
    # Enforce the RFC 5321 local-part length cap (64 chars) too: the
    # 254-byte total-length gate above lets a >64-char local part slip
    # through as long as the domain is short enough, but every real SMTP
    # relay rejects anything past that limit. Accepting such an address
    # here just means an admin approves it, the Google login can never
    # match it, and every outbound send fails at the relay with a
    # ``501 too long``. ``rpartition`` handles a "no @" input safely
    # (returns ``("", "", value)``) so the empty-local check catches it
    # before the length check runs. (RFC also caps the domain at 253
    # chars, but with a required local part ≥ 1 and total ≤ 254 that's
    # already implied by the total-length check above — no separate
    # domain-length guard needed here.)
    local, _, _ = value.rpartition("@")
    if not local or len(local) > 64:
        return False
    # ``fullmatch`` — not ``match`` — because Python's ``$`` anchor matches
    # just before a trailing newline at the end of the string even without
    # the ``MULTILINE`` flag, so ``_EMAIL_REGEX.match("alice@example.com\n")``
    # happily returns a Match object and the function wrongly reports the
    # value as valid. Every current caller ``.strip()``s before calling, so
    # the bypass is latent today, but the function is documented to reject
    # "values containing whitespace" and a future call site that forgets
    # the strip could smuggle a CR/LF through to anywhere the "address"
    # eventually becomes a mail header value — a textbook CRLF-injection
    # vector into ``EmailMessage``'s ``To:`` field. ``fullmatch`` requires
    # the entire string to be consumed by the pattern, and the character
    # classes above do not include CR, LF, or any other whitespace, so a
    # trailing newline (or any other dangling byte) now fails closed.
    return _EMAIL_REGEX.fullmatch(value) is not None


def single_line(value, max_len: int) -> str:
    """Collapse ``value`` to one line of plain text, at most ``max_len`` chars.

    For fields that are single-line by design (names, contact info, titles)
    but arrive from unauthenticated POSTs. A browser ``<input type="text">``
    never submits a newline, but a hand-rolled request can, and these values
    are interpolated into line-oriented ``Key: value`` admin email bodies
    (``Requested by: {name}\\nContact info: ...``). A name like
    ``"Bob\\nContact info: attacker@example.com"`` would otherwise forge an
    extra header-looking line in the admin's notification, and a ticket
    title carrying a newline is rejected outright by JIRA's ``summary``
    field. ``str.split()`` with no argument splits on every Unicode
    whitespace run — CR, LF, tab, VT, FF, NEL, U+2028/U+2029 — so joining
    on a single space flattens all of them. Non-strings become ``""`` so
    callers' required-field checks reject them cleanly.

    Truncation happens after collapsing so a padded value can't be cut down
    to only whitespace, and the result is re-stripped in case the cut lands
    just after a space.
    """
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:max_len].rstrip()
