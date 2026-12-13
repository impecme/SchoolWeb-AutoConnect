import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from schoolnet_autoconnect.link import CampusLink
from schoolnet_autoconnect.portal import (
    EPortalClient,
    HttpResponse,
    double_url_encode,
    rsa_encrypt_js,
)
from schoolnet_autoconnect.windows import (
    _startup_script_content,
    _task_command,
    install_task,
)


LOGIN_HTML = """
<html><body>
<input id="username" name="username" />
<input id="pwd" name="pwd" type="password" />
<input id="passwordEncrypt" value="false" />
<input id="net_access_type" value="校园网" />
<script src="AuthInterFace.js"></script>
</body></html>
"""


def make_client(**overrides):
    config = {
        "portal_base_url": "http://172.16.54.18/eportal/",
        "login_url": "http://172.16.54.18/eportal/index.jsp?wlanuserip=10.0.0.2&wlanacname=test",
        "probe_url": "http://probe.test/connecttest.txt",
        "probe_expected_body": "Microsoft Connect Test",
        "service": "校园网",
        "username": "student",
        "password_encrypt": "false",
        "password": "secret",
        "timeout_seconds": 1,
        "max_retries": 1,
    }
    config.update(overrides)
    client = EPortalClient(config, config.get("password", ""), logging.getLogger("test"))
    client._select_link = lambda host: CampusLink(7, "WLAN", "192.0.2.7")
    client._read_ssid = lambda index: b"iHBUT"
    client._fetch_page_info = lambda login_url, query_string: {}
    return client


class PortalTests(unittest.TestCase):
    def test_double_url_encode_matches_javascript_style(self):
        self.assertEqual(double_url_encode("校园网"), "%25E6%25A0%25A1%25E5%259B%25AD%25E7%25BD%2591")

    def test_payload_contains_double_encoded_eportal_fields(self):
        client = make_client()
        payload = client._build_login_payload(
            client.config["login_url"], LOGIN_HTML
        ).decode("ascii")
        self.assertIn("userId=student", payload)
        self.assertIn("password=secret", payload)
        self.assertIn("service=%25E6%25A0%25A1%25E5%259B%25AD%25E7%25BD%2591", payload)
        self.assertIn("wlanuserip%253D10.0.0.2%2526wlanacname%253Dtest", payload)
        self.assertIn("passwordEncrypt=false", payload)

    def test_page_info_maps_display_name_and_supplies_rsa_settings(self):
        client = make_client(password_encrypt="auto", service="校园网")
        client._fetch_page_info = lambda login_url, query_string: {
            "passwordEncrypt": "true",
            "publicKeyExponent": "11",
            "publicKeyModulus": "c34f1234",
            "service": {
                "default": {
                    "serviceName": "default",
                    "serviceShowName": "校园网",
                    "serviceDefault": "true",
                }
            },
        }
        payload = client._build_login_payload(
            client.config["login_url"],
            '<input id="username"><input id="pwd" type="password">',
        ).decode("ascii")
        self.assertIn("service=default", payload)
        self.assertIn("passwordEncrypt=true", payload)
        self.assertNotIn("password=secret", payload)

    def test_probe_detects_expected_body_as_online(self):
        client = make_client()
        with patch.object(
            client,
            "_request",
            return_value=HttpResponse(200, "http://probe.test/connecttest.txt", b"Microsoft Connect Test"),
        ):
            self.assertTrue(client.probe().online)

    def test_probe_detects_portal_login_page_as_offline(self):
        client = make_client()
        with patch.object(
            client,
            "_request",
            return_value=HttpResponse(
                200,
                "http://172.16.54.18/eportal/index.jsp?mac=abc",
                LOGIN_HTML.encode("gbk"),
            ),
        ):
            self.assertFalse(client.probe().online)

    def test_admin_login_page_is_not_treated_as_user_portal(self):
        admin_html = '<input id="username"><input id="pwd"><script src="admin/login.js"></script>'
        self.assertFalse(
            EPortalClient._looks_like_login_page(
                "http://172.16.54.18/eportal/", admin_html
            )
        )

    def test_login_page_detection_accepts_single_quoted_attributes(self):
        html = "<input id='username'><input name='pwd'><script src='AuthInterFace.js'></script>"
        self.assertTrue(
            EPortalClient._looks_like_login_page(
                "http://172.16.54.18/eportal/index.jsp", html
            )
        )

    def test_successful_login_is_verified_by_a_follow_up_probe(self):
        client = make_client(max_retries=1)
        offline = HttpResponse(
            200,
            "http://172.16.54.18/eportal/index.jsp?mac=abc",
            LOGIN_HTML.encode("gbk"),
        )
        auth_result = HttpResponse(
            200,
            "http://172.16.54.18/eportal/InterFace.do?method=login",
            b'{"result":"success","message":"ok","userIndex":"test-index"}',
        )
        online = HttpResponse(
            200,
            "http://probe.test/connecttest.txt",
            b"Microsoft Connect Test",
        )
        with patch.object(
            client, "_request", side_effect=[
                offline, auth_result, HttpResponse(200, "http://1.1.1.1/", b""), online
            ]
        ):
            result = client.login()
        self.assertTrue(result.success)
        self.assertEqual(result.user_index, "test-index")

    def test_login_refuses_to_submit_credentials_to_another_host(self):
        client = make_client(
            login_url="http://malicious.test/eportal/index.jsp?mac=abc",
            max_retries=1,
        )
        login_page = HttpResponse(
            200,
            "http://malicious.test/eportal/index.jsp?mac=abc",
            LOGIN_HTML.encode("gbk"),
        )
        auth_result = HttpResponse(
            200,
            "http://malicious.test/eportal/InterFace.do?method=login",
            b'{"result":"success","message":"ok"}',
        )
        online = HttpResponse(
            200,
            "http://probe.test/connecttest.txt",
            b"Microsoft Connect Test",
        )

        with patch.object(
            client,
            "_request",
            side_effect=[login_page, login_page, auth_result, online],
        ) as request:
            result = client.login()

        self.assertFalse(result.success)
        self.assertIn("主机", result.message)
        self.assertFalse(any(call.kwargs.get("method") == "POST" for call in request.call_args_list))

    def test_scheduled_task_command_keeps_custom_config_path(self):
        command = _task_command(Path(r"C:\Users\student\AppData\Local\SchoolWebAutoConnect\config.json"))
        self.assertIn("--config", command)
        self.assertIn("config.json", command)
        self.assertTrue(command.endswith('watch'))

    def test_frozen_task_command_runs_the_packaged_exe(self):
        with patch("schoolnet_autoconnect.windows.sys.frozen", True, create=True):
            command = _task_command(
                Path(r"C:\Users\student\AppData\Local\SchoolWebAutoConnect\config.json")
            )
        self.assertIn("--config", command)
        self.assertNotIn("autoconnect.py", command)
        self.assertTrue(command.endswith("watch"))

    def test_startup_script_keeps_hidden_watch_command(self):
        script = _startup_script_content(
            Path(r"C:\Users\student\AppData\Local\SchoolWebAutoConnect\config.json")
        )
        self.assertIn("WScript.Shell", script)
        self.assertIn("pythonw.exe", script)
        self.assertIn("config.json", script)
        self.assertIn("watch", script)

    def test_install_falls_back_when_task_scheduler_denies_access(self):
        with tempfile.TemporaryDirectory() as directory:
            startup_path = Path(directory) / "Startup" / "SchoolWebAutoConnect.vbs"
            with patch(
                "schoolnet_autoconnect.windows._register_logon_task",
                return_value=SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr="ERROR: Access is denied.",
                ),
            ), patch("schoolnet_autoconnect.windows.installed_app_root", return_value=Path(directory) / "app"), patch(
                "schoolnet_autoconnect.windows._task_result",
                return_value=SimpleNamespace(returncode=1, stdout="", stderr="Cannot find the file specified"),
            ), patch(
                "schoolnet_autoconnect.windows._startup_script_path",
                return_value=startup_path,
            ):
                mode = install_task(Path(r"C:\Users\student\config.json"))
            self.assertIn("启动文件夹", mode)
            self.assertTrue(startup_path.exists())

    def test_rsa_output_is_deterministic(self):
        # Small public key used only to verify the packing/format contract.
        first = rsa_encrypt_js("ab", "11", "c34f1234")
        second = rsa_encrypt_js("ab", "11", "c34f1234")
        self.assertEqual(first, second)
        self.assertRegex(first, r"^[0-9a-f]+(?: [0-9a-f]+)*$")


if __name__ == "__main__":
    unittest.main()
