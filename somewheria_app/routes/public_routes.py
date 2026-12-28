import datetime
from xml.sax.saxutils import escape

from flask import Response, jsonify, render_template, request, url_for

from ..services.auth import (
    get_current_user,
    high_admin_required,
    login_required,
)
from ..services.registry import get_services
from ..services.security import rate_limit
from ..services.timeutil import utcnow_iso
from ..services.validation import is_valid_email, single_line


MAX_NAME_LEN = 120
MAX_CONTACT_LEN = 200
MAX_DESCRIPTION_LEN = 4000
MAX_DATE_LEN = 10

# Cap appointment requests at a year out. Legitimate viewings happen within a
# few weeks; nothing realistic needs more lead time, and an unbounded date
# field invites year-9999 junk that wastes admin attention.
MAX_APPOINTMENT_DAYS_AHEAD = 365

ALLOWED_CONTACT_METHODS = {"email", "phone", "text", "sms", "call"}


def home():
    return render_template(
        "home.html",
        title="Home",
        meta_description=(
            "Somewheria, LLC is a family-run landlord renting clean, well-kept homes. "
            "See what's available, learn how renting with us works, and get in touch."
        ),
    )


@login_required
def manage_listings():
    services = get_services()
    return render_template(
        "manage_listings.html",
        title="Manage Listings",
        properties=services.properties.get_cached_properties(),
        hidden_ids=services.properties.hidden_listing_ids(),
        user=get_current_user(),
    )


def report_issue_complete():
    return render_template("report_issue.html", title="Report an Issue", confirmation=True)


def for_rent():
    services = get_services()
    # Serve cached listings at once; stale ones are refreshed in the background.
    try:
        services.properties.refresh_if_stale()
    except Exception as exc:
        services.properties.logger.warning(
            "Refresh failed on /for-rent, serving cache: %s", exc
        )
    properties = services.properties.get_visible_properties()
    count = len(properties)
    if count:
        meta_description = (
            f"{count} rental home{'s' if count != 1 else ''} available now from "
            "Somewheria, LLC. Filter by bedrooms, bathrooms, rent, and pets, then apply online."
        )
    else:
        meta_description = (
            "Browse rental homes from Somewheria, LLC. Check back for new listings, "
            "or join the notify list to hear about openings first."
        )
    return render_template(
        "for_rent.html",
        properties=properties,
        title="For Rent",
        meta_description=meta_description,
    )


def for_rent_json():
    services = get_services()
    # Serve cached listings at once; stale ones are refreshed in the background.
    try:
        services.properties.refresh_if_stale()
    except Exception as exc:
        services.properties.logger.warning(
            "Refresh failed on /for-rent.json, serving cache: %s", exc
        )
    properties = services.properties.get_visible_properties()
    return jsonify(services.properties.serialize_properties(properties))


@rate_limit(limit=6, window_seconds=60, methods=("GET", "POST"))
def for_rent_refresh_json():
    services = get_services()
    actor_email = (get_current_user() or {}).get("email", "anonymous")
    services.properties.trigger_background_refresh(actor_email)
    return jsonify(services.properties.serialize_properties(services.properties.get_visible_properties()))


# Google typically shows the first ~155-160 characters of a page's meta
# description in search results and truncates the rest. Cap both meta paths
# at the same ceiling so search snippets aren't cut mid-word.
_META_DESCRIPTION_MAX = 158
_META_DESCRIPTION_TRUNCATE_AT = _META_DESCRIPTION_MAX - 1  # room for the ellipsis


def _truncate_meta_description(text: str) -> str:
    if len(text) <= _META_DESCRIPTION_MAX:
        return text
    return text[:_META_DESCRIPTION_TRUNCATE_AT].rstrip() + "…"


def _property_meta_description(prop: dict) -> str:
    """A concise, factual search-result summary for one listing.

    Prefers the listing's own blurb/description; otherwise builds one from the
    structured facts. Both paths are capped at ~158 chars — the length Google
    typically shows before truncating in search results.
    """
    blurb = (prop.get("blurb") or prop.get("description") or "").strip()
    if blurb:
        return _truncate_meta_description(" ".join(blurb.split()))

    name = (prop.get("name") or "Rental home").strip()
    bits = []
    beds, baths = prop.get("bedrooms"), prop.get("bathrooms")
    if beds not in (None, "", "N/A"):
        bits.append(f"{beds} bed")
    if baths not in (None, "", "N/A"):
        bits.append(f"{baths} bath")
    rent = prop.get("rent")
    if rent not in (None, "", "N/A"):
        # Trim a trailing ".0" the upstream sends (rent comes back as a float),
        # so search snippets read "$1500/mo" not "$1500.0/mo".
        try:
            rent = f"{float(rent):g}"
        except (TypeError, ValueError):
            pass
        bits.append(f"${rent}/mo")
    address = (prop.get("address") or "").strip()
    lead = f"{name} — " + ", ".join(bits) if bits else name
    tail = f" in {address}." if address and address != "N/A" else "."
    return _truncate_meta_description(
        f"{lead}{tail} Available to rent from Somewheria, LLC. "
        "See photos and details, or request a tour."
    )


def property_details(uuid):
    services = get_services()
    # A deactivated listing is unpublished: hide the page from the public,
    # but let admins keep previewing it (e.g. before reactivating).
    if services.properties.is_listing_hidden(uuid):
        role = (get_current_user() or {}).get("role", "")
        if role not in ("admin", "high_admin"):
            return "Property not found", 404
    property_info = services.properties.get_property(uuid)
    if not property_info and not services.properties.is_known_absent(uuid):
        # Cold cache (e.g. just after a restart) or a listing that wasn't in
        # the last refresh: fetch the single record directly so a visitor
        # arriving straight at this URL — a crawler following the sitemap, a
        # shared link — gets the page instead of a 404. Skipped when a recent
        # upstream id listing says the id doesn't exist, so probes for junk
        # ids don't each cost an outbound API call.
        try:
            property_info = services.properties.fetch_property_record(uuid)
            if property_info:
                property_info = services.properties.apply_thumbnail_choice(property_info)
        except Exception as exc:
            services.properties.logger.warning(
                "Direct fetch failed for property %s: %s", uuid, exc
            )
            property_info = None
    if not property_info:
        return "Property not found", 404

    booked_dates = services.appointments.upcoming_booked_dates(uuid)
    nowdate = datetime.date.today().strftime("%Y-%m-%d")
    normalized = services.properties.normalize_property(property_info)
    # Use the listing's own thumbnail as the social-share image when it's a
    # real URL (S3 photos are absolute https); skip base64/relative values.
    thumb = normalized.get("thumbnail") or ""
    og_image = thumb if thumb.startswith("http") else None
    return render_template(
        "property_details.html",
        property=normalized,
        nowdate=nowdate,
        booked_dates=booked_dates,
        title=property_info.get("name", "Property"),
        meta_description=_property_meta_description(normalized),
        og_image=og_image,
    )


@rate_limit(limit=5, window_seconds=600)
def schedule_appointment(uuid):
    services = get_services()
    # A deactivated (hidden) listing is unpublished — the ``/property/<uuid>``
    # page already 404s the public view. Mirror the same gate here so a
    # visitor who obtained the URL before deactivation (bookmark, shared link,
    # crawler cache) can't still POST a booking that fires an admin email for
    # a listing meant to be off-market. Admins retain the ability to schedule
    # against a hidden listing so they can exercise the flow when previewing.
    if services.properties.is_listing_hidden(uuid):
        role = (get_current_user() or {}).get("role", "")
        if role not in ("admin", "high_admin"):
            return jsonify(success=False, error="Property not found."), 404
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(success=False, error="Invalid payload."), 400

    # ``request.form`` always hands back strings, but a JSON body can smuggle
    # a truthy non-string value (``{"name": 42, "date": true, ...}``) under
    # any of these keys. The ``(x or "")`` idiom only coerces FALSY values;
    # a non-falsy non-string sails through and the following ``.strip()``
    # raises ``AttributeError: 'int' object has no attribute 'strip'`` on the
    # unauthenticated POST path, which the crash handler then turns into an
    # empty 503 (plus an admin crash email per fingerprint). Coerce to ``""``
    # so bad input falls out as a clean 400 via the "required fields"/invalid
    # date checks below. Matches the isinstance guards PRs #173-#186 added at
    # other string-coercion call sites.
    def _str_field(key: str) -> str:
        value = data.get(key)
        return value if isinstance(value, str) else ""

    if data.get("website"):
        return jsonify(success=True)  # honeypot: look successful, book nothing
    name = single_line(data.get("name"), MAX_NAME_LEN)
    date = _str_field("date").strip()[:MAX_DATE_LEN]
    contact_method = _str_field("contact_method").strip().lower()[:32]
    contact_info = single_line(data.get("contact_info"), MAX_CONTACT_LEN)

    if not name or not contact_info:
        return jsonify(success=False, error="Name and contact info are required."), 400
    if contact_method and contact_method not in ALLOWED_CONTACT_METHODS:
        return jsonify(success=False, error="Invalid contact method."), 400
    try:
        requested_date = datetime.date.fromisoformat(date)
    except Exception:
        return jsonify(success=False, error="Invalid date."), 400
    if requested_date < datetime.date.today():
        return jsonify(success=False, error="Date cannot be in the past."), 400
    if requested_date > datetime.date.today() + datetime.timedelta(days=MAX_APPOINTMENT_DAYS_AHEAD):
        return jsonify(
            success=False,
            error=f"Date must be within {MAX_APPOINTMENT_DAYS_AHEAD} days.",
        ), 400

    # Try the in-memory cache first (no HTTP, no deep copy) and fall back to
    # the live upstream only on a cache miss. Visitors reach this POST via the
    # /property/<uuid> page, which itself was reached either from /for-rent
    # (which refreshes the cache synchronously) or from a direct link that
    # populated the record via ``fetch_property_record``, so the cache is
    # almost always warm and the extra 10s-timeout outbound request is pure
    # user-facing latency. Mirrors the cache-first idiom already used in
    # ``ticket_routes.create_ticket``.
    property_name = services.properties.get_property_name(uuid)
    if not property_name and not services.properties.is_known_absent(uuid):
        property_name = services.properties.fetch_live_property_name(uuid)
    if not property_name:
        return jsonify(success=False, error="Property not found."), 404

    iso_date = requested_date.isoformat()
    booked = services.appointments.book(uuid, iso_date)
    if booked is None:
        # The booking could not be written to disk. Say so (503) rather than
        # reporting the date as taken — a 409 here would send the visitor off
        # to pick another date that fails the same way. No admin email: the
        # booking does not exist.
        return jsonify(
            success=False,
            error="We couldn't save your request right now. Please try again shortly.",
        ), 503
    if not booked:
        return jsonify(success=False, error="That date is already booked."), 409

    message = (
        "Appointment requested!\n\n"
        f"Property: {property_name}\n"
        f"Requested by: {name}\n"
        f"For date: {iso_date}\n"
        f"Contact method: {contact_method}\n"
        f"Contact info: {contact_info}\n"
        f"Requested at: {utcnow_iso()}"
    )
    # Dispatch off the request thread: the booking is already persisted and
    # the JSON response doesn't depend on delivery, so blocking the caller for
    # up to SMTP_TIMEOUT_SECONDS (30 s) on a slow Gmail relay is pure user-
    # facing latency. Same shape as the ticket-email async dispatch.
    services.notifications.send_email_async("Viewing Appointment Request", message)
    return jsonify(success=True)


def about():
    return render_template(
        "about.html",
        title="About",
        meta_description=(
            "About Somewheria, LLC — a family-run rental company focused on well-kept "
            "homes and responsive, person-to-person service for renters."
        ),
    )


_CONTACT_META_DESCRIPTION = (
    "Contact Somewheria, LLC about renting a home, scheduling a tour, or a "
    "current tenancy. Reach a real person by phone or email."
)


def contact(sent=False, error=None, form=None):
    return render_template(
        "contact.html",
        title="Contact",
        meta_description=_CONTACT_META_DESCRIPTION,
        sent=sent,
        error=error,
        form=form or {},
    )


@rate_limit(limit=5, window_seconds=600)
def contact_submit():
    # The form used to be ``action="mailto:..."`` — it never reached the
    # server, and on machines with no mail client the button did nothing at
    # all. Mirror the appointment flow instead: validate, email the
    # configured recipient, confirm on-page.
    services = get_services()
    name = single_line(request.form.get("name"), MAX_NAME_LEN)
    email = (request.form.get("email") or "").strip()[:254]
    message = (request.form.get("message") or "").strip()[:MAX_DESCRIPTION_LEN]
    form = {"name": name, "email": email, "message": message}
    if request.form.get("website"):
        return contact(sent=True)  # honeypot: look successful, send nothing
    if not name or not message or not is_valid_email(email):
        return contact(error="Name, a valid email, and a message are required.", form=form), 400
    # Dispatch off the request thread: send_email blocks up to
    # SMTP_TIMEOUT_SECONDS (30 s), long enough for a slow Gmail relay to pin
    # a gunicorn worker per POST on this unauthenticated endpoint. The 5/600s
    # per-IP rate limit is thin cover against an IP-rotating client. Same
    # shape as the report_issue / appointment / registration dispatches; a
    # delivery failure is logged inside send_email itself.
    services.notifications.send_email_async(
        "Contact Form Message",
        f"From: {name} <{email}>\n\n{message}",
    )
    return contact(sent=True)


@high_admin_required
def view_logs():
    services = get_services()
    return render_template("logs.html", log_entries=services.notifications.read_logs(), title="Logger")


def report_issue_form():
    return render_template("report_issue.html", title="Report an Issue", confirmation=False)


@rate_limit(limit=3, window_seconds=600)
def report_issue():
    services = get_services()
    user_name = single_line(request.form.get("name"), MAX_NAME_LEN)
    issue_description = (request.form.get("description") or "").strip()[:MAX_DESCRIPTION_LEN]
    if request.form.get("website"):
        # honeypot: look successful, send nothing
        return render_template("report_issue.html", title="Report an Issue", confirmation=True)
    if not user_name or not issue_description:
        return "Name and description are required fields.", 400
    # Async: the confirmation template is rendered regardless of delivery, so
    # a slow SMTP relay must not stall the response. See send_email_async.
    services.notifications.send_email_async(
        "User Reported Issue",
        f"Issue reported by {user_name}:\n\n{issue_description}",
    )
    return render_template(
        "report_issue.html",
        title="Report an Issue",
        confirmation=True,
        name=user_name,
        desc=issue_description,
    )


def sitemap():
    """XML sitemap of the public, indexable pages plus every live listing.

    Referenced from robots.txt so Google/Bing can discover all listing pages
    without having to crawl them one link at a time. Admin, renter, and auth
    pages are intentionally excluded — they aren't public content.
    """
    services = get_services()
    # Best-effort refresh so freshly-listed properties appear; fall back to
    # cache (mirrors the /for-rent behavior) rather than failing the sitemap.
    try:
        services.properties.refresh_if_stale()
    except Exception as exc:
        services.properties.logger.warning("Sitemap refresh failed, using cache: %s", exc)

    def loc(endpoint, **values):
        return escape(url_for(endpoint, _external=True, _scheme="https", **values))

    urls = [
        (loc("home"), "weekly", "1.0"),
        (loc("for_rent"), "daily", "0.9"),
        (loc("about"), "monthly", "0.5"),
        (loc("contact"), "monthly", "0.5"),
        (loc("register"), "yearly", "0.3"),
    ]
    for prop in services.properties.get_visible_properties():
        prop_id = prop.get("id")
        if prop_id:
            urls.append((loc("property_details", uuid=prop_id), "weekly", "0.8"))

    entries = "".join(
        f"<url><loc>{u}</loc><changefreq>{freq}</changefreq><priority>{pri}</priority></url>"
        for u, freq, pri in urls
    )
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{entries}</urlset>"
    )
    return Response(body, mimetype="application/xml")


def register_public_routes(app) -> None:
    app.add_url_rule("/", endpoint="home", view_func=home)
    app.add_url_rule("/sitemap.xml", endpoint="sitemap", view_func=sitemap)
    app.add_url_rule("/manage-listings", endpoint="manage_listings", view_func=manage_listings)
    app.add_url_rule("/report-issue-complete", endpoint="report_issue_complete", view_func=report_issue_complete)
    app.add_url_rule("/for-rent", endpoint="for_rent", view_func=for_rent)
    app.add_url_rule("/for-rent.json", endpoint="for_rent_json", view_func=for_rent_json)
    app.add_url_rule("/for-rent-refresh.json", endpoint="for_rent_refresh_json", view_func=for_rent_refresh_json)
    app.add_url_rule("/property/<uuid>", endpoint="property_details", view_func=property_details)
    app.add_url_rule(
        "/property/<uuid>/schedule",
        endpoint="schedule_appointment",
        view_func=schedule_appointment,
        methods=["POST"],
    )
    app.add_url_rule("/about", endpoint="about", view_func=about)
    app.add_url_rule("/contact", endpoint="contact", view_func=contact)
    app.add_url_rule("/contact", endpoint="contact_submit", view_func=contact_submit, methods=["POST"])
    app.add_url_rule("/logs", endpoint="view_logs", view_func=view_logs)
    app.add_url_rule("/report-issue", endpoint="report_issue_form", view_func=report_issue_form, methods=["GET"])
    app.add_url_rule("/report-issue", endpoint="report_issue", view_func=report_issue, methods=["POST"])
