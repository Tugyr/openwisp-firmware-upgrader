from unittest import mock

import swapper
from celery.exceptions import SoftTimeLimitExceeded
from django.core.cache import cache
from django.test import TransactionTestCase

from openwisp_controller.config.signals import checksum_requested
from openwisp_utils.tests import capture_any_output

from .. import tasks
from ..swapper import load_model
from .base import TestUpgraderMixin

BatchUpgradeOperation = load_model("BatchUpgradeOperation")
UpgradeOperation = load_model("UpgradeOperation")
Device = swapper.load_model("config", "Device")


class TestTasks(TestUpgraderMixin, TransactionTestCase):
    _mock_upgrade = "openwisp_firmware_upgrader.upgraders.openwrt.OpenWrt.upgrade"
    _mock_connect = "openwisp_controller.connection.models.DeviceConnection.connect"

    @mock.patch(_mock_upgrade, side_effect=SoftTimeLimitExceeded())
    @mock.patch(
        "openwisp_firmware_upgrader.base.models.AbstractUpgradeOperation.upgrade",
        side_effect=SoftTimeLimitExceeded(),
    )
    @capture_any_output()
    def test_upgrade_firmware_timeout(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            device_fw = self._create_device_firmware(upgrade=True)
            self.assertEqual(UpgradeOperation.objects.count(), 1)
            uo = device_fw.image.upgradeoperation_set.first()
            self.assertEqual(uo.status, "failed")
            self.assertIn("Operation timed out.", uo.log)

    @mock.patch(_mock_upgrade, return_value=True)
    @mock.patch(
        "openwisp_firmware_upgrader.base.models.AbstractDeviceFirmware.create_upgrade_operation",
        side_effect=SoftTimeLimitExceeded(),
    )
    @capture_any_output()
    def test_batch_upgrade_timeout(self, *args):
        with mock.patch(self._mock_connect, return_value=True):
            env = self._create_upgrade_env()
            batch = BatchUpgradeOperation.objects.create(build=env["build2"])
            # will be executed synchronously due to CELERY_IS_EAGER = True
            tasks.batch_upgrade_operation.delay(batch_id=batch.pk, firmwareless=False)
            self.assertEqual(BatchUpgradeOperation.objects.count(), 1)
            batch = BatchUpgradeOperation.objects.first()
            self.assertEqual(batch.status, "failed")

    @mock.patch(_mock_upgrade, return_value=True)
    @mock.patch("logging.Logger.warning")
    def test_upgrade_firmware_resilience(self, mocked_logger, *args):
        with mock.patch(self._mock_connect, return_value=True):
            upgrade_op_id = UpgradeOperation().id
            tasks.upgrade_firmware.run(upgrade_op_id)
            mocked_logger.assert_called_with(
                f"The UpgradeOperation object with id {upgrade_op_id} has been deleted"
            )

    @mock.patch(_mock_upgrade, return_value=True)
    @mock.patch("logging.Logger.warning")
    def test_batch_upgrade_operation_resilience(self, mocked_logger, *args):
        with mock.patch(self._mock_connect, return_value=True):
            batch_id = BatchUpgradeOperation().id
            tasks.batch_upgrade_operation.run(batch_id=batch_id, firmwareless=False)
            mocked_logger.assert_called_with(
                f"The BatchUpgradeOperation object with id {batch_id} has been deleted"
            )

    @mock.patch.object(tasks.requeue_lost_upgrades, "delay")
    def test_checksum_request(self, delay):
        device = self._create_device()

        with self.subTest("a device without upgrade operations in progress"):
            checksum_requested.send(sender=Device, instance=device)
            delay.assert_not_called()

        with self.subTest("a device with upgrade operations in progress"):
            UpgradeOperation.objects.create(
                device=device, image=self._create_firmware_image()
            )
            checksum_requested.send(sender=Device, instance=device)
            delay.assert_called_once_with(str(device.pk))

        with self.subTest("a failure does not fail the request of the device"):
            delay.side_effect = RuntimeError("broker is down")
            with self.assertLogs(
                "openwisp_firmware_upgrader.base.models", level="ERROR"
            ) as logs:
                checksum_requested.send(sender=Device, instance=device)
            self.assertIn("Could not schedule the search", logs.output[0])

    @mock.patch.object(tasks.upgrade_firmware, "delay")
    def test_requeue_lost_upgrades(self, delay):
        device = self._create_device()
        operation = UpgradeOperation.objects.create(
            device=device, image=self._create_firmware_image()
        )
        request = {
            "name": tasks.upgrade_firmware.name,
            "args": [operation.pk],
            "kwargs": {},
        }
        held = {
            "active": [request],
            "reserved": [request],
            "scheduled": [{"eta": None, "priority": 6, "request": request}],
        }
        control = tasks.upgrade_firmware.app.control
        lock = f"firmware_upgrader:requeue:lock:{device.pk}"

        def answers(**replies):
            """Answers each request with the replies given for it, by default
            with the empty list of one worker."""
            return lambda command, reply: replies.get(command, [{"celery@w1": []}])

        def check(in_broker, broadcast):
            """Runs the search with the given reads of the broker."""
            delay.reset_mock()
            with mock.patch.object(
                tasks, "operations_in_broker", side_effect=in_broker
            ) as broker:
                with mock.patch.object(
                    control, "broadcast", side_effect=broadcast
                ) as asked:
                    tasks.requeue_lost_upgrades.run(device.pk)
            return broker, asked

        for command, tasks_held in held.items():
            with self.subTest(f"a task the workers report as {command}"):
                check([set(), set()], answers(**{command: [{"celery@w1": tasks_held}]}))
                delay.assert_not_called()

        with self.subTest("a task waiting in the broker"):
            _broker, asked = check([{str(operation.pk)}], answers())
            asked.assert_not_called()
            delay.assert_not_called()

        with self.subTest("a task queued while the workers are asked"):
            check([set(), {str(operation.pk)}], answers())
            delay.assert_not_called()

        with self.subTest("a lost task is queued again once for the same operation"):
            with self.assertLogs("openwisp_firmware_upgrader.tasks", "WARNING") as logs:
                check([set(), set()], answers())
            delay.assert_called_once_with(operation.pk)
            self.assertIn("queued again", logs.output[0])

        for name, replies in (
            ("no worker answers", dict(scheduled=[], reserved=[], active=[])),
            (
                "a worker does not answer every request",
                dict(
                    scheduled=[{"celery@w1": []}, {"celery@w2": []}],
                    active=[{"celery@w1": []}, {"celery@w2": []}],
                ),
            ),
            ("a worker answers twice", dict(reserved=[{"celery@w1": []}] * 2)),
            (
                "a worker answers with an error",
                dict(active=[{"celery@w1": {"error": "KeyError()"}}]),
            ),
        ):
            with self.subTest(name):
                with self.assertLogs(
                    "openwisp_firmware_upgrader.tasks", "INFO"
                ) as logs:
                    check([set(), set()], answers(**replies))
                delay.assert_not_called()
                self.assertIn("is unknown", logs.output[0])

        with self.subTest("a broker which cannot be read"):
            with mock.patch.object(control, "broadcast") as asked:
                with self.assertLogs(
                    "openwisp_firmware_upgrader.tasks", "INFO"
                ) as logs:
                    tasks.requeue_lost_upgrades.run(device.pk)
            asked.assert_not_called()
            delay.assert_not_called()
            self.assertIn("is unknown", logs.output[0])

        with self.subTest("a search is skipped while another one holds the lock"):
            cache.add(lock, True, 60)
            with self.assertLogs("openwisp_firmware_upgrader.tasks", "INFO") as logs:
                broker, asked = check([set(), set()], answers())
            cache.delete(lock)
            broker.assert_not_called()
            asked.assert_not_called()
            delay.assert_not_called()
            self.assertIn("another search holds the lock", logs.output[0])

        with self.subTest("a search releases its lock, even when it fails"):
            with self.assertRaises(ConnectionError):
                check(ConnectionError("broker is down"), answers())
            self.assertIsNone(cache.get(lock))

        for status in ("success", "failed", "aborted", "cancelled"):
            with self.subTest("an operation which is not in progress", status=status):
                UpgradeOperation.objects.filter(pk=operation.pk).update(status=status)
                broker, asked = check([set(), set()], answers())
                broker.assert_not_called()
                asked.assert_not_called()
                delay.assert_not_called()
