"""Native HTML forms for the clinical bench use the normal scoped facility APIs."""

from datetime import timedelta
from html.parser import HTMLParser
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from lc_server.settings import lab_hours
from standalone import services
from standalone.clinical_models import (
    BenchRoute,
    ParsedRun,
    SourceAnalyte,
    TubeAlias,
    TubeLink,
)
from standalone.clinical_results import REJECTED
from standalone.models import Assignment, Audit, Device, Gateway, Issue, Receipt
from standalone.operators import role_names
from standalone.tasks import WORKER_NAME

FACILITY = "191b9c5d-b022-4dc5-9267-848d0c86ee40"


class Inputs(HTMLParser):
    def __init__(self, content):
        super().__init__()
        self.values = {}
        self.lists = {}
        self.links = []
        self.feed(content.decode())

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "input" and attrs.get("name"):
            self.values[attrs["name"]] = attrs.get("value")
            self.lists.setdefault(attrs["name"], []).append(attrs.get("value"))
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])


@override_settings(
    LABCONNECT_TENANT="console-clinical",
    LABCONNECT_FACILITY_ID=FACILITY,
    LABCONNECT_DEMO=True,
    CARE_WEB_URL="https://care.example.test",
)
class ClinicalConsoleTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user("benchoperator")
        self.browser = Client(enforce_csrf_checks=True)
        self.browser.force_login(self.staff)
        self.roles("approve", "review")
        site = reverse("console-facility", kwargs={"facility": FACILITY})
        self.worklist = site + "?tab=worklist"
        self.review = site + "?tab=clinical-review"
        self.dev = Device.objects.create(
            gateway=Gateway.objects.create(
                tenant="console-clinical", facility_id=FACILITY, name="Synthetic bench"
            ),
            name="Synthetic CBC",
            profile="cbc-hl7-v1",
            mode="query",
            status="simulated",
            capabilities=["query", "push", "results"],
            connection={},
        )
        (
            self.patient,
            self.report,
            self.specimen,
            self.order,
            self.encounter,
            self.definition,
        ) = (uuid4() for _ in range(6))
        self.work = services.revise_assignment(
            self.dev,
            self.order,
            self.specimen,
            "SAMPLE-PRIVATE-42",
            [{"code": "WBC"}],
            "query",
        )
        r = self.browser.get(self.worklist)
        self.assertEqual(r.status_code, 200)
        self.csrf = Inputs(r.content).values["csrfmiddlewaretoken"]

    def roles(self, *roles):
        self.staff.groups.set(
            [Group.objects.get_or_create(name=role_names()[role])[0] for role in roles]
        )

    def post(self, url, action, **body):
        return self.browser.post(
            url, {"csrfmiddlewaretoken": self.csrf, "action": action, **body}
        )

    def analyte(self, disposition, accession=None):
        r = Receipt.objects.create(
            device=self.dev,
            profile=self.dev.profile,
            edge_id=uuid4(),
            wire=b"private synthetic transport bytes",
            digest="a" * 64,
            captured_at=timezone.now(),
            status="review" if disposition == "review" else "processed",
        )
        run = ParsedRun.objects.create(
            device=self.dev,
            profile=self.dev.profile,
            run_id="RUN-" + str(uuid4()),
            accession=accession or self.work.accession,
            specimen_type="EDTA",
            sample_kind="patient",
        )
        return SourceAnalyte.objects.create(
            run=run,
            receipt=r,
            code="WBC",
            source={
                "code": "WBC",
                "value": "5.20",
                "raw_value": "5.20",
                "unit": "10*3/uL",
                "status": "C",
                "flags": "HH",
                "reference_range": "4–11",
            },
            assignment=self.work,
            revision=1,
            patient_id=self.patient,
            report_id=self.report,
            observation_id=uuid4() if disposition == "posted" else None,
            original_observation_id=uuid4(),
            original_value={"value": "4.11", "unit": {"code": "10*3/uL"}},
            disposition=disposition,
            reason="Review synthetic correction.",
        )

    def test_health_status_counts_held_samples_without_identifiers(self):
        self.analyte("review")
        self.analyte("review")
        self.analyte("review", "SAMPLE-PRIVATE-43")
        self.analyte("posted", "SAMPLE-PRIVATE-44")
        Issue.objects.create(device=self.dev, code="work_sync_failed", detail="x")
        status = Client().get("/health/status/")
        self.assertEqual(
            status.json(),
            {
                "worker_running": False,
                "care_reachable": False,
                "held_samples": 2,
                "silent_devices": [],
                "closed_programs": [],
            },
        )
        self.assertNotIn(b"SAMPLE-PRIVATE", status.content)
        params = connection.get_connection_params()
        with psycopg.connect(
            **{k: params[k] for k in ("dbname", "user", "password", "host", "port")},
            application_name=WORKER_NAME,
        ) as worker:
            worker.execute("SELECT 1")
            # The test transaction would otherwise reuse its first activity snapshot.
            connection.cursor().execute("SELECT pg_stat_clear_snapshot()")
            self.assertTrue(Client().get("/health/status/").json()["worker_running"])

    def test_silence_warns_only_with_waiting_work_after_the_window(self):
        def silent():
            return Client().get("/health/status/").json()["silent_devices"]

        ago = timezone.now() - timedelta(minutes=45)
        Device.objects.filter(pk=self.dev.pk).update(created_at=ago)
        Gateway.objects.filter(pk=self.dev.gateway_id).update(last_seen=timezone.now())
        self.assertEqual(silent(), [], "work collected just now")
        Assignment.objects.filter(pk=self.work.pk).update(created_at=ago)
        self.assertEqual(silent(), [{"name": "Synthetic CBC", "minutes": 45}])
        page = self.browser.get(
            self.review.replace("clinical-review", "bench-overview")
        )
        self.assertContains(page, "No results for 45 min")
        self.assertContains(page, "its network cable is in")
        self.assertNotIn(b"SAMPLE-PRIVATE", Client().get("/health/status/").content)
        r = self.analyte("posted").receipt
        Receipt.objects.filter(pk=r.pk).update(received_at=ago + timedelta(minutes=20))
        self.assertEqual(silent(), [], "a result within the window")
        Receipt.objects.filter(pk=r.pk).update(received_at=ago)
        self.assertEqual(silent(), [{"name": "Synthetic CBC", "minutes": 45}])
        Assignment.objects.filter(pk=self.work.pk).update(status="completed")
        self.assertEqual(silent(), [], "no work waiting")

    def test_silence_for_results_only_analyzers_uses_lab_hours(self):
        today = timezone.now().replace(minute=0, second=0, microsecond=0)
        Device.objects.filter(pk=self.dev.pk).update(
            capabilities=["results"], created_at=today - timedelta(days=1)
        )

        def silent(hour):
            with patch(
                "django.utils.timezone.now", return_value=today.replace(hour=hour)
            ):
                return Client().get("/health/status/").json()["silent_devices"]

        self.assertEqual(settings.LABCONNECT_LAB_HOURS, [8, 18], "default local hours")
        self.assertEqual(len(silent(9)), 1, "inside default hours")
        self.assertEqual(silent(18), [], "end hour is exclusive")
        with override_settings(TIME_ZONE="Asia/Kolkata"):
            self.assertEqual(len(silent(3)), 1, "03:00 UTC is 08:30 IST")
            self.assertEqual(silent(13), [], "13:00 UTC is 18:30 IST")
            with override_settings(LABCONNECT_LAB_HOURS=lab_hours("off")):
                self.assertEqual(silent(3), [], "turned off")
            with override_settings(LABCONNECT_LAB_HOURS=lab_hours("0,24")):
                self.assertEqual(len(silent(20)), 1, "open all day")
            with override_settings(LABCONNECT_LAB_HOURS=lab_hours("1,4")):
                self.assertEqual(len(silent(20)), 1, "20:00 UTC is 01:30 IST")
                self.assertEqual(silent(0), [], "00:00 UTC is 05:30 IST")
        self.assertIsNone(lab_hours(""))
        self.assertIsNone(lab_hours(" OFF "))
        with self.assertRaises(ImproperlyConfigured):
            lab_hours("3")

    def test_native_order_report_provenance_and_private_filters(self):
        source = self.analyte("posted")
        page = self.browser.get(self.worklist)
        self.assertIn(
            f"https://care.example.test/facility/{FACILITY}/service_requests/{self.order}",
            Inputs(page.content).links,
        )
        self.assertIn(
            f"https://care.example.test/facility/{FACILITY}/patient/{self.patient}/diagnostic_reports/{self.report}",
            Inputs(page.content).links,
        )
        self.assertContains(page, "Where this result came from")
        none = self.post(
            self.worklist,
            "filter-work",
            search="NOT-THIS-TUBE",
            instrument=str(self.dev.pk),
        )
        self.assertContains(none, "No matching samples")
        self.assertNotContains(none, self.work.accession)
        self.assertTrue(
            all(self.work.accession not in link for link in Inputs(page.content).links)
        )
        self.roles("read")
        proof = self.post(self.worklist, "provenance", report=str(self.report))
        self.assertContains(proof, source.run.run_id)
        self.assertContains(proof, "5.20")
        self.assertContains(proof, "HH")
        self.assertNotContains(proof, "private synthetic transport bytes")
        self.assertNotContains(proof, "Approve short barcode")
        self.assertEqual(
            self.post(self.worklist, "rerun", assignment_id=self.work.pk).status_code,
            403,
        )

    def test_scoped_clinical_decision_preserves_original_and_rejects_changed_preview(
        self,
    ):
        row = self.analyte("review")
        clinical_issue = Issue.objects.create(
            device=self.dev,
            receipt=row.receipt,
            code="clinical_review",
            detail="Await a signed amendment decision.",
        )
        generic = self.post(
            self.worklist, "resolve", issue_id=clinical_issue.pk, reason="Reviewed."
        )
        self.assertEqual(generic.status_code, 409)
        clinical_issue.refresh_from_db()
        self.assertTrue(clinical_issue.open)
        self.dev.paused = True
        self.dev.save(update_fields=["paused"])
        held = self.browser.get(self.review)
        self.assertContains(held, "Review tests")
        self.assertContains(held, '<td data-label="Held tests">1</td>', html=False)
        preview = self.post(self.review, "case-preview", analyte_id=row.pk)
        self.assertContains(preview, "4.11")
        self.assertContains(preview, "5.20")
        self.assertContains(preview, "View CARE report")
        self.assertNotContains(preview, 'value="reprocess"')
        digest = Inputs(preview.content).values["preview"]
        args = {
            "analyte_id": row.pk,
            "decision": "document_amendment",
            "note": "Reviewed source and followed the laboratory amendment procedure.",
            "preview": digest,
        }
        self.assertEqual(
            self.browser.post(
                self.review, {"action": "case-decision", **args}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.post(
                self.review, "case-decision", **{**args, "decision": "reprocess"}
            ).status_code,
            409,
        )
        row.reason = "Review the updated synthetic correction."
        row.save(update_fields=["reason"])
        self.assertEqual(
            self.post(self.review, "case-decision", **args).status_code, 409
        )
        fresh = self.post(self.review, "case-preview", analyte_id=row.pk)
        args["preview"] = Inputs(fresh.content).values["preview"]
        self.roles("read")
        self.assertEqual(
            self.post(self.review, "case-decision", **args).status_code, 403
        )
        self.roles("review")
        success = self.post(self.review, "case-decision", **args)
        self.assertEqual(success.status_code, 303)
        row.refresh_from_db()
        self.assertEqual(row.disposition, "amendment_documented")
        self.assertEqual(row.original_value["value"], "4.11")
        self.assertEqual(row.reviewed_by, self.staff)
        self.assertTrue(
            Audit.objects.filter(
                subject=row.pk, action="clinical.document_amendment", actor=self.staff
            ).exists()
        )

    def test_sample_list_detail_and_paging(self):
        self.dev.paused = True
        self.dev.save(update_fields=["paused"])
        first = self.analyte("review")
        second = self.analyte("review")
        SourceAnalyte.objects.filter(pk=second.pk).update(
            code="PLT", reason="Check platelet clumps."
        )
        listing = self.browser.get(self.review)
        self.assertContains(listing, "Review tests<span", count=1)
        self.assertContains(listing, '<td data-label="Held tests">2</td>', html=False)
        self.assertNotContains(listing, "Check platelet clumps.")
        for row in (first, second):
            Issue.objects.create(
                device=self.dev,
                receipt=row.receipt,
                code="clinical_review",
                detail=row.reason,
            )
        overview = self.browser.get(
            self.review.replace("clinical-review", "bench-overview")
        )
        self.assertContains(overview, "Lab Connect was not sure about these", count=1)
        self.assertNotContains(overview, "Check platelet clumps.")
        self.assertNotContains(listing, "Preview result")
        detail = self.review + f"&sample=SAMPLE-PRIVATE-42&machine={self.dev.pk}&page=1"
        self.assertIn(
            detail, [u.replace("&amp;", "&") for u in Inputs(listing.content).links]
        )
        page = self.browser.get(detail)
        self.assertContains(page, "Sample SAMPLE-PRIVATE-42 · Synthetic CBC")
        self.assertContains(page, "Preview result<span", count=2)
        self.assertContains(page, "All samples on hold")

        def decide(row):
            preview = self.post(detail, "case-preview", analyte_id=row.pk)
            return self.post(
                detail,
                "case-decision",
                analyte_id=row.pk,
                decision="dismiss",
                note="Synthetic sample dismissed.",
                preview=Inputs(preview.content).values["preview"],
            )

        self.assertEqual(decide(first)["Location"], detail)
        self.assertEqual(decide(second)["Location"], self.review + "&page=1")

        for n in range(27):
            self.analyte("review", accession=f"PAGED-{n:02}")
        one = self.browser.get(self.review)
        self.assertContains(one, "Review tests<span", count=25)
        self.assertContains(one, "Page 1 of 2")
        self.assertNotContains(one, "PAGED-00<")
        two = self.browser.get(self.review + "&page=2")
        self.assertContains(two, "Review tests<span", count=2)
        self.assertContains(two, "PAGED-00<")
        self.assertContains(two, "Previous page")
        found = self.browser.get(self.review + "&q=paged-0")
        self.assertContains(found, "Review tests<span", count=10)
        self.assertNotContains(found, "Page 1 of")
        first_hit = next(
            u.replace("&amp;", "&")
            for u in Inputs(found.content).links
            if "sample=PAGED-0" in u
        )
        self.assertIn("&q=paged-0", first_hit)
        back = Inputs(self.browser.get(first_hit).content).links
        self.assertIn(
            self.review + "&page=1&q=paged-0", [u.replace("&amp;", "&") for u in back]
        )
        self.assertContains(
            self.browser.get(self.review + "&q=NOPE"), "Nothing is on hold for “NOPE”"
        )
        self.assertNotContains(two, "Next page")
        links = [u.replace("&amp;", "&") for u in Inputs(two.content).links]
        paged = next(u for u in links if "sample=PAGED-00" in u)
        self.assertTrue(paged.endswith("&page=2"))
        back = Inputs(self.browser.get(paged).content).links
        self.assertIn(self.review + "&page=2", [u.replace("&amp;", "&") for u in back])

    def test_overview_lists_each_cause_once_and_closes_an_unreadable_result(self):
        overview = self.review.replace("clinical-review", "bench-overview")
        unreadable = self.analyte("review").receipt
        SourceAnalyte.objects.filter(receipt=unreadable).delete()
        issue = Issue.objects.create(
            device=self.dev,
            receipt=unreadable,
            code="clinical_review",
            detail="The result was cut short.",
        )
        page = self.browser.get(overview)
        self.assertContains(page, "Result could not be read")
        self.assertContains(page, "The result was cut short.")
        self.assertContains(page, "Could not be read")
        self.assertEqual(
            self.post(
                self.worklist,
                "resolve",
                issue_id=issue.pk,
                reason="Sent again from the analyzer.",
                disposition="reviewed",
            ).status_code,
            303,
        )
        self.assertNotContains(self.browser.get(overview), "was cut short")

        def care_reachable():
            return Client().get("/health/status/").json()["care_reachable"]

        for accession in ("WAITING-1", "WAITING-2"):
            Issue.objects.create(
                device=self.dev,
                receipt=self.analyte("pending", accession).receipt,
                code="worker_retry",
                detail="Something went wrong inside Lab Connect.",
            )
        self.assertTrue(care_reachable(), "the cause is not CARE")
        Issue.objects.filter(code="worker_retry").update(detail="CARE did not answer.")
        self.assertFalse(care_reachable())
        page = self.browser.get(overview)
        self.assertContains(page, "Results are waiting to go to CARE", count=1)
        self.assertContains(page, "Clears by itself")

    def test_retry_sample_button_shows_the_outcome(self):
        held = self.analyte("review")
        detail = self.review + f"&sample=SAMPLE-PRIVATE-42&machine={self.dev.pk}&page=1"
        self.assertContains(self.browser.get(detail), "Retry this sample now</button>")
        SourceAnalyte.objects.filter(pk=held.pk).update(reason=REJECTED)
        # Retry never sends a value CARE refused, so it is not offered for one.
        self.assertNotContains(self.browser.get(detail), "Retry this sample now<")
        SourceAnalyte.objects.filter(pk=held.pk).update(reason=held.reason)
        with patch(
            "standalone.clinical_views.retry_sample",
            return_value={"posted": 4, "held": 18},
        ) as retry:
            done = self.post(detail, "sample-retry")
            self.assertEqual(done.status_code, 303)
            self.assertContains(
                self.browser.get(done["Location"]), "4 sent to CARE, 18 still on hold."
            )
            device, accession, actor = retry.call_args.args
            self.assertEqual(
                (device.pk, accession, actor),
                (self.dev.pk, "SAMPLE-PRIVATE-42", self.staff),
            )
            self.roles("approve")
            self.assertEqual(self.post(detail, "sample-retry").status_code, 403)
            self.assertEqual(retry.call_count, 1)

    def test_batch_decision_for_selected_tests_leaves_the_rest_held(self):
        self.dev.paused = True
        self.dev.save(update_fields=["paused"])
        unmapped = "No single current order matches this result."
        pdw, mpv, hgb = (self.analyte("review") for _ in range(3))
        for row, code in ((pdw, "PDW"), (mpv, "MPV")):
            SourceAnalyte.objects.filter(pk=row.pk).update(code=code, reason=unmapped)
        SourceAnalyte.objects.filter(pk=hgb.pk).update(code="HGB")
        detail = self.review + f"&sample=SAMPLE-PRIVATE-42&machine={self.dev.pk}&page=1"
        page = self.browser.get(detail)
        self.assertContains(page, "Select all with this reason<span", count=2)
        self.assertContains(page, "5.20 10*3/uL", count=3)
        self.assertContains(page, "4.11 10*3/uL", count=3)
        self.assertNotContains(page, " checked")
        select = next(u for u in Inputs(page.content).links if "select=" in u)
        ticked = self.browser.get(select.replace("&amp;", "&"))
        self.assertContains(ticked, " checked", count=2)

        self.assertEqual(self.post(detail, "batch-preview").status_code, 400)
        preview = self.browser.post(
            detail,
            {
                "csrfmiddlewaretoken": self.csrf,
                "action": "batch-preview",
                "selected": [pdw.pk, mpv.pk],
            },
        )
        self.assertContains(preview, "Decision for 2 selected tests")
        self.assertNotContains(preview, 'value="reprocess"')
        hidden = Inputs(preview.content).lists
        self.assertEqual(hidden["analyte_id"][:2], [str(pdw.pk), str(mpv.pk)])
        self.assertEqual(len(hidden["preview"]), 2)
        body = {
            "csrfmiddlewaretoken": self.csrf,
            "action": "batch-decision",
            "analyte_id": hidden["analyte_id"][:2],
            "preview": hidden["preview"],
            "note": "Platelet indices are not ordered in CARE here.",
        }
        self.assertEqual(
            self.browser.post(detail, {**body, "decision": "reprocess"}).status_code,
            400,
        )
        SourceAnalyte.objects.filter(pk=mpv.pk).update(reason="Changed meanwhile.")
        done = self.browser.post(detail, {**body, "decision": "dismiss"}, follow=True)
        self.assertEqual(done.redirect_chain[-1][0], detail)
        self.assertContains(
            done,
            "1 result dismissed and not sent to CARE. Changed since the preview, so preview again: MPV.",
        )
        dispositions = dict(
            SourceAnalyte.objects.filter(pk__in=[pdw.pk, mpv.pk, hgb.pk]).values_list(
                "code", "disposition"
            )
        )
        self.assertEqual(
            dispositions, {"PDW": "dismissed", "MPV": "review", "HGB": "review"}
        )

    def test_resolve_unknown_requires_bench_outcome_then_separate_rerun(self):
        self.work.status = "unknown"
        self.work.save(update_fields=["status"])
        issue = Issue.objects.create(
            device=self.dev,
            assignment=self.work,
            code="unknown_delivery",
            detail="Original instrument outcome unknown.",
        )
        form = self.browser.get(self.worklist + "&issue=" + str(issue.pk))
        self.assertContains(form, 'id="issue-resolution"')
        self.assertContains(form, "Confirmed bench outcome")
        self.assertEqual(
            self.post(
                self.worklist,
                "resolve",
                issue_id=issue.pk,
                reason="Checked bench.",
                disposition="reviewed",
            ).status_code,
            400,
        )
        response = self.post(
            self.worklist,
            "resolve",
            issue_id=issue.pk,
            reason="Instrument confirmed no run.",
            disposition="not_run",
        )
        self.assertEqual(response.status_code, 303)
        preview = self.post(self.worklist, "prepare-rerun", assignment_id=self.work.pk)
        self.assertContains(preview, "Reason for rerun")
        self.assertEqual(Assignment.objects.count(), 1)
        with patch("standalone.clinical.sync_device"):
            repeat = self.post(
                self.worklist,
                "rerun",
                assignment_id=self.work.pk,
                reason="Bench authorized a repeat.",
            )
        self.assertEqual(repeat.status_code, 303)
        self.assertTrue(Assignment.objects.filter(parent=self.work).exists())

    def test_approve_scanned_alias_link_and_route_against_current_stock_tube(self):
        care = Mock(facility=FACILITY, core=f"facility/{FACILITY}/")
        top = {
            "id": str(self.order),
            "title": "CBC order",
            "activity_definition": {"slug": "cbc"},
            "encounter": {
                "id": str(self.encounter),
                "facility": {"id": FACILITY},
                "patient": {"id": str(self.patient)},
            },
        }
        second = {**top, "id": str(uuid4()), "title": "Additional test"}
        tube = {
            "id": str(self.specimen),
            "accession_identifier": self.work.accession,
            "service_request": top,
        }
        match = (top, tube)
        care.label.side_effect = lambda code: (
            ("found", match) if code == self.work.accession else ("absent", None)
        )
        care.tube.return_value = match
        care.order.side_effect = lambda pk: top if str(pk) == top["id"] else second
        care.orders_for_encounter.return_value = [top, second]
        care.request.return_value = tube
        panel = {
            "observation_result_requirements": [
                {
                    "id": str(self.definition),
                    "title": "White cell count",
                    "facility": {"id": FACILITY},
                }
            ]
        }
        care.panel.return_value = panel
        care.panel_by_slug.return_value = panel
        with patch("standalone.clinical.client", return_value=care):
            scan = self.post(self.worklist, "find-tube", accession=self.work.accession)
            self.assertContains(scan, "Scanned sample ID")
            self.assertContains(scan, "White cell count")
            self.assertContains(scan, "Additional test")
            posted = {"accession": self.work.accession, "specimen_id": self.specimen}
            self.assertEqual(
                self.post(self.worklist, "aliases", **posted, alias="E4").status_code,
                303,
            )
            self.assertContains(
                self.post(self.worklist, "find-tube", accession="E4"),
                self.work.accession,
            )
            posted["service_request_id"] = second["id"]
            self.assertEqual(
                self.post(self.worklist, "tube-links", **posted).status_code, 303
            )
            self.assertEqual(
                self.post(
                    self.worklist,
                    "routes",
                    **posted,
                    definition_id=self.definition,
                    device_id=self.dev.pk,
                ).status_code,
                303,
            )
            self.roles("read")
            self.assertEqual(
                self.post(self.worklist, "aliases", **posted, alias="X4").status_code,
                403,
            )
        self.assertEqual(TubeAlias.objects.count(), 1)
        self.assertEqual(TubeLink.objects.get().approved_by, self.staff)
        self.assertEqual(BenchRoute.objects.get().device, self.dev)
