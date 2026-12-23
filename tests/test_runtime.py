import logging
import os
import tempfile
import threading
import unittest
import uuid
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest.mock import patch

from schoolnet_autoconnect.cli import configure_logging, main, run_watch
from schoolnet_autoconnect.config import save_config
from schoolnet_autoconnect.portal import NetworkState, ProbeResult
from schoolnet_autoconnect.windows import SingleInstance, StopSignal


class _SequenceClient:
    def __init__(self, outcomes):
        self.outcomes = iter(outcomes)
        self.probe_count = 0

    def probe(self):
        self.probe_count += 1
        outcome = next(self.outcomes)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class RuntimeTests(unittest.TestCase):
    def test_stop_and_disable_do_not_need_a_valid_configuration(self):
        with patch("schoolnet_autoconnect.cli.stop_monitor") as stop, \
                patch("schoolnet_autoconnect.cli._load_or_exit", side_effect=AssertionError):
            for action in ("stop", "disable"):
                self.assertEqual(main([action]), 0)
                stop.assert_called_with(disable=action == "disable")
            stop.side_effect = RuntimeError("Access is denied")
            self.assertEqual(main(["disable"]), 1)

    def test_watch_recovers_with_backoff_and_resets_after_success(self):
        online = ProbeResult(NetworkState.ONLINE, 200)
        client = _SequenceClient(
            [OSError("first"), OSError("second"), online, OSError("third"), online]
        )
        stop_event = threading.Event()
        waits = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 5:
                stop_event.set()

        run_watch(
            {
                "check_interval_seconds": 60,
                "retry_delay_seconds": 10,
            },
            logging.getLogger("runtime-test"),
            client,
            wait=wait,
            stop_event=stop_event,
        )

        self.assertEqual(client.probe_count, 5)
        self.assertEqual(waits, [10, 20, 60, 10, 60])

    def test_normal_logging_rotates_three_one_megabyte_files(self):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "schoolnet.log"
            logger = configure_logging({"log_path": str(log_path)}, verbose=False)
            try:
                file_handlers = [
                    handler
                    for handler in logger.handlers
                    if isinstance(handler, RotatingFileHandler)
                ]
                self.assertEqual(len(file_handlers), 1)
                self.assertEqual(file_handlers[0].maxBytes, 1024 * 1024)
                self.assertEqual(file_handlers[0].backupCount, 3)
                self.assertEqual(file_handlers[0].level, logging.INFO)
            finally:
                for handler in logger.handlers[:]:
                    handler.close()
                    logger.removeHandler(handler)

    @unittest.skipUnless(os.name == "nt", "Windows named mutex")
    def test_single_instance_allows_only_one_owner(self):
        name = "SchoolWebAutoConnect-Test-{}".format(uuid.uuid4().hex)
        first = SingleInstance(name)
        second = SingleInstance(name)
        third = SingleInstance(name)
        try:
            self.assertTrue(first.acquire())
            self.assertFalse(second.acquire())
            first.close()
            self.assertTrue(third.acquire())
        finally:
            first.close()
            second.close()
            third.close()

    @unittest.skipUnless(os.name == "nt", "Windows named mutex")
    def test_watch_command_exits_cleanly_when_monitor_is_running(self):
        name = "SchoolWebAutoConnect-Watch-Test-{}".format(uuid.uuid4().hex)
        owner = SingleInstance(name)
        self.assertTrue(owner.acquire())
        try:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                config_path = root / "config.json"
                save_config(
                    config_path,
                    {
                        "username": "student",
                        "password": "test-only",
                        "startup_delay_seconds": 0,
                        "log_path": str(root / "watch.log"),
                    },
                )
                with patch(
                    "schoolnet_autoconnect.cli.SingleInstance",
                    lambda: SingleInstance(name),
                ):
                    self.assertEqual(
                        main(["--config", str(config_path), "watch"]),
                        0,
                    )
                logger = logging.getLogger("schoolnet_autoconnect")
                for handler in logger.handlers[:]:
                    handler.close()
                    logger.removeHandler(handler)
        finally:
            owner.close()

    @unittest.skipUnless(os.name == "nt", "Windows named event")
    def test_stop_signal_wakes_another_handle(self):
        name = "SchoolWebAutoConnect-Stop-Test-{}".format(uuid.uuid4().hex)
        waiter = StopSignal(name)
        sender = StopSignal(name)
        try:
            waiter.reset()
            sender.set()
            self.assertTrue(waiter.wait(0.1))
            self.assertTrue(waiter.is_set())
        finally:
            waiter.close()
            sender.close()


if __name__ == "__main__":
    unittest.main()
