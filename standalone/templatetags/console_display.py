"""Formatting shared by the server-rendered laboratory console."""

from datetime import datetime
from urllib.parse import quote

from django import template
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.html import format_html

from labconnect.protocol import ProtocolError, get_profile

register = template.Library()

LABELS = {
    "bench_verified": "Verified on a real analyzer",
    "simulated": "Verified with simulator",
    "query": "Analyzer looks up orders by barcode",
    "push": "Orders sent automatically",
    "results": "Results only",
    "claimed": "Picked up by lab PC",
    "unknown": "Outcome unknown",
    "acknowledged": "Analyzer accepted",
    "pending": "Waiting to be processed",
    "reconciliation": "Needs checking at the bench",
    "active": "Live",
    "needs_activity": "Needs tests checked",
    "commissioning": "Test sample",
    "revoked": "Revoked",
    "sent": "Offered to analyzer",
    "transmitting": "Sending to analyzer",
    "reconciled": "Bench outcome confirmed",
    "rejected": "Analyzer rejected",
    "approved": "Matched before",
    "select": "Choose analyzer test",
    "check": "Check this match",
    "conflict": "Needs attention",
    "manual": "Enter in CARE by hand",
    # What kind of value a CARE test takes.
    "quantity": "Number",
    "decimal": "Number",
    "integer": "Whole number",
    "string": "Text",
    # A message from an analyzer.
    "review": "On hold",
    "withheld": "Closed, not sent",
    # Problems on the bench overview.
    "clinical_review": "Results on hold",
    "unreadable": "Result could not be read",
    "commissioning_parse": "Test result could not be read",
    "worker_retry": "Results are waiting to go to CARE",
    "work_sync_failed": "Orders are not coming from CARE",
    "order_sync_failed": "One order could not be read from CARE",
    "activity_changed": "A test was changed in CARE",
    "shared_sample_id": "Sample ID is on more than one patient visit",
    "auto_numbered_ids": "Sample IDs are not from CARE",
    "partial_run": "Some tests of a sample are missing",
    "critical_source_flag": "Critical result",
    "missing_mapping": "Ordered test is not matched",
    "inactive_definition": "Test is switched off in CARE",
    "specimen_requirement": "Wrong specimen for this test",
    "choose_route": "Choose which analyzer runs a sample",
    "overlapping_panel": "Same test ordered twice on a sample",
    "prior_bench_attempt": "A sample may have been run already",
    "amended_after_presentation": "Order changed after it was sent",
    "amended_rerun": "Order changed after it was sent",
    "unknown_delivery": "Not sure the analyzer got an order",
    "instrument_unknown": "Not sure the analyzer got an order",
    "instrument_rejected": "Analyzer refused an order",
}

# An analyzer's own state; elsewhere the same keys describe messages and matches.
STATES = {
    "active": "Live",
    "paused": "Paused",
    "commissioning": "Needs test sample",
    "ready": "Ready to go live",
    "needs_activity": "Needs tests checked",
    "revoked": "Lab PC disconnected",
}


@register.filter
def analyzer_state(value):
    return STATES.get(value, value)


@register.filter
def status_label(value):
    if not value:
        return "—"
    return LABELS.get(value, str(value).replace("_", " ").capitalize())


@register.filter
def analyzer_model(profile):
    try:
        return get_profile(profile)["model"]
    except ProtocolError:
        return profile


@register.filter
def status_tone(value):
    if value in {"completed", "bench_verified", "acknowledged", "reconciled", "active"}:
        return "success"
    if value in {
        "unknown",
        "reconciliation",
        "paused",
        "needs_activity",
        "commissioning",
        "review",
    }:
        return "warning"
    if value in {"rejected", "revoked"}:
        return "danger"
    if value in {"simulated", "available", "pending", "ready"}:
        return "info"
    return "neutral"


def timestamp(value):
    if isinstance(value, str):
        try:
            value = parse_datetime(value)
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    return timezone.localtime(value)


@register.filter
def display_time(value):
    when = timestamp(value)
    # Non-breaking spaces: a narrow column breaks only between date and time.
    return when.strftime("%d\u00a0%b\u00a0%Y, %H:%M\u00a0%Z") if when else "—"


@register.filter
def ago(value):
    when = timestamp(value)
    if when is None:
        return "—"
    minutes = int((timezone.now() - when).total_seconds() // 60)
    if minutes < 1:
        return "Just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 1440:
        return f"{minutes // 60} hr ago"
    return f"{minutes // 1440} d ago"


CARE_PAGES = {
    "activity": "activity_definitions",
    "observation": "observation_definitions",
    "specimen": "specimen_definitions",
}


def care_definition_url(kind, slug):
    """CARE's own page for a definition; care_fe routes take the full slug."""
    from standalone.console_clinical import care_origin

    origin = care_origin()
    if not origin or not slug:
        return ""
    facility = settings.LABCONNECT_FACILITY_ID
    return f"{origin}/facility/{facility}/settings/{CARE_PAGES[kind]}/{quote(slug, safe='')}"


@register.simple_tag
def care_link(kind, slug, title):
    url = care_definition_url(kind, slug)
    if not url:
        return title
    return format_html(
        '<a href="{}" target="_blank" rel="noopener noreferrer">{}<span class="sr-only"> (opens CARE in a new tab)</span></a>',
        url,
        title,
    )
