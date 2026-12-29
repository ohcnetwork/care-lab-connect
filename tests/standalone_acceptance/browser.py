"""Operate the installed Django console with scripts disabled, then review the report in stock CARE."""

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

from tests.standalone_acceptance.browser_setup import machine_setup, native_gateway
from tests.standalone_acceptance.client import ROOT, STATE, load, loopback, private_json

SECTIONS = (
    "Bench overview",
    "Worklist",
    "Clinical review",
    "Settings",
)


def visit(page, name):
    page.get_by_role("navigation", name="Lab Connect sections").get_by_role(
        "link", name=name, exact=True
    ).click()
    page.wait_for_load_state("load")
    expect(
        page.get_by_role("navigation", name="Lab Connect sections").get_by_role(
            "link", name=name, exact=True
        )
    ).to_have_attribute("aria-current", "page")


def stock_review(browser, care, url, shot):
    # CARE uses its own client-side application and its own human clinician.
    context = browser.new_context(viewport={"width": 1440, "height": 1000})
    context.route(
        "**/*",
        lambda route: (
            route.continue_()
            if urlsplit(route.request.url).netloc == urlsplit(care).netloc
            else route.abort()
        ),
    )
    try:
        page = context.new_page()
        page.goto(care + "/login")
        doctor = load("care-actor.json")
        page.locator('input[name="username"]').fill(doctor["username"])
        page.locator('input[name="password"]').fill(doctor["password"])
        with page.expect_response(
            lambda r: (
                r.request.method == "POST"
                and urlsplit(r.url).path.endswith("/auth/login/")
            )
        ) as login:
            page.locator('form button[type="submit"]').click()
        assert login.value.ok
        page.wait_for_function('Boolean(localStorage.getItem("care_access_token"))')
        page.goto(url)
        expect(page.get_by_text("Test Results", exact=True).first).to_be_visible(
            timeout=20000
        )
        expect(page.get_by_text("Preliminary", exact=True).first).to_be_visible()
        expect(
            page.get_by_role("row")
            .filter(has_text=re.compile(r"14(?:\.0+)?\s*g/dL"))
            .first
        ).to_be_visible()
        shot("stock-care-report", page)
    finally:
        context.close()


def operator_journey(browser, app, care, shot, passed):
    account = load("operator.json")
    seed = load("seed.json")
    assert account["facility_id"] == seed["facility_id"]
    facility = app + "/facilities/" + seed["facility_id"]
    context = browser.new_context(
        java_script_enabled=False,
        service_workers="block",
        viewport={"width": 1440, "height": 1000},
    )
    posts, app_requests = [], []
    care_navigations = []
    styles = {}

    def observe_styles(response):
        parsed = urlsplit(response.url)
        if (
            parsed.netloc == urlsplit(app).netloc
            and response.request.resource_type == "stylesheet"
        ):
            styles[parsed.path] = response.status

    def inspect(request):
        location = urlsplit(request.url)
        if location.netloc == urlsplit(app).netloc:
            app_requests.append((location.path, request.resource_type))
            if request.method == "POST":
                fields = parse_qs(request.post_data or "")
                posts.append(
                    bool(fields.get("csrfmiddlewaretoken"))
                    and "authorization" not in request.headers
                )
        if location.netloc == urlsplit(care).netloc and request.is_navigation_request():
            headers = request.all_headers()
            care_navigations.append(
                not any(key in headers for key in ("authorization", "referer"))
                and "labconnect_session" not in headers.get("cookie", "")
                and "labconnect_csrf" not in headers.get("cookie", "")
            )

    context.on("request", inspect)
    context.on("response", observe_styles)
    context.route(
        "**/*",
        lambda route: (
            route.continue_()
            if urlsplit(route.request.url).netloc
            in {urlsplit(app).netloc, urlsplit(care).netloc}
            else route.abort()
        ),
    )
    page = context.new_page()
    page.set_default_timeout(12000)
    try:
        page.goto(app)
        expect(page.get_by_label("Username", exact=True)).to_be_visible()
        assert urlsplit(page.url).path.rstrip("/") == "/login"
        page.get_by_label("Username", exact=True).fill(account["username"])
        page.get_by_label("Password", exact=True).fill(account["password"])
        page.get_by_role("button", name="Sign in", exact=True).click()
        expect(
            page.get_by_role("heading", name="Bench overview", exact=True)
        ).to_be_visible()
        assert urlsplit(page.url).path.rstrip("/") == urlsplit(facility).path
        expect(page.get_by_text("Analyzers", exact=True).first).to_be_visible()
        assert page.locator("script[src]").count() == 0
        page.wait_for_load_state("load")
        for asset in ("care-tokens.css", "console.css"):
            assert styles.get("/static/standalone/" + asset) == 200, (
                f"Missing stylesheet {asset}"
            )
        shot("standalone-overview", page)
        passed.append(
            "Signed into the local Django console with JavaScript disabled and reached the facility bench overview"
        )

        page.set_viewport_size({"width": 390, "height": 844})
        for name in SECTIONS:
            visit(page, name)
            assert page.evaluate(
                "document.documentElement.scrollWidth <= innerWidth + 1"
            ), f"{name} overflows the mobile viewport"
            if name == "Bench overview":
                shot("standalone-mobile", page)
        page.set_viewport_size({"width": 1440, "height": 1000})
        visit(page, "Settings")
        previous = page.url
        visit(page, "Worklist")
        page.go_back()
        assert page.url == previous
        page.reload()
        passed.append(
            "Navigated four sections on a narrow screen and restored a server-rendered page from browser history"
        )

        machine_setup(page, seed, shot)
        passed.append(
            "Verified real CARE specimen and observation requirements, a conflicting assay mapping, and a saved machine activity after reload"
        )
        visit(page, "Settings")
        native_gateway(page, app)
        passed.append(
            "Issued a gateway credential through an HTML form, authenticated a real native Go process over TLS and revoked it"
        )
        visit(page, "Worklist")
        sample = seed["orders"]["send"]
        scan = page.get_by_label("Sample ID or short barcode", exact=True)
        scan.fill(sample["accession"])
        page.get_by_role("button", name="Find tube", exact=True).click()
        expect(
            page.get_by_role("status").filter(has_text="Scanned sample ID")
        ).to_contain_text(sample["accession"])
        alias = "S" + sample["specimen"].replace("-", "")[-6:]
        assert len(alias) < len(sample["accession"])
        page.get_by_label("Short barcode", exact=True).fill(alias)
        page.get_by_role("button", name="Approve short barcode", exact=True).click()
        expect(page.get_by_text("Short barcode approved.", exact=True)).to_be_visible()
        scan.fill(alias)
        page.get_by_role("button", name="Find tube", exact=True).click()
        expect(
            page.get_by_role("status").filter(has_text="Scanned sample ID")
        ).to_contain_text(sample["accession"])
        passed.append(
            "Approved a short barcode and resolved it back to the original collected CARE tube"
        )

        page.get_by_label("Find sample ID", exact=True).fill(sample["accession"])
        page.get_by_role("button", name="Apply filters", exact=True).click()
        row = (
            page.get_by_role("row")
            .filter(has_text=sample["accession"])
            .filter(has=page.get_by_role("link", name="View CARE report"))
            .first
        )
        report_url = row.get_by_role("link", name="View CARE report").get_attribute(
            "href"
        )
        assert report_url and urlsplit(report_url).netloc == urlsplit(care).netloc
        assert re.fullmatch(
            r".*/diagnostic_reports/[0-9a-f-]+/?", urlsplit(report_url).path
        )
        order_url = row.get_by_role("link", name="Open CARE order").first.get_attribute(
            "href"
        )
        assert order_url and urlsplit(order_url).netloc == urlsplit(care).netloc
        row.get_by_role("button", name="Where this result came from").first.click()
        expect(
            page.get_by_role("heading", name="Where this result came from", exact=True)
        ).to_be_visible()
        expect(
            page.get_by_text(re.compile(r"14(?:\.0+)?\s*g/dL")).first
        ).to_be_visible()
        shot("standalone-worklist", page)
        passed.append(
            "Matched the machine’s work item and 14 g/dL haemoglobin reading to its stock CARE order and report"
        )
        with context.expect_event(
            "request",
            predicate=lambda r: r.is_navigation_request() and r.url == report_url,
        ):
            page.locator(f'a[href="{report_url}"]').first.click()
        assert care_navigations and all(care_navigations)
        stock_review(browser, care, report_url, shot)
        passed.append(
            "Followed the stock CARE link without Lab Connect credentials and reviewed the preliminary result with a clinical account"
        )

        page.goto(facility)
        peer = context.new_page()
        peer.goto(facility)
        expect(
            peer.get_by_role("heading", name="Bench overview", exact=True)
        ).to_be_visible()
        page.get_by_role("button", name="Sign out", exact=True).click()
        expect(page.get_by_label("Password", exact=True)).to_be_visible()
        peer.reload()
        expect(peer.get_by_label("Password", exact=True)).to_be_visible()
        assert len(posts) >= 10 and all(posts)
        assert not any(
            t in {"xhr", "fetch", "script"} or p.startswith("/api/")
            for p, t in app_requests
        )
        passed.append(
            "Verified CSRF on HTML submissions, zero browser API or script requests to Lab Connect and protected pages after sign-out"
        )
        return {
            "operator_form_posts": len(posts),
            "operator_script_requests": 0,
            "operator_api_requests": 0,
            "stock_care_dashboard_session_shared": False,
        }
    finally:
        context.close()


def main():
    if os.getenv("LABCONNECT_DEMO") != "true":
        raise RuntimeError(
            "Run the browser journey only against the isolated synthetic demonstration"
        )
    app = loopback("LABCONNECT_URL", "http://127.0.0.1:3000")
    care = loopback("CARE_WEB_URL", "http://localhost:3001")
    assert urlsplit(care).hostname != urlsplit(app).hostname, (
        "Use distinct synthetic cookie hosts"
    )
    output = Path(
        os.getenv("LAB_UI_EVIDENCE", ROOT / "evidence" / "standalone-operator.json")
    )
    movie = Path(
        os.getenv("LAB_UI_MOVIE", ROOT / "evidence" / "standalone-console.mp4")
    )
    shots = Path(os.getenv("LAB_UI_SCREENSHOTS", STATE / "screenshots"))
    shots.mkdir(parents=True, exist_ok=True)
    events: list[str] = []
    evidence = {
        "status": "running",
        "stack": "Django templates and HTML forms",
        "operator_javascript": False,
        "events": events,
    }
    private_json(output, evidence)
    try:
        with tempfile.TemporaryDirectory() as folder, sync_playwright() as pw:
            frames: list[Path] = []

            def shot(name, page):
                path = shots / (name + ".png")
                page.screenshot(path=path, animations="disabled")
                copy = Path(folder) / f"frame-{len(frames):02d}.png"
                shutil.copyfile(path, copy)
                frames.append(copy)

            with pw.chromium.launch(
                executable_path=os.getenv("CHROMIUM_PATH") or shutil.which("chromium"),
                args=["--disable-dev-shm-usage"],
            ) as browser:
                evidence["chromium"] = browser.version
                evidence.update(operator_journey(browser, app, care, shot, events))
            movie.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-loglevel",
                    "error",
                    "-y",
                    "-framerate",
                    "1/3",
                    "-i",
                    f"{folder}/frame-%02d.png",
                    "-vf",
                    "scale=1152:720:force_original_aspect_ratio=decrease,pad=1152:720:(ow-iw)/2:(oh-ih)/2",
                    "-c:v",
                    "libx264",
                    "-r",
                    "12",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    str(movie),
                ],
                check=True,
            )
        evidence["status"] = "pass"
        print(f"Passed {len(events)} server-rendered operator browser checks.")
    except Exception as exc:
        evidence.update(status="failed", error=type(exc).__name__)
        raise
    finally:
        private_json(output, evidence)


if __name__ == "__main__":
    main()
