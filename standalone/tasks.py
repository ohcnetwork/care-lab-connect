"""Recoverable, fair database polling. A failed CARE site never acknowledges clinical posting."""

from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from . import site
from .clinical import process_receipt, reconcile_page
from .models import Device, Issue, Receipt


def reconcile():
    devices = Device.objects.filter(
        gateway__tenant=settings.LABCONNECT_TENANT,
        gateway__facility_id=site.facility_id(),
        gateway__revoked=False,
        paused=False,
        status__in=["simulated", "bench_verified"],
    ).order_by("id")
    discovery_cache: dict = {}
    for device in devices:
        if device.effective_paused:
            continue
        pending = (
            Receipt.objects.filter(device=device, status="pending")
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
                        "detail": f"Processing pending ({type(exc).__name__}). Check CARE connectivity and the local worker."
                    },
                )
        try:
            reconcile_page(device, discovery_cache)
            Issue.objects.filter(
                device=device, code="work_sync_failed", open=True
            ).update(open=False, resolution="CARE synchronization recovered.")
        except Exception as exc:
            Issue.objects.get_or_create(
                device=device,
                code="work_sync_failed",
                open=True,
                defaults={
                    "detail": f"Order synchronization pending ({type(exc).__name__}). Check CARE connectivity and scope."
                },
            )
