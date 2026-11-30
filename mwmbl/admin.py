from django import forms
from django.contrib import admin
from django.contrib.admin import ModelAdmin
from django.contrib.auth.admin import UserAdmin

from mwmbl.models import (
    ApiKey,
    BlockedUrl,
    Curation,
    DomainSubmission,
    FlagCuration,
    MarketingConsent,
    Membership,
    MwmblUser,
    OldIndex,
    UserBilling,
    UserNotification,
    VolunteerMembership,
    generate_api_key,
)
from mwmbl.utils import utc_today
from mwmbl.volunteer_membership import notify_volunteer_membership_granted


class ApiKeyForm(forms.ModelForm):
    scopes = forms.MultipleChoiceField(
        choices=ApiKey.Scope.choices,
        widget=forms.CheckboxSelectMultiple,
        required=False,
    )

    class Meta:
        model = ApiKey
        fields = "__all__"


class ApiKeyAdmin(ModelAdmin):
    form = ApiKeyForm
    list_display = ("user", "name", "scopes", "created_on")
    readonly_fields = ("key", "created_on")
    fields = ("user", "name", "scopes", "key", "created_on")
    _pending_raw_key = None

    def save_model(self, request, obj, form, change):
        if not change:
            raw_key, key_hash = generate_api_key()
            obj.key = key_hash
            self._pending_raw_key = raw_key
        super().save_model(request, obj, form, change)
        if self._pending_raw_key:
            self.message_user(
                request,
                f"API key created. Save this key now — it will not be shown again: {self._pending_raw_key}",
                level="warning",
            )
            self._pending_raw_key = None

    def get_readonly_fields(self, request, obj=None):
        if obj:
            return self.readonly_fields + ("user",)
        return self.readonly_fields


admin.site.register(MwmblUser, UserAdmin)
admin.site.register(Curation, ModelAdmin)
admin.site.register(OldIndex, ModelAdmin)
admin.site.register(FlagCuration, ModelAdmin)
admin.site.register(DomainSubmission, ModelAdmin)


class BlockedUrlAdmin(ModelAdmin):
    """Blocks one URL, such as a Commons file that should never be shown.

    A block takes effect when the blacklist snapshot rebuilds, which is scheduled a few minutes after saving
    (BLACKLIST_SNAPSHOT_APPROVAL_DELAY_SECONDS) and then reaches each worker on its next check, so it is not
    instant. A rebuild already running when a block is saved may have missed it, and the next is up to six hours away.

    A page classifier's blocks are listed here too, by their source. Mark a wrong one overridden rather than
    deleting it, or the classifier will block the page again the next time it sees it.
    """

    list_display = ("key", "source", "category", "reason", "overridden", "created_at")
    list_filter = ("source", "category", "overridden")
    search_fields = ("key", "reason")
    fields = ("url", "reason", "overridden", "source", "category")
    readonly_fields = ("source", "category")


admin.site.register(BlockedUrl, BlockedUrlAdmin)


class MarketingConsentAdmin(ModelAdmin):
    list_display = ("user", "source", "opted_in", "timestamp")
    list_filter = ("source", "opted_in")
    readonly_fields = ("user", "source", "opted_in", "timestamp")


class UserBillingAdmin(ModelAdmin):
    list_display = (
        "user",
        "max_monthly_spend_cents",
        "polar_customer_id",
        "current_period_end",
        "cancel_at_period_end",
    )
    readonly_fields = ("polar_customer_id", "polar_subscription_id", "current_period_end")
    search_fields = ("user__username", "user__email", "polar_customer_id")


admin.site.register(ApiKey, ApiKeyAdmin)
admin.site.register(MarketingConsent, MarketingConsentAdmin)
admin.site.register(UserBilling, UserBillingAdmin)


class MembershipAdmin(ModelAdmin):
    list_display = ("user", "tier", "current_period_end", "cancel_at_period_end", "started")
    list_filter = ("tier", "cancel_at_period_end")
    readonly_fields = ("polar_subscription_id", "current_period_end", "started")
    search_fields = ("user__username", "user__email", "polar_subscription_id")


admin.site.register(Membership, MembershipAdmin)


class VolunteerMembershipAdmin(ModelAdmin):
    list_display = ("user", "tier", "valid_until", "started")
    list_filter = ("tier",)
    readonly_fields = ("started",)
    search_fields = ("user__username", "user__email")

    def save_model(self, request, obj, form, change):
        # Notify a gift, or the revival of a lapsed membership, but not an edit to a current one.
        today = utc_today()
        granted = obj.valid_until >= today and (not change or form.initial["valid_until"] < today)
        super().save_model(request, obj, form, change)
        if granted:
            notify_volunteer_membership_granted(obj.user_id, obj.tier, obj.valid_until)


admin.site.register(VolunteerMembership, VolunteerMembershipAdmin)


class UserNotificationAdmin(ModelAdmin):
    list_display = ("user", "kind", "created", "dismissed_at")
    list_filter = ("kind",)
    readonly_fields = ("created",)
    search_fields = ("user__username", "user__email")


admin.site.register(UserNotification, UserNotificationAdmin)

# Adds the "Status" panel linking to the blacklist status page (mwmbl.admin_views) to the
# admin front page.
admin.site.index_template = "admin/mwmbl_index.html"
