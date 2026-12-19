import json
import logging
from collections import defaultdict
from contextvars import ContextVar
from datetime import timedelta
from urllib.parse import urlencode

import reversion
import semver
import swapper
from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.actions import delete_selected
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.core.exceptions import BadRequest, PermissionDenied, ValidationError
from django.core.paginator import InvalidPage, Paginator
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Count
from django.forms.formsets import DELETION_FIELD_NAME
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.templatetags.static import static
from django.urls import path, resolve, reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.timezone import localtime
from django.utils.translation import get_language
from django.utils.translation import gettext_lazy as _
from reversion.admin import VersionAdmin

from openwisp_controller.config.admin import DeactivatedDeviceReadOnlyMixin, DeviceAdmin
from openwisp_users.multitenancy import MultitenantAdminMixin, MultitenantOrgFilter
from openwisp_utils.admin import (
    BlockDeleteAllowCascadeMixin,
    ReadOnlyAdmin,
    TimeReadonlyAdminMixin,
)

from . import settings as app_settings
from .distribution import State, distribution_status, evaluate
from .filters import (
    BuildCategoryFilter,
    BuildCategoryOrganizationFilter,
    BuildFilter,
    CategoryFilter,
    CategoryOrganizationFilter,
    GroupFilter,
    LocationFilter,
)
from .swapper import load_model
from .utils import get_upgrader_schema_for_device
from .widgets import FirmwareSchemaWidget, MassUpgradeSelect2Widget

logger = logging.getLogger(__name__)
BatchUpgradeOperation = load_model("BatchUpgradeOperation")
UpgradeOperation = load_model("UpgradeOperation")
DeviceFirmware = load_model("DeviceFirmware")
FirmwareImage = load_model("FirmwareImage")
Category = load_model("Category")
Build = load_model("Build")
BuildDistribution = load_model("BuildDistribution")
DistributionUpgrade = load_model("DistributionUpgrade")
Device = swapper.load_model("config", "Device")
DeviceConnection = swapper.load_model("connection", "DeviceConnection")
Organization = swapper.load_model("openwisp_users", "Organization")
Location = swapper.load_model("geo", "Location")
DeviceGroup = swapper.load_model("config", "DeviceGroup")

IN_PROGRESS_DELETE_MESSAGE = _(
    "Some selected operations are still in progress and cannot be deleted. "
    "Remove them from the selection and try again."
)
IN_PROGRESS_STATUS = UpgradeOperation.CANCELLABLE_STATUS


class BaseAdmin(MultitenantAdminMixin, TimeReadonlyAdminMixin, admin.ModelAdmin):
    save_on_top = True


class BaseVersionAdmin(MultitenantAdminMixin, TimeReadonlyAdminMixin, VersionAdmin):
    history_latest_first = True
    save_on_top = True


@admin.register(load_model("Category"))
class CategoryAdmin(BaseVersionAdmin):
    list_display = ["name", "organization", "created", "modified"]
    list_filter = [MultitenantOrgFilter]
    list_select_related = ["organization"]
    search_fields = ["name"]
    ordering = ["-name", "-created"]


class FirmwareImageInline(TimeReadonlyAdminMixin, admin.StackedInline):
    model = FirmwareImage
    extra = 0

    class Media:
        extra = "" if getattr(settings, "DEBUG", False) else ".min"
        i18n_name = admin.widgets.SELECT2_TRANSLATIONS.get(get_language())
        i18n_file = (
            ("admin/js/vendor/select2/i18n/%s.js" % i18n_name,) if i18n_name else ()
        )
        js = (
            (
                "admin/js/vendor/jquery/jquery%s.js" % extra,
                "admin/js/vendor/select2/select2.full%s.js" % extra,
            )
            + i18n_file
            + ("admin/js/jquery.init.js", "firmware-upgrader/js/build.js")
        )

        css = {
            "screen": ("admin/css/vendor/select2/select2%s.css" % extra,),
        }

    def has_change_permission(self, request, obj=None):
        if obj:
            return False
        return True


class BatchUpgradeConfirmationForm(forms.ModelForm):
    upgrade_options = forms.JSONField(widget=FirmwareSchemaWidget(), required=False)
    build = forms.ModelChoiceField(
        widget=forms.HiddenInput(), required=False, queryset=Build.objects.all()
    )
    group = forms.ModelChoiceField(
        queryset=DeviceGroup.objects.none(),
        required=False,
        help_text=_("Limit the upgrade to devices belonging to this group"),
        widget=MassUpgradeSelect2Widget(placeholder=_("Select a group")),
    )
    location = forms.ModelChoiceField(
        queryset=Location.objects.none(),
        required=False,
        help_text=_("Limit the upgrade to devices at this location"),
        widget=MassUpgradeSelect2Widget(placeholder=_("Select a location")),
    )

    class Meta:
        model = BatchUpgradeOperation
        fields = ("build", "group", "location", "upgrade_options")

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop("user")
        super().__init__(*args, **kwargs)
        build = self.initial.get("build")
        device_group_qs = DeviceGroup.objects
        location_qs = Location.objects
        organization_id = None
        if build:
            organization_id = build.category.organization_id
        if organization_id:
            device_group_qs = device_group_qs.filter(organization_id=organization_id)
            location_qs = location_qs.filter(organization_id=organization_id)
        if not self.user.is_superuser:
            device_group_qs = device_group_qs.filter(
                organization_id__in=self.user.organizations_managed
            )
            location_qs = location_qs.filter(
                organization_id__in=self.user.organizations_managed
            )
        self.fields["group"].queryset = device_group_qs
        self.fields["location"].queryset = location_qs

    class Media:
        # We don't need to include any select2 JS/CSS files as they are
        # included by the JSONSchemaWidget used for upgrade_options.
        js = [
            "admin/js/jquery.init.js",
            "firmware-upgrader/js/upgrade-selected-confirmation.js",
            "firmware-upgrader/js/mass-upgrade-select2.js",
        ]
        css = {
            "all": [
                "admin/css/forms.css",
                "admin/css/autocomplete.css",
                "admin/css/ow-auto-filter.css",
                "firmware-upgrader/css/upgrade-selected-confirmation.css",
            ]
        }


# computed columns of every object on the changelist page being rendered, by pk
page_columns = ContextVar("firmware_upgrader_page_columns", default=None)
DISTRIBUTION_DEVICE_STATES = (
    State.UPDATING,
    State.PENDING,
    State.PAUSED,
    State.FAILED,
    State.UP_TO_DATE,
)


def render_with_page_columns(response, compute):
    context = getattr(response, "context_data", None) or {}
    if "cl" not in context:
        return response
    token = page_columns.set(compute(context["cl"].result_list))
    # the template would render after the view returns, when the columns are unset
    try:
        response.render()
    finally:
        page_columns.reset(token)
    return response


def page_column(obj):
    columns = page_columns.get()
    if columns is None:
        raise RuntimeError("Computed columns exist only while a changelist renders")
    return columns[obj.pk]


def change_url(model, pk):
    opts = model._meta
    return reverse(f"admin:{opts.app_label}_{opts.model_name}_change", args=[pk])


def managed_devices(request):
    devices = Device.objects.all()
    if request.user.is_superuser:
        return devices
    return devices.filter(organization_id__in=request.user.organizations_managed)


def targeted_devices(request, distributions):
    """
    Returns the (device, evaluation) pairs of the devices
    which each distribution gives its build to, by distribution pk.
    """
    organization_ids = {d.build.category.organization_id for d in distributions}
    devices = managed_devices(request).order_by("name")
    if None not in organization_ids:
        devices = devices.filter(organization_id__in=organization_ids)
    devices = list(devices)
    evaluations = evaluate(devices)
    targeted = defaultdict(list)
    for device in devices:
        evaluation = evaluations[device.pk]
        if evaluation.target is not None:
            targeted[evaluation.target.distribution_id].append((device, evaluation))
    return targeted


def relation_counts(distributions, relation):
    """
    Returns the number of objects related to each distribution, by distribution pk.
    """
    # one query per relation: joining both would multiply their rows
    return dict(
        BuildDistribution.objects.filter(pk__in=[d.pk for d in distributions])
        .annotate(number=Count(relation))
        .values_list("pk", "number")
    )


def progress_text(states):
    return _("%(done)s of %(total)s up to date") % {
        "done": states.count(State.UP_TO_DATE),
        "total": len(states),
    }


def start_text(distribution):
    if distribution.start_at is None:
        return _("at once")
    # With seconds: the form takes them, and the minute alone can read as passed
    # while the distribution is still scheduled.
    return date_format(localtime(distribution.start_at), "Y-m-d H:i:s T")


class BuildDistributionFormSet(forms.BaseInlineFormSet):
    def add_fields(self, form, index):
        super().add_fields(form, index)
        if DELETION_FIELD_NAME in form.fields:
            form.fields[DELETION_FIELD_NAME].label = _(
                "Delete: its devices go back to the build that another "
                "distribution gives them, if any"
            )

    def clean(self):
        super().clean()
        kept = [
            form
            for form in self.forms
            if (not form.instance._state.adding or form.has_changed())
            and not self._should_delete_form(form)
        ]
        if not kept:
            return
        build = self.instance
        try:
            semver.Version.parse(build.version)
        except ValueError:
            raise ValidationError(
                _(
                    'The version "%(version)s" is not a semantic version: '
                    "a build with such a version cannot be distributed."
                )
                % {"version": build.version}
            )
        now = timezone.now()
        for form in kept:
            if not any(
                form.cleaned_data.get(field)
                for field in ("all_devices", "groups", "devices")
            ):
                form.add_error(
                    None,
                    _(
                        "A distribution needs an audience: all devices, "
                        "device groups or devices."
                    ),
                )
            stored = form.initial.get("start_at")
            in_effect = not form.instance._state.adding and (
                stored is None or stored <= now
            )
            start_at = form.cleaned_data.get("start_at")
            if in_effect and start_at is not None and start_at > now:
                form.add_error(
                    "start_at",
                    _(
                        "This distribution is already in effect and cannot be "
                        "scheduled again: pause it instead."
                    ),
                )
        # without a valid category the build form shows its own error
        if build.category_id is None:
            return
        organization = build.category.organization
        if organization is None:
            return
        for form in kept:
            for field in ("groups", "devices"):
                foreign = [
                    str(obj)
                    for obj in form.cleaned_data.get(field, [])
                    if obj.organization_id != organization.pk
                ]
                if foreign:
                    form.add_error(
                        field,
                        _(
                            "Not in %(organization)s, the organization "
                            "of the build category: %(objects)s"
                        )
                        % {"organization": organization, "objects": ", ".join(foreign)},
                    )

    def save_existing(self, form, obj, commit=True):
        # The form of a page opened before a pause or resume elsewhere must not
        # write back the flag it was rendered with.
        if "paused" not in form.changed_data:
            form.instance.paused = form.initial["paused"]
        obj = super().save_existing(form, obj, commit=commit)
        if "paused" in form.changed_data:
            if obj.paused:
                obj.pause()
            else:
                obj.resume()
        return obj


class BuildDistributionInline(MultitenantAdminMixin, admin.StackedInline):
    model = BuildDistribution
    formset = BuildDistributionFormSet
    fields = [
        "all_devices",
        "groups",
        "devices",
        "start_at",
        "paused",
        "distribution_page",
    ]
    readonly_fields = ["distribution_page"]
    autocomplete_fields = ["groups", "devices"]
    multitenant_shared_relations = ["groups", "devices"]
    extra = 0

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        formfield = super().formfield_for_dbfield(db_field, request, **kwargs)
        if db_field.name == "start_at":
            formfield.help_text = _("%(help_text)s Time zone: %(time_zone)s.") % {
                "help_text": db_field.help_text,
                "time_zone": timezone.get_current_timezone_name(),
            }
        if db_field.name == "paused":
            # A change is a change against the page as it was rendered, not
            # against a flag that was paused or resumed elsewhere meanwhile.
            formfield.show_hidden_initial = True
        return formfield

    @admin.display(description=_("progress"))
    def distribution_page(self, obj):
        if obj._state.adding:
            return ""
        return format_html(
            '<a href="{}">{}</a>',
            change_url(BuildDistribution, obj.pk),
            _("Distribution page"),
        )


@admin.register(load_model("Build"))
class BuildAdmin(BaseAdmin):
    list_display = ["__str__", "organization", "category", "created", "modified"]
    list_filter = [CategoryOrganizationFilter, CategoryFilter]
    list_select_related = ["category", "category__organization"]
    search_fields = ["category__name", "version", "os"]
    ordering = ["-created", "-version"]
    inlines = [FirmwareImageInline, BuildDistributionInline]
    actions = ["upgrade_selected"]
    multitenant_parent = "category"
    autocomplete_fields = ["category"]

    # Allows apps that extend this modules to use this template with less hacks
    change_form_template = "admin/firmware_upgrader/change_form.html"

    def organization(self, obj):
        return obj.category.organization

    organization.short_description = _("organization")

    @admin.action(
        description=_("Mass-upgrade devices related to the selected build"),
        permissions=["change"],
    )
    def upgrade_selected(self, request, queryset):
        opts = self.model._meta
        app_label = opts.app_label
        # multiple concurrent batch upgrades are not supported
        # (it's not yet possible to select more builds and upgrade
        #  all of them at the same time)
        if queryset.count() > 1:
            self.message_user(
                request,
                _(
                    "Multiple mass upgrades requested but at the moment only "
                    "a single mass upgrade operation at time is supported."
                ),
                messages.ERROR,
            )
            # returning None will display the change list page again
            return None
        upgrade_all = request.POST.get("upgrade_all")
        upgrade_related = request.POST.get("upgrade_related")
        upgrade_options = request.POST.get("upgrade_options")
        group_id = request.POST.get("group")
        location_id = request.POST.get("location")
        build = queryset.first()
        form = BatchUpgradeConfirmationForm(initial={"build": build}, user=request.user)
        # upgrade has been confirmed
        if upgrade_all or upgrade_related:
            form = BatchUpgradeConfirmationForm(
                data={
                    "upgrade_options": upgrade_options,
                    "build": build,
                    "group": group_id,
                    "location": location_id,
                },
                user=request.user,
            )
            form.full_clean()
            if not form.errors:
                upgrade_options = form.cleaned_data["upgrade_options"]
                group = form.cleaned_data.get("group")
                location = form.cleaned_data.get("location")
                try:
                    batch = build.batch_upgrade(
                        firmwareless=upgrade_all,
                        upgrade_options=upgrade_options,
                        group=group,
                        location=location,
                    )
                    # Success message for when batch upgrade starts successfully
                    text = _(
                        "You can track the progress of this mass upgrade operation "
                        "in this page."
                    )
                    self.message_user(request, mark_safe(text), messages.SUCCESS)
                    url = reverse(
                        f"admin:{app_label}_batchupgradeoperation_change",
                        args=[batch.pk],
                    )
                    return redirect(url)
                except ValidationError as e:
                    self.message_user(
                        request, str(e.messages[0] if e.messages else e), messages.ERROR
                    )
        dry_run_kwargs = {
            "build": build,
        }
        if form.is_bound:
            group = form.cleaned_data.get("group") if not form.errors else None
            location = form.cleaned_data.get("location") if not form.errors else None
            dry_run_kwargs["group"] = group
            dry_run_kwargs["location"] = location
        result = BatchUpgradeOperation.dry_run(
            **dry_run_kwargs,
        )
        related_device_fw = result["device_firmwares"]
        firmwareless_devices = result["devices"]
        title = _("Confirm mass upgrade operation")
        context = self.admin_site.each_context(request)
        upgrader_schema = BatchUpgradeOperation(build=build)._get_upgrader_schema(
            related_device_fw=related_device_fw,
            firmwareless_devices=firmwareless_devices,
        )
        context.update(
            {
                "title": title,
                "related_device_fw": related_device_fw,
                "related_count": len(related_device_fw),
                "firmwareless_devices": firmwareless_devices,
                "firmwareless_count": len(firmwareless_devices),
                "form": form,
                "firmware_upgrader_schema": json.dumps(
                    upgrader_schema, cls=DjangoJSONEncoder
                ),
                "upgrade_operation_path": reverse(
                    f"admin:{app_label}_upgradeoperation_change",
                    args=["00000000-0000-0000-0000-000000000000"],
                ),
                "build": build,
                "opts": opts,
                "action_checkbox_name": ACTION_CHECKBOX_NAME,
                "media": self.media + form.media,
            }
        )
        request.current_app = self.admin_site.name
        return TemplateResponse(
            request,
            [
                "admin/%s/%s/upgrade_selected_confirmation.html"
                % (app_label, opts.model_name),
                "admin/%s/upgrade_selected_confirmation.html" % app_label,
                "admin/upgrade_selected_confirmation.html",
            ],
            context,
        )

    def change_view(self, request, object_id, extra_context=None, **kwargs):
        app_label = self.model._meta.app_label
        extra_context = extra_context or {}
        upgrade_url = f"{app_label}_build_changelist"
        extra_context.update({"upgrade_url": upgrade_url})
        extra_context["django_locale"] = get_language()
        return super().change_view(
            request, object_id, extra_context=extra_context, **kwargs
        )


class UpgradeOperationForm(forms.ModelForm):
    class Meta:
        fields = ["image", "status", "log", "modified"]
        labels = {"modified": _("last updated")}


class UpgradeOperationInline(admin.StackedInline):
    model = UpgradeOperation
    form = UpgradeOperationForm
    readonly_fields = UpgradeOperationForm.Meta.fields
    extra = 0

    def has_add_permission(self, request, obj):
        return False

    class Media:
        css = {"all": ["firmware-upgrader/css/upgrade-options.css"]}


class ReadonlyUpgradeOptionsMixin:

    class Media:
        css = {"all": ["firmware-upgrader/css/upgrade-options.css"]}

    @admin.display(description=_("Upgrade options"))
    def readonly_upgrade_options(self, obj):
        upgrader_schema = obj.upgrader_schema
        if not upgrader_schema:
            return _("Upgrade options are not supported for this upgrader.")
        options = []
        for key, value in upgrader_schema["properties"].items():
            option_used = "yes" if obj.upgrade_options.get(key, False) else "no"
            option_title = value["title"]
            icon_url = static(f"admin/img/icon-{option_used}.svg")
            options.append(
                format_html(
                    '<li><img src="{}" alt="{}">{}</li>',
                    icon_url,
                    _(option_used),
                    option_title,
                )
            )
        return format_html(
            '<ul class="readonly-upgrade-options">{}</ul>',
            mark_safe("".join(options)),
        )


class BaseUpgradeAdmin(ReadonlyUpgradeOptionsMixin, ReadOnlyAdmin, BaseAdmin):
    actions = ["delete_selected"]

    def get_actions(self, request):
        # skip ReadOnlyAdmin
        return super(ReadOnlyAdmin, self).get_actions(request)

    def delete_model(self, request, obj):
        # skip ReadOnlyAdmin
        super(ReadOnlyAdmin, self).delete_model(request, obj)

    def has_delete_permission(self, request, obj=None):
        # allow deleting except if in-progress, in which case operation must
        # be cancelled first or wait until resolved (success/failed).
        if not super(ReadOnlyAdmin, self).has_delete_permission(request, obj):
            return False
        if obj and obj.status == IN_PROGRESS_STATUS:
            if BlockDeleteAllowCascadeMixin.is_admin_cascade_delete_request(
                self, request
            ):
                self._add_in_progress_upgrade_delete_error(request)
            return False
        return True

    def _add_in_progress_upgrade_delete_error(self, request):
        if getattr(request, "_in_progress_upgrade_delete_error", False):
            return
        self.message_user(
            request,
            _(
                "This deletion is blocked because one or more upgrade operations are "
                "in progress. Cancel them or wait for them to finish before "
                "continuing."
            ),
            messages.ERROR,
        )
        request._in_progress_upgrade_delete_error = True

    @admin.action(description=delete_selected.short_description, permissions=["delete"])
    def delete_selected(self, request, queryset):
        """Overrides default delete_selected action of from Django admin"""
        if queryset.filter(status=IN_PROGRESS_STATUS).exists():
            self.message_user(request, IN_PROGRESS_DELETE_MESSAGE, messages.ERROR)
            return None
        return delete_selected(self, request, queryset)


@admin.register(UpgradeOperation)
class UpgradeOperationAdmin(BaseUpgradeAdmin):
    form = UpgradeOperationForm
    list_display = ["device", "status", "image", "modified"]
    list_filter = ["status"]
    search_fields = ["device__name"]
    readonly_fields = ["device", "image", "status", "log", "modified"]
    ordering = ["-modified"]
    fields = [
        "device",
        "image",
        "status",
        "log",
        "readonly_upgrade_options",
        "modified",
    ]
    change_form_template = "admin/firmware_upgrader/upgrade_operation_change_form.html"

    def _should_display_batch(self, obj, fields):
        return (
            obj
            and hasattr(obj, "batch")
            and obj.batch is not None
            and "batch" not in fields
        )

    def get_readonly_fields(self, request, obj=None):
        # Since "readonly_upgrade_options" is dynamically added, we need to
        # override get_readonly_fields to include it.
        fields = super().get_readonly_fields(request, obj).copy()
        if "readonly_upgrade_options" not in fields:
            fields.append("readonly_upgrade_options")
        if self._should_display_batch(obj, fields):
            fields.append("batch")
        return fields

    def change_view(self, request, object_id, extra_context=None, **kwargs):
        extra_context = extra_context or {}
        extra_context["upgrade_operation_cancel_url"] = (
            reverse(
                "upgrader:api_upgradeoperation_cancel",
                args=["00000000-0000-0000-0000-000000000000"],
            )
            if app_settings.FIRMWARE_UPGRADER_API
            else ""
        )
        extra_context["django_locale"] = get_language()
        obj = self.get_object(request, object_id)
        # for custom breadcrumbs
        if obj and obj.batch_id:
            batch_opts = BatchUpgradeOperation._meta
            batch_admin_prefix = f"admin:{batch_opts.app_label}_{batch_opts.model_name}"
            extra_context["batch"] = obj.batch
            extra_context["batch_changelist_url"] = reverse(
                f"{batch_admin_prefix}_changelist"
            )
            extra_context["batch_change_url"] = reverse(
                f"{batch_admin_prefix}_change",
                args=[obj.batch_id],
            )
            batch_admin = self.admin_site._registry.get(BatchUpgradeOperation)
            extra_context["batch_has_view_permission"] = (
                batch_admin.has_view_permission(request) if batch_admin else False
            )
        return super().change_view(
            request, object_id, extra_context=extra_context, **kwargs
        )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("batch")

    def get_object(self, request, object_id, from_field=None):
        """Avoids duplicating queries in change_view custom logic"""
        cache_attr = f"_cached_object_{object_id}_{from_field}"
        if not hasattr(request, cache_attr):
            setattr(
                request, cache_attr, super().get_object(request, object_id, from_field)
            )
        return getattr(request, cache_attr)

    def get_fields(self, request, obj=None):
        fields = super().get_fields(request, obj).copy()
        if self._should_display_batch(obj, fields):
            fields.insert(1, "batch")
        return fields

    def has_add_permission(self, request):
        return False


@admin.register(BatchUpgradeOperation)
class BatchUpgradeOperationAdmin(BaseUpgradeAdmin):
    list_display = ["build", "organization", "status", "created", "modified"]
    list_filter = [
        BuildCategoryOrganizationFilter,
        "status",
        BuildCategoryFilter,
        BuildFilter,
        GroupFilter,
        LocationFilter,
        "created",
    ]
    list_select_related = ["build__category__organization", "group", "location"]
    ordering = ["-created"]
    multitenant_parent = "build__category"
    fields = [
        "build",
        "group",
        "location",
        "status",
        "completed",
        "success_rate",
        "failed_rate",
        "aborted_rate",
        "cancelled_rate",
        "readonly_upgrade_options",
        "created",
        "modified",
    ]
    autocomplete_fields = ["build", "group", "location"]
    readonly_fields = [
        "completed",
        "success_rate",
        "failed_rate",
        "aborted_rate",
        "cancelled_rate",
        "readonly_upgrade_options",
    ]
    change_form_template = (
        "admin/firmware_upgrader/batch_upgrade_operation_change_form.html"
    )
    device_upgrades_per_page = 20

    def get_upgrade_operations(self, request, obj):
        qs = obj.upgradeoperation_set.select_related("device", "image")
        if request.user.is_superuser:
            return qs
        return qs.filter(device__organization_id__in=request.user.organizations_managed)

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["title"] = _("Mass upgrade operations")
        return super().changelist_view(request, extra_context)

    def _build_filter_specs(self, request, obj, current_status, current_org):
        """Return a list of filter spec objects for the change view.

        ``upgrades_qs`` is not strictly required here but could be passed if
        future filters need to inspect the queryset.  For now the filters are
        based on request parameters and the build's organization.
        """
        filter_specs = []
        # Status filter
        status_choices = []
        # build a base QueryDict with all current GET params
        params = request.GET.copy()

        # generic choice builder used by both status and organization filters
        def _make_choice(current_value, display, param_name, value):
            # start with a fresh copy so we don't mutate params
            q = params.copy()
            # always remove existing key for this filter
            q.pop(param_name, None)
            if value:
                q[param_name] = value
            qs = q.urlencode()
            query_string = f"?{qs}" if qs else ""
            return {
                "display": display,
                "selected": current_value == value,
                "query_string": query_string,
            }

        for status_value, display_name in (
            ("", _("All")),
        ) + UpgradeOperation.STATUS_CHOICES:
            status_choices.append(
                _make_choice(current_status, display_name, "status", status_value)
            )

        class StatusFilter:
            title = _("status")
            choices = status_choices

        filter_specs.append(StatusFilter())
        # Organization filter (only for shared builds)
        if obj.build.category.organization is None:
            org_choices = []
            # "All" choice is selected when there is no current_org value
            org_choices.append(_make_choice(current_org, _("All"), "organization", ""))
            org_qs = Organization.objects
            if not request.user.is_superuser:
                org_qs = org_qs.filter(id__in=request.user.organizations_managed)
            for org in org_qs.order_by("name"):
                org_choices.append(
                    _make_choice(current_org, org.name, "organization", str(org.id))
                )

            class OrganizationFilter:
                title = _("organization")
                choices = org_choices

            filter_specs.append(OrganizationFilter())
        return filter_specs

    def _paginate_operations(self, upgrades_qs, page_param, per_page=None):
        """Paginate ``upgrades_qs`` returning (page_obj, paginator, object_list)."""
        per_page = per_page or self.device_upgrades_per_page
        paginator = Paginator(upgrades_qs.order_by("id"), per_page)
        page_number = page_param or 1
        try:
            page_obj = paginator.page(page_number)
        except InvalidPage:
            page_obj = paginator.page(1)
        return page_obj, paginator, page_obj.object_list

    def change_view(self, request, object_id, form_url="", extra_context=None):
        extra_context = extra_context or {}
        obj = self.get_object(request, object_id)
        if obj:
            upgrades_qs = self.get_upgrade_operations(request, obj)
            search_query = request.GET.get("q", "")
            if search_query:
                upgrades_qs = upgrades_qs.filter(device__name__icontains=search_query)
            # Get current filter values
            current_status = request.GET.get("status", "")
            current_org = request.GET.get("organization", "")
            # apply filters to queryset
            if current_status:
                upgrades_qs = upgrades_qs.filter(status=current_status)
            if current_org:
                upgrades_qs = upgrades_qs.filter(device__organization_id=current_org)
            # build filter specs and paginate results
            filter_specs = self._build_filter_specs(
                request, obj, current_status, current_org
            )
            page_obj, paginator, upgrade_operations = self._paginate_operations(
                upgrades_qs, request.GET.get("page", 1)
            )
            upgrade_operation_app_label = UpgradeOperation._meta.app_label
            extra_context.update(
                {
                    "upgrade_operations": upgrade_operations,
                    "page_obj": page_obj,
                    "paginator": paginator,
                    "filter_specs": filter_specs,
                    "has_active_filters": any(
                        request.GET.get(param) for param in ["status", "organization"]
                    ),
                    "upgrade_operation_app_label": upgrade_operation_app_label,
                }
            )
        return super().change_view(request, object_id, extra_context=extra_context)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return fields + self.__class__.readonly_fields

    def organization(self, obj):
        return obj.build.category.organization

    organization.short_description = _("organization")

    def completed(self, obj):
        return obj.progress_report

    def success_rate(self, obj):
        return self.__get_rate(obj.success_rate)

    def failed_rate(self, obj):
        return self.__get_rate(obj.failed_rate)

    def aborted_rate(self, obj):
        return self.__get_rate(obj.aborted_rate)

    def cancelled_rate(self, obj):
        return self.__get_rate(obj.cancelled_rate)

    def __get_rate(self, value):
        if value:
            return f"{value}%"
        return _("N/A")

    completed.short_description = _("completed")
    success_rate.short_description = _("success rate")
    failed_rate.short_description = _("failure rate")
    aborted_rate.short_description = _("abortion rate")
    cancelled_rate.short_description = _("cancellation rate")


@admin.register(BuildDistribution)
class BuildDistributionAdmin(
    BlockDeleteAllowCascadeMixin, MultitenantAdminMixin, admin.ModelAdmin
):
    multitenant_parent = "build__category"
    list_display = ["build", "audience", "start_time", "status", "progress"]
    list_select_related = ["build__category"]

    def has_add_permission(self, request):
        # distributions are added in the page of their build
        return False

    def get_urls(self):
        name = f"{self.opts.app_label}_{self.opts.model_name}"
        site = self.admin_site
        return [
            path(
                "<uuid:pk>/progress/",
                site.admin_view(self.progress_view),
                name=f"{name}_progress",
            ),
            path(
                "<uuid:pk>/pause/",
                site.admin_view(self.action(self.pause_view)),
                name=f"{name}_pause",
            ),
            path(
                "<uuid:pk>/resume/",
                site.admin_view(self.action(self.resume_view)),
                name=f"{name}_resume",
            ),
            path(
                "<uuid:pk>/resume/<uuid:device_pk>/",
                site.admin_view(self.action(self.resume_device_view)),
                name=f"{name}_resume_device",
            ),
            *super().get_urls(),
        ]

    def action(self, view):
        def post_only(request, pk, **kwargs):
            # The login of an expired session sends the browser back here with
            # a GET: show the page, where the button can be pressed again.
            if request.method != "POST":
                return redirect(self.url("change", pk) + self.state_query(request))
            return view(request, pk, **kwargs)

        return post_only

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        return render_with_page_columns(
            response, lambda distributions: self.summaries(request, distributions)
        )

    def summaries(self, request, distributions):
        targeted = targeted_devices(request, distributions)
        group_counts = relation_counts(distributions, "groups")
        device_counts = relation_counts(distributions, "devices")
        summaries = {}
        for distribution in distributions:
            states = [e.state for _device, e in targeted[distribution.pk]]
            summaries[distribution.pk] = (
                BuildDistribution.summarize_audience(
                    distribution.all_devices,
                    group_counts[distribution.pk],
                    device_counts[distribution.pk],
                ),
                distribution_status(distribution, states),
                progress_text(states),
            )
        return summaries

    @admin.display(description=_("audience"))
    def audience(self, obj):
        return page_column(obj)[0]

    @admin.display(description=_("start time"), ordering="start_at")
    def start_time(self, obj):
        return start_text(obj)

    @admin.display(description=_("status"))
    def status(self, obj):
        return page_column(obj)[1]

    @admin.display(description=_("progress"))
    def progress(self, obj):
        return page_column(obj)[2]

    def change_view(self, request, object_id, form_url="", extra_context=None):
        distribution = self.viewed_distribution(request, object_id)
        context = {
            **self.admin_site.each_context(request),
            **self.progress_context(request, distribution),
            "opts": self.opts,
            "title": str(distribution),
            "build_url": change_url(Build, distribution.build_id),
            "progress_url": self.url("progress", distribution.pk),
        }
        return TemplateResponse(
            request, "admin/firmware_upgrader/distribution.html", context
        )

    def progress_view(self, request, pk):
        distribution = self.viewed_distribution(request, pk)
        return TemplateResponse(
            request,
            "admin/firmware_upgrader/distribution_progress.html",
            self.progress_context(request, distribution),
        )

    def pause_view(self, request, pk):
        distribution = self.changed_distribution(request, pk)
        distribution.pause()
        self.message_user(
            request,
            _("Paused: %(distribution)s") % {"distribution": distribution},
            messages.SUCCESS,
        )
        return self.back_to_page(request, distribution)

    def resume_view(self, request, pk):
        distribution = self.changed_distribution(request, pk)
        distribution.resume()
        self.message_user(
            request,
            _("Resumed: %(distribution)s") % {"distribution": distribution},
            messages.SUCCESS,
        )
        return self.back_to_page(request, distribution)

    def resume_device_view(self, request, pk, device_pk):
        distribution = self.changed_distribution(request, pk)
        device = get_object_or_404(managed_devices(request), pk=device_pk)
        target = evaluate([device])[device.pk].target
        if target is None or target.distribution_id != distribution.pk:
            raise Http404
        distribution.resume(device)
        self.message_user(
            request,
            _("Resumed %(device)s in %(distribution)s")
            % {"device": device, "distribution": distribution},
            messages.SUCCESS,
        )
        return self.back_to_page(request, distribution)

    def viewed_distribution(self, request, pk):
        distribution = self.get_object(request, pk)
        if distribution is None:
            raise Http404
        if not self.has_view_or_change_permission(request, distribution):
            raise PermissionDenied
        return distribution

    def changed_distribution(self, request, pk):
        distribution = self.get_object(request, pk)
        if distribution is None:
            raise Http404
        if not self.has_change_permission(request, distribution):
            raise PermissionDenied
        return distribution

    def url(self, action, *args):
        opts = self.opts
        return reverse(f"admin:{opts.app_label}_{opts.model_name}_{action}", args=args)

    def state_query(self, request):
        state = request.GET.get("state")
        return f"?{urlencode({'state': state})}" if state else ""

    def back_to_page(self, request, distribution):
        return redirect(self.url("change", distribution.pk) + self.state_query(request))

    def progress_context(self, request, distribution):
        state_filter = request.GET.get("state")
        if state_filter not in (None, *(s.value for s in DISTRIBUTION_DEVICE_STATES)):
            raise BadRequest(f"Unknown state {state_filter!r}")
        targeted = targeted_devices(request, [distribution])[distribution.pk]
        states = [e.state for _device, e in targeted]
        can_change = self.has_change_permission(request, distribution)
        latest_operations = dict(
            DistributionUpgrade.objects.filter(
                distribution=distribution,
                operation__device_id__in=[device.pk for device, _e in targeted],
            )
            .order_by("operation__created")
            .values_list("operation__device_id", "operation_id")
        )
        rows = []
        for device, evaluation in targeted:
            if state_filter not in (None, evaluation.state.value):
                continue
            operation_id = latest_operations.get(device.pk)
            resumable = (
                can_change
                and not distribution.paused
                and evaluation.state in (State.PAUSED, State.FAILED)
            )
            rows.append(
                {
                    "name": device.name,
                    "url": change_url(Device, device.pk),
                    "installed": evaluation.installed.version,
                    "state": evaluation.state.label,
                    "operation_url": (
                        change_url(UpgradeOperation, operation_id)
                        if operation_id
                        else None
                    ),
                    "resume_url": (
                        self.url("resume_device", distribution.pk, device.pk)
                        if resumable
                        else None
                    ),
                }
            )
        return {
            "distribution": distribution,
            "start": start_text(distribution),
            "status": distribution_status(distribution, states),
            "progress": progress_text(states),
            "counts": [
                (s.value, s.label, states.count(s)) for s in DISTRIBUTION_DEVICE_STATES
            ],
            "state_filter": state_filter,
            "state_query": self.state_query(request),
            "rows": rows,
            "can_change": can_change,
            "pause_url": self.url("pause", distribution.pk),
            "resume_url": self.url("resume", distribution.pk),
        }


class DeviceFirmwareForm(forms.ModelForm):
    upgrade_options = forms.JSONField(widget=FirmwareSchemaWidget, required=False)

    class Meta:
        model = DeviceFirmware
        fields = "__all__"

    class Media:
        js = ["admin/js/jquery.init.js", "firmware-upgrader/js/device-firmware.js"]
        css = {"all": ["firmware-upgrader/css/device-firmware.css"]}

    def __init__(self, device, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["image"].queryset = DeviceFirmware.get_image_queryset_for_device(
            device, device_firmware=self.instance
        )

    def _has_credentials_in_form(self):
        if not self.data:
            return False
        try:
            total = int(self.data.get("deviceconnection_set-TOTAL_FORMS", 0))
        except (TypeError, ValueError):
            return False
        for i in range(total):
            prefix = f"deviceconnection_set-{i}"
            has_cred = self.data.get(f"{prefix}-credentials")
            is_deleted = self.data.get(f"{prefix}-DELETE")
            if has_cred and not is_deleted:
                return True
        return False

    def full_clean(self):
        if self._has_credentials_in_form():
            self.instance._skip_connection_check = True
        super().full_clean()
        if not self.is_bound:
            return
        if self.errors:
            return
        cleaned_data = getattr(self, "cleaned_data", {})
        device = cleaned_data.get("device")
        image = cleaned_data.get("image")
        upgrade_options = cleaned_data.get("upgrade_options")
        if not image:
            self.add_error("image", _("This field is required."))
            return
        if not device:
            return
        upgrade_op = UpgradeOperation(
            device=device,
            image=image,
            upgrade_options=upgrade_options,
        )
        try:
            upgrade_op.full_clean()
        except ValidationError as error:
            self.add_error(None, error)

    def save(self, commit=True):
        """
        Adapted from ModelForm.save()
        Passes "upgrade_options to DeviceFirmware.save()
        """
        if commit:
            # If committing, save the instance and the m2m data immediately.
            self.instance.save(upgrade_options=self.cleaned_data["upgrade_options"])
        return self.instance


class DeviceFormSet(forms.BaseInlineFormSet):
    def get_form_kwargs(self, index):
        kwargs = super().get_form_kwargs(index)
        kwargs["device"] = self.instance
        return kwargs


class DeviceUpgradeOperationFormSet(DeviceFormSet):
    """Disable inline deletion of in-progress operations server-side."""

    def add_fields(self, form, index):
        super().add_fields(form, index)
        if (
            form.instance.pk
            and form.instance.status == IN_PROGRESS_STATUS
            and DELETION_FIELD_NAME in form.fields
        ):
            form.fields[DELETION_FIELD_NAME].disabled = True


class DeviceFirmwareInline(
    MultitenantAdminMixin, DeactivatedDeviceReadOnlyMixin, admin.StackedInline
):
    model = DeviceFirmware
    formset = DeviceFormSet
    form = DeviceFirmwareForm
    exclude = ["created"]
    select_related = ["device", "image"]
    readonly_fields = ["installed", "modified"]
    verbose_name = _("Firmware")
    verbose_name_plural = verbose_name
    extra = 0
    multitenant_shared_relations = ["device"]
    template = "admin/firmware_upgrader/device_firmware_inline.html"
    # hack for openwisp-monitoring integartion
    # TODO: remove when this issue solved:
    # https://github.com/theatlantic/django-nested-admin/issues/128#issuecomment-665833142
    sortable_options = {"disabled": True}

    class Media:
        js = [
            "connection/js/lib/reconnecting-websocket.min.js",
            "firmware-upgrader/js/upgrade-utils.js",
            "firmware-upgrader/js/upgrade-progress.js",
        ]
        css = {
            "all": [
                "firmware-upgrader/css/upgrade-progress.css",
            ]
        }

    def _get_conditional_queryset(self, request, obj, select_related=False):
        return bool(obj)

    def get_formset(self, request, obj=None, **kwargs):
        formset = super().get_formset(request, obj=obj, **kwargs)
        if app_settings.FIRMWARE_UPGRADER_API:
            formset.upgrade_operation_cancel_url = reverse(
                "upgrader:api_upgradeoperation_cancel",
                args=["00000000-0000-0000-0000-000000000000"],
            )
        else:
            formset.upgrade_operation_cancel_url = ""
        if obj:
            try:
                schema = get_upgrader_schema_for_device(obj)
                formset.extra_context = json.dumps(schema, cls=DjangoJSONEncoder)
            except DeviceConnection.DoesNotExist:
                # We cannot retrieve the schema for upgrade options because this
                # device does not have any related DeviceConnection object.
                pass
        return formset


class DeviceUpgradeOperationForm(UpgradeOperationForm):
    class Meta(UpgradeOperationForm.Meta):
        pass

    def __init__(self, device, *args, **kwargs):
        self.device = device
        super().__init__(*args, **kwargs)


class DeviceUpgradeOperationInline(ReadonlyUpgradeOptionsMixin, UpgradeOperationInline):
    verbose_name = _("Recent Firmware Upgrades")
    verbose_name_plural = verbose_name
    formset = DeviceUpgradeOperationFormSet
    form = DeviceUpgradeOperationForm
    # hack for openwisp-monitoring integration
    # TODO: remove when this issue solved:
    # https://github.com/theatlantic/django-nested-admin/issues/128#issuecomment-665833142
    sortable_options = {"disabled": True}
    fields = [
        "device",
        "image",
        "status",
        "log",
        "readonly_upgrade_options",
        "modified",
    ]
    readonly_fields = fields

    class Media:
        js = [
            "connection/js/lib/reconnecting-websocket.min.js",
            "firmware-upgrader/js/upgrade-utils.js",
            "firmware-upgrader/js/upgrade-progress.js",
        ]
        css = {
            "all": [
                "firmware-upgrader/css/upgrade-progress.css",
                "firmware-upgrader/css/upgrade-options.css",
            ]
        }

    def get_queryset(self, request, select_related=True):
        """
        Return recent upgrade operations for this device
        (created within the last 7 days)
        """
        qs = super().get_queryset(request)
        resolved = resolve(request.path_info)
        if "object_id" in resolved.kwargs:
            seven_days = localtime() - timedelta(days=7)
            qs = qs.filter(
                device_id=resolved.kwargs["object_id"], created__gte=seven_days
            ).order_by("-created")
        if select_related:
            qs = qs.select_related()
        return qs

    def _get_conditional_queryset(self, request, obj, select_related=False):
        if obj:
            return self.get_queryset(request, select_related=False).exists()
        return False


# DeviceAdmin.get_inlines = device_admin_get_inlines
DeviceAdmin.conditional_inlines += [DeviceFirmwareInline, DeviceUpgradeOperationInline]

reversion.register(model=DeviceFirmware, follow=["device"])
reversion.register(model=UpgradeOperation)
DeviceAdmin.add_reversion_following(follow=["devicefirmware", "upgradeoperation_set"])


class DistributionDeviceAdmin(type(admin.site.get_model_admin(Device))):
    """
    Adds to the list of devices what each device has
    installed and the build which is distributed to it.
    """

    list_display = list(type(admin.site.get_model_admin(Device)).list_display)
    list_display.insert(list_display.index("config_status") + 1, "firmware")

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        return render_with_page_columns(
            response,
            lambda devices: {pk: str(e) for pk, e in evaluate(devices).items()},
        )

    @admin.display(description=_("Firmware"))
    def firmware(self, obj):
        return page_column(obj)


admin.site.unregister(Device)
admin.site.register(Device, DistributionDeviceAdmin)
