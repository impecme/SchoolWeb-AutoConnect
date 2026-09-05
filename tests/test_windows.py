import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from schoolnet_autoconnect.windows import install_task, uninstall_task


class WindowsInstallTests(unittest.TestCase):
    def test_frozen_install_uses_stable_versioned_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "download" / "SchoolWebAutoConnect.exe"
            source.parent.mkdir()
            source.write_bytes(b"MZ-test-executable")
            config = root / "Local" / "SchoolWebAutoConnect" / "config.json"
            config.parent.mkdir(parents=True)
            config.write_text("{}", encoding="utf-8")
            startup = (
                root
                / "Roaming"
                / "Microsoft"
                / "Windows"
                / "Start Menu"
                / "Programs"
                / "Startup"
                / "SchoolWebAutoConnect.vbs"
            )
            expected = (
                root
                / "Local"
                / "SchoolWebAutoConnect"
                / "app"
                / "0.2.0"
                / "SchoolWebAutoConnect.exe"
            )

            with patch.dict(
                "os.environ",
                {
                    "LOCALAPPDATA": str(root / "Local"),
                    "APPDATA": str(root / "Roaming"),
                },
            ), patch("schoolnet_autoconnect.windows.sys.frozen", True, create=True), patch(
                "schoolnet_autoconnect.windows.sys.executable", str(source)
            ), patch(
                "schoolnet_autoconnect.windows.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr="ERROR: Access is denied.",
                ),
            ):
                mode = install_task(config)

            self.assertIn("启动文件夹", mode)
            self.assertEqual(expected.read_bytes(), source.read_bytes())
            script = startup.read_text(encoding="utf-16")
            self.assertIn(str(expected), script)
            self.assertNotIn(str(source), script)

    def test_uninstall_reports_access_denied_after_removing_startup_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            startup = (
                root
                / "Roaming"
                / "Microsoft"
                / "Windows"
                / "Start Menu"
                / "Programs"
                / "Startup"
                / "SchoolWebAutoConnect.vbs"
            )
            startup.parent.mkdir(parents=True)
            startup.write_text("owned by test", encoding="utf-8")

            with patch.dict(
                "os.environ",
                {
                    "LOCALAPPDATA": str(root / "Local"),
                    "APPDATA": str(root / "Roaming"),
                },
            ), patch(
                "schoolnet_autoconnect.windows.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr="ERROR: Access is denied.",
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "Access is denied"):
                    uninstall_task()

            self.assertFalse(startup.exists())

    def test_uninstall_removes_installed_program_when_task_is_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app_root = root / "Local" / "SchoolWebAutoConnect" / "app"
            installed = app_root / "0.2.0" / "SchoolWebAutoConnect.exe"
            installed.parent.mkdir(parents=True)
            installed.write_bytes(b"installed")
            config = root / "Local" / "SchoolWebAutoConnect" / "config.json"
            config.write_text("{}", encoding="utf-8")
            startup = (
                root
                / "Roaming"
                / "Microsoft"
                / "Windows"
                / "Start Menu"
                / "Programs"
                / "Startup"
                / "SchoolWebAutoConnect.vbs"
            )
            startup.parent.mkdir(parents=True)
            startup.write_text("owned by test", encoding="utf-8")

            with patch.dict(
                "os.environ",
                {
                    "LOCALAPPDATA": str(root / "Local"),
                    "APPDATA": str(root / "Roaming"),
                },
            ), patch(
                "schoolnet_autoconnect.windows.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr="ERROR: The system cannot find the file specified.",
                ),
            ):
                uninstall_task()

            self.assertFalse(startup.exists())
            self.assertFalse(app_root.exists())
            self.assertTrue(config.exists())

    def test_installed_executable_can_schedule_its_own_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app_root = root / "Local" / "SchoolWebAutoConnect" / "app"
            installed = app_root / "0.2.0" / "SchoolWebAutoConnect.exe"
            installed.parent.mkdir(parents=True)
            installed.write_bytes(b"installed")

            with patch.dict(
                "os.environ",
                {
                    "LOCALAPPDATA": str(root / "Local"),
                    "APPDATA": str(root / "Roaming"),
                },
            ), patch(
                "schoolnet_autoconnect.windows.sys.executable", str(installed)
            ), patch(
                "schoolnet_autoconnect.windows.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr="ERROR: The system cannot find the file specified.",
                ),
            ), patch("schoolnet_autoconnect.windows.subprocess.Popen") as launch:
                uninstall_task()

            cleanup_scripts = list(
                (root / "Local" / "SchoolWebAutoConnect").glob("cleanup-*.vbs")
            )
            self.assertEqual(len(cleanup_scripts), 1)
            self.assertIn(str(app_root), cleanup_scripts[0].read_text(encoding="utf-16"))
            launch.assert_called_once()


if __name__ == "__main__":
    unittest.main()
