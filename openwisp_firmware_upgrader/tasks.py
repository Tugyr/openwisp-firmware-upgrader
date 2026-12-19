import logging

import redis
import swapper
from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.db import OperationalError
from django.utils.translation import gettext_lazy as _
from kombu.serialization import prepare_accept_content
from kombu.transport import redis as kombu_redis
from kombu.utils.json import loads

from openwisp_utils.tasks import OpenwispCeleryTask

from . import settings as app_settings
from .distribution import check_firmware
from .exceptions import RecoverableFailure
from .swapper import load_model

logger = logging.getLogger(__name__)
# seconds after which the per-device lock of a task that did not end expires
LOCK_TIMEOUT = 600


@shared_task(
    bind=True,
    autoretry_for=(RecoverableFailure,),
    soft_time_limit=app_settings.TASK_TIMEOUT,
    **app_settings.RETRY_OPTIONS,
)
def upgrade_firmware(self, operation_id):
    """
    Calls the ``upgrade()`` method of an
    ``UpgradeOperation`` instance in the background
    """
    try:
        operation = load_model("UpgradeOperation").objects.get(pk=operation_id)
        recoverable = self.request.retries < self.max_retries
        operation.upgrade(recoverable=recoverable)
    except SoftTimeLimitExceeded:
        operation.status = "failed"
        operation.log_line(_("Operation timed out."))
        logger.warning("SoftTimeLimitExceeded raised in upgrade_firmware task")
    except ObjectDoesNotExist:
        logger.warning(
            f"The UpgradeOperation object with id {operation_id} has been deleted"
        )


@shared_task(bind=True, soft_time_limit=app_settings.TASK_TIMEOUT)
def batch_upgrade_operation(self, batch_id, firmwareless):
    """
    Calls the ``batch_upgrade()`` method of a
    ``Build`` instance in the background
    """
    try:
        batch_operation = load_model("BatchUpgradeOperation").objects.get(pk=batch_id)
        batch_operation.upgrade(firmwareless=firmwareless)
    except SoftTimeLimitExceeded:
        batch_operation.status = "failed"
        batch_operation.save()
        logger.warning("SoftTimeLimitExceeded raised in batch_upgrade_operation task")
    except ObjectDoesNotExist:
        logger.warning(
            f"The BatchUpgradeOperation object with id {batch_id} has been deleted"
        )


@shared_task(base=OpenwispCeleryTask, bind=True)
def create_device_firmware(self, device_id):
    DeviceFirmware = load_model("DeviceFirmware")
    Device = swapper.load_model("config", "Device")

    qs = DeviceFirmware.objects.filter(device_id=device_id)
    if qs.exists():
        return

    device = Device.objects.get(pk=device_id)
    DeviceFirmware.create_for_device(device)


@shared_task(base=OpenwispCeleryTask, bind=True)
def create_all_device_firmwares(self, firmware_image_id):
    DeviceFirmware = load_model("DeviceFirmware")
    FirmwareImage = load_model("FirmwareImage")
    Device = swapper.load_model("config", "Device")

    fw_image = FirmwareImage.objects.select_related("build").get(pk=firmware_image_id)

    queryset = Device.objects.filter(os=fw_image.build.os)
    for device in queryset.iterator():
        DeviceFirmware.create_for_device(device, fw_image)


@shared_task(base=OpenwispCeleryTask)
def delete_firmware_files(files_to_delete):
    """
    Celery task to delete firmware image files and their parent directories if empty.

    Args:
        files_to_delete (list[str]): A list of file paths (relative to the storage backend)
                                     that should be deleted.
    """
    FirmwareImage = load_model("FirmwareImage")
    for file_path in files_to_delete:
        FirmwareImage._remove_file(file_path)


@shared_task(base=OpenwispCeleryTask)
def requeue_lost_upgrades(device_id):
    """
    Queues again the upgrade operations of the device which are in
    progress while neither the broker nor any worker holds their task
    """
    # one search per device at a time
    lock = f"firmware_upgrader:requeue:lock:{device_id}"
    if not cache.add(lock, True, LOCK_TIMEOUT):
        logger.info(
            "Search for the lost upgrade tasks of device %s skipped: "
            "another search holds the lock",
            device_id,
        )
        return
    try:
        operation_ids = list(
            load_model("UpgradeOperation")
            .objects.filter(device_id=device_id, status="in-progress")
            .values_list("pk", flat=True)
        )
        if not operation_ids:
            return
        found = operations_in_broker()
        if found is not None and not {str(pk) for pk in operation_ids} <= found:
            # A task moves from the broker to a worker, while a retry queues a new
            # task as the one it replaces ends: the broker is read before and
            # after the workers to find a task moving between them.
            reads = (operations_in_workers(), operations_in_broker())
            found = None if None in reads else found.union(*reads)
        if found is None:
            logger.info(
                "Whether the upgrade tasks of device %s are lost is unknown: "
                "the broker cannot be read or not every worker answered",
                device_id,
            )
            return
        for pk in operation_ids:
            if str(pk) not in found:
                logger.warning(
                    "Upgrade operation %s is in progress but neither the broker "
                    "nor any worker holds its task: queued again",
                    pk,
                )
                upgrade_firmware.delay(pk)
    finally:
        cache.delete(lock)


def operations_in_workers():
    """
    Returns the ids of the operations whose upgrade task a worker holds:
    executes, has taken or keeps for later. None when no worker answers,
    or a worker answers twice, with an error or not to every request.
    """
    control = upgrade_firmware.app.control
    nodes = None
    found = set()
    # in the order a task moves through them, to find one moving meanwhile
    for command in ("scheduled", "reserved", "active"):
        replies = control.broadcast(command, reply=True)
        names = [name for reply in replies for name in reply]
        if not names or len(set(names)) < len(names):
            return None
        if nodes is not None and set(names) != nodes:
            return None
        nodes = set(names)
        for reply in replies:
            for tasks in reply.values():
                if not isinstance(tasks, list):
                    return None
                for task in tasks:
                    request = task["request"] if command == "scheduled" else task
                    if (
                        request["name"] == upgrade_firmware.name
                        and len(request["args"]) == 1
                    ):
                        found.add(str(request["args"][0]))
    return found


def operations_in_broker():
    """
    Returns the ids of the operations whose upgrade task waits in the
    broker: in the queue, or delivered to a worker which has not
    acknowledged it. None when the broker cannot be read.

    Celery and kombu read a queue only by taking its messages,
    so the keys of the Redis transport are read directly;
    no other broker can be read.
    """
    app = upgrade_firmware.app
    queue = app.amqp.router.route({}, upgrade_firmware.name)["queue"].name
    with app.connection_for_read() as connection:
        if not isinstance(connection.transport, kombu_redis.Transport):
            return None
        channel = connection.default_channel
        prefix = channel.global_keyprefix
        # one transaction, so that no message moves between the keys meanwhile
        with redis.Redis(connection_pool=channel.pool).pipeline() as pipe:
            for priority in channel.priority_steps:
                pipe.lrange(prefix + channel._q_for_pri(queue, priority), 0, -1)
            pipe.hvals(prefix + channel.unacked_key)
            *queued, unacked = pipe.execute()
        payloads = [loads(raw) for raws in queued for raw in raws]
        # an unacknowledged message is kept with its exchange and routing key
        payloads += [loads(raw)[0] for raw in unacked]
        accept = prepare_accept_content(app.conf.accept_content)
        found = set()
        for payload in payloads:
            task = payload["headers"].get("task")
            # not a task message of Celery's protocol 2: its task is unknown
            if task is None:
                return None
            if task != upgrade_firmware.name:
                continue
            message = channel.message_to_python(payload)
            message.accept = accept
            args, _kwargs, _embed = message.decode()
            if len(args) == 1:
                found.add(str(args[0]))
    return found


# a database which locks on concurrent writes raises OperationalError
@shared_task(
    base=OpenwispCeleryTask,
    autoretry_for=(OperationalError,),
    max_retries=3,
    retry_backoff=True,
)
def check_device_firmware(device_id):
    """
    Starts the upgrade of the device to the
    build distributed to it, if it is needed
    """
    # one check per device at a time, on every database backend
    lock = f"firmware_upgrader:distribution:lock:{device_id}"
    if not cache.add(lock, True, LOCK_TIMEOUT):
        logger.info(
            "Firmware check of device %s skipped: another check holds the lock",
            device_id,
        )
        return
    try:
        check_firmware(device_id)
    finally:
        cache.delete(lock)
