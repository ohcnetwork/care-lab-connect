import re
import unittest
from importlib.resources import files

from labconnect.protocol import ProtocolError, get_profile, parse_query
from labconnect.protocol.drivers import Driver, driver_names, get_driver


class DriverRegistryTests(unittest.TestCase):
    def test_every_profile_loads_with_a_registered_driver(self):
        self.assertTrue({"lc-astm-serial", "lc-hl7-2.5.1"} <= set(driver_names()))
        for path in files("profiles").iterdir():
            if re.fullmatch(r"[a-z0-9-]+-v[0-9]+\.json", path.name):
                with self.subTest(path.name):
                    profile = get_profile(path.name.removesuffix(".json"))
                    self.assertIn(profile["driver"], driver_names())

    def test_unknown_driver_is_a_protocol_error(self):
        with self.assertRaisesRegex(ProtocolError, "unknown_driver"):
            get_driver("no-such-driver")

    def test_driver_config_must_match_the_driver(self):
        cfg = get_profile("cbc-hl7-v1")
        cfg["driver_config"] = {"anything": 1}
        with self.assertRaisesRegex(ProtocolError, "unexpected_driver_config"):
            get_driver(cfg["driver"]).check_profile(cfg)

    def test_missing_direction_in_a_driver_is_unsupported(self):
        self.assertRaisesRegex(
            ProtocolError, "query_unsupported", Driver().parse_query, {}, b""
        )
        # The shared capability rule applies before the driver is asked.
        with self.assertRaisesRegex(ProtocolError, "query_unsupported"):
            parse_query("chem-astm-v1", b"")
