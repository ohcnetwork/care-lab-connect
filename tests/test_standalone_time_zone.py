"""Times are stored in UTC and shown in the lab's zone."""

import os
import subprocess
import sys
from datetime import UTC, datetime

from django.test import SimpleTestCase, override_settings

from standalone.templatetags.console_display import display_time


def startup_zone(value):
    env = {k: v for k, v in os.environ.items() if k != "LABCONNECT_TIME_ZONE"}
    if value is not None:
        env["LABCONNECT_TIME_ZONE"] = value
    return subprocess.run(
        [sys.executable, "-c", "import lc_server.settings as s; print(s.TIME_ZONE)"],
        env=env,
        capture_output=True,
        text=True,
    )


class TimeZoneTest(SimpleTestCase):
    def test_startup_setting(self):
        self.assertEqual(startup_zone("Asia/Colombo").stdout.strip(), "Asia/Colombo")
        self.assertEqual(startup_zone(None).stdout.strip(), "UTC")
        for bad in ("Mars/Olympus", "../etc"):
            run = startup_zone(bad)
            self.assertNotEqual(run.returncode, 0)
            self.assertIn("LABCONNECT_TIME_ZONE", run.stderr)

    @override_settings(TIME_ZONE="Asia/Kolkata")
    def test_console_shows_lab_time(self):
        when = datetime(2026, 1, 5, 8, 35, tzinfo=UTC)
        self.assertEqual(display_time(when), "05\u00a0Jan\u00a02026, 14:05\u00a0IST")
        self.assertEqual(
            display_time(when.isoformat()), "05\u00a0Jan\u00a02026, 14:05\u00a0IST"
        )
        self.assertEqual(display_time(None), "—")
