"""Create synthetic CARE fixtures before starting Lab Connect with separate DB credentials."""

import os
import secrets
import shlex
from datetime import UTC, datetime

from deploy.demo.terminology import ASSAYS, LOCAL, LOINC, PANELS, UCUM, VALUESETS
from tests.standalone_acceptance.client import (
    STATE,
    Stock,
    load,
    private_json,
    private_text,
)

PERMISSIONS = (
    "can_list_facility_locations",
    "can_read_specimen_definition",
    "can_read_specimen",
    "can_read_service_request",
    "can_read_activity_definition",
    "can_read_observation_definition",
    "can_read_diagnostic_report",
    "can_write_diagnostic_report",
    "can_view_clinical_data",
)


def guard_stock_fixture():
    from django.apps import apps
    from django.conf import settings

    if (
        os.environ.get("DJANGO_SETTINGS_MODULE") != "stock_settings"
        or apps.is_installed("labconnect")
        or settings.DATABASES["default"]["HOST"] not in {"127.0.0.1", "localhost"}
    ):
        raise RuntimeError("Use the isolated stock CARE fixture deployment")


def grant_fixture_permissions(site):
    from care.emr.models.organization import FacilityOrganizationUser
    from care.security.models import PermissionModel, RolePermission

    guard_stock_fixture()
    membership = FacilityOrganizationUser.objects.get(
        user__external_id=site["service_account_id"],
        user__is_service_account=True,
        user__is_superuser=False,
        organization__facility__external_id=site["facility_id"],
        role__name="Standalone integration " + site["site"],
    )
    for slug in PERMISSIONS:
        RolePermission.objects.get_or_create(
            role=membership.role, permission=PermissionModel.objects.get(slug=slug)
        )
    return membership.user.username


def bootstrap(*, existing_terminology=False):
    # These imports and DB grants are exclusively for provisioning the stock CARE lab.
    from care.emr.models import Encounter, EncounterOrganization, Organization, Patient
    from care.emr.models.location import FacilityLocation, FacilityLocationOrganization
    from care.emr.models.organization import FacilityOrganizationUser
    from care.emr.models.valueset import ValueSet
    from care.facility.models import Facility
    from care.security.models import RoleModel
    from care.users.models import User
    from django.db import transaction

    guard_stock_fixture()
    site = secrets.token_hex(3)

    def account(label):
        return {
            "username": f"synthetic{label}{site}",
            "password": "aA9!" + secrets.token_urlsafe(25),
        }

    admin_auth, human, integration = (
        account(label) for label in ("setup", "lab", "integration")
    )
    with transaction.atomic():
        for slug, (system, codes) in VALUESETS.items():
            if existing_terminology:
                ValueSet.objects.get(
                    slug=slug, auth_context="instance", status="active"
                )
                continue
            ValueSet.objects.update_or_create(
                slug=slug,
                auth_context="instance",
                defaults={
                    "name": slug,
                    "status": "active",
                    "compose": {
                        "include": [
                            {
                                "system": system,
                                "concept": [{"code": c} for c in sorted(codes)],
                            }
                        ],
                        "exclude": [],
                    },
                },
            )
        org = Organization.objects.create(
            org_type="govt", name=f"Synthetic district {site}"
        )
        admin = User.objects.create_superuser(
            **admin_auth,
            email=f"{site}@example.com",
            first_name="Synthetic",
            last_name="Provisioner",
            gender="non_binary",
            geo_organization=org,
        )
        actor = User.objects.create_user(
            **human,
            first_name="Synthetic",
            last_name="Lab lead",
            gender="non_binary",
            user_type="doctor",
            geo_organization=org,
        )
        facility = Facility.objects.create(
            name=f"Synthetic standalone lab {site}",
            facility_type=10,
            address="Synthetic site",
            created_by=actor,
            geo_organization=org,
            verified=True,
        )
        unit = facility.default_internal_organization
        patient = Patient.objects.create(
            name=f"Synthetic lab specimen {site}",
            gender="non_binary",
            year_of_birth=1990,
            blood_group="unknown",
            geo_organization=org,
            created_by=actor,
        )
        encounter = Encounter.objects.create(
            patient=patient,
            facility=facility,
            status="in_progress",
            encounter_class="amb",
            priority="routine",
            created_by=actor,
        )
        EncounterOrganization.objects.create(encounter=encounter, organization=unit)
        location = FacilityLocation.objects.create(
            name=f"Synthetic bench {site}",
            facility=facility,
            status="active",
            form="ro",
        )
        FacilityLocationOrganization.objects.create(
            location=location, organization=unit
        )
    fid = str(facility.external_id)
    actor_api = Stock({**admin_auth, "facility_id": fid})
    actor_api.post(
        "/api/v1/users/",
        {
            **integration,
            "first_name": "Synthetic",
            "last_name": "Analyzer",
            "email": f"{integration['username']}@example.com",
            "gender": "non_binary",
            "geo_organization": str(org.external_id),
            "phone_number": "9" + str(secrets.randbelow(1000000000)).zfill(9),
            "role_orgs": [],
            "is_service_account": True,
        },
    )
    with transaction.atomic():
        service = User.objects.get(username=integration["username"])
        if not service.is_service_account or service.is_superuser:
            raise RuntimeError("Expected a scoped CARE service account")
        role = RoleModel.objects.create(
            name="Standalone integration " + site, contexts=["facility"]
        )
        FacilityOrganizationUser.objects.create(
            user=service, role=role, organization=unit
        )
        admin.is_active = False
        admin.set_unusable_password()
        admin.save(update_fields=["is_active", "password"])
    dataset = {
        "facility_id": fid,
        "site": site,
        "user": str(actor.external_id),
        "service_account_id": str(service.external_id),
        "patient": str(patient.external_id),
        "encounter": str(encounter.external_id),
        "location": str(location.external_id),
        "definitions": {},
        "panels": {},
        "orders": {},
    }
    private_json(STATE / "care-actor.json", {**human, "facility_id": fid})
    private_text(STATE / "care-service.password", integration["password"] + "\n")
    private_json(STATE / "seed.json", dataset)
    return dataset


def write_connection(dataset, username):
    environment = {
        "CARE_FACILITY_ID": dataset["facility_id"],
        "LABCONNECT_FACILITY_ID": dataset["facility_id"],
        "CARE_SERVICE_USERNAME": username,
        "CARE_SERVICE_PASSWORD_FILE": str((STATE / "care-service.password").resolve()),
        "CARE_LOCATION_IDS": dataset["location"],
        "CARE_ENCOUNTER_IDS": "",
    }
    private_text(
        STATE / "care-connection.env",
        "".join(
            f"export {key}={shlex.quote(value)}\n" for key, value in environment.items()
        ),
    )


def catalogue(api, seed, seed_path, *, extra_panels):
    for code, (loinc, title, unit) in ASSAYS.items():
        if code in seed["definitions"]:
            continue
        definition = api.post(
            "/api/v1/observation_definition/",
            {
                "facility": api.facility,
                "slug_value": f"synthetic-{code.lower()}",
                "title": title,
                "status": "active",
                "category": "laboratory",
                "description": "Synthetic demonstration",
                "code": {"system": LOINC, "code": loinc, "display": title},
                "permitted_data_type": "quantity",
                "permitted_unit": {"system": UCUM, "code": unit, "display": unit},
                "qualified_ranges": [],
            },
        )
        seed["definitions"][code] = {"id": definition["id"], "slug": definition["slug"]}
        private_json(seed_path, seed)
    panels = {name: (name, f"Synthetic {name.upper()} panel") for name in PANELS}
    panels.update(extra_panels)
    for key, (name, title) in panels.items():
        kind, codes = PANELS[name]
        specimen = seed["specimen_definitions"][kind]
        payload = {
            "title": title,
            "slug_value": "synthetic-" + key.replace("_", "-"),
            "status": "active",
            "classification": "laboratory",
            "kind": "service_request",
            "code": {"system": LOCAL, "code": name, "display": f"Synthetic {name}"},
            "specimen_requirements": [specimen["slug"]],
            "observation_result_requirements": [
                seed["definitions"][c]["slug"] for c in codes
            ],
            "charge_item_definitions": [],
            "healthcare_service": None,
            "locations": [seed["location"]],
            "category": None,
        }
        path = api.core + "activity_definition/"
        if key in seed["panels"]:
            path += seed["panels"][key] + "/"
            old = api.get(path)
            if [x["slug"] for x in old["specimen_requirements"]] == payload[
                "specimen_requirements"
            ] and [x["id"] for x in old["locations"]] == payload["locations"]:
                continue
            panel = api.request("PUT", path, payload)
        else:
            panel = api.post(path, payload)
        seed["panels"][key] = panel["slug"]
        private_json(seed_path, seed)


def order(api, seed, name, label, accession=None, *, activity_key=None, locations=None):
    panel = api.post(
        api.core + "service_request/apply_activity_definition/",
        {
            "activity_definition": seed["panels"][activity_key or name],
            "encounter": seed["encounter"],
            "service_request": {
                "status": "active",
                "priority": "routine",
                "intent": "order",
                "category": "laboratory",
                "requester": seed["user"],
                "locations": [seed["location"]] if locations is None else locations,
                "do_not_perform": False,
            },
        },
    )
    accession = accession or f"LC{seed['site'].upper()}{label.upper()}"
    kind = PANELS[name][0]
    collection = {
        "accession_identifier": accession,
        "status": "available",
        "specimen_type": {"system": LOCAL, "code": kind, "display": kind},
        "collection": {"collected_date_time": datetime.now(UTC).isoformat()},
    }
    path = api.core + f"service_request/{panel['id']}/"
    template = seed["specimen_definitions"][kind]["id"]
    specimen = api.post(
        path + "create_specimen_from_definition/",
        {"specimen_definition": template, "specimen": collection},
    )
    if (specimen.get("specimen_definition") or {}).get("id") != template:
        raise RuntimeError("Collected tube lost its CARE specimen definition")
    return {
        "service_request": panel["id"],
        "specimen": specimen["id"],
        "accession": accession,
        "panel": name,
    }


def main(*, existing_terminology=False):
    import django

    django.setup()
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    site = (
        load("seed.json")
        if (STATE / "seed.json").exists()
        else bootstrap(existing_terminology=existing_terminology)
    )
    write_connection(site, grant_fixture_permissions(site))
    care = Stock(load("care-actor.json"))
    specimens = site.setdefault("specimen_definitions", {})
    for kind, _ in PANELS.values():
        if kind not in specimens:
            definition = care.post(
                care.core + "specimen_definition/",
                {
                    "slug_value": "synthetic-" + kind.lower(),
                    "title": f"Synthetic {kind} specimen",
                    "description": "Synthetic analyzer acceptance tube",
                    "status": "active",
                    "type_collected": {"system": LOCAL, "code": kind, "display": kind},
                },
            )
            specimens[kind] = {"slug": definition["slug"], "id": definition["id"]}
            private_json(STATE / "seed.json", site)
    catalogue(
        care,
        site,
        STATE / "seed.json",
        extra_panels={
            "cbc_auto": ("cbc", "Synthetic automatic CBC panel"),
            "cbc_unrouted": ("cbc", "Synthetic unassigned CBC panel"),
        },
    )
    for key, panel in (("scan", "cbc"), ("send", "cbc"), ("chem", "chem")):
        label = key
        previous = site["orders"].get(key)
        if previous:
            request = care.get(
                care.core + "service_request/" + previous["service_request"] + "/"
            )
            if site["location"] in [loc["id"] for loc in request.get("locations", [])]:
                continue
            # A sample from an earlier encounter-only demo is retained as-is.
            # Fresh orders use the location selected by the guided installer.
            label += secrets.token_hex(3)
        site["orders"][key] = order(care, site, panel, label)
        private_json(STATE / "seed.json", site)
    print(
        f"Provisioned {len(site['orders'])} stock CARE orders and {len(site['definitions'])} assay definitions."
    )


if __name__ == "__main__":
    main()
