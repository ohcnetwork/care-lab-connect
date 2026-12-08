"""Private Lab Connect ledger; CARE identifiers are external UUIDs, never database relationships."""

import uuid
from functools import cached_property

from django.conf import settings
from django.db import models
from django.db.models import Q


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
    # NULL is reserved for installations upgraded from the mapping-only workflow.
    activity_revision = models.PositiveIntegerField(null=True, default=0)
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


class CareConnection(models.Model):
    """The CARE deployment, facility and service account chosen on the setup page. One row.

    When no row exists, the env file's CARE_* settings apply (installs from before the setup page).
    """

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    api_url = models.URLField()
    web_url = models.URLField()
    facility_id = models.UUIDField()
    facility_name = models.CharField(max_length=255)
    location_ids = models.JSONField(default=list)
    username = models.CharField(max_length=150)
    # Encrypted with a key derived from LABCONNECT_SECRET_KEY (site.seal/unseal). It cannot be
    # hashed: Lab Connect must send the password itself to CARE's login.
    password = models.TextField()
    account_id = models.UUIDField(null=True)
    password_changed_at = models.DateTimeField()
    checked_at = models.DateTimeField(null=True)
    check_error = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL
    )

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(id=1), name="ls_one_care_connection")
        ]
