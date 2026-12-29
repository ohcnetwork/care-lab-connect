"""Facility-local operator actions. Clinical authority is fetched through stock CARE."""

from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, F, Max
from django.http import Http404
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.decorators import api_view
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from .care_api import LOOKUP
from .clinical import SHARED_VISITS, identity, scoped, tube_for
from .clinical_models import BenchRoute, SourceAnalyte, TubeAlias, TubeLink
from .clinical_results import decide, preview, retry_sample
from .http import validated
from .models import Device
from .operators import operator_scope, tenant
from .services import Conflict, audit


class Association(serializers.Serializer):
    specimen_id = serializers.UUIDField()
    service_request_id = serializers.UUIDField(required=False)
    alias = serializers.RegexField(r"^[A-Za-z0-9._-]{1,64}$", required=False)
    device_id = serializers.UUIDField(required=False)
    definition_id = serializers.UUIDField(required=False)


class TubeScan(serializers.Serializer):
    accession = serializers.CharField(max_length=255, trim_whitespace=False)


class Decision(serializers.Serializer):
    action = serializers.ChoiceField(
        choices=("reprocess", "document_amendment", "dismiss")
    )
    note = serializers.CharField(min_length=5, max_length=1000)
    preview = serializers.RegexField(r"^[a-f0-9]{64}$")


def rows(facility):
    return SourceAnalyte.objects.filter(
        run__device__gateway__tenant=tenant(),
        run__device__gateway__facility_id=facility,
    )


def order_list_item(order):
    return {
        "id": order["id"],
        "title": order["title"],
        "activity_definition": (
            {"slug": order["activity_definition"]["slug"]}
            if order.get("activity_definition")
            else None
        ),
    }


@api_view(["POST"])
def tube_lookup(request, facility_id):
    f = operator_scope(request, facility_id, "read")
    code = validated(TubeScan, request)["accession"]
    match = tube_for(f, code)
    if not match:
        raise Http404("Tube unavailable.")
    order, tube = match
    return Response(
        {
            "specimen_id": tube["id"],
            "accession": tube["accession_identifier"],
            "service_request_id": order["id"],
            "encounter_id": identity(order)[1],
        }
    )


@api_view(["GET"])
def orders(request, facility_id, order_id=None):
    care = scoped(operator_scope(request, facility_id, "approve"))
    if order_id:
        order = care.order(order_id)
        if not order:
            raise Http404()
        return Response(order_list_item(order))
    encounter = serializers.UUIDField().run_validation(
        request.query_params.get("encounter")
    )
    return Response(
        {
            "results": [
                order_list_item(o)
                for o in care.orders_for_encounter(encounter)
                if identity(o)[0] == care.facility
            ]
        }
    )


@api_view(["GET"])
def panel(request, facility_id, slug):
    care = scoped(operator_scope(request, facility_id, "approve"))
    found = care.panel_by_slug(slug)
    if not found:
        raise Http404()
    return Response(
        {
            "observation_result_requirements": [
                {"id": d["id"], "title": d["title"]}
                for d in found["observation_result_requirements"]
                if (d.get("facility") or {}).get("id") == care.facility
            ]
        }
    )


def tube_by_id(facility, specimen_id):
    care = scoped(facility)
    # Stock CARE specimen detail also needs explicit scope verification.
    tube = care.request(
        "GET", care.core + "specimen/" + str(specimen_id) + "/", missing=True
    )
    encounter = ((tube or {}).get("service_request") or {}).get("encounter") or {}
    if (encounter.get("facility") or {}).get("id") != str(facility):
        raise Http404("Tube unavailable.")
    found = care.tube(tube["accession_identifier"])
    if not found or found[1]["id"] != str(specimen_id):
        raise Http404("Tube unavailable.")
    return found


@api_view(["POST"])
def associate(request, facility_id, kind):
    f = operator_scope(request, facility_id, "approve")
    care = scoped(f)
    values = validated(Association, request)
    owner, tube = tube_by_id(f, values["specimen_id"])
    if kind == "aliases":
        code = values.get("alias")
        if not code or care.label(code)[0] not in {"absent", "short"}:
            raise ValidationError("Choose a short barcode that is not already in use.")
        row, _ = TubeAlias.objects.get_or_create(
            facility_id=f,
            code=code,
            defaults={
                "specimen_id": tube["id"],
                "accession": tube["accession_identifier"],
                "approved_by": request.user,
            },
        )
        if (
            str(row.specimen_id) != tube["id"]
            or row.accession != tube["accession_identifier"]
        ):
            raise Conflict("This short barcode already belongs to another sample.")
    else:
        if "service_request_id" not in values:
            raise ValidationError("Choose the order.")
        order = care.order(values["service_request_id"])
        if not order or identity(order) != identity(owner):
            raise ValidationError(
                "The order and tube must belong to the same patient visit."
            )
        if kind == "tube-links":
            TubeLink.objects.get_or_create(
                facility_id=f,
                specimen_id=tube["id"],
                service_request_id=order["id"],
                defaults={
                    "accession": tube["accession_identifier"],
                    "approved_by": request.user,
                },
            )
        else:
            if (
                owner["id"] != order["id"]
                and not TubeLink.objects.filter(
                    facility_id=f,
                    specimen_id=tube["id"],
                    service_request_id=order["id"],
                ).exists()
            ):
                raise ValidationError("Link the order to this tube first.")
            definition = str(values.get("definition_id"))
            panel = care.panel(order)
            if definition not in {
                d["id"]
                for d in (panel or {}).get("observation_result_requirements", [])
            }:
                raise ValidationError("Choose a test from this order.")
            device = get_object_or_404(
                Device,
                gateway__tenant=tenant(),
                gateway__facility_id=f,
                pk=values.get("device_id"),
            )
            with transaction.atomic():
                BenchRoute.objects.update_or_create(
                    facility_id=f,
                    service_request_id=order["id"],
                    definition_id=definition,
                    defaults={
                        "specimen_id": tube["id"],
                        "device": device,
                        "approved_by": request.user,
                    },
                )
                audit(
                    device.gateway,
                    "route.approved",
                    order["id"],
                    device=device,
                    actor=request.user,
                    definition=definition,
                    specimen=tube["id"],
                )
    return Response({"status": "approved"}, status=201)


def case_row(r):
    return {
        "id": str(r.pk),
        "receipt_id": str(r.receipt_id),
        "code": r.code,
        "reason": r.reason,
        "device_id": str(r.run.device_id),
        "accession": r.run.accession,
        "received_at": r.receipt.received_at,
    }


def held(facility):
    return rows(facility).filter(disposition="review").select_related("run", "receipt")


@api_view(["GET"])
def cases(request, facility_id):
    f = operator_scope(request, facility_id, "review")
    return Response(
        [case_row(r) for r in held(f).order_by("-receipt__received_at", "id")[:200]]
    )


@api_view(["GET"])
def samples(request, facility_id):
    f = operator_scope(request, facility_id, "review")
    search = serializers.CharField(
        max_length=255, allow_blank=True, required=False
    ).run_validation(request.query_params.get("q", ""))
    grouped = (
        rows(f)
        .filter(disposition="review", run__accession__icontains=search)
        .values(accession=F("run__accession"), device_id=F("run__device_id"))
        .annotate(
            held=Count("id"),
            reasons=Count("reason", distinct=True),
            reason=Max("reason"),
            received_at=Max("receipt__received_at"),
        )
        .order_by("-received_at", "accession", "device_id")
    )
    page = Paginator(grouped, 25).get_page(request.query_params.get("page"))
    return Response(
        {
            "count": page.paginator.count,
            "page": page.number,
            "pages": page.paginator.num_pages,
            "results": list(page),
        }
    )


# What CARE answered at the last sample lookup, as the stored hold reason records it.
CARE_SAID = {
    LOOKUP["absent"]: "No specimen with this sample ID (404)",
    LOOKUP["refused"]: "Refused the lookup (403)",
    LOOKUP["multiple"]: "Several specimens share this sample ID",
    LOOKUP["short"]: "Not asked: the sample ID is under 5 characters",
    LOOKUP["other_facility"]: "The specimen is at another facility",
    LOOKUP["order_unreadable"]: "Specimen found, but its order could not be read",
    LOOKUP["mismatch"]: "Specimen found, but not on its order exactly once",
    LOOKUP["blocked"]: "Not asked, or a different specimen came back",
    SHARED_VISITS: "The sample ID is on more than one patient visit",
}


@api_view(["GET"])
def sample(request, facility_id, device_id):
    f = operator_scope(request, facility_id, "review")
    accession = serializers.CharField(
        max_length=255, trim_whitespace=False
    ).run_validation(request.query_params.get("accession"))
    return Response(
        [
            {
                **case_row(r),
                "value": r.source.get("raw_value") or str(r.source.get("value") or ""),
                "unit": r.source.get("unit") or "",
                "original_value": r.original_value,
                "retries": int(r.receipt.metadata.get("tube_retries", 0)),
                "next_retry": r.receipt.metadata.get("retry_at"),
                "last_lookup": CARE_SAID.get(r.reason, ""),
            }
            for r in held(f)
            .filter(run__device_id=device_id, run__accession=accession)
            .order_by("reason", "code", "-receipt__received_at", "id")
        ]
    )


@api_view(["POST"])
def sample_retry(request, facility_id, device_id):
    f = operator_scope(request, facility_id, "review")
    device = get_object_or_404(
        Device.objects.select_related("gateway"),
        gateway__tenant=tenant(),
        gateway__facility_id=f,
        pk=device_id,
    )
    accession = validated(TubeScan, request)["accession"]
    return Response(retry_sample(device, accession, request.user))


@api_view(["GET", "POST"])
def decision(request, facility_id, analyte_id):
    f = operator_scope(request, facility_id, "review")
    row = get_object_or_404(rows(f), pk=analyte_id)
    if request.method == "GET":
        return Response(preview(row))
    data = validated(Decision, request)
    return Response(
        {
            "status": decide(
                row.pk, data["preview"], request.user, data["note"], data["action"]
            )
        }
    )


@api_view(["GET"])
def provenance(request, facility_id):
    f = operator_scope(request, facility_id, "read")
    report = serializers.UUIDField().run_validation(request.query_params.get("report"))
    return Response(
        [
            {
                "analyte_id": str(r.pk),
                "source": r.source,
                "run_id": r.run.run_id,
                "observation_id": str(r.observation_id),
                "receipt_id": str(r.receipt_id),
                "assignment_id": str(r.assignment_id),
                "version": r.revision,
                "profile": r.receipt.profile,
                "mapping_id": str(r.mapping_id),
                "received_at": r.receipt.received_at,
                "captured_at": r.receipt.captured_at,
            }
            for r in rows(f)
            .filter(report_id=report, observation_id__isnull=False)
            .select_related("run", "receipt")
            .order_by("receipt__received_at")
        ]
    )
