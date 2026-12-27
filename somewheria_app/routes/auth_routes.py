from flask import redirect, render_template, request, session, url_for
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token
from google_auth_oauthlib.flow import Flow

from ..services.console import get_console_logger
from ..services.auth import auth_status_payload, is_logged_in
from ..services.registry import get_services

logger = get_console_logger("auth")


def oauth_not_configured_response():
    return (
        render_template(
            "oauth_unavailable.html",
            title="Google Sign-In Unavailable",
        ),
        503,
    )


def _landing_redirect():
    """Where a logged-in user starts: admins land in the admin panel, not on
    a public page. The Dashboard is high_admin-only, so plain admins land on
    Users (any admin page renders the panel sidebar)."""
    # ``session.get("user") or {}`` only coerces FALSY shapes to ``{}``; a
    # truthy non-dict value under the key (from a legacy / hand-written
    # session that bypassed ``login_user``) sails past it and then raises
    # ``AttributeError: 'str' object has no attribute 'get'`` inside
    # ``.get("role", "")`` — 503'ing the post-login redirect via the crash
    # handler's empty response. Match the isinstance guard
    # ``AuthService.current_user`` applies for the same corrupted-session
    # shape.
    stored = session.get("user")
    role = stored.get("role", "") if isinstance(stored, dict) else ""
    if role == "high_admin":
        return redirect(url_for("admin_dashboard_combined"))
    if role == "admin":
        return redirect(url_for("admin_users"))
    return redirect(url_for("manage_listings"))


def login():
    services = get_services()
    if is_logged_in():
        return _landing_redirect()
    if request.method == "POST":
        return _landing_redirect()
    return render_template(
        "login.html",
        title="Login",
        whitelist_configured=services.auth.whitelist_configured(),
    )


def google_login():
    services = get_services()
    config = services.config
    if not config.google_client_id or not config.google_client_secret:
        return oauth_not_configured_response()

    flow = Flow.from_client_config(
        {
            "web": {
                "client_id": config.google_client_id,
                "client_secret": config.google_client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": [config.google_redirect_uri],
            }
        },
        scopes=[
            "openid",
            "https://www.googleapis.com/auth/userinfo.profile",
            "https://www.googleapis.com/auth/userinfo.email",
        ],
    )
    flow.redirect_uri = config.google_redirect_uri
    authorization_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="select_account",
    )
    session["oauth_state"] = state
    # google_auth_oauthlib >= 1.0 enables PKCE: authorization_url() above sent
    # a code_challenge, and the token exchange must present the matching
    # code_verifier. The callback builds a fresh Flow (this one dies with the
    # request), so the verifier has to ride along in the session like state.
    # getattr: older google_auth_oauthlib (and the tests' FlowMock) have no
    # code_verifier attribute — those flows don't do PKCE, so None is correct.
    session["oauth_code_verifier"] = getattr(flow, "code_verifier", None)
    return redirect(authorization_url)


def google_callback():
    services = get_services()
    config = services.config
    if not config.google_client_id or not config.google_client_secret:
        return oauth_not_configured_response()

    expected_state = session.pop("oauth_state", None)
    code_verifier = session.pop("oauth_code_verifier", None)
    returned_state = request.args.get("state", "")
    if not expected_state or expected_state != returned_state:
        logger.warning("OAuth state mismatch (expected=%r got=%r)", bool(expected_state), bool(returned_state))
        return render_template(
            "login.html",
            title="Login",
            error="Authentication failed: invalid state. Please try again.",
        ), 400

    # Google redirects back with ``?error=<code>&state=...`` (and no
    # ``code``) when the user cancels the account picker / consent screen
    # (``access_denied``) or the authorization request is otherwise refused
    # (RFC 6749 §4.1.2.1). Previously that fell straight into
    # ``flow.fetch_token``, which raised; the broad ``except`` below then
    # routed it through ``log_and_notify_error("Google OAuth Error", ...)``
    # — counting an error on the dashboard, logging at ERROR, emailing the
    # admin, and (because that email is cooldown-throttled per subject)
    # suppressing the alert for any *real* OAuth failure in the next
    # 10 minutes. A user changing their mind is not an operational fault:
    # handle it here without the admin notification.
    oauth_error = request.args.get("error", "")
    if oauth_error:
        logger.info("OAuth callback returned error=%r", oauth_error[:64])
        message = (
            "Sign-in was cancelled. You can try again whenever you're ready."
            if oauth_error == "access_denied"
            else "Authentication failed. Please try again."
        )
        return render_template("login.html", title="Login", error=message), 400

    try:
        flow = Flow.from_client_config(
            {
                "web": {
                    "client_id": config.google_client_id,
                    "client_secret": config.google_client_secret,
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "redirect_uris": [config.google_redirect_uri],
                }
            },
            scopes=[
                "openid",
                "https://www.googleapis.com/auth/userinfo.profile",
                "https://www.googleapis.com/auth/userinfo.email",
            ],
            # Reuse the PKCE verifier from the login leg; a fresh Flow would
            # otherwise autogenerate a new one and Google rejects the exchange
            # with (invalid_grant) Missing code verifier.
            code_verifier=code_verifier,
        )
        flow.redirect_uri = config.google_redirect_uri
        flow.fetch_token(authorization_response=request.url)

        credentials = flow.credentials
        id_info = id_token.verify_oauth2_token(
            credentials.id_token,
            google_requests.Request(),
            config.google_client_id,
        )
        # Reject an id_token that doesn't carry a usable string email. In
        # normal Google flows this always ships, but a hand-rolled /
        # replayed / partially-formed token can produce a payload where
        # ``email`` is absent or a non-string; ``id_info["email"].lower()``
        # would then KeyError / AttributeError and the outer try/except
        # would swallow it as a generic "Google OAuth callback error" —
        # emailing the admin and giving the user an opaque failure. Fail
        # closed with a clear message instead.
        raw_email = id_info.get("email") if isinstance(id_info, dict) else None
        if not isinstance(raw_email, str) or not raw_email.strip():
            logger.warning("OAuth id_token missing email claim")
            return render_template(
                "login.html",
                title="Login",
                error="Authentication failed: your Google account has no accessible email address.",
            ), 400
        # Only trust the ``email`` claim when Google itself confirms it verified
        # the address. Per Google's OpenID Connect guidance, ``email_verified``
        # distinguishes a Google-verified address from one the user or a
        # Workspace admin merely asserted; treating an unverified value as
        # ground truth lets anyone whose Google account claims
        # ``alice@ekbergproperties.com`` sign in as Alice. Missing / falsy
        # closes the door — real Google tokens always carry this claim.
        if id_info.get("email_verified") is not True:
            logger.warning(
                "Rejecting OAuth login with unverified email %r", raw_email
            )
            return render_template(
                "login.html",
                title="Login",
                error=(
                    "Access denied. Your Google account's email address is "
                    "not verified. Verify it with Google and try again."
                ),
            ), 401
        user_email = raw_email.strip().lower()
        role = services.auth.get_user_role(user_email)
        # Two ways in: a company-domain account, OR an account that has been
        # explicitly approved — a renter admitted through the registration
        # flow (their role is stored as "renter"), or anyone named in the
        # AUTHORIZED_USERS / ADMIN_USERS / HIGH_ADMIN_USERS env lists. This is
        # what lets an approved Gmail/Outlook applicant actually sign in; the
        # domain check alone used to turn them away before this point.
        domain_ok = user_email.endswith(("@ekbergproperties.com", "@somewheria.com"))
        approved = role != "guest" or user_email in config.authorized_users
        if not domain_ok and not approved:
            return (
                render_template(
                    "login.html",
                    title="Login",
                    error=(
                        "Access denied. Sign in with a Somewheria account, or request "
                        "an account and an admin will approve your email."
                    ),
                ),
                401,
            )
        # Every refusal below answers 401, like the non-domain and
        # unverified-email refusals above. These two used to fall through
        # with Flask's default 200, so a denied company-domain login showed
        # up in the request log (``GET /google/callback -> 200``) and to any
        # status-code-based monitoring as a successful page load.
        if config.authorized_users and user_email not in config.authorized_users and role == "guest":
            services.notifications.log_and_notify_error(
                "Unauthorized Login Attempt",
                f"Unauthorized access attempt by: {user_email}",
            )
            return render_template(
                "login.html",
                title="Login",
                error="Access denied. Your email is not authorized to use this application.",
            ), 401
        if role == "guest":
            services.notifications.log_and_notify_error(
                "Unauthorized Login Attempt",
                f"Unrecognized account denied: {user_email}",
            )
            return render_template(
                "login.html",
                title="Login",
                error="Access denied. Please request an account.",
            ), 401
        # Rotate the session id to defend against session fixation.
        session.clear()
        user = services.auth.login_user(id_info)
        services.analytics.record_login(user["email"].lower())
        logger.info("Successful login for %s", user_email)
        return _landing_redirect()
    # A failed token exchange / id_token verification is a server-side
    # failure (the admin is paged for it below), so answer 500 rather than
    # the 200 a bare ``render_template`` return would send.
    except Exception as exc:
        services.notifications.log_and_notify_error(
            "Google OAuth Error",
            f"Google OAuth callback error: {exc}",
        )
        return render_template(
            "login.html", title="Login", error="Authentication failed. Please try again."
        ), 500


def logout():
    # Drop the whole session, not just the user. Popping one key left the
    # CSRF token (and any half-finished OAuth state) alive across the
    # logout, so the token a logged-in session issued stayed valid for
    # whoever used the browser next — the same fixation risk the callback
    # already clears with session.clear() on the way in.
    session.clear()
    return redirect(url_for("home"))


def auth_status():
    return auth_status_payload()


def register_auth_routes(app) -> None:
    app.add_url_rule("/login", endpoint="login", view_func=login, methods=["GET", "POST"])
    app.add_url_rule("/google/login", endpoint="google_login", view_func=google_login)
    app.add_url_rule("/google/callback", endpoint="google_callback", view_func=google_callback)
    app.add_url_rule("/logout", endpoint="logout", view_func=logout)
    app.add_url_rule("/auth/status", endpoint="auth_status", view_func=auth_status)
