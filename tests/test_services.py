import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from schoolnet_autoconnect import bundle, cli
from schoolnet_autoconnect.config import install_service
from schoolnet_autoconnect.portal import LoginState
from tests.test_reconnect import Campus


# Deliberately in portal order, which differs from the keyboard shortcuts.
OPTIONS = {
    "default": {"serviceName": "default", "serviceShowName": "校园网", "serviceDefault": "true"},
    "DX": {"serviceName": "DX", "serviceShowName": "电信", "serviceDefault": "false"},
    "LT": {"serviceName": "LT", "serviceShowName": "联通", "serviceDefault": "false"},
    "YD": {"serviceName": "YD", "serviceShowName": "移动", "serviceDefault": "false"},
}
CHOICES = (("1", "移动", "YD"), ("2", "电信", "DX"),
           ("3", "联通", "LT"), ("4", "校园网", "default"))


def portal(service):
    campus = Campus(service=service)
    campus.services = {k: dict(v) for k, v in OPTIONS.items()}
    campus.probe_mode = "form"
    return campus


class PortalServices(unittest.TestCase):
    def test_four_choices_override_preselected_and_default_with_one_post(self):
        for _, name, code in CHOICES:
            for value in (name, code, code.swapcase(), "中国" + name if code != "default" else "校园网"):
                with self.subTest(service=value):
                    campus = portal(value)
                    campus.login_html = campus.login_html.replace("校园网", "电信")
                    self.assertEqual(campus.client.login().state, LoginState.VERIFIED)
                    self.assertEqual([p["service"] for p in campus.posts], [[code]])

    def test_auto_prefers_preselection_then_declared_default(self):
        for hidden, expected in (("联通", "LT"), ("中国移动", "YD"), ("", "default")):
            with self.subTest(hidden=hidden):
                campus = portal("auto")
                campus.login_html = campus.login_html.replace("校园网", hidden)
                self.assertTrue(campus.client.login().success)
                self.assertEqual([p["service"] for p in campus.posts], [[expected]])

    def test_resolves_known_aliases_and_returns_live_internal_value(self):
        for name, code, internal in (("中国移动", "YD", "CMCC"), ("中国电信", "DX", "Telecom-01"),
                                     ("中国联通", "LT", "CUCC"), ("校园网", "default", "CampusNet")):
            with self.subTest(code=code):
                campus = portal(code)
                campus.services = [{"serviceName": internal, "serviceShowName": name}]
                self.assertTrue(campus.client.login().success)
                self.assertEqual([p["service"] for p in campus.posts], [[internal]])

    def test_missing_explicit_service_never_uses_hidden_default_or_another_operator(self):
        for _, name, code in CHOICES:
            with self.subTest(code=code):
                campus = portal(name)
                del campus.services[code]
                result = campus.client.login()
                self.assertEqual(result.state, LoginState.MANUAL)
                self.assertIn(name, result.message)
                self.assertFalse(campus.posts)

    def test_ambiguous_or_conflicting_options_do_not_submit(self):
        for other in ({"serviceName": "other", "serviceShowName": "中国移动"},
                      {"serviceName": "YD", "serviceShowName": "电信"}):
            campus = portal("移动")
            campus.services["other"] = other
            self.assertEqual(campus.client.login().state, LoginState.MANUAL)
            self.assertFalse(campus.posts)

    def test_hidden_service_only_allowed_when_it_matches_and_listing_is_absent(self):
        for service, options, sent in (("中国移动", {}, True), ("DX", {}, False),
                                       ("YD", {"bad": {"serviceName": None}}, False)):
            with self.subTest(service=service, options=options):
                campus = portal(service)
                campus.services = options
                campus.login_html = campus.login_html.replace("校园网", "YD")
                campus.client.config["max_retries"] = 1
                self.assertEqual(campus.client.login().success, sent)
                self.assertEqual([p["service"] for p in campus.posts], [["YD"]] if sent else [])

    def test_custom_display_name_and_internal_value_are_preserved(self):
        for value in ("访客", "Guest-123"):
            campus = portal(value)
            campus.services = {"g": {"serviceName": "Guest-123", "serviceShowName": "访客"}}
            self.assertTrue(campus.client.login().success)
            self.assertEqual(campus.posts[0]["service"], ["Guest-123"])


class ServicePicker(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "config.json"
        self.args = ["--config", str(self.path)]
        self.original = {"username": "student", "password_protected": "fixture", "service": "DX",
                         "extra": "keep", "campus_ssids": ["test"]}
        self.path.write_text(json.dumps(self.original), encoding="utf-8")

    def test_setup_all_numbers_names_and_codes(self):
        for number, name, code in CHOICES:
            for choice in (number, name, code.lower()):
                output = io.StringIO()
                with self.subTest(choice=choice), redirect_stdout(output), \
                        patch("builtins.input", side_effect=["", choice, "student"]), \
                        patch("getpass.getpass", return_value="test-only"), \
                        patch.object(cli, "protect", return_value="fixture"):
                    self.assertEqual(cli.main(self.args + ["setup"]), 0)
                    self.assertEqual(json.loads(self.path.read_bytes())["service"], code)
                    self.assertIn(f"{number}. {name}（{code}）", output.getvalue())

    def test_invalid_selection_reprompts_and_custom_value_is_possible(self):
        with redirect_stdout(io.StringIO()), patch("builtins.input", side_effect=["9", "错字", "5", "guest-2"]):
            self.assertEqual(cli._choose_service(), "guest-2")
        with redirect_stdout(io.StringIO()), patch("builtins.input", side_effect=["", "0"]):
            self.assertEqual(cli._choose_service(), "auto")
            self.assertEqual(cli._choose_service("DX"), "auto")

    def test_switch_updates_only_service_and_does_not_request_credentials(self):
        def activate(path, service):
            with install_service(path, service):
                return "test"

        self.assertIn("switch_service_one_click.cmd", bundle.RELEASE_ASSETS)
        for number, name, code in CHOICES:
            for args in (["--choose-service"], ["--service", name]):
                with self.subTest(code=code, args=args), redirect_stdout(io.StringIO()), \
                        patch("builtins.input", side_effect=[number]), patch.object(cli, "get_password", return_value="ok"), \
                        patch.object(cli, "install_and_start", side_effect=activate) as start, \
                        patch("getpass.getpass") as password:
                    self.assertEqual(cli.main(self.args + ["install"] + args), 0)
                    start.assert_called_once_with(self.path.resolve(), code)
                    password.assert_not_called()
                    self.assertEqual(json.loads(self.path.read_bytes()), dict(self.original, service=code))

    def test_cancel_empty_or_interrupted_leaves_monitor_and_file_untouched(self):
        original = self.path.read_bytes()
        for choice in ("", EOFError(), KeyboardInterrupt()):
            with redirect_stdout(io.StringIO()), patch("builtins.input", side_effect=[choice]), \
                    patch.object(cli, "get_password", return_value="ok"), patch.object(cli, "install_and_start") as start:
                self.assertEqual(cli.main(self.args + ["install", "--choose-service"]), 0)
                start.assert_not_called()
                self.assertEqual(self.path.read_bytes(), original)

    def test_failed_switch_restores_old_service_and_other_settings(self):
        def fail(path, service):
            with install_service(path, service):
                self.assertEqual(json.loads(path.read_bytes())["service"], "LT")
                raise OSError("unable to register")

        original = self.path.read_bytes()
        with redirect_stderr(io.StringIO()), patch.object(cli, "get_password", return_value="ok"), \
                patch.object(cli, "install_and_start", side_effect=fail):
            self.assertEqual(cli.main(self.args + ["install", "--service", "中国联通"]), 1)
        self.assertEqual(self.path.read_bytes(), original)
