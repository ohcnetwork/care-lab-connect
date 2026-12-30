"""Installation errors must not replace a working site's secrets or create a partial setup."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from deploy.standalone import configure


class GuidedSetupTest(TestCase):
    def test_missing_clinical_grant_is_reported_before_environment_is_written(self):
        fid = str(uuid4())
        with (
            TemporaryDirectory() as directory,
            patch(
                "builtins.input",
                side_effect=[
                    "https://lab.example",
                    # A mistyped address is asked again, not a reason to start over.
                    "https://api.example/api",
                    "https://api.example",
                    "https://care.example",
                    "test-user",
                ],
            ),
            patch.object(configure.getpass, "getpass", return_value="synthetic"),
            patch.object(
                configure.Stock,
                "request",
                side_effect=[
                    {"access": "synthetic"},
                    {
                        "is_service_account": True,
                        "is_superuser": False,
                        "facilities": [{"id": fid, "name": "Lab"}],
                    },
                    {"id": fid, "permissions": ["can_read_service_request"]},
                ],
            ),
        ):
            output = Path(directory, "site.env")
            with self.assertRaisesRegex(
                configure.SetupError, "can_write_diagnostic_report"
            ):
                configure.configure(output)
            self.assertEqual(list(output.parent.iterdir()), [])

    def test_existing_file_and_invalid_values_preserve_private_configuration(self):
        with TemporaryDirectory() as directory:
            path = Path(directory, "site.env")
            configure.write_private(path, {"KEY": "real-value"})
            with self.assertRaises(FileExistsError):
                configure.write_private(path, {"KEY": "new-value"})
            self.assertEqual(path.read_text(), 'KEY="real-value"\n')
            with self.assertRaises(configure.SetupError):
                configure.write_private(path.parent / "second.env", {"KEY": "x\nY=z"})
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_scope_choices_preserve_distinct_facility_identifiers(self):
        rows = [
            {"name": "Central", "id": str(uuid4())},
            {"name": "West", "id": str(uuid4())},
        ]
        with patch("builtins.input", side_effect=["0", "1,3", "2,1,2"]):
            self.assertEqual(
                configure.select(rows, "locations", multiple=True),
                [(r["id"], r["name"]) for r in rows],
            )
        for row in rows:
            row["name"] = "Collection room"
        with (
            patch("builtins.print") as display,
            patch("builtins.input", return_value="2"),
        ):
            selected = configure.select(rows, "locations", multiple=True)
        ordered_ids = sorted(r["id"] for r in rows)
        self.assertEqual(selected, [(ordered_ids[1], "Collection room")])
        for i, key in enumerate(ordered_ids, 1):
            display.assert_any_call(f"  {i}. Collection room ({key})")
