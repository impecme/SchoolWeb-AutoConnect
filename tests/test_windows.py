import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from xml.etree import ElementTree
from zipfile import ZipFile

from schoolnet_autoconnect.windows import install_task, uninstall_task
from schoolnet_autoconnect.windows import SingleInstance, StopSignal
from schoolnet_autoconnect import bundle, cleanup, windows
from schoolnet_autoconnect import __version__
from schoolnet_autoconnect.config import load_config


def write_runtime(root, *, image=b"MZ-test-executable", dll=b"python runtime"):
    files = {
        bundle.EXECUTABLE_NAME: image,
        "_internal/python313.dll": dll,
        "_internal/base_library.zip": b"stdlib",
        "_internal/nested path/codec.pyd": b"extension",
    }
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return files


def write_bundle(root, *, version=__version__, **kwargs):
    files = write_runtime(root, **kwargs)
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    manifest = json.dumps({"version": version, "sha256": hashes}, indent=2, sort_keys=True)
    (root / bundle.MANIFEST).write_bytes((manifest + "\n").encode())
    return files


@unittest.skipUnless(os.name == "nt", "Windows Script Host")
class WindowsLauncherTests(unittest.TestCase):
    def test_scheduled_wrapper_reports_clean_exit_failure_and_launch_error(self):
        system = Path(os.environ["SystemRoot"]) / "System32"
        with tempfile.TemporaryDirectory(prefix="SchoolWeb-wrapper-") as directory:
            root = Path(directory)
            wrapper = root / "watch.vbs"
            cmd = system / "cmd.exe"
            for command, expected in (
                (f'"{cmd}" /d /c exit 0', 0),  # Intentional stop or duplicate instance.
                (f'"{cmd}" /d /c exit 37', 37),
                (f'"{root / "missing.exe"}"', 1),
            ):
                with self.subTest(command=command), patch.object(windows, "_task_command", return_value=command):
                    script = windows._startup_script_content(root / "config.json", wait=True)
                    wrapper.write_bytes(script.encode("utf-16"))
                    result = subprocess.run(
                        [system / "wscript.exe", "//B", "//NoLogo", wrapper], cwd=root, timeout=10
                    )
                    self.assertEqual(result.returncode, expected)

    def test_scheduled_wrapper_retry_budget_and_cancellation(self):
        system = Path(os.environ["SystemRoot"]) / "System32"
        token = uuid.uuid4().hex
        for enabled, current, code, runs in (
            (True, token, 37, 4),  # Initial attempt plus exactly three retries.
            (True, token, 0, 1),
            (True, token, -1073741510, 1),  # STATUS_CONTROL_C_EXIT
            (False, token, 37, 1),
            (True, uuid.uuid4().hex, 37, 1),
        ):
            with self.subTest(enabled=enabled, current=current, code=code), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                wrapper = root / "watch.vbs"
                marker = root / "runs.txt"
                command = f'"{system / "cmd.exe"}" /d /c echo run >>"{marker}" & exit {code}'
                with patch.object(windows, "_task_command", return_value=command), patch.object(
                    windows, "TASK_RESTART_MINUTES", 0
                ), patch.object(windows, "TASK_NAME", "Test-" + uuid.uuid4().hex):
                    script = windows._startup_script_content(root / "config.json", wait=True)
                # Exercise the actual loop and registration check without connecting to Task Scheduler.
                script = script.replace('CreateObject("Schedule.Service")', "New FakeScheduler")
                self.assertNotIn("Schedule.Service", script)
                script += f"""
Class FakeScheduler
    Public Enabled, Arguments, Definition, Actions
    Sub Connect()
        Enabled = {enabled}
        Arguments = "watch.vbs {current}"
        Set Definition = Me
        Set Actions = Me
    End Sub
    Function GetFolder(path)
        Set GetFolder = Me
    End Function
    Function GetTask(name)
        Set GetTask = Me
    End Function
    Function Item(index)
        Set Item = Me
    End Function
End Class
"""
                wrapper.write_bytes(script.encode("utf-16"))
                result = subprocess.run(
                    [system / "wscript.exe", "//B", "//NoLogo", wrapper, token], cwd=root, timeout=10
                )
                self.assertEqual(result.returncode, code & 0xFFFFFFFF)
                self.assertEqual(len(marker.read_bytes().splitlines()), runs)


class WindowsInstallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="SchoolWeb-tests-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ, {
            "LOCALAPPDATA": str(self.root / "Local"), "APPDATA": str(self.root / "Roaming"),
        })
        environment.start()
        self.addCleanup(environment.stop)
        # Any test reaching a real task, process launch or stop is an isolation failure.
        for guard in (patch.object(windows.subprocess, "run", side_effect=AssertionError("real subprocess")),
                      patch.object(windows.subprocess, "Popen", side_effect=AssertionError("real launch")),
                      patch.object(cleanup, "_recycle", side_effect=AssertionError("real recycle")),
                      patch.object(cleanup, "_running_images", return_value=set()),
                      patch.object(windows, "_request_monitor_stop", return_value=True)):
            guard.start()
            self.addCleanup(guard.stop)
        self.source = self.root / "download"
        self.target = windows.installed_executable_path().parent
        self.config = self.target.parent.parent / "config.json"
        namespace = "SchoolWeb-Install-Test-" + uuid.uuid4().hex
        for name, factory in [("SingleInstance", SingleInstance), ("StopSignal", StopSignal)]:
            replacement = patch("schoolnet_autoconnect.windows." + name,
                                lambda custom=None, factory=factory, name=name: factory(namespace + (custom or name)))
            replacement.start()
            self.addCleanup(replacement.stop)

    def use_frozen_source(self, source=None):
        for attribute, value in (("frozen", True), ("executable", str((source or self.source) / bundle.EXECUTABLE_NAME))):
            mock = patch.object(windows.sys, attribute, value, create=True)
            mock.start()
            self.addCleanup(mock.stop)

    def test_existing_startup_folder_upgrades_to_immediate_user_logon(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            startup = root / "Startup" / "SchoolWebAutoConnect.vbs"
            startup.parent.mkdir()
            startup.write_bytes(b"old startup")
            exe = root / "installed & stable" / "SchoolWebAutoConnect.exe"
            exe.parent.mkdir()
            config = root / "my config.json"
            sid = "S-1-5-21-10-20-30-1001"
            registered = []
            def scheduler(*args):
                if args[0] == "/Query":
                    return SimpleNamespace(returncode=1, stderr="Cannot find the file specified", stdout="")
                self.assertEqual(args[0], "/Create")
                xml = Path(args[args.index("/XML") + 1]).read_bytes()
                registered.append(ElementTree.fromstring(xml))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with patch.object(windows, "_startup_script_path", return_value=startup), patch.object(
                windows, "_current_user_sid", return_value=sid, create=True
            ), patch.object(windows, "_task_result", side_effect=scheduler):
                mode = install_task(config, exe)
            self.assertIn("任务计划", mode)
            self.assertFalse(startup.exists())
            self.assertEqual(len(registered), 1)
            task = registered[0]
            ns = {"": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
            def field(path):
                return task.findtext(path, namespaces=ns)
            self.assertEqual(field("Triggers/LogonTrigger/UserId"), sid)
            self.assertIn(field("Triggers/LogonTrigger/Delay"), (None, "PT0S"))
            self.assertEqual(field("Principals/Principal/UserId"), sid)
            self.assertEqual(field("Principals/Principal/LogonType"), "InteractiveToken")
            self.assertEqual(field("Principals/Principal/RunLevel"), "LeastPrivilege")
            self.assertEqual(field("Settings/MultipleInstancesPolicy"), "IgnoreNew")
            self.assertEqual(field("Settings/DisallowStartIfOnBatteries"), "false")
            self.assertEqual(field("Settings/StopIfGoingOnBatteries"), "false")
            self.assertEqual(field("Settings/RunOnlyIfNetworkAvailable"), "false")
            self.assertEqual(field("Settings/ExecutionTimeLimit"), "PT0S")
            self.assertEqual(field("Settings/Priority"), "5")
            self.assertEqual(field("Settings/RestartOnFailure/Interval"), "PT1M")
            self.assertEqual(field("Settings/RestartOnFailure/Count"), "3")
            self.assertTrue(field("Actions/Exec/Command").lower().endswith("wscript.exe"))
            wrapper = exe.with_name("watch.vbs")
            arguments, token = field("Actions/Exec/Arguments").rsplit(" ", 1)
            self.assertEqual(arguments, f'//B //NoLogo "{wrapper}"')
            self.assertRegex(token, r"^[0-9a-f]{32}$")
            self.assertEqual(field("Actions/Exec/WorkingDirectory"), str(exe.parent))
            action = wrapper.read_text(encoding="utf-16")
            self.assertIn(str(exe), action)
            self.assertIn(str(config), action)
            self.assertIn("0, True", action)
            self.assertIn("For attempt = 0 To 3", action)
            self.assertIn("WScript.Sleep 60000", action)
            self.assertIn("StillRegistered(WScript.Arguments(0))", action)

    def test_activation_rolls_back_before_resuming_previous_monitor(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            original = b'{"service":"auto","password_protected":"test-token","extra":42}'
            config.write_bytes(original)
            observed = []
            with patch.object(windows, "_monitor_running", return_value=True, create=True), patch.object(
                windows, "_request_monitor_stop", return_value=True
            ), patch.object(windows, "_launch_monitor", create=True), patch.object(
                windows, "install_task", side_effect=OSError("registration failed")
            ), patch.object(windows, "_resume_previous_monitor", create=True,
                           side_effect=lambda: observed.append(config.read_bytes())):
                with self.assertRaisesRegex(OSError, "registration failed"):
                    windows.install_and_start(config, "DX")
            self.assertEqual(config.read_bytes(), original)
            self.assertEqual(observed, [original])

    def test_new_monitor_uses_an_installed_working_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "app" / "SchoolWebAutoConnect.exe"
            config = Path(directory) / "config.json"
            with patch.object(windows, "StopSignal") as ready, patch.object(
                windows.subprocess, "Popen"
            ) as launch:
                ready.return_value.wait.return_value = True
                windows._launch_monitor(config, executable)
            self.assertEqual(launch.call_args.kwargs.get("cwd"), executable.parent)
            self.assertEqual(launch.call_args.kwargs["env"].get("PYINSTALLER_RESET_ENVIRONMENT"), "1")

    def test_handshake_timeout_reaps_the_unacknowledged_child(self):
        with patch.object(windows, "StopSignal") as ready, patch.object(
            windows.subprocess, "Popen"
        ) as launch, patch.object(windows.time, "monotonic", side_effect=[0, 46]):
            ready.return_value.wait.return_value = False
            launch.return_value.poll.return_value = None
            with self.assertRaisesRegex(RuntimeError, "超时"):
                windows._launch_monitor(self.config, self.target / bundle.EXECUTABLE_NAME)
        token = launch.call_args.kwargs["env"][windows.STARTUP_TOKEN_ENV]
        self.assertRegex(token, r"^[0-9a-f]{32}$")
        ready.assert_called_once_with(windows.TASK_NAME + "-Ready-" + token)
        launch.return_value.terminate.assert_called_once_with()
        launch.return_value.wait.assert_called_once()
        ready.return_value.close.assert_called_once_with()

    def test_failed_same_version_reinstall_restores_the_running_image(self):
        write_bundle(self.target, dll=b"previous DLL")
        write_bundle(self.source, dll=b"replacement")
        self.use_frozen_source()
        self.config.write_bytes(b'{"service":"auto","extra":42}')
        startup = windows._startup_script_path()
        startup.parent.mkdir(parents=True)
        startup.write_bytes(b"old startup")
        launcher = self.target / "watch.vbs"
        launcher.write_bytes(b"old wrapper")
        old_manifest = (self.target / bundle.MANIFEST).read_bytes()
        observations = []

        def observe(*args):
            observations.append(((self.target / "_internal/python313.dll").read_bytes(),
                                 json.loads(self.config.read_bytes())["service"]))

        def acknowledge(*args):
            observe()
            return Mock()

        with patch.object(windows, "_monitor_running", return_value=True), patch.object(
            windows, "_request_monitor_stop", side_effect=lambda timeout: (observe() or True)
        ), patch.object(windows, "_launch_monitor", side_effect=acknowledge), patch.object(
            windows, "_register_logon_task", side_effect=OSError("registration failed")
        ), patch.object(windows, "_resume_previous_monitor", side_effect=observe), patch.object(
            cleanup, "_cleanup_after_install"
        ) as retain:
            with self.assertRaisesRegex(OSError, "registration failed"):
                windows.install_and_start(self.config, "DX")
        retain.assert_not_called()
        self.assertEqual(observations, [(b"previous DLL", "auto"), (b"replacement", "DX"),
                                        (b"replacement", "DX"), (b"previous DLL", "auto")])
        self.assertEqual(self.config.read_bytes(), b'{"service":"auto","extra":42}')
        self.assertEqual(launcher.read_bytes(), b"old wrapper")
        self.assertEqual(startup.read_bytes(), b"old startup")
        self.assertEqual((self.target / bundle.MANIFEST).read_bytes(), old_manifest)
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_activation_preserves_other_config_fields_without_connectivity(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_bytes(b'{"service":"auto","password_protected":"test-token","extra":42}')
            with patch.object(windows, "_monitor_running", return_value=False, create=True), patch.object(
                windows, "_launch_monitor", create=True
            ), patch.object(windows, "install_task", return_value="startup"), patch.object(
                cleanup, "_cleanup_after_install"
            ) as retain:
                self.assertEqual(windows.install_and_start(config, "DX"), "startup")
            retain.assert_not_called()
            settings = load_config(config)
            self.assertEqual((settings["service"], settings["extra"], settings["password_protected"]),
                             ("DX", 42, "test-token"))

    def test_retention_failure_after_frozen_publication_cannot_roll_back_activation(self):
        write_bundle(self.source)
        self.use_frozen_source()
        self.config.parent.mkdir(parents=True)
        self.config.write_bytes(b'{"service":"auto"}')
        events = []

        def fail_cleanup(config, executable):
            events.append(("cleanup", config, executable, list(self.target.parent.glob(".install-*"))))
            raise OSError("bin unavailable")

        with (
            patch.object(windows, "_monitor_running", return_value=True),
            patch.object(windows, "_launch_monitor", side_effect=lambda *_: events.append("ready")),
            patch.object(windows, "install_task", side_effect=lambda *_: events.append("published") or "mode"),
            patch.object(windows, "_stop_activated_child") as stop,
            patch.object(windows, "_resume_previous_monitor") as resume,
            patch.object(cleanup, "_cleanup_after_install", side_effect=fail_cleanup),
            self.assertLogs("schoolnet_autoconnect", "WARNING") as logs,
        ):
            self.assertEqual(windows.install_and_start(self.config, "DX"), "mode")
        self.assertEqual(events, ["ready", "published",
                                  ("cleanup", self.config, self.target / bundle.EXECUTABLE_NAME, [])])
        self.assertIn("bin unavailable", logs.output[0])
        self.assertEqual(load_config(self.config)["service"], "DX")
        self.assertTrue(self.target.is_dir())
        stop.assert_not_called()
        resume.assert_not_called()

    def test_frozen_install_uses_stable_versioned_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "download" / "SchoolWebAutoConnect.exe"
            write_bundle(source.parent)
            (source.parent / "config.json").write_bytes(b"never install this")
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
                / __version__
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
                "schoolnet_autoconnect.windows._register_logon_task",
                return_value=SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr="ERROR: Access is denied.",
                ),
            ), patch.object(windows, "_task_result", return_value=SimpleNamespace(
                returncode=1, stdout="", stderr="Cannot find the file specified"
            )), patch.object(windows, "_launch_monitor") as launch:
                mode = install_task(config)

            self.assertIn("启动文件夹", mode)
            self.assertEqual(bundle.verify_runtime(expected.parent), bundle.verify_runtime(source.parent))
            self.assertEqual({p.name for p in expected.parent.iterdir()},
                             {bundle.EXECUTABLE_NAME, bundle.INTERNAL, bundle.MANIFEST})
            launch.assert_called_once_with(config, expected)
            script = startup.read_text(encoding="utf-16")
            self.assertIn(str(expected), script)
            self.assertNotIn(str(source), script)
            self.assertIn("0, False", script)
            self.assertNotIn("WScript.Quit", script)

    def test_rejected_task_update_restores_both_existing_launchers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            exe = root / "SchoolWebAutoConnect.exe"
            startup, launcher = root / "startup.vbs", root / "watch.vbs"
            startup.write_bytes(b"previous startup entry")
            launcher.write_bytes(b"previous scheduled entry")
            with patch.object(windows, "_startup_script_path", return_value=startup), patch.object(
                windows, "_register_logon_task",
                return_value=SimpleNamespace(returncode=1, stdout="", stderr="Access is denied")
            ), patch.object(windows, "_task_result", return_value=SimpleNamespace(returncode=0)):
                with self.assertRaisesRegex(RuntimeError, "无权"):
                    install_task(root / "new config.json", exe)
            self.assertEqual(startup.read_bytes(), b"previous startup entry")
            self.assertEqual(launcher.read_bytes(), b"previous scheduled entry")

    def test_reinstall_repairs_the_entire_tree_and_retains_previous_install_and_data(self):
        files = write_bundle(self.source)
        self.use_frozen_source()
        old = self.target.parent / "0.1.0" / bundle.EXECUTABLE_NAME
        old.parent.mkdir(parents=True)
        old.write_bytes(b"old onefile install")
        self.config.write_bytes(b'{"extra": 42}')
        cache = self.config.with_name("password-mode-cache.json")
        cache.write_bytes(b"existing cache")
        for damage in ("missing DLL", "altered DLL", "extra library", "different valid build", "missing manifest"):
            with self.subTest(damage=damage):
                write_bundle(self.target)
                dll = self.target / "_internal/python313.dll"
                if damage == "missing DLL":
                    dll.unlink()
                elif damage == "altered DLL":
                    dll.write_bytes(b"corrupt")
                elif damage == "extra library":
                    (dll.parent / "stale.pyd").write_bytes(b"stale extension")
                elif damage == "different valid build":
                    write_bundle(self.target, dll=b"other build with same version and EXE")
                else:
                    (self.target / bundle.MANIFEST).unlink()
                before = set(self.target.parent.iterdir())
                with patch.object(windows, "_launch_monitor") as launch, patch.object(
                    windows, "install_task", return_value="registered"
                ):
                    self.assertEqual(windows.install_and_start(self.config), "registered")
                launch.assert_called_once_with(self.config, self.target / bundle.EXECUTABLE_NAME)
                self.assertEqual(bundle.verify_runtime(self.target), bundle.verify_runtime(self.source))
                self.assertEqual({name: (self.target / name).read_bytes() for name in files}, files)
                backups = set(self.target.parent.iterdir()) - before
                self.assertEqual(len(backups), 1)
                backup = backups.pop()
                self.assertTrue(backup.name.startswith(".previous-"))
                self.assertTrue((backup / bundle.EXECUTABLE_NAME).is_file())
                self.assertEqual(old.read_bytes(), b"old onefile install")
                self.assertEqual(self.config.read_bytes(), b'{"extra": 42}')
                self.assertEqual(cache.read_bytes(), b"existing cache")

    def test_matching_install_is_verified_and_reused(self):
        write_bundle(self.source)
        write_bundle(self.target)
        self.use_frozen_source()
        with patch.object(shutil, "copyfile", side_effect=AssertionError("unexpected copy")), patch.object(
            windows, "_launch_monitor"
        ), patch.object(windows, "install_task", return_value="registered"):
            self.assertEqual(windows.install_and_start(self.config), "registered")
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_invalid_source_or_copy_preserves_running_install_before_handoff(self):
        write_bundle(self.target, dll=b"old")
        self.use_frozen_source()
        real_copy = shutil.copyfile

        def copy_then_damage(source, target):
            real_copy(source, target)
            if target.suffix == ".pyd":
                target.write_bytes(b"damaged in staging")

        for damage in ("source DLL", "source manifest", "copy"):
            with self.subTest(damage=damage):
                write_bundle(self.source)
                if damage == "source DLL":
                    (self.source / "_internal/nested path/codec.pyd").unlink()
                elif damage == "source manifest":
                    (self.source / bundle.MANIFEST).write_bytes(b'{"../outside": "bad"}')
                with patch.object(shutil, "copyfile", side_effect=copy_then_damage), patch.object(
                    windows, "_monitor_running"
                ) as running, patch.object(windows, "_launch_monitor") as launch:
                    with self.assertRaises(ValueError):
                        windows.install_and_start(self.config)
                running.assert_not_called()
                launch.assert_not_called()
                self.assertEqual((self.target / "_internal/python313.dll").read_bytes(), b"old")
                self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_running_from_installed_exe_still_verifies_its_siblings(self):
        write_bundle(self.target)
        self.use_frozen_source(self.target)
        (self.target / "_internal/nested path/codec.pyd").write_bytes(b"corruption")
        with patch.object(windows, "_monitor_running") as running:
            with self.assertRaisesRegex(ValueError, "清单"):
                windows.install_and_start(self.config)
        running.assert_not_called()

    def test_failed_promotion_restores_old_tree_before_resume(self):
        write_bundle(self.source)
        write_bundle(self.target, dll=b"old")
        self.use_frozen_source()
        rename = windows._rename_runtime
        resumed = []

        def fail_promotion(source, destination):
            if source.parent.name.startswith(".install-"):
                raise PermissionError("locked directory")
            rename(source, destination)

        with patch.object(windows, "_rename_runtime", side_effect=fail_promotion), patch.object(
            windows, "_monitor_running", return_value=True
        ), patch.object(windows, "_resume_previous_monitor", side_effect=lambda: resumed.append(
            (self.target / "_internal/python313.dll").read_bytes()
        )), patch.object(windows, "_launch_monitor") as launch:
            with self.assertRaisesRegex(PermissionError, "locked directory"):
                windows.install_and_start(self.config)
        self.assertEqual(resumed, [b"old"])
        launch.assert_not_called()
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_new_version_failing_readiness_leaves_only_the_prior_version_and_entry(self):
        write_bundle(self.source)
        self.use_frozen_source()
        old = self.target.parent / "0.1.0" / "watch.vbs"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"old entry")
        with patch.object(windows, "_monitor_running", return_value=True), patch.object(
            windows, "_launch_monitor", side_effect=RuntimeError("child did not acknowledge")
        ), patch.object(windows, "install_task") as register, patch.object(
            windows, "_resume_previous_monitor"
        ) as resume, patch.object(cleanup, "_cleanup_after_install") as retain:
            with self.assertRaisesRegex(RuntimeError, "acknowledge"):
                windows.install_and_start(self.config)
        retain.assert_not_called()
        self.assertEqual(list(self.target.parent.iterdir()), [old.parent])
        self.assertEqual(old.read_bytes(), b"old entry")
        register.assert_not_called()
        resume.assert_called_once_with()

    def test_rollback_retries_task_after_old_scheduled_wrapper_exits(self):
        for status in (0, 1):
            with self.subTest(first_run_exit_code=status):
                runs = []
                now = [0.0]

                def schedule(*args):
                    self.assertEqual(args, ("/Run", "/TN", windows.TASK_NAME))
                    runs.append(now[0])
                    return SimpleNamespace(returncode=status if len(runs) == 1 else 0,
                                           stdout="Task instance is still running", stderr="")

                def advance(seconds):
                    now[0] += seconds

                with patch.object(windows, "_task_result", side_effect=schedule), patch.object(
                    windows, "_monitor_running", side_effect=lambda: len(runs) == 2
                ), patch.object(windows.time, "monotonic", side_effect=lambda: now[0]), patch.object(
                    windows.time, "sleep", side_effect=advance
                ):
                    windows._resume_previous_monitor()
                self.assertEqual(len(runs), 2)
                self.assertGreaterEqual(runs[1] - runs[0], 1)

    def test_rollback_surfaces_permanent_task_error(self):
        with patch.object(windows, "_task_result", return_value=SimpleNamespace(
            returncode=1, stdout="", stderr="Access is denied"
        )) as run, patch.object(windows, "_monitor_running", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "Access is denied"):
                windows._resume_previous_monitor()
        run.assert_called_once()

    def test_reparse_points_cannot_redirect_an_install_or_directory_move(self):
        import _winapi

        write_bundle(self.source)
        self.use_frozen_source()
        outside = self.root / "other data"
        outside.mkdir()
        sentinel = outside / "keep"
        sentinel.write_bytes(b"keep")
        self.target.parent.mkdir(parents=True)
        _winapi.CreateJunction(str(outside), str(self.target))
        with patch.object(windows, "_monitor_running") as running:
            with self.assertRaises(ValueError):
                windows.install_and_start(self.config)
        running.assert_not_called()
        with self.assertRaises(RuntimeError):
            windows._rename_runtime(outside, self.target.parent / "invalid")
        with self.assertRaises(RuntimeError):
            windows._rename_runtime(self.target, self.target.parent / "invalid")
        self.assertEqual(sentinel.read_bytes(), b"keep")
        self.assertEqual(list(outside.iterdir()), [sentinel])

    def test_packaging_allowlist_and_manifest_cover_every_archived_byte(self):
        project = self.root / "project"
        project.mkdir()
        files = write_runtime(self.source)
        for name in bundle.RELEASE_ASSETS:
            (project / name).write_bytes((name + "\n").encode())
        (project / "config.json").write_bytes(b"private config")
        archive = self.root / "fixture.zip"
        bundle.package_release(project, self.source, archive)
        with ZipFile(archive) as saved:
            self.assertIsNone(saved.testzip())
            self.assertCountEqual(saved.namelist(), [*files, bundle.MANIFEST, *bundle.RELEASE_ASSETS])
            manifest = json.loads(saved.read(bundle.MANIFEST))
            self.assertEqual(manifest["version"], __version__)
            self.assertEqual(manifest["sha256"], {p: hashlib.sha256(saved.read(p)).hexdigest() for p in files})
            self.assertEqual(saved.read("install_one_click.cmd"), b"install_one_click.cmd\r\n")
            for name in saved.namelist():
                self.assertEqual(saved.read(name), (self.source / name).read_bytes())
        self.assertEqual(bundle.verify_runtime(self.source), manifest["sha256"])

    def test_packaging_rejects_unexpected_collect_outputs_and_incomplete_runtime(self):
        write_runtime(self.source)
        extra = self.source / "config.json"
        extra.write_bytes(b"private")
        archive = self.root / "fixture.zip"
        with self.assertRaisesRegex(ValueError, "Unexpected"):
            bundle.package_release(self.root, self.source, archive)
        extra.unlink()
        (self.source / "_internal/python313.dll").unlink()
        with self.assertRaisesRegex(ValueError, "python313.dll"):
            bundle.package_release(self.root, self.source, archive)
        self.assertFalse(archive.exists())

    def test_uninstall_refuses_unsafe_tree_before_changing_startup_or_stopping_monitor(self):
        import _winapi

        app_root = self.target.parent
        app_root.parent.mkdir(parents=True)
        startup = windows._startup_script_path()
        startup.parent.mkdir(parents=True)
        startup.write_bytes(b"keep my launcher")
        outside = self.root / "unrelated"
        outside.mkdir()
        keep = outside / "keep"
        keep.write_bytes(b"user data")
        for kind in ("file as app root", "junction as app root", "junction inside runtime"):
            with self.subTest(kind=kind):
                if kind == "file as app root":
                    app_root.write_bytes(b"unrelated file")
                elif kind == "junction as app root":
                    _winapi.CreateJunction(str(outside), str(app_root))
                else:
                    self.target.mkdir(parents=True)
                    _winapi.CreateJunction(str(outside), str(self.target / bundle.INTERNAL))
                with patch.object(windows.subprocess, "run") as scheduler, patch.object(
                    windows, "_request_monitor_stop"
                ) as stop:
                    with self.assertRaisesRegex(ValueError, "拒绝卸载"):
                        windows.uninstall_task()
                scheduler.assert_not_called()
                stop.assert_not_called()
                self.assertEqual(startup.read_bytes(), b"keep my launcher")
                self.assertEqual(keep.read_bytes(), b"user data")
                if kind == "file as app root":
                    self.assertEqual(app_root.read_bytes(), b"unrelated file")
                    app_root.unlink()
                elif kind == "junction as app root":
                    app_root.rmdir()

    def test_disable_preserves_installed_runtime_and_cleans_both_entries(self):
        self.target.mkdir(parents=True)
        marker = self.target / "keep"
        marker.touch()
        startup = windows._startup_script_path()
        startup.parent.mkdir(parents=True, exist_ok=True)
        startup.touch()
        with patch.object(windows, "_task_result", return_value=SimpleNamespace(
                returncode=0, stderr="", stdout="")) as command, patch.object(
                windows, "_request_monitor_stop", return_value=True) as stop:
            windows.stop_monitor(disable=True)
        stop.assert_called_once()
        command.assert_called_once_with("/Delete", "/TN", windows.TASK_NAME, "/F")
        self.assertTrue(marker.exists())
        self.assertFalse(startup.exists())

    def test_stop_does_not_change_startup_and_failure_is_reported(self):
        with patch.object(windows, "_task_result") as command, patch.object(
                windows, "_request_monitor_stop", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "停止"):
                windows.stop_monitor()
            command.assert_not_called()

    def test_disable_reports_scheduler_denial_and_still_stops(self):
        with patch.object(windows, "_task_result", return_value=SimpleNamespace(
                returncode=1, stderr="Access is denied", stdout="")), patch.object(
                windows, "_request_monitor_stop", return_value=True) as stop:
            with self.assertRaisesRegex(RuntimeError, "Access is denied"):
                windows.stop_monitor(disable=True)
            stop.assert_called_once()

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
