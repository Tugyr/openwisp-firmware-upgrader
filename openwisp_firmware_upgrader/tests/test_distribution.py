import importlib
import uuid
from datetime import timedelta
from unittest import mock

import semver
import swapper
from django.contrib import admin
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory, TestCase, override_settings
from django.urls import resolve, reverse
from django.utils import timezone

from openwisp_controller.config.signals import checksum_requested
from openwisp_users.tests.utils import TestMultitenantAdminMixin
from openwisp_utils.tests import AssertNumQueriesSubTestMixin

from .. import settings as app_settings
from .. import tasks
from ..distribution import (
    DistributedBuild,
    State,
    evaluate,
    os_version,
    select_target,
    start_upgrade,
)
from ..swapper import load_model
from .base import TestUpgraderMixin

Build = load_model("Build")
BuildDistribution = load_model("BuildDistribution")
DeviceFirmware = load_model("DeviceFirmware")
DistributionUpgrade = load_model("DistributionUpgrade")
UpgradeOperation = load_model("UpgradeOperation")
Device = swapper.load_model("config", "Device")
DeviceConnection = swapper.load_model("connection", "DeviceConnection")
Group = swapper.load_model("openwisp_users", "Group")
Notification = swapper.load_model("openwisp_notifications", "Notification")


class DistributionTestMixin(TestUpgraderMixin):
    OS = "OpenWrt 24.10.0 r28427 Custom {version}"

    def setUp(self):
        super().setUp()
        # the debounce of the firmware checks and their locks live in the cache
        cache.clear()

    def _create_distributable_build(self, version, images=True, **kwargs):
        kwargs.setdefault("os", self.OS.format(version=version))
        if "category" not in kwargs:
            kwargs.setdefault("organization", self._get_org())
        build = self._create_build(version=version, **kwargs)
        if images:
            self._create_firmware_image(build=build, type=self.TPLINK_4300_IMAGE)
        return build

    def _create_upgradable_device(self, name="device1", version="1.0.0", **kwargs):
        options = dict(
            name=name,
            organization=self._get_org(),
            model="TP-Link TL-WDR4300 v1",
            os=self.OS.format(version=version),
            mac_address=f"00:22:bb:33:cc:{Device.objects.count():02x}",
        )
        options.update(kwargs)
        device = self._create_device(**options)
        self._create_config(device=device)
        self._create_device_connection(
            device=device, credentials=self._get_credentials(organization=None)
        )
        return device

    def _create_distribution(self, build, groups=(), devices=(), **kwargs):
        kwargs.setdefault("all_devices", not (groups or devices))
        distribution = BuildDistribution.objects.create(build=build, **kwargs)
        distribution.groups.set(groups)
        distribution.devices.set(devices)
        return distribution

    def _evaluate(self, device):
        return evaluate([device])[device.pk]

    def _fail_upgrade(self, device):
        """Runs the firmware check of the device and fails the upgrade it starts."""
        tasks.check_device_firmware.run(device.pk)
        operation = UpgradeOperation.objects.get(device=device, status="in-progress")
        operation.status = "failed"
        operation.save()
        return operation


class TestDistribution(DistributionTestMixin, TestCase):
    def test_os_version(self):
        for os, expected in (
            ("OpenWrt 24.10.0 r28427", "24.10.0"),
            ("OpenWrt 24.10.0 r28427 Custom 1.2.0", "1.2.0"),
            ("OpenWrt 24.10.0 r28427 Custom 1.2.0-rc.1+build.5", "1.2.0-rc.1+build.5"),
            ("Base 1.0.0 Middle 2.0.0 Custom 3.0.0", "3.0.0"),
            # a leading zero is not allowed by semver
            ("OpenWrt 23.05.5 r24106 Custom 1.2.0", "1.2.0"),
            ("OpenWrt 23.05.5 r24106", None),
            ("OpenWrt SNAPSHOT r28000", None),
            ("", None),
            (None, None),
        ):
            with self.subTest(os=os):
                self.assertEqual(os_version(os), expected)

    def test_evaluate(self):
        device = self._create_upgradable_device(version="1.0.0")
        old = self._create_distributable_build("1.0.0")
        new = self._create_distributable_build("1.1.0")

        with self.subTest("no build is distributed to the device"):
            evaluation = self._evaluate(device)
            self.assertIs(evaluation.state, State.NOT_DISTRIBUTED)
            self.assertEqual(evaluation.installed.build_ids, {old.pk})
            self.assertEqual(str(evaluation), "1.0.0, not distributed")

        distribution = self._create_distribution(new)
        with self.subTest("a newer build is distributed to the device"):
            evaluation = self._evaluate(device)
            self.assertIs(evaluation.state, State.PENDING)
            self.assertEqual(evaluation.target.build_id, new.pk)
            self.assertEqual(evaluation.target.distribution_id, distribution.pk)
            self.assertEqual(str(evaluation), "1.0.0 → 1.1.0, pending")

        with self.subTest("the device reports the OS of the distributed build"):
            device.os = new.os
            evaluation = self._evaluate(device)
            self.assertIs(evaluation.state, State.UP_TO_DATE)
            self.assertEqual(str(evaluation), "1.1.0")

        with self.subTest("the OS of the device belongs to no build"):
            device.os = "OpenWrt 24.10.0 r28427"
            evaluation = self._evaluate(device)
            self.assertIs(evaluation.state, State.PENDING)
            self.assertEqual(evaluation.installed.build_ids, frozenset())
            self.assertEqual(evaluation.installed.version, "24.10.0")

        with self.subTest("the OS of the device has no version"):
            device.os = "OpenWrt SNAPSHOT"
            evaluation = self._evaluate(device)
            self.assertIs(evaluation.state, State.PENDING)
            self.assertEqual(str(evaluation.installed.version), "unknown")

        with self.subTest("an empty OS identifier matches no build without one"):
            Build.objects.filter(pk=old.pk).update(os="")
            device.os = ""
            evaluation = self._evaluate(device)
            self.assertEqual(evaluation.installed.build_ids, frozenset())

    def test_firmware_record(self):
        device = self._create_upgradable_device(version="1.0.0")
        unidentified = self._create_distributable_build("1.1.0", os=None)
        identified = self._create_distributable_build("1.0.5")
        self._create_distribution(unidentified)
        device_fw = self._create_device_firmware(
            device=device,
            image=unidentified.firmwareimage_set.get(),
            installed=True,
            device_connection=False,
        )

        def evaluate_with_record(build, installed):
            DeviceFirmware.objects.filter(pk=device_fw.pk).update(
                image=build.firmwareimage_set.get(), installed=installed
            )
            return self._evaluate(device)

        for os in (None, ""):
            with self.subTest("an installed build without OS identifier", os=os):
                Build.objects.filter(pk=unidentified.pk).update(os=os)
                evaluation = evaluate_with_record(unidentified, installed=True)
                self.assertIs(evaluation.state, State.UP_TO_DATE)
                self.assertEqual(evaluation.installed.build_ids, {unidentified.pk})
                self.assertEqual(str(evaluation), "1.1.0")

        with self.subTest("a build without OS identifier which is not installed"):
            evaluation = evaluate_with_record(unidentified, installed=False)
            self.assertIs(evaluation.state, State.PENDING)
            self.assertEqual(evaluation.installed.build_ids, frozenset())
            self.assertEqual(evaluation.installed.version, "1.0.0")

        with self.subTest("a build with an OS identifier the device does not report"):
            evaluation = evaluate_with_record(identified, installed=True)
            self.assertEqual(evaluation.installed.build_ids, frozenset())
            self.assertEqual(evaluation.installed.version, "1.0.0")

        with self.subTest("the OS identifier of the device prevails over the record"):
            device.os = identified.os
            evaluation = evaluate_with_record(unidentified, installed=True)
            self.assertIs(evaluation.state, State.PENDING)
            self.assertEqual(evaluation.installed.build_ids, {identified.pk})
            self.assertEqual(evaluation.installed.version, "1.0.5")

    def test_target(self):
        org = self._get_org()
        group = self._create_device_group(organization=org)
        device = self._create_upgradable_device(group=group)
        for_all = self._create_distributable_build("1.3.0")
        for_group = self._create_distributable_build("1.2.0")
        for_device = self._create_distributable_build("1.1.0")
        self._create_distribution(for_all)

        with self.subTest("the highest version of the builds for all devices"):
            self._create_distribution(self._create_distributable_build("1.2.5"))
            self.assertEqual(self._evaluate(device).target.build_id, for_all.pk)

        with self.subTest("a build for the group overrides those for all devices"):
            self._create_distribution(for_group, groups=[group])
            self.assertEqual(self._evaluate(device).target.build_id, for_group.pk)

        with self.subTest("a build for the device overrides those for its group"):
            self._create_distribution(for_device, devices=[device])
            self.assertEqual(self._evaluate(device).target.build_id, for_device.pk)

        BuildDistribution.objects.all().delete()
        with self.subTest("a distribution which has not started gives no build"):
            self._create_distribution(
                for_all, start_at=timezone.now() + timedelta(hours=1)
            )
            self.assertIsNone(self._evaluate(device).target)

        BuildDistribution.objects.all().delete()
        with self.subTest("a build without an image for the device model"):
            self._create_distribution(
                self._create_distributable_build("2.0.0", images=False)
            )
            self.assertIsNone(self._evaluate(device).target)

        BuildDistribution.objects.all().delete()
        with self.subTest("a build of another organization"):
            org2 = self._create_org(name="org2", slug="org2")
            self._create_distribution(
                self._create_distributable_build("3.0.0", organization=org2)
            )
            self.assertIsNone(self._evaluate(device).target)

        BuildDistribution.objects.all().delete()
        with self.subTest("a build whose version is not semver is ignored"):
            self._create_distribution(self._create_distributable_build("4.0"))
            with self.assertLogs(
                "openwisp_firmware_upgrader.distribution", level="WARNING"
            ) as logs:
                self.assertIsNone(self._evaluate(device).target)
            self.assertIn("is not semver", logs.output[0])

    def test_target_of_equal_versions(self):
        device = self._create_upgradable_device()
        now = timezone.now()
        earlier = now - timedelta(hours=1)

        def distributed(created=now, paused=False, distribution_created=now):
            """Returns a distribution to all devices of a build of version 1.1.0."""
            return DistributedBuild(
                distribution_id=uuid.uuid4(),
                distribution_created=distribution_created,
                paused=paused,
                build_id=uuid.uuid4(),
                label="1.1.0",
                version=semver.Version.parse("1.1.0"),
                created=created,
                organization_id=device.organization_id,
                image_ids={self.TPLINK_4300_IMAGE: uuid.uuid4()},
                all_devices=True,
                group_ids=frozenset(),
                device_ids=frozenset(),
            )

        for name, winner, loser in (
            (
                "the build created later, even paused and distributed earlier",
                distributed(paused=True, distribution_created=earlier),
                distributed(created=earlier),
            ),
            (
                "then the active distribution, even if older",
                distributed(distribution_created=earlier),
                distributed(paused=True),
            ),
            (
                "then the newer distribution",
                distributed(),
                distributed(distribution_created=earlier),
            ),
        ):
            with self.subTest(name):
                for builds in ([winner, loser], [loser, winner]):
                    self.assertEqual(
                        select_target(builds, device).distribution_id,
                        winner.distribution_id,
                    )

    @mock.patch.object(app_settings, "DISTRIBUTION_UPGRADE_OPTIONS", {"c": True})
    def test_firmware_check_starts_upgrade(self):
        device = self._create_upgradable_device()
        new = self._create_distributable_build("1.1.0")
        distribution = self._create_distribution(new)
        tasks.check_device_firmware.run(device.pk)
        operation = UpgradeOperation.objects.get()
        self.assertEqual(operation.device, device)
        self.assertEqual(operation.image.build, new)
        self.assertEqual(operation.upgrade_options, {"c": True})
        self.assertEqual(operation.distribution_upgrade.distribution, distribution)
        device_fw = DeviceFirmware.objects.get(device=device)
        self.assertEqual(device_fw.image, operation.image)
        self.assertFalse(device_fw.installed)
        self.assertIs(self._evaluate(device).state, State.UPDATING)

        with self.subTest("no second upgrade starts while the first one runs"):
            tasks.check_device_firmware.run(device.pk)
            self.assertEqual(UpgradeOperation.objects.count(), 1)

        with self.subTest("an up to date device is not upgraded"):
            UpgradeOperation.objects.all().delete()
            Device.objects.filter(pk=device.pk).update(os=new.os)
            tasks.check_device_firmware.run(device.pk)
            self.assertEqual(UpgradeOperation.objects.count(), 0)

        with self.subTest("a device which no longer exists is skipped"):
            tasks.check_device_firmware.run(uuid.uuid4())
            self.assertEqual(UpgradeOperation.objects.count(), 0)

    @mock.patch.object(DeviceConnection, "get_working_connection")
    @mock.patch("openwisp_firmware_upgrader.upgraders.openwrt.OpenWrt.upgrade")
    def test_upgrade_to_build_without_os_identifier(
        self, _upgrade, get_working_connection
    ):
        device = self._create_upgradable_device()
        get_working_connection.return_value = device.deviceconnection_set.get()
        self._create_distribution(self._create_distributable_build("1.1.0", os=None))
        with self.captureOnCommitCallbacks(execute=True):
            tasks.check_device_firmware.run(device.pk)
        self.assertEqual(UpgradeOperation.objects.get().status, "success")
        tasks.check_device_firmware.run(device.pk)
        self.assertEqual(
            UpgradeOperation.objects.count(),
            1,
            "the device is upgraded again to the build it has just installed",
        )
        self.assertIs(self._evaluate(device).state, State.UP_TO_DATE)

    def test_firmware_check_device_without_connection(self):
        device = self._create_upgradable_device()
        device.deviceconnection_set.all().delete()
        self._create_distribution(self._create_distributable_build("1.1.0"))
        with self.assertLogs(
            "openwisp_firmware_upgrader.distribution", level="ERROR"
        ) as logs:
            tasks.check_device_firmware.run(device.pk)
        self.assertIn("cannot be upgraded to 1.1.0", logs.output[0])
        self.assertEqual(UpgradeOperation.objects.count(), 0)

    @mock.patch("openwisp_firmware_upgrader.base.models.upgrade_firmware.delay")
    def test_upgrade_of_withdrawn_distribution(self, delay):
        device = self._create_upgradable_device()
        build = self._create_distributable_build("1.1.0")
        for name, withdraw in (
            ("the distribution has been deleted", BuildDistribution.delete),
            ("the distribution has been paused", BuildDistribution.pause),
        ):
            with self.subTest(name):
                distribution = self._create_distribution(build)
                target = self._evaluate(device).target
                withdraw(distribution)
                with self.captureOnCommitCallbacks(execute=True):
                    with self.assertLogs(
                        "openwisp_firmware_upgrader.distribution", level="INFO"
                    ) as logs:
                        start_upgrade(device, target)
                self.assertIn("has been paused or deleted meanwhile", logs.output[0])
                self.assertEqual(UpgradeOperation.objects.count(), 0)
                self.assertEqual(DistributionUpgrade.objects.count(), 0)
                delay.assert_not_called()

    def test_attempts(self):
        # the notification settings of a new user are created on commit
        with self.captureOnCommitCallbacks(execute=True):
            self._get_admin()
            device = self._create_upgradable_device()
        distribution = self._create_distribution(
            self._create_distributable_build("1.1.0")
        )
        for _attempt in range(app_settings.DISTRIBUTION_ATTEMPTS):
            self.assertIs(self._evaluate(device).state, State.PENDING)
            self._fail_upgrade(device)
        self.assertIs(self._evaluate(device).state, State.FAILED)

        with self.subTest("the failure is notified once"):
            for _check in range(2):
                with self.captureOnCommitCallbacks(execute=True):
                    tasks.check_device_firmware.run(device.pk)
            self.assertEqual(
                UpgradeOperation.objects.count(), app_settings.DISTRIBUTION_ATTEMPTS
            )
            notification = Notification.objects.get()
            self.assertEqual(notification.level, "error")
            self.assertEqual(notification.target, device)
            self.assertIn(
                f"does not have firmware 1&#46;1&#46;0 after "
                f"{app_settings.DISTRIBUTION_ATTEMPTS} upgrade operations in a row",
                notification.message,
            )

        with self.subTest("resuming one device forgets its failed attempts"):
            other = self._create_upgradable_device(name="device2")
            for _attempt in range(app_settings.DISTRIBUTION_ATTEMPTS):
                self._fail_upgrade(other)
            distribution.resume(device)
            self.assertIs(self._evaluate(device).state, State.PENDING)
            self.assertIs(self._evaluate(other).state, State.FAILED)

        with self.subTest("an upgrade started by hand does not count as an attempt"):
            UpgradeOperation.objects.filter(device=other).order_by("-created")[
                0
            ].distribution_upgrade.delete()
            self.assertIs(self._evaluate(other).state, State.PENDING)

    def test_pause_and_resume(self):
        device = self._create_upgradable_device()
        distribution = self._create_distribution(
            self._create_distributable_build("1.1.0")
        )
        tasks.check_device_firmware.run(device.pk)
        operation = UpgradeOperation.objects.get()

        with self.subTest("a pause cancels the upgrades which are not flashing yet"):
            distribution.pause()
            distribution.refresh_from_db()
            operation.refresh_from_db()
            self.assertTrue(distribution.paused)
            self.assertEqual(operation.status, "cancelled")
            self.assertIs(self._evaluate(device).state, State.PAUSED)
            tasks.check_device_firmware.run(device.pk)
            self.assertEqual(UpgradeOperation.objects.count(), 1)

        with self.subTest("a resume lets the upgrades start again"):
            distribution.resume()
            distribution.refresh_from_db()
            self.assertFalse(distribution.paused)
            self.assertIs(self._evaluate(device).state, State.PENDING)

        with self.subTest("an upgrade which is flashing is not cancelled"):
            tasks.check_device_firmware.run(device.pk)
            flashing = UpgradeOperation.objects.get(status="in-progress")
            flashing.update_progress(90)
            distribution.pause()
            flashing.refresh_from_db()
            self.assertEqual(flashing.status, "in-progress")

        with self.subTest("cancelling the upgrade of a device pauses that device"):
            distribution.resume()
            flashing.update_progress(10)
            flashing.cancel()
            self.assertIs(self._evaluate(device).state, State.PAUSED)

    def test_deleted_distribution_cancels_its_upgrades(self):
        device = self._create_upgradable_device()
        distribution = self._create_distribution(
            self._create_distributable_build("1.1.0")
        )
        tasks.check_device_firmware.run(device.pk)
        distribution.delete()
        self.assertEqual(UpgradeOperation.objects.get().status, "cancelled")
        self.assertEqual(DistributionUpgrade.objects.count(), 0)
        self.assertIs(self._evaluate(device).state, State.NOT_DISTRIBUTED)

    def test_checksum_request(self):
        device = self._create_upgradable_device()
        path = "openwisp_firmware_upgrader.base.models.check_device_firmware.delay"

        with self.subTest("the requests of one minute start one check"):
            with mock.patch(path) as delay:
                for _request in range(2):
                    checksum_requested.send(sender=Device, instance=device)
            delay.assert_called_once_with(str(device.pk))

        cache.clear()
        with self.subTest("a failure does not fail the request of the device"):
            with mock.patch(path, side_effect=RuntimeError("broker is down")):
                with self.assertLogs(
                    "openwisp_firmware_upgrader.base.models", level="ERROR"
                ) as logs:
                    checksum_requested.send(sender=Device, instance=device)
            self.assertIn("Could not schedule the firmware check", logs.output[0])

    def test_firmware_check_lock(self):
        device = self._create_upgradable_device()
        self._create_distribution(self._create_distributable_build("1.1.0"))
        lock = f"firmware_upgrader:distribution:lock:{device.pk}"

        with self.subTest("a check is skipped while another one holds the lock"):
            cache.add(lock, True, 60)
            tasks.check_device_firmware.run(device.pk)
            self.assertEqual(UpgradeOperation.objects.count(), 0)

        with self.subTest("a check releases its lock"):
            cache.delete(lock)
            tasks.check_device_firmware.run(device.pk)
            self.assertEqual(UpgradeOperation.objects.count(), 1)
            self.assertIsNone(cache.get(lock))

    def test_default_group_permissions(self):
        opts = BuildDistribution._meta
        codenames = {
            name: set(
                Group.objects.get(name=name)
                .permissions.filter(
                    content_type__app_label=opts.app_label,
                    content_type__model=opts.model_name,
                )
                .values_list("codename", flat=True)
            )
            for name in ("Administrator", "Operator")
        }
        self.assertEqual(
            codenames["Administrator"],
            {
                f"{action}_builddistribution"
                for action in ("add", "change", "delete", "view")
            },
        )
        self.assertEqual(codenames["Operator"], {"view_builddistribution"})

    def test_attempts_setting(self):
        # the setting is validated when the settings module is imported
        self.addCleanup(importlib.reload, app_settings)
        for value in (0, -1, "3", None):
            with self.subTest(value=value):
                with override_settings(
                    OPENWISP_FIRMWARE_UPGRADER_DISTRIBUTION_ATTEMPTS=value
                ):
                    with self.assertRaises(ImproperlyConfigured):
                        importlib.reload(app_settings)


class TestDistributionAdmin(
    AssertNumQueriesSubTestMixin,
    TestMultitenantAdminMixin,
    DistributionTestMixin,
    TestCase,
):
    app_label = BuildDistribution._meta.app_label
    config_app_label = Device._meta.app_label

    def setUp(self):
        super().setUp()
        self.device = self._create_upgradable_device()
        self.build = self._create_distributable_build("1.1.0")
        self.distribution = self._create_distribution(self.build)
        self.client.force_login(self._get_admin())

    def _url(self, name, *args):
        return reverse(f"admin:{self.app_label}_builddistribution_{name}", args=args)

    def _build_params(self, build, **distribution):
        params = {
            "category": str(build.category_id),
            "version": build.version,
            "os": build.os or "",
            "changelog": "",
            "firmwareimage_set-TOTAL_FORMS": 0,
            "firmwareimage_set-INITIAL_FORMS": 0,
            "firmwareimage_set-MIN_NUM_FORMS": 0,
            "firmwareimage_set-MAX_NUM_FORMS": 1000,
            "distributions-TOTAL_FORMS": 1,
            "distributions-INITIAL_FORMS": 0,
            "distributions-MIN_NUM_FORMS": 0,
            "distributions-MAX_NUM_FORMS": 1000,
            "distributions-0-build": str(build.pk),
            "distributions-0-start_at_0": "",
            "distributions-0-start_at_1": "",
        }
        params.update(
            {f"distributions-0-{key}": value for key, value in distribution.items()}
        )
        return params

    def test_build_inline(self):
        build = self._create_distributable_build("1.2.0", images=False)
        path = reverse(f"admin:{self.app_label}_build_change", args=[build.pk])

        with self.subTest("a distribution needs an audience"):
            response = self.client.post(
                path, self._build_params(build, paused="on"), follow=True
            )
            self.assertContains(response, "A distribution needs an audience")
            self.assertEqual(build.distributions.count(), 0)

        with self.subTest("a device of another organization is refused"):
            org2 = self._create_org(name="org2", slug="org2")
            foreign = self._create_upgradable_device(name="foreign", organization=org2)
            response = self.client.post(
                path, self._build_params(build, devices=str(foreign.pk)), follow=True
            )
            self.assertContains(response, "the organization of the build category")
            self.assertEqual(build.distributions.count(), 0)

        with self.subTest("a distribution to all devices is added"):
            response = self.client.post(
                path, self._build_params(build, all_devices="on"), follow=True
            )
            self.assertEqual(response.status_code, 200)
            distribution = build.distributions.get()
            self.assertTrue(distribution.all_devices)
            self.assertContains(
                self.client.get(path), self._url("change", distribution.pk)
            )

        with self.subTest("a build whose version is not semver is not distributed"):
            other = self._create_build(version="0.2")
            response = self.client.post(
                reverse(f"admin:{self.app_label}_build_change", args=[other.pk]),
                self._build_params(other, all_devices="on"),
                follow=True,
            )
            self.assertContains(response, "is not a semantic version")
            self.assertEqual(other.distributions.count(), 0)

    def test_build_inline_existing_distribution(self):
        path = reverse(f"admin:{self.app_label}_build_change", args=[self.build.pk])

        def params(**distribution):
            result = self._build_params(
                self.build,
                id=str(self.distribution.pk),
                all_devices="on",
                **distribution,
            )
            result["distributions-INITIAL_FORMS"] = 1
            return result

        with self.subTest("a distribution in effect cannot be scheduled again"):
            start = timezone.localtime(timezone.now() + timedelta(days=1))
            response = self.client.post(
                path,
                params(
                    start_at_0=start.strftime("%Y-%m-%d"),
                    start_at_1=start.strftime("%H:%M:%S"),
                ),
                follow=True,
            )
            self.assertContains(
                response,
                "This distribution is already in effect and cannot be "
                "scheduled again: pause it instead.",
            )
            self.distribution.refresh_from_db()
            self.assertIsNone(self.distribution.start_at)

        with self.subTest("pausing in the inline cancels the upgrades"):
            tasks.check_device_firmware.run(self.device.pk)
            operation = UpgradeOperation.objects.get()
            self.client.post(path, params(paused="on"))
            self.distribution.refresh_from_db()
            operation.refresh_from_db()
            self.assertTrue(self.distribution.paused)
            self.assertEqual(operation.status, "cancelled")
            self.assertIs(self._evaluate(self.device).state, State.PAUSED)

        with self.subTest("resuming in the inline lets the upgrades start again"):
            self.client.post(
                path, {**params(), "initial-distributions-0-paused": "True"}
            )
            self.distribution.refresh_from_db()
            self.assertFalse(self.distribution.paused)
            self.assertIs(self._evaluate(self.device).state, State.PENDING)

        with self.subTest("a pause made after the page was opened is kept"):
            self.distribution.pause()
            self.client.post(
                path,
                {
                    **params(devices=str(self.device.pk)),
                    "initial-distributions-0-paused": "False",
                },
            )
            self.distribution.refresh_from_db()
            self.assertEqual(list(self.distribution.devices.all()), [self.device])
            self.assertTrue(self.distribution.paused)

        with self.subTest("a resume made after the page was opened is kept"):
            self.distribution.resume()
            self.client.post(
                path, {**params(paused="on"), "initial-distributions-0-paused": "True"}
            )
            self.distribution.refresh_from_db()
            self.assertFalse(self.distribution.devices.exists())
            self.assertFalse(self.distribution.paused)

    def test_changelist(self):
        group = self._create_device_group()
        other = self._create_upgradable_device(name="device2", group=group)
        self._create_distribution(
            self._create_distributable_build("1.2.0"), groups=[group], devices=[other]
        )
        with self.assertNumQueries(17):
            response = self.client.get(self._url("changelist"))
        self.assertContains(response, "all devices")
        self.assertContains(response, "1 group, 1 device")
        self.assertNotContains(response, group.name)
        self.assertNotContains(response, other.name)
        self.assertContains(response, "at once")
        self.assertContains(response, "pending")
        self.assertContains(response, "0 of 1 up to date", count=2)
        self.assertNotContains(response, self._url("add"))

    def test_distribution_page(self):
        up_to_date = self._create_upgradable_device(name="device2", version="1.1.0")
        path = self._url("change", self.distribution.pk)
        with self.assertNumQueries(20):
            response = self.client.get(path)
        self.assertContains(response, self.device.name)
        self.assertContains(response, up_to_date.name)
        self.assertContains(response, "1 of 2 up to date")
        self.assertContains(response, self._url("pause", self.distribution.pk))

        with self.subTest("the devices are filtered by state"):
            response = self.client.get(path, {"state": "pending"})
            self.assertContains(response, self.device.name)
            self.assertNotContains(response, up_to_date.name)
            self.assertNotContains(
                self.client.get(path, {"state": "failed"}), self.device.name
            )
            self.assertEqual(self.client.get(path, {"state": "x"}).status_code, 400)

        with self.subTest("the progress alone is served for the refresh"):
            with self.assertNumQueries(15):
                response = self.client.get(self._url("progress", self.distribution.pk))
            self.assertContains(response, self.device.name)
            self.assertContains(response, up_to_date.name)
            self.assertNotContains(response, "<html")

        with self.subTest("a scheduled distribution lists no devices"):
            self.distribution.start_at = timezone.now() + timedelta(hours=1)
            self.distribution.save()
            response = self.client.get(path)
            self.assertContains(response, "Scheduled: starts at")
            self.assertNotContains(response, self.device.name)
            self.assertNotContains(response, up_to_date.name)

        with self.subTest("the page names each group and device of the audience"):
            group = self._create_device_group()
            distribution = self._create_distribution(
                self._create_distributable_build("1.2.0"),
                groups=[group],
                devices=[self.device],
            )
            response = self.client.get(self._url("change", distribution.pk))
            self.assertContains(response, "1 group, 1 device")
            self.assertContains(
                response, f"group {group.name}, device {self.device.name}"
            )

    def test_pause_and_resume(self):
        pause = self._url("pause", self.distribution.pk)
        resume = self._url("resume", self.distribution.pk)
        page = self._url("change", self.distribution.pk)

        with self.subTest("a GET request changes nothing"):
            self.assertRedirects(self.client.get(pause), page)
            self.distribution.refresh_from_db()
            self.assertFalse(self.distribution.paused)

        with self.subTest("pause"):
            self.assertRedirects(self.client.post(pause), page)
            self.distribution.refresh_from_db()
            self.assertTrue(self.distribution.paused)
            self.assertContains(self.client.get(page), resume)

        with self.subTest("resume"):
            self.assertRedirects(self.client.post(resume), page)
            self.distribution.refresh_from_db()
            self.assertFalse(self.distribution.paused)

        with self.subTest("resume one device"):
            for _attempt in range(app_settings.DISTRIBUTION_ATTEMPTS):
                self._fail_upgrade(self.device)
            resume_device = self._url(
                "resume_device", self.distribution.pk, self.device.pk
            )
            self.assertContains(self.client.get(page), resume_device)
            self.assertRedirects(
                self.client.post(resume_device + "?state=failed"),
                page + "?state=failed",
            )
            self.assertIs(self._evaluate(self.device).state, State.PENDING)

    def test_resume_device_not_upgraded(self):
        other = self._create_upgradable_device(name="device2")
        self._create_distribution(
            self._create_distributable_build("1.2.0"), devices=[other]
        )
        org2 = self._create_org(name="org2", slug="org2")
        foreign = self._create_upgradable_device(name="foreign", organization=org2)

        with self.subTest("a device which gets the build of another distribution"):
            response = self.client.post(
                self._url("resume_device", self.distribution.pk, other.pk)
            )
            self.assertEqual(response.status_code, 404)

        with self.subTest("a device of an organization the user does not manage"):
            self.client.force_login(
                self._create_administrator(organizations=[self._get_org()])
            )
            response = self.client.post(
                self._url("resume_device", self.distribution.pk, foreign.pk)
            )
            self.assertEqual(response.status_code, 404)

    def test_permissions(self):
        pause = self._url("pause", self.distribution.pk)
        page = self._url("change", self.distribution.pk)

        with self.subTest("an operator sees the distribution but cannot pause it"):
            self.client.force_login(
                self._create_operator(organizations=[self._get_org()])
            )
            response = self.client.get(page)
            self.assertContains(response, self.device.name)
            self.assertNotContains(response, pause)
            self.assertEqual(self.client.post(pause).status_code, 403)
            self.distribution.refresh_from_db()
            self.assertFalse(self.distribution.paused)

        with self.subTest("an administrator of another organization"):
            org2 = self._create_org(name="org2", slug="org2")
            self.client.force_login(self._create_administrator(organizations=[org2]))
            self.assertEqual(self.client.get(page).status_code, 404)
            self.assertEqual(
                self.client.get(
                    self._url("progress", self.distribution.pk)
                ).status_code,
                404,
            )
            self.assertEqual(self.client.post(pause).status_code, 404)
            self.assertNotContains(
                self.client.get(self._url("changelist")), str(self.build)
            )

    def test_delete_permission(self):
        model_admin = admin.site.get_model_admin(BuildDistribution)
        org = self._get_org()
        administrator = self._create_administrator(organizations=[org])
        build_delete = reverse(
            f"admin:{self.app_label}_build_delete", args=[self.build.pk]
        )
        for name, user, path, expected in (
            ("an administrator deletes the build", administrator, build_delete, True),
            (
                "an operator deletes the build",
                self._create_operator(organizations=[org]),
                build_delete,
                False,
            ),
            (
                "an administrator deletes the distribution alone",
                administrator,
                self._url("delete", self.distribution.pk),
                False,
            ),
        ):
            with self.subTest(name):
                request = RequestFactory().get(path)
                request.resolver_match = resolve(path)
                request.user = user
                self.assertIs(
                    model_admin.has_delete_permission(request, self.distribution),
                    expected,
                )

    def test_device_list(self):
        self._create_upgradable_device(name="device2", version="1.1.0")
        org2 = self._create_org(name="org2", slug="org2")
        self._create_upgradable_device(name="device3", organization=org2)
        with self.assertNumQueries(16):
            response = self.client.get(
                reverse(f"admin:{self.config_app_label}_device_changelist")
            )
        for name, firmware in (
            ("a pending device", "1.0.0 → 1.1.0, pending"),
            ("an up to date device", "1.1.0"),
            ("a device to which no build is distributed", "1.0.0, not distributed"),
        ):
            with self.subTest(name):
                self.assertContains(
                    response, f'<td class="field-firmware">{firmware}</td>', html=True
                )
