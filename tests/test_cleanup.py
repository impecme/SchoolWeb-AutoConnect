import ctypes
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from schoolnet_autoconnect import __version__, bundle, cleanup, windows
from tests.test_windows import write_bundle


class RetentionTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        temp = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, LOCALAPPDATA=temp))
        self.images = stack.enter_context(patch.object(cleanup, "_running_images", return_value=set()))
        self.recycle = stack.enter_context(patch.object(cleanup, "_recycle"))
        self.active = windows.installed_executable_path().parent
        self.root = self.active.parent
        self.root.mkdir(parents=True)
        self.config = self.root.parent / "config.json"
        self.config.write_bytes(b"{}")

    def runtime(self, version, *, backup=None, **kwargs):
        name = version if backup is None else f".previous-{version}-{backup * 32}"
        path = self.root / name
        write_bundle(path, version=version, **kwargs)
        return path

    def apply(self):
        cleanup._cleanup_after_install(self.config, self.active / bundle.EXECUTABLE_NAME)

    def test_preview_before_install_then_only_known_old_runtimes_reach_shell(self):
        previous = self.runtime("0.2.5")
        duplicate = self.runtime("0.2.5", backup="a", dll=b"older release")
        script = windows._startup_script_content(self.config, previous / bundle.EXECUTABLE_NAME, wait=True)
        (duplicate / "watch.vbs").write_bytes(script.encode("utf-16"))
        old = self.runtime("0.2.4")
        legacy = [self.root / f"0.2.{i}" for i in range(4)]
        for directory in legacy:
            directory.mkdir()
            (directory / bundle.EXECUTABLE_NAME).write_bytes(b"onefile")
        script = windows._startup_script_content(self.config, legacy[-1] / bundle.EXECUTABLE_NAME)
        script = script.replace("shell.Run ", "WScript.Quit shell.Run(").replace(", 0, False", ", 0, True)")
        (legacy[-1] / "watch.vbs").write_bytes(script.encode("utf-16"))
        unrelated = [self.root / name for name in ("source", "build", "release", "0.1.0", "99.0.0",
                                                   ".install-temp", ".previous-0.2.5-bad")]
        for path in unrelated:
            path.mkdir()
        data = [self.root / "release.zip", self.root.parent / "password-mode-cache.json",
                self.root.parent / "settings.json", self.root.parent / "schoolnet_autoconnect.log"]
        for path in data:
            path.write_bytes(b"keep")

        with patch.object(cleanup, "_legacy_image_matches", return_value=True):
            plan = cleanup.preview_app_cleanup()
            self.assertEqual((plan.active, plan.rollback), (self.active, previous))
            self.assertCountEqual(plan.candidates, [*legacy, old, duplicate])
            self.assertCountEqual(plan.skipped, [*unrelated, data[0]])
            self.recycle.assert_not_called()
            self.assertFalse(self.active.exists())
            self.runtime(__version__)
            with self.assertLogs("schoolnet_autoconnect", "WARNING"):
                self.apply()
        self.assertCountEqual([call.args[0] for call in self.recycle.call_args_list], plan.candidates)
        self.assertTrue(all(path.read_bytes() == b"keep" for path in data))
        self.assertEqual(self.config.read_bytes(), b"{}")

    def test_numeric_versions_and_damaged_newer_versions(self):
        with patch.object(cleanup, "__version__", "0.2.12"):
            latest = self.runtime("0.2.10")
            older = self.runtime("0.2.9")
            corrupt = self.runtime("0.2.11")
            (corrupt / "_internal/python313.dll").write_bytes(b"changed")
            wrong = self.runtime("0.2.8")
            write_bundle(wrong, version="0.2.7")
            future = self.runtime("0.2.13")
            plan = cleanup.preview_app_cleanup()
            self.assertEqual(plan.rollback, latest)
            self.assertEqual(plan.candidates, [older])
            self.assertCountEqual(plan.skipped, [corrupt, wrong, future])

    def test_current_backup_requires_identical_runtime_and_normal_prior_rollback(self):
        self.runtime(__version__)
        match = self.runtime(__version__, backup="a")
        rebuilt = self.runtime(__version__, backup="b", dll=b"different")
        sole_prior = self.runtime("0.2.5", backup="c")
        with self.assertLogs("schoolnet_autoconnect", "WARNING"):
            self.apply()
        self.recycle.assert_not_called()
        previous = self.runtime("0.2.4")
        plan = cleanup.preview_app_cleanup()
        self.assertEqual(plan.rollback, previous)
        self.assertEqual(plan.candidates, [match])
        self.assertCountEqual(plan.skipped, [rebuilt, sole_prior])

    def test_unrecognized_files_hardlinks_empty_directories_and_wrapper_are_protected(self):
        rollback = self.runtime("0.2.5")
        for index, extra in enumerate(("personal.txt", "_internal/extra.pyd", "watch.vbs", "empty", "link")):
            directory = self.runtime("0.2.4", backup=str(index))
            if extra == "empty":
                (directory / "_internal/empty").mkdir()
            elif extra == "link":
                os.link(directory / bundle.EXECUTABLE_NAME, self.root.parent / "linked")
            else:
                (directory / extra).write_bytes(b"private")
        plan = cleanup.preview_app_cleanup()
        self.assertEqual(plan.rollback, rollback)
        self.assertEqual(len(plan.skipped), 5)
        self.assertFalse(plan.candidates)

    def test_running_images_custom_config_and_relative_or_absolute_logs_are_protected(self):
        self.runtime("0.2.5")
        old = self.runtime("0.2.4")
        self.images.return_value = {old / bundle.EXECUTABLE_NAME}
        self.assertIn(old, cleanup.preview_app_cleanup().skipped)
        self.images.return_value = set()
        for value in (str(old / "custom.log"), "../0.2.4/monitor.log"):
            self.config.write_text(json.dumps({"log_path": value}), encoding="utf-8")
            self.assertIn(old, cleanup.preview_app_cleanup().skipped)
        self.config.write_bytes(b"{}")
        self.assertIn(old, cleanup.preview_app_cleanup(old / bundle.MANIFEST).skipped)

    def test_recycle_unavailable_has_no_delete_fallback(self):
        self.runtime(__version__)
        self.runtime("0.2.5")
        old = self.runtime("0.2.4")
        self.recycle.side_effect = OSError("no recycle bin")
        with self.assertLogs("schoolnet_autoconnect", "WARNING") as logs:
            self.apply()
        self.recycle.assert_called_once()
        self.assertIn("no recycle bin", logs.output[0])
        self.assertTrue((old / bundle.EXECUTABLE_NAME).is_file())

    def test_shell_guard_rechecks_paths_content_running_images_and_rollback(self):
        self.runtime(__version__)
        previous = self.runtime("0.2.5")
        old = self.runtime("0.2.4")
        self.apply()
        path, check = self.recycle.call_args.args
        self.assertEqual(path, old)
        check(path)
        for unsafe in (self.active, previous, self.root.parent / "0.2.4"):
            with self.assertRaises(ValueError):
                check(unsafe)
        self.images.return_value = {old / bundle.EXECUTABLE_NAME}
        with self.assertRaises(ValueError):
            check(old)
        self.images.return_value = set()
        (old / "user.txt").write_bytes(b"new")
        with self.assertRaises(ValueError):
            check(old)
        (old / "user.txt").unlink()
        moved = old.rename(self.root / "saved")
        self.runtime("0.2.4")
        with self.assertRaises(ValueError):
            check(old)
        old.rename(self.root / "replacement")
        moved.rename(old)
        (previous / bundle.MANIFEST).write_bytes(b"damaged")
        with self.assertRaises(ValueError):
            check(old)

    @unittest.skipUnless(os.name == "nt", "NTFS junctions")
    def test_junction_inside_tree_and_replaced_root_are_rejected(self):
        import _winapi

        self.runtime(__version__)
        self.runtime("0.2.5")
        old = self.runtime("0.2.4")
        outside = self.root.parent / "personal"
        outside.mkdir()
        linked = self.runtime("0.2.4", backup="b")
        _winapi.CreateJunction(str(outside), str(linked / "_internal/extra"))
        with self.assertLogs("schoolnet_autoconnect", "WARNING"):
            self.apply()
        self.recycle.assert_called_once()
        path, check = self.recycle.call_args.args
        self.assertEqual(path, old)
        moved = self.root.with_name("moved")
        self.root.rename(moved)
        _winapi.CreateJunction(str(moved), str(self.root))
        with self.assertRaises(ValueError):
            check(path)


@unittest.skipUnless(os.name == "nt", "Windows Shell and version APIs")
class WindowsRetentionTests(unittest.TestCase):
    def test_company_exception_is_specific_to_020_and_requires_matching_resources(self):
        fields = {"CompanyName": "SchoolWeb AutoConnect", "ProductName": "SchoolWeb AutoConnect",
                  "OriginalFilename": bundle.EXECUTABLE_NAME, "FileDescription": "Campus network automatic connector"}

        def query(data, name, value, length):
            value._obj.value = fields[name.split("\\")[-1]]
            return True

        with patch.object(ctypes, "WinDLL") as loader:
            api = loader.return_value
            api.GetFileVersionInfoSizeW.return_value = 128
            api.VerQueryValueW.side_effect = query
            for version in ("0.2.0", "0.2.1"):
                fields.update(FileVersion=version, ProductVersion=version)
                self.assertEqual(cleanup._legacy_image_matches(Path("fixture"), version), version == "0.2.0")
            fields.update(CompanyName="impecme")
            self.assertTrue(cleanup._legacy_image_matches(Path("fixture"), "0.2.1"))
            self.assertFalse(cleanup._legacy_image_matches(Path("fixture"), "0.2.0"))

    def test_shell_vetoes_permanent_delete_and_guard_failure(self):
        check = Mock()
        sink = cleanup._recycle_sink(check)
        before = cleanup._method(11, "PreDeleteItem", ctypes.c_ulong, ctypes.c_void_p)
        with self.assertRaises(OSError):
            before(sink, 0, None)
        check.assert_not_called()
        before(sink, 0x80, None)
        check.assert_called_once()
        check.side_effect = ValueError("changed")
        with self.assertRaises(OSError):
            before(sink, 0x80, None)

    def test_shell_unavailable_aborts_before_queuing_anything(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(ctypes, "OleDLL") as dll:
            dll.return_value.SHQueryRecycleBinW.return_value = 1
            with self.assertRaises(OSError):
                cleanup._recycle(Path(temp), Mock())
            dll.return_value.CoCreateInstance.assert_not_called()
            self.assertTrue(Path(temp).exists())
