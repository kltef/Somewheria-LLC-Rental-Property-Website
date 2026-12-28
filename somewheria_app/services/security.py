import secrets
import time
from collections import deque
from functools import wraps
from threading import Lock

from flask import abort, current_app, jsonify, request, session


CSRF_SESSION_KEY = "_csrf_token"
CSRF_HEADER_NAME = "X-CSRF-Token"
CSRF_FORM_FIELD = "_csrf_token"
CSRF_SAFE_METHODS = {"GET", "HEAD", "OPTIONS", "TRACE"}
# Endpoints that are intentionally stateless and must not require CSRF
# (e.g. Google OAuth callback arrives via GET redirect from Google).
# ``jira_webhook`` is authenticated by the X-JIRA-Webhook-Secret header
# (shared secret, see services/jira.py and routes/webhook_routes.py) so
# the standard session+CSRF check doesn't apply.
CSRF_EXEMPT_ENDPOINTS = {"google_callback", "static", "jira_webhook"}


def _get_or_create_csrf_token() -> str:
    token = session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


def csrf_token() -> str:
    return _get_or_create_csrf_token()


def _extract_submitted_token() -> str:
    token = request.headers.get(CSRF_HEADER_NAME, "")
    if token:
        return token
    if request.form:
        token = request.form.get(CSRF_FORM_FIELD, "")
        if token:
            return token
    if request.is_json:
        payload = request.get_json(silent=True) or {}
        if isinstance(payload, dict):
            # Coerce non-string values (lists, numbers, dicts) to "" — passing
            # them to secrets.compare_digest below would raise TypeError and
            # turn a malformed CSRF body into a 500 instead of a clean 400.
            candidate = payload.get(CSRF_FORM_FIELD, "")
            if isinstance(candidate, str):
                token = candidate
    return token or ""


def _csrf_before_request() -> None:
    # Tests use Flask's test client, which can't easily round-trip a token.
    # Mirror Flask-WTF: when TESTING is set, short-circuit the entire check
    # (including token pre-population — templates call csrf_token() lazily).
    if current_app.config.get("TESTING"):
        return
    # Ensure a token exists for any authenticated session so templates can render it.
    _get_or_create_csrf_token()
    if request.method in CSRF_SAFE_METHODS:
        return
    endpoint = request.endpoint or ""
    if endpoint in CSRF_EXEMPT_ENDPOINTS:
        return
    # Isinstance-guard the stored value. ``_get_or_create_csrf_token`` only
    # ever writes a ``secrets.token_urlsafe(32)`` string, so in normal
    # operation this is a no-op — but a legacy session issued by a different
    # build (or a hand-written test harness that bypassed the write path) can
    # still carry a truthy non-string value (an int, a list, a dict) under
    # this key. The ``not expected`` short-circuit only catches FALSY shapes;
    # a truthy non-string sails past it, and ``secrets.compare_digest`` then
    # raises ``TypeError`` because its first argument must be ``str`` /
    # ``bytes``. That TypeError propagates through ``_csrf_before_request``
    # — a ``before_request`` hook that fires on EVERY non-safe method —
    # into the global crash handler's empty 503, so every POST / PUT /
    # DELETE across the whole site 503s (plus an admin crash email per
    # (ExceptionType, path) fingerprint) until the user clears cookies.
    # Coerce non-strings to ``""`` so the check falls through to the clean
    # "CSRF token missing or invalid" 400 the same way an actually-missing
    # token does. Mirrors the isinstance guards PRs #173 / #179 applied at
    # the ``session["user"]`` call sites, and the one ``_extract_submitted_token``
    # itself already applies on the JSON body side.
    expected = session.get(CSRF_SESSION_KEY, "")
    if not isinstance(expected, str):
        expected = ""
    submitted = _extract_submitted_token()
    # Compare as bytes, not strings: ``secrets.compare_digest`` raises
    # ``TypeError: comparing strings with non-ASCII characters is not
    # supported`` when either operand contains a non-ASCII codepoint. The
    # session-side ``expected`` is a ``secrets.token_urlsafe(32)`` output
    # and therefore always ASCII, but ``submitted`` comes from client-
    # controlled input — an ``X-CSRF-Token`` header, a form field, or a
    # JSON body — any of which can legitimately deliver a Latin-1 / UTF-8
    # codepoint past the ``isinstance(str)`` checks in
    # ``_extract_submitted_token``. A bare non-ASCII character in the
    # submitted token would then raise ``TypeError`` here, propagate out
    # of this ``before_request`` hook (which fires on EVERY non-safe
    # method), and land in the global crash handler's empty 503 — the
    # exact "every POST 503s" failure mode the isinstance guard above was
    # added to prevent for the stored side. ``.encode("utf-8")`` lossless-
    # roundtrips every Python string to ``bytes`` and ``compare_digest``
    # on bytes-like objects has no ASCII restriction, so the same submitted
    # value now falls through to the clean "CSRF token missing or invalid"
    # 400 the function was designed to return.
    if (
        not expected
        or not submitted
        or not secrets.compare_digest(expected.encode("utf-8"), submitted.encode("utf-8"))
    ):
        abort(400, description="CSRF token missing or invalid.")


def register_csrf(app) -> None:
    app.before_request(_csrf_before_request)

    @app.context_processor
    def _inject_csrf_token():
        return {"csrf_token": csrf_token}


_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
}

# Content Security Policy. The existing templates use Tailwind via CDN and
# inline <script>/<style> blocks, so unsafe-inline is required; keep it tight
# elsewhere. img-src includes data: for base64 thumbnails used on the site.
_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com https://accounts.google.com https://apis.google.com https://unpkg.com; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.tailwindcss.com https://unpkg.com; "
    "font-src 'self' https://fonts.gstatic.com data:; "
    "img-src 'self' data: https: https://*.tile.openstreetmap.org; "
    "connect-src 'self' https://accounts.google.com https://my.matterport.com https://kuula.co https://nominatim.openstreetmap.org; "
    "frame-src https://accounts.google.com https://my.matterport.com https://kuula.co https://www.google.com; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self' https://accounts.google.com"
)


def register_security_headers(app) -> None:
    @app.after_request
    def _apply_security_headers(response):
        for name, value in _SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        response.headers.setdefault("Content-Security-Policy", _CSP)
        if request.is_secure:
            response.headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )
        return response


class _RateLimiter:
    # Drop keys whose newest hit is older than this. Comfortably exceeds the
    # longest configured rate-limit window (currently 600s / 10 min) so an
    # active client's bucket is never sweep-evicted while still throttling.
    _STALE_KEY_TTL_SECONDS = 3600
    # How often (in check() calls) to sweep stale keys. Keeps the amortized
    # cost of memory hygiene at O(1) per request.
    _SWEEP_INTERVAL_CALLS = 1024

    def __init__(self) -> None:
        # Plain dict so unseen keys don't auto-create empty buckets that would
        # otherwise leak: the rate limiter is keyed by ``endpoint:client_ip``,
        # and a busy public site sees a long tail of one-shot IPs that would
        # otherwise grow this map without bound.
        self._hits: dict[str, deque] = {}
        self._lock = Lock()
        self._calls_since_sweep = 0

    def check(self, key: str, limit: int, window_seconds: int) -> bool:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            bucket = self._hits.get(key)
            if bucket is None:
                bucket = deque()
                self._hits[key] = bucket
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            allowed = len(bucket) < limit
            if allowed:
                bucket.append(now)

            self._calls_since_sweep += 1
            if self._calls_since_sweep >= self._SWEEP_INTERVAL_CALLS:
                self._calls_since_sweep = 0
                self._sweep_stale_keys(now)
            return allowed

    def _sweep_stale_keys(self, now: float) -> None:
        # Caller holds self._lock. Drop buckets whose newest entry has aged
        # beyond the TTL; their owning clients can't be rate-limited anymore
        # so the state has no value.
        cutoff = now - self._STALE_KEY_TTL_SECONDS
        stale = [k for k, b in self._hits.items() if not b or b[-1] < cutoff]
        for key in stale:
            del self._hits[key]


_limiter = _RateLimiter()


def _client_ip() -> str:
    # ``remote_addr`` is the only client identifier we'll trust here.
    # When the app sits behind a proxy chain the operator declared via
    # ``TRUSTED_PROXY_COUNT`` (see ``somewheria_app/__init__.py``),
    # Werkzeug's ProxyFix has already rewritten ``remote_addr`` to the
    # actual client. When no proxy is declared we MUST NOT read
    # ``X-Forwarded-For`` directly: anyone making an unauthenticated POST
    # to a rate-limited route can rotate that header per request and
    # gain a fresh bucket each time, defeating the throttle entirely.
    return request.remote_addr or "0.0.0.0"


def rate_limit(limit: int, window_seconds: int, *, methods: tuple[str, ...] = ("POST",)):
    def decorator(view_func):
        @wraps(view_func)
        def wrapped(*args, **kwargs):
            if current_app.config.get("TESTING"):
                return view_func(*args, **kwargs)
            if request.method in methods:
                key = f"{request.endpoint}:{_client_ip()}"
                if not _limiter.check(key, limit, window_seconds):
                    if request.accept_mimetypes.best == "application/json" or request.is_json:
                        return (
                            jsonify({"error": "Too many requests. Please slow down."}),
                            429,
                        )
                    return (
                        "Too many requests. Please slow down and try again later.",
                        429,
                    )
            return view_func(*args, **kwargs)

        return wrapped

    return decorator
