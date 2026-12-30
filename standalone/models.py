"""Private Lab Connect ledger; CARE identifiers are external UUIDs, never database relationships."""

import re
import uuid
from datetime import timedelta
from functools import cached_property

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from labconnect.protocol import ProtocolError, parse_result


class Record(models.Model):
    id = models.UUIDField(default=uuid.uuid4, primary_key=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True


class Gateway(Record):
    facility_id = models.UUIDField(db_index=True)
    tenant = models.CharField(max_length=160)
    name = models.CharField(max_length=120)
    token_digest = models.CharField(max_length=64, unique=True, null=True)
    enrollment_digest = models.CharField(max_length=64, unique=True, null=True)
    enrollment_expires_at = models.DateTimeField(null=True)
    revoked = models.BooleanField(default=False)
    last_seen = models.DateTimeField(null=True)

    class Meta:
        indexes = [models.Index(fields=["tenant", "facility_id"])]


class ProfileHold(Record):
    tenant = models.CharField(max_length=160)
    facility_id = models.UUIDField(db_index=True)
    profile = models.CharField(max_length=64)
    paused = models.BooleanField()
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    changed_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "facility_id", "profile"],
                name="ls_facility_profile_hold",
            )
        ]


class Device(Record):
    activity_revision = models.PositiveIntegerField(default=0)
    activity_last_request = models.CharField(max_length=64, blank=True, default="")
    gateway = models.ForeignKey(Gateway, on_delete=models.PROTECT)
    name = models.CharField(max_length=120)
    profile = models.CharField(max_length=64)
    mode = models.CharField(max_length=12)
    capabilities = models.JSONField(default=list)
    connection = models.JSONField()
    status = models.CharField(max_length=20, default="draft")
    paused = models.BooleanField(default=False)
    commissioning = models.JSONField(default=dict)
    telemetry = models.JSONField(default=dict)
    ignored_codes = models.JSONField(default=list)
    clinical_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT
    )

    @cached_property
    def profile_paused(self):
        return ProfileHold.objects.filter(
            tenant=self.gateway.tenant,
            facility_id=self.gateway.facility_id,
            profile=self.profile,
            paused=True,
        ).exists()

    @property
    def effective_paused(self):
        return (
            self.paused
            or self.profile_paused
            or (self.status == "simulated" and not settings.LABCONNECT_DEMO)
        )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["gateway", "name"], name="ls_device_binding_name"
            )
        ]


class SpecimenAlias(Record):
    """The CARE specimen code a facility uses for a profile's specimen type."""

    tenant = models.CharField(max_length=160)
    facility_id = models.UUIDField(db_index=True)
    profile = models.CharField(max_length=64)
    specimen = models.CharField(max_length=100)
    care_code = models.CharField(max_length=100)
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "facility_id", "profile", "specimen"],
                name="ls_specimen_alias",
            )
        ]


class OrderScope(Record):
    """The CARE order locations and encounters this Lab Connect watches for orders."""

    tenant = models.CharField(max_length=160)
    facility_id = models.UUIDField()
    locations = models.JSONField(default=list)
    encounters = models.JSONField(default=list)
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "facility_id"], name="ls_order_scope"
            )
        ]


def care_specimens(device):
    """Profile specimen -> this facility's CARE specimen code (identity when unmapped)."""
    return dict(
        SpecimenAlias.objects.filter(
            tenant=device.gateway.tenant,
            facility_id=device.gateway.facility_id,
            profile=device.profile,
        ).values_list("specimen", "care_code")
    )


def parse_for(device, profile, raw):
    parsed = parse_result(profile, raw)
    code = parsed.get("specimen_type")
    parsed["specimen_type"] = care_specimens(device).get(code, code)
    return parsed


def readable(device, receipt):
    """The parsed result, or None if this analyzer's profile can't read it."""
    try:
        return parse_for(device, device.profile, bytes(receipt.wire))
    except ProtocolError:
        return None


def recent_results(device):
    """Readable results from the last 14 days, newest first, with what each carries."""
    since = timezone.now() - timedelta(days=14)
    rows = []
    # shortcut: parses at most 50 messages per page view; store parsed codes if that gets slow.
    for receipt in Receipt.objects.filter(
        device=device, profile=device.profile, received_at__gte=since
    ).order_by("-received_at")[:50]:
        preview = readable(device, receipt)
        if preview:
            rows.append(
                {
                    "id": receipt.id,
                    "received_at": receipt.received_at,
                    "accession": preview["accession"],
                    "carried": {
                        (a["code"], a["unit"], preview["specimen_type"])
                        for a in preview["analytes"]
                    },
                }
            )
    return rows


MIDDLEWARE_SEND = "Sent with the Send sample button of the analyzer company's program, not from the analyzer. Send it again from the analyzer itself (AutoChem: Sample Results → Send To LIS)."
WRONG_HEADER = "The message is not the kind this analyzer model sends for a patient sample. Check the analyzer's LIS settings, and that Lab Connect Settings shows the right model. Then send the result again from the analyzer."


def parse_problem(raw, error, fallback):
    """Plain words for why an analyzer message did not parse."""
    if str(error) != "unsupported_header":
        return fallback
    msh = re.split(rb"[\r\n]", bytes(raw).lstrip(b"\x0b"))[0].decode("latin-1")
    fields = msh.split("|") + [""] * 16  # MSH-n is index n-1
    # The middleware's own send names itself (MSH-3) but leaves out MSH-16.
    if fields[0] == "MSH" and fields[2].strip() and not fields[15].strip():
        return MIDDLEWARE_SEND
    return WRONG_HEADER


class ActivityBinding(Record):
    device = models.ForeignKey(
        Device, on_delete=models.PROTECT, related_name="activity_bindings"
    )
    activity_id = models.UUIDField()
    slug = models.CharField(max_length=255)
    title = models.TextField()
    fingerprint = models.CharField(max_length=64)
    assays = models.JSONField()
    revision = models.PositiveIntegerField()
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    retired_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["device", "activity_id"],
                condition=Q(retired_at__isnull=True),
                name="ls_current_activity",
            )
        ]


class Mapping(Record):
    device = models.ForeignKey(Device, on_delete=models.PROTECT)
    direction = models.CharField(max_length=8)
    version = models.PositiveIntegerField()
    source_code = models.CharField(max_length=80)
    definition_id = models.UUIDField()
    specimen_type = models.CharField(max_length=100)
    method = models.CharField(max_length=100)
    unit = models.CharField(max_length=100)
    # The CARE component code inside a multi-value definition; blank for a single value.
    component_code = models.CharField(max_length=100, blank=True, default="")
    coding_system = models.CharField(max_length=255)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "device",
                    "direction",
                    "source_code",
                    "specimen_type",
                    "method",
                    "version",
                ],
                name="ls_mapping_revision",
            )
        ]
        indexes = [models.Index(fields=["device", "direction", "definition_id"])]


class Assignment(Record):
    device = models.ForeignKey(Device, on_delete=models.PROTECT)
    parent = models.ForeignKey("self", null=True, on_delete=models.PROTECT)
    service_request_id = models.UUIDField()
    specimen_id = models.UUIDField()
    accession = models.CharField(max_length=180)
    revision = models.PositiveIntegerField(default=1)
    delivery_id = models.UUIDField(default=uuid.uuid4, unique=True)
    status = models.CharField(max_length=20, default="available")
    mode = models.CharField(max_length=8)
    assays = models.JSONField()
    evidence = models.JSONField(default=dict)
    expires_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["device", "service_request_id", "specimen_id"],
                condition=Q(parent__isnull=True),
                name="ls_order_specimen_origin",
            )
        ]
        indexes = [
            models.Index(fields=["device", "accession", "status"]),
            models.Index(fields=["device", "mode", "status"]),
        ]


class AssignmentRevision(Record):
    assignment = models.ForeignKey(Assignment, on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()
    delivery_id = models.UUIDField(unique=True)
    accession = models.CharField(max_length=180)
    profile = models.CharField(max_length=64)
    assays = models.JSONField()
    eligible = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["assignment", "revision"], name="ls_assignment_revision"
            )
        ]


class Attempt(Record):
    assignment = models.ForeignKey(Assignment, on_delete=models.PROTECT)
    delivery_id = models.UUIDField()
    revision = models.PositiveIntegerField()
    mode = models.CharField(max_length=8)
    status = models.CharField(max_length=20)
    lease_until = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(auto_now=True)
    response = models.BinaryField(null=True)
    wire = models.BinaryField()
    assays = models.JSONField()
    request_id = models.CharField(max_length=150, blank=True)

    class Meta:
        indexes = [models.Index(fields=["assignment", "revision", "status"])]


class Receipt(Record):
    device = models.ForeignKey(Device, on_delete=models.PROTECT)
    profile = models.CharField(max_length=64)
    edge_id = models.UUIDField()
    wire = models.BinaryField()
    digest = models.CharField(max_length=64)
    captured_at = models.DateTimeField()
    received_at = models.DateTimeField(auto_now_add=True)
    metadata = models.JSONField(default=dict)
    status = models.CharField(max_length=20, default="pending")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["device", "edge_id"], name="ls_edge_replay")
        ]
        indexes = [
            models.Index(fields=["status", "received_at"]),
            models.Index(fields=["device", "received_at"]),
        ]


class Issue(Record):
    device = models.ForeignKey(Device, on_delete=models.PROTECT)
    receipt = models.ForeignKey(Receipt, null=True, on_delete=models.PROTECT)
    assignment = models.ForeignKey(Assignment, null=True, on_delete=models.PROTECT)
    code = models.CharField(max_length=80)
    detail = models.CharField(max_length=500)
    open = models.BooleanField(default=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT
    )
    resolution = models.TextField(blank=True)

    class Meta:
        indexes = [models.Index(fields=["device", "open"])]


class Audit(Record):
    gateway = models.ForeignKey(Gateway, on_delete=models.PROTECT)
    device = models.ForeignKey(Device, on_delete=models.PROTECT, null=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT
    )
    action = models.CharField(max_length=80)
    subject = models.UUIDField()
    details = models.JSONField(default=dict)

    class Meta:
        indexes = [models.Index(fields=["gateway", "created_at"])]


from . import clinical_models  # noqa: E402,F401
