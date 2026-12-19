Distributions
=============

A distribution gives a firmware build to devices and keeps them on it:
each of its devices is upgraded to the build automatically, without
launching an upgrade operation by hand.

.. contents:: **Table of contents**:
    :depth: 1
    :local:

Creating a Distribution
-----------------------

Distributions are added in the page of their build, in the admin
interface. A distribution has:

- an audience: all the devices, some device groups or some devices;
- an optional start time, before which it gives its build to no device;
- a pause flag.

The version of a distributed build must be a `semantic version
<https://semver.org/>`_, e.g. ``1.2.0``.

Which Build a Device Gets
-------------------------

When more than one distribution includes a device, the most specific
audience wins:

1. the distributions which name the device;
2. the distributions which name the group of the device;
3. the distributions to all the devices.

Among the builds of the winning audience, the device gets the one with the
highest version.

A distribution to all the devices of a build which belongs to a shared
category includes the devices of every organization.

Which Build a Device Has
------------------------

A device has a build installed when the OS identifier it reports is equal
to the OS identifier of the build, as explained in
:doc:`automatic-device-firmware-detection`.

A build without OS identifier cannot be recognized this way. When the OS
identifier of the device belongs to no build, the device has the build of
the firmware image selected in the *Firmware* section of its page if that
build has no OS identifier and the image is marked as installed, as it is
after a successful upgrade operation. A build with an OS identifier is
installed only when the device reports that identifier.

A device which has no build installed is upgraded to the build it gets.

The admin interface shows the version of the build the device has
installed. When the device has no build installed, it shows the last
semantic version found in its OS identifier, or *unknown* if there is
none. For example, the version of a device which reports ``OpenWrt 24.10.0
r28427 Custom 1.2.0`` is then ``1.2.0``.

When Devices Are Upgraded
-------------------------

A device is checked when it requests the checksum of its configuration,
which the :doc:`openwisp-config agent </openwrt-config-agent/index>` does
periodically. If the device does not have the build it gets, an upgrade
operation is started, with the options of
:ref:`OPENWISP_FIRMWARE_UPGRADER_DISTRIBUTION_UPGRADE_OPTIONS
<openwisp_firmware_upgrader_distribution_upgrade_options>`.

After :ref:`a number of upgrade operations in a row
<openwisp_firmware_upgrader_distribution_attempts>` which did not give the
device the build, whatever their status, the distribution stops upgrading
the device and a notification is sent. The upgrades of the device start
again when the distribution, or the device in the page of the
distribution, is resumed.

Pausing and Resuming
--------------------

A paused distribution starts no upgrade. Pausing it also cancels its
upgrade operations which have not started flashing yet. The devices which
already have the build keep it.

Cancelling the upgrade operation of one device pauses the distribution for
that device only.

A paused distribution still takes part in the choice of the build each
device gets, described in `Which Build a Device Gets`_: the devices which
get its build stay paused and do not get the build of another distribution
instead. Deleting a distribution cancels its upgrade operations which have
not started flashing yet, as pausing does, and its devices then get the
build of another distribution, if any.

Following the Progress
----------------------

The page of a distribution, linked from the page of its build and from the
list of distributions, shows each of its devices with the installed
version and the state of the upgrade: up to date, updating, pending,
paused or failed. The list of devices shows the same information in the
*Firmware* column.
