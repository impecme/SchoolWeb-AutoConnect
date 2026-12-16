import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from schoolnet_autoconnect.cli import main
from schoolnet_autoconnect.config import load_config, merged_config, validate_config


class ConfigTests(unittest.TestCase):
    def test_wifi_recovery_opt_out_requires_a_boolean(self):
        self.assertIs(merged_config()["auto_reconnect_wifi"], True)
        validate_config(merged_config({"auto_reconnect_wifi": False}))
        for invalid in ("false", 0, None):
            with self.assertRaisesRegex(ValueError, "auto_reconnect_wifi"):
                validate_config(merged_config({"auto_reconnect_wifi": invalid}))

    def test_wifi_names_are_optional_and_limited_by_utf8_octets(self):
        for names in (None, [], ["iHBUT", "I HBUT"], ["校园", "a" * 32]):
            validate_config(merged_config({"campus_ssids": names}))
        for names in ("foo", 1, [None], ["  "], ["a\0b"], ["中" * 11]):
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, "campus_ssids"):
                validate_config(merged_config({"campus_ssids": names}))

    def test_load_rejects_invalid_urls_and_runtime_ranges(self):
        cases = [
            ({"portal_base_url": "ftp://172.16.54.18/eportal/"}, "portal_base_url"),
            ({"probe_url": "not-a-url"}, "probe_url"),
            ({"portal_base_url": "http://name:pass@portal.test/eportal/"}, "portal_base_url"),
            ({"login_url": "http://172.16.54.18:99999/index.jsp"}, "login_url"),
            ({"check_interval_seconds": "every minute"}, "check_interval_seconds"),
            ({"check_interval_seconds": 5}, "check_interval_seconds"),
            ({"startup_delay_seconds": 601}, "startup_delay_seconds"),
            ({"max_retries": 0}, "max_retries"),
            ({"timeout_seconds": 121}, "timeout_seconds"),
        ]

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            for values, field in cases:
                with self.subTest(field=field, value=values[field]):
                    path.write_text(
                        json.dumps(values, ensure_ascii=False),
                        encoding="utf-8",
                    )
                    with self.assertRaisesRegex(ValueError, field):
                        load_config(path)

    def test_setup_reports_invalid_portal_without_writing_config(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            error_output = io.StringIO()
            with patch(
                "builtins.input",
                side_effect=["ftp://172.16.54.18/eportal/", "", "student"],
            ), patch(
                "schoolnet_autoconnect.cli.getpass.getpass",
                return_value="secret",
            ), redirect_stderr(error_output):
                result = main(["--config", str(path), "setup"])

            self.assertEqual(result, 1)
            self.assertIn("portal_base_url", error_output.getvalue())
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
