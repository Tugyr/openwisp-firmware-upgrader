from django.db import migrations

from . import create_permissions_for_default_groups


def create_permissions_for_default_groups_helper(apps, schema_editor):
    create_permissions_for_default_groups(
        apps,
        schema_editor,
        "firmware_upgrader",
        operators_read_only_admins_manage=("builddistribution",),
        admins_can_manage=(),
    )


class Migration(migrations.Migration):
    dependencies = [
        ("firmware_upgrader", "0018_build_distributions"),
    ]

    operations = [
        migrations.RunPython(
            create_permissions_for_default_groups_helper,
            reverse_code=migrations.RunPython.noop,
        )
    ]
