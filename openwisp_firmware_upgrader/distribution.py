import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from uuid import UUID

import semver
import swapper
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q, Window
from django.db.models.functions import RowNumber
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from openwisp_notifications.signals import notify

from . import settings as app_settings
from .hardware import REVERSE_FIRMWARE_IMAGE_MAP
from .swapper import load_model

logger = logging.getLogger(__name__)

FINISHED_STATUSES = ("success", "failed", "aborted", "cancelled")
# https://semver.org/#is-there-a-suggested-regular-expression-regex-to-check-a-semver-string
# without the anchors, bounded so that it does not match inside a longer token
SEMVER = re.compile(
    r"(?<![\w.+-])"
    r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:-(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*)?"
    r"(?:\+[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?"
    r"(?![\w.+-])"
)


@dataclass(frozen=True)
class DistributedBuild:
    distribution_id: UUID
    distribution_created: datetime
    paused: bool
    build_id: UUID
    label: str
    version: semver.Version
    created: datetime
    organization_id: UUID | None
    image_ids: dict[str, UUID]
    all_devices: bool
    group_ids: frozenset[UUID]
    device_ids: frozenset[UUID]


@dataclass(frozen=True)
class OsBuild:
    build_id: UUID
    version: str
    organization_id: UUID | None


@dataclass(frozen=True)
class RecordedFirmware:
    installed: bool
    build_id: UUID
    version: str
    os: str | None


@dataclass(frozen=True)
class Target:
    build_id: UUID
    version: str
    image_id: UUID
    distribution_id: UUID
    paused: bool


@dataclass(frozen=True)
class Installed:
    build_ids: frozenset[UUID]
    version: str


class State(Enum):
    NOT_DISTRIBUTED = "not distributed"
    UP_TO_DATE = "up to date"
    UPDATING = "updating"
    FAILED = "failed"
    PENDING = "pending"
    PAUSED = "paused"

    @property
    def label(self):
        return STATE_LABELS[self]


STATE_LABELS = {
    State.NOT_DISTRIBUTED: _("not distributed"),
    State.UP_TO_DATE: _("up to date"),
    State.UPDATING: _("updating"),
    State.FAILED: _("failed"),
    State.PENDING: _("pending"),
    State.PAUSED: _("paused"),
}


@dataclass(frozen=True)
class Evaluation:
    state: State
    installed: Installed
    target: Target | None

    def __str__(self):
        if self.state is State.UP_TO_DATE:
            return str(self.installed.version)
        if self.state is State.NOT_DISTRIBUTED:
            return f"{self.installed.version}, {self.state.label}"
        return f"{self.installed.version} → {self.target.version}, {self.state.label}"


def os_version(os):
    """
    Returns the version found in the OS identifier of a device.

    A firmware built on another system names more than one version, as in
    "OpenWrt 24.10.0 r28427 Custom 1.2.0": the last one is its own.
    """
    versions = SEMVER.findall(os or "")
    return versions[-1] if versions else None


def select_target(builds, device):
    image_type = REVERSE_FIRMWARE_IMAGE_MAP.get(device.model)
    visible = [b for b in builds if b.organization_id in (None, device.organization_id)]
    levels = (
        [b for b in visible if device.pk in b.device_ids],
        [b for b in visible if device.group_id in b.group_ids],
        [b for b in visible if b.all_devices],
    )
    level = next(filter(None, levels), [])
    candidates = [b for b in level if image_type in b.image_ids]
    if not candidates:
        return None
    # The creation time breaks the ties of semver (build metadata, one version
    # in two categories), so the target never alternates between two builds.
    # Of two distributions of one build the active one wins, then the newer one.
    best = max(
        candidates,
        key=lambda b: (b.version, b.created, not b.paused, b.distribution_created),
    )
    return Target(
        best.build_id,
        best.label,
        best.image_ids[image_type],
        best.distribution_id,
        best.paused,
    )


def resolve_installed(device, os_builds, recorded):
    visible = [
        b for b in os_builds if b.organization_id in (device.organization_id, None)
    ]
    if visible:
        # The OS identifier is unique per organization only, so a shared category
        # can hold a build with the same one: each of them counts as installed.
        own = min(visible, key=lambda b: b.organization_id is None)
        return Installed(frozenset(b.build_id for b in visible), own.version)
    # a build with an OS identifier is installed only when the device reports it
    if recorded is not None and recorded.installed and not recorded.os:
        return Installed(frozenset({recorded.build_id}), recorded.version)
    return Installed(frozenset(), os_version(device.os) or _("unknown"))


def attempts_exhausted(recent_counted_for, distribution_id):
    latest = recent_counted_for[: app_settings.DISTRIBUTION_ATTEMPTS]
    return len(latest) == app_settings.DISTRIBUTION_ATTEMPTS and all(
        i == distribution_id for i in latest
    )


def decide(target, installed, in_progress, cancelled, recent_counted_for):
    if target is None:
        return State.NOT_DISTRIBUTED
    if target.build_id in installed.build_ids:
        return State.UP_TO_DATE
    if in_progress:
        return State.UPDATING
    if target.paused or cancelled:
        return State.PAUSED
    if attempts_exhausted(recent_counted_for, target.distribution_id):
        return State.FAILED
    return State.PENDING


def distribution_status(distribution, states):
    if distribution.paused:
        return State.PAUSED.label
    if distribution.scheduled:
        return _("scheduled")
    for state in (State.UPDATING, State.PENDING, State.FAILED, State.PAUSED):
        if state in states:
            return state.label
    return State.UP_TO_DATE.label


def load_distributed_builds():
    distributions = load_model("BuildDistribution").objects.filter(
        Q(start_at__isnull=True) | Q(start_at__lte=timezone.now())
    )
    group_ids = defaultdict(set)
    for pk, group_id in distributions.filter(groups__isnull=False).values_list(
        "pk", "groups"
    ):
        group_ids[pk].add(group_id)
    device_ids = defaultdict(set)
    for pk, device_id in distributions.filter(devices__isnull=False).values_list(
        "pk", "devices"
    ):
        device_ids[pk].add(device_id)
    image_ids = defaultdict(dict)
    images = load_model("FirmwareImage").objects.filter(
        build_id__in=distributions.values("build_id")
    )
    for build_id, image_type, image_id in images.values_list("build_id", "type", "pk"):
        image_ids[build_id][image_type] = image_id
    rows = distributions.values_list(
        "pk",
        "created",
        "paused",
        "build_id",
        "build__version",
        "build__created",
        "build__category__organization_id",
        "all_devices",
    )
    builds = []
    for (
        pk,
        distribution_created,
        paused,
        build_id,
        label,
        created,
        organization_id,
        all_devices,
    ) in rows:
        try:
            version = semver.Version.parse(label)
        except ValueError:
            logger.warning(
                "Distribution %s is ignored: the version %r of its build %s "
                "is not semver",
                pk,
                label,
                build_id,
            )
            continue
        builds.append(
            DistributedBuild(
                distribution_id=pk,
                distribution_created=distribution_created,
                paused=paused,
                build_id=build_id,
                label=label,
                version=version,
                created=created,
                organization_id=organization_id,
                image_ids=image_ids[build_id],
                all_devices=all_devices,
                group_ids=frozenset(group_ids[pk]),
                device_ids=frozenset(device_ids[pk]),
            )
        )
    return builds


def load_installed(devices):
    os_builds = defaultdict(list)
    builds = load_model("Build").objects.filter(os__in={d.os for d in devices if d.os})
    for build_id, version, os, organization_id in builds.values_list(
        "pk", "version", "os", "category__organization_id"
    ):
        os_builds[os].append(OsBuild(build_id, version, organization_id))
    records = load_model("DeviceFirmware").objects.filter(
        device_id__in=[d.pk for d in devices]
    )
    recorded = {
        device_id: RecordedFirmware(installed, build_id, version, os)
        for device_id, installed, build_id, version, os in records.values_list(
            "device_id",
            "installed",
            "image__build_id",
            "image__build__version",
            "image__build__os",
        )
    }
    return {
        d.pk: resolve_installed(d, os_builds[d.os] if d.os else [], recorded.get(d.pk))
        for d in devices
    }


def load_operations(device_pks):
    operations = load_model("UpgradeOperation").objects.filter(device_id__in=device_pks)
    in_progress = set(
        operations.filter(status="in-progress").values_list("device_id", flat=True)
    )
    latest_finished = (
        operations.filter(status__in=FINISHED_STATUSES)
        .annotate(
            position=Window(
                RowNumber(), partition_by=F("device_id"), order_by=F("created").desc()
            )
        )
        .filter(position__lte=app_settings.DISTRIBUTION_ATTEMPTS)
        .order_by("position")
        .values_list(
            "device_id",
            "distribution_upgrade__distribution_id",
            "distribution_upgrade__counted",
        )
    )
    # the distribution each operation counts as an attempt for, None for none
    recent_counted_for = defaultdict(list)
    for device_id, distribution_id, counted in latest_finished:
        recent_counted_for[device_id].append(distribution_id if counted else None)
    latest_counted = (
        load_model("DistributionUpgrade")
        .objects.filter(
            operation__device_id__in=device_pks,
            operation__status__in=FINISHED_STATUSES,
            counted=True,
        )
        .annotate(
            position=Window(
                RowNumber(),
                partition_by=[F("operation__device_id"), F("distribution_id")],
                order_by=F("operation__created").desc(),
            )
        )
        .filter(position=1)
        .values_list("operation__device_id", "distribution_id", "operation__status")
    )
    # (device, distribution) pairs paused by cancelling the upgrade of the device
    cancelled = {
        (device_id, distribution_id)
        for device_id, distribution_id, status in latest_counted
        if status == "cancelled"
    }
    return in_progress, cancelled, recent_counted_for


def evaluate(devices):
    """
    Returns the evaluation of each device by its pk: what it has
    installed, the build distributed to it and the state of its upgrade.
    """
    devices = list(devices)
    builds = load_distributed_builds()
    installed = load_installed(devices)
    in_progress, cancelled, recent_counted_for = load_operations(
        [d.pk for d in devices]
    )
    evaluations = {}
    for device in devices:
        target = select_target(builds, device)
        state = decide(
            target,
            installed[device.pk],
            device.pk in in_progress,
            target is not None and (device.pk, target.distribution_id) in cancelled,
            recent_counted_for[device.pk],
        )
        evaluations[device.pk] = Evaluation(state, installed[device.pk], target)
    return evaluations


def check_firmware(device_pk):
    """
    Starts the upgrade of the device to the build distributed to it, if needed.
    """
    Device = swapper.load_model("config", "Device")
    device = Device.objects.select_related("organization").filter(pk=device_pk).first()
    if device is None:
        logger.info(
            "Firmware check of device %s skipped: the device no longer exists",
            device_pk,
        )
        return
    evaluation = evaluate([device])[device.pk]
    logger.info("Firmware of device %s (%s): %s", device.name, device.pk, evaluation)
    if evaluation.state is State.PENDING:
        start_upgrade(device, evaluation.target)
    elif evaluation.state is State.FAILED:
        notify_failure(device, evaluation.target)


def start_upgrade(device, target):
    BuildDistribution = load_model("BuildDistribution")
    DeviceFirmware = load_model("DeviceFirmware")
    try:
        device_fw = DeviceFirmware.objects.get(device=device)
    except DeviceFirmware.DoesNotExist:
        device_fw = DeviceFirmware(device=device)
    image = (
        load_model("FirmwareImage")
        .objects.select_related("build__category")
        .get(pk=target.image_id)
    )
    try:
        with transaction.atomic():
            # With the row locked, a concurrent pause() or deletion has either
            # committed by now or waits for this commit and cancels the operation.
            # Locked before the inserts: their foreign key would deadlock a deletion.
            active = (
                BuildDistribution.objects.select_for_update()
                .filter(pk=target.distribution_id, paused=False)
                .exists()
            )
            if active:
                operation = device_fw.start_upgrade(
                    image, app_settings.DISTRIBUTION_UPGRADE_OPTIONS
                )
                load_model("DistributionUpgrade").objects.create(
                    operation=operation, distribution_id=target.distribution_id
                )
    except ValidationError as error:
        logger.error(
            "Device %s (%s) cannot be upgraded to %s: %s",
            device.name,
            device.pk,
            target.version,
            "; ".join(error.messages),
        )
        return
    if not active:
        logger.info(
            "Upgrade of device %s (%s) to %s not started: "
            "its distribution %s has been paused or deleted meanwhile",
            device.name,
            device.pk,
            target.version,
            target.distribution_id,
        )
        return
    logger.info(
        "Upgrade of device %s (%s) to %s started",
        device.name,
        device.pk,
        target.version,
    )


def notify_failure(device, target):
    latest = (
        load_model("UpgradeOperation")
        .objects.filter(device=device, status__in=FINISHED_STATUSES)
        .order_by("-created")[:1]
    )
    # The claim rolls back if the notification fails, so that the next check
    # sends it.
    with transaction.atomic():
        # the conditional update claims the notification of this exhaustion once
        claimed = (
            load_model("DistributionUpgrade")
            .objects.filter(
                operation__in=latest,
                distribution_id=target.distribution_id,
                counted=True,
                failure_notified=False,
            )
            .update(failure_notified=True)
        )
        if not claimed:
            return
        notify.send(
            sender=device,
            target=device,
            type="generic_message",
            level="error",
            message=_(
                "%(device)s still does not have firmware %(version)s after "
                "%(attempts)s upgrade operations in a row; its distribution does "
                "not try again until it is resumed"
            )
            % {
                "device": escape_markdown(device.name),
                "version": escape_markdown(target.version),
                "attempts": app_settings.DISTRIBUTION_ATTEMPTS,
            },
        )


def escape_markdown(text):
    # entities keep the text literal through str.format, Markdown and HTML
    return re.sub(r"[^\w ]|_", lambda match: f"&#{ord(match.group())};", text)
