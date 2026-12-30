"""Recoverable, fair database polling. A failed CARE site never acknowledges clinical posting."""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import connection
from django.db.models import Q
from django.utils import timezone

from .care_api import CareUnavailable, cause
from .clinical import reconcile_page
from .clinical_results import process_receipt, retry_unknown_tube
from .models import Device, Issue, Receipt

log = logging.getLogger(__name__)


def _failed(what, exc):
    # A CARE failure is already logged with its HTTP status; anything else needs its traceback.
    log.warning(
        "%s failed: %s",
        what,
        type(exc).__name__,
        exc_info=not isinstance(exc, CareUnavailable),
    )


# The console reads this worker's last database activity as its heartbeat.
WORKER_NAME = "labconnect-worker"


def worker_running():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE application_name = %s"
            " AND state_change > now() - interval '1 minute')",
            [WORKER_NAME],
        )
        return cursor.fetchone()[0]


def reconcile():
    devices = Device.objects.filter(
        gateway__tenant=settings.LABCONNECT_TENANT,
        gateway__facility_id=settings.LABCONNECT_FACILITY_ID,
        gateway__revoked=False,
        paused=False,
    )
    # An analyzer still being set up only posts the test copies sent from its console.
    test_copy = Q(status="pending", metadata__test_copy=True)
    devices = (
        devices.filter(status__in=["simulated", "bench_verified"])
        | devices.filter(
            status="draft", pk__in=Receipt.objects.filter(test_copy).values("device")
        )
    ).order_by("id")
    discovery_cache: dict = {}
    for device in devices:
        if device.effective_paused:
            continue
        pending = (
            Receipt.objects.filter(device=device, status="pending")
            .filter(Q() if device.status != "draft" else test_copy)
            .filter(
                ~Q(metadata__has_key="retry_at")
                | Q(metadata__retry_at__lte=timezone.now().isoformat())
            )
            .order_by("received_at", "pk")
        )
        for pk in list(pending.values_list("pk", flat=True)[:12]):
            try:
                status = process_receipt(pk)
                if status != "pending":
                    Issue.objects.filter(
                        receipt_id=pk, code="worker_retry", open=True
                    ).update(open=False, resolution="Worker resumed processing.")
            except Exception as exc:
                _failed("Processing receipt", exc)
                r = Receipt.objects.get(pk=pk)
                count = int(r.metadata.get("processing_failures", 0)) + 1
                r.metadata = {
                    **r.metadata,
                    "processing_failures": count,
                    "retry_at": (
                        timezone.now() + timedelta(seconds=min(60, 2 ** min(count, 6)))
                    ).isoformat(),
                }
                r.save(update_fields=["metadata"])
                Issue.objects.get_or_create(
                    device=device,
                    receipt_id=pk,
                    code="worker_retry",
                    open=True,
                    defaults={
                        "detail": f"Processing pending: {cause(exc)} The worker will retry."[
                            :500
                        ]
                    },
                )
        due = Receipt.objects.filter(
            device=device,
            status="review",
            metadata__has_key="tube_retries",
            metadata__retry_at__lte=timezone.now().isoformat(),
        ).order_by("received_at", "pk")
        for pk in list(due.values_list("pk", flat=True)[:12]):
            try:
                retry_unknown_tube(pk)
            except Exception as exc:
                # The receipt is pending again; the normal pending retry takes over.
                _failed("Retrying a held result", exc)
        try:
            if reconcile_page(device, discovery_cache) is not False:
                Issue.objects.filter(
                    device=device, code="work_sync_failed", open=True
                ).update(open=False, resolution="CARE synchronization recovered.")
        except Exception as exc:
            _failed("Order synchronization", exc)
            Issue.objects.get_or_create(
                device=device,
                code="work_sync_failed",
                open=True,
                defaults={
                    "detail": f"Order synchronization pending: {cause(exc)} The worker will retry, waiting longer after each failure (up to 10 minutes)."[
                        :500
                    ]
                },
            )
