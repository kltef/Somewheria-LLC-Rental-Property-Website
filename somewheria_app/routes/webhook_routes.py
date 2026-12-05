"""Inbound webhook endpoints — Phase 3 §6.

Currently exposes one route, ``POST /webhooks/jira``, which JIRA's
automation rules call when an issue transitions. We update the local
ticket's status to mirror the change.

These endpoints are intentionally CSRF-exempt (they're authenticated by
a shared secret in a header, not by session+token). The exemption is
declared in ``services.security.CSRF_EXEMPT_ENDPOINTS``.
"""

from __future__ import annotations

import secrets

from flask import jsonify, request

from ..services.console import get_console_logger
from ..services.registry import get_services
from ..services.security import rate_limit


_logger = get_console_logger("webhooks")


def _extract_jira_status(payload: dict) -> str:
    """Pull the new status name out of a JIRA webhook payload.

    JIRA emits several shapes; the two we care about:
      * issue_updated/transitioned: ``issue.fields.status.name``
      * automation/manual: top-level ``status`` for testability

    ``isinstance(..., str)`` on the nested ``name`` value — not ``str(...)``
    coercion — matches the top-level fallback's contract. A hand-crafted
    (or replay-corrupted) payload that stores a dict/list/number under
    ``status.name`` would otherwise be coerced to a Python repr string
    (``"{'foo': 'bar'}"``), which flows into ``map_jira_status`` as a
    never-matching junk string and into the webhook's response as
    ``ignored_status``. Returning ``""`` instead lets the webhook fall
    through to the same "ignored" path without echoing the garbage back.
    """
    if not isinstance(payload, dict):
        return ""
    issue = payload.get("issue") or {}
    fields = (issue.get("fields") or {}) if isinstance(issue, dict) else {}
    status = (fields.get("status") or {}) if isinstance(fields, dict) else {}
    if isinstance(status, dict):
        name = status.get("name")
        if isinstance(name, str) and name:
            return name
    # Fallback for hand-rolled / test payloads.
    if isinstance(payload.get("status"), str):
        return payload["status"]
    return ""


def _extract_jira_key(payload: dict) -> str:
    """Pull the issue key out of a JIRA webhook payload.

    See ``_extract_jira_status``: the nested ``issue.key`` path is
    isinstance-checked so a non-string value (dict/list/number from a
    malformed payload) can't be ``str(...)``-coerced into a junk key that
    ``find_by_jira_key``'s linear scan would then miss with a misleading
    404 whose ``jira_key`` echoes the Python repr back to the caller.
    """
    if not isinstance(payload, dict):
        return ""
    issue = payload.get("issue") or {}
    if isinstance(issue, dict):
        key = issue.get("key")
        if isinstance(key, str) and key:
            return key
    if isinstance(payload.get("key"), str):
        return payload["key"]
    return ""


# Per-IP rate limit on the unauthenticated-by-session webhook endpoint.
# The shared-secret check still fails closed on a wrong header, but each
# miss parses up to MAX_CONTENT_LENGTH (16 MB) of JSON and writes a
# WARNING log line — so a flood of secret-less POSTs from one source
# turns into real CPU + disk pressure. Every other public POST
# (``/for-rent-refresh.json``, ``/register``, ``/lead-capture``, ticket
# submission) is wrapped the same way; this endpoint was the one gap.
# 30/60 comfortably fits any realistic Atlassian retry burst for a single
# subscription — JIRA sends one webhook per issue transition, and even a
# runaway automation rule stays well under that cadence.
@rate_limit(limit=30, window_seconds=60, methods=("POST",))
def jira_webhook():
    services = get_services()
    expected = (services.config.jira_webhook_secret or "").strip()
    submitted = (request.headers.get("X-JIRA-Webhook-Secret") or "").strip()

    # 401 covers both "we never configured a secret" and "wrong secret".
    # We never want this endpoint to be open if the operator forgot to set
    # JIRA_WEBHOOK_SECRET — fail closed.
    #
    # Compare as bytes, not strings: ``secrets.compare_digest`` raises
    # ``TypeError: comparing strings with non-ASCII characters is not
    # supported`` when either operand contains a non-ASCII codepoint. The
    # ``submitted`` header value is attacker-controlled on this endpoint
    # (the whole point of the secret check is to gate an unauthenticated
    # external caller), and any client that sets ``X-JIRA-Webhook-Secret``
    # to a Latin-1 / UTF-8 byte (whether by mistake or by probing) would
    # otherwise raise ``TypeError`` here, propagate up through
    # ``jira_webhook`` into the global crash handler's empty 503 — same
    # "fail open from a fail-closed path" we closed in
    # ``services.security._csrf_before_request``. ``.encode("utf-8")``
    # lossless-roundtrips every Python string to ``bytes`` and
    # ``compare_digest`` on bytes-like objects has no ASCII restriction,
    # so the same submitted value now falls through to the intended
    # 401 "unauthorized" response.
    if (
        not expected
        or not submitted
        or not secrets.compare_digest(expected.encode("utf-8"), submitted.encode("utf-8"))
    ):
        _logger.warning("Rejected JIRA webhook: bad or missing secret")
        return jsonify({"error": "unauthorized"}), 401

    payload = request.get_json(silent=True) or {}
    jira_key = _extract_jira_key(payload)
    jira_status = _extract_jira_status(payload)
    if not jira_key:
        return jsonify({"error": "missing issue key"}), 400

    ticket = services.tickets.find_by_jira_key(jira_key)
    if not ticket:
        return jsonify({"error": "ticket not found", "jira_key": jira_key}), 404

    updated = services.jira.transition_local_ticket(
        services.tickets, ticket["id"], jira_status, actor_email="jira-webhook"
    )
    if updated is None:
        # Status didn't map to anything we track; ack so JIRA doesn't retry.
        return jsonify({"ok": True, "ignored_status": jira_status}), 200
    return jsonify({"ok": True, "ticket_id": ticket["id"], "status": updated.get("status")}), 200


def register_webhook_routes(app) -> None:
    app.add_url_rule(
        "/webhooks/jira",
        endpoint="jira_webhook",
        view_func=jira_webhook,
        methods=["POST"],
    )
