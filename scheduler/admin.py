from django import forms
from django.contrib import admin
from .models import Editor, EditorVideoTypeRank, EditJob, Videographer, VideographerServiceState, Shoot, Invite, SchedulingSettings, FacebookLead, GameOpportunitySnapshot, ScheduleEvent


@admin.register(SchedulingSettings)
class SchedulingSettingsAdmin(admin.ModelAdmin):
    """Singleton admin — disable add/delete, force editing the one row."""

    def has_add_permission(self, request):
        return not SchedulingSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False

    def changelist_view(self, request, extra_context=None):
        obj = SchedulingSettings.get()
        from django.shortcuts import redirect
        return redirect(f"./{obj.pk}/change/")


class VideographerAdminForm(forms.ModelForm):
    class Meta:
        model = Videographer
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["lat"].required = True
        self.fields["lng"].required = True
        self.fields["lat"].help_text = (
            "Required. Get coords from "
            "<a href='https://www.latlong.net/' target='_blank'>latlong.net</a> "
            "or right-click a location in Google Maps."
        )
        self.fields["lng"].help_text = "Required."


class VideographerServiceStateInline(admin.TabularInline):
    model = VideographerServiceState
    extra = 1


@admin.register(Videographer)
class VideographerAdmin(admin.ModelAdmin):
    form = VideographerAdminForm
    list_display = ("name", "state", "service_states_display", "city", "rating", "active", "has_coords", "email")
    list_filter = ("state", "service_states__state", "active")
    search_fields = ("name", "email", "city")
    list_editable = ("active", "rating")
    inlines = [VideographerServiceStateInline]


    @admin.display(description="Service states")
    def service_states_display(self, obj):
        return ", ".join(obj.service_state_codes)

    @admin.display(boolean=True, description="Coords?")
    def has_coords(self, obj):
        return obj.lat is not None and obj.lng is not None


class InviteInline(admin.TabularInline):
    model = Invite
    extra = 0
    readonly_fields = ("sent_at", "responded_at", "score", "drive_minutes", "drive_miles")


class EditorVideoTypeRankInline(admin.TabularInline):
    model = EditorVideoTypeRank
    extra = 0


@admin.register(Editor)
class EditorAdmin(admin.ModelAdmin):
    list_display = ("name", "max_active_jobs", "active", "clickup_user_id", "email")
    list_filter = ("active",)
    search_fields = ("name", "email", "clickup_user_id")
    list_editable = ("active", "max_active_jobs")
    inlines = [EditorVideoTypeRankInline]


@admin.register(EditorVideoTypeRank)
class EditorVideoTypeRankAdmin(admin.ModelAdmin):
    list_display = ("video_type", "rank", "editor", "active")
    list_filter = ("video_type", "active")
    search_fields = ("editor__name", "editor__email")
    list_editable = ("rank", "active")


@admin.register(EditJob)
class EditJobAdmin(admin.ModelAdmin):
    list_display = ("title", "video_type", "due_datetime", "status", "assigned_editor", "clickup_task_id", "active_job_count_at_assignment")
    list_filter = ("status", "assigned_editor")
    search_fields = ("title", "pipedrive_deal_id", "pipedrive_activity_id", "assigned_editor__name")
    readonly_fields = ("created_at", "updated_at", "active_job_count_at_assignment", "clickup_synced_at", "clickup_error")


@admin.register(Shoot)
class ShootAdmin(admin.ModelAdmin):
    list_display = ("title", "client_name", "client_name_override", "location", "shoot_datetime", "status", "confirmed_videographer", "google_drive_folder_url")
    list_filter = ("status",)
    search_fields = ("title", "client_name", "client_name_override", "location", "pipedrive_deal_id")
    inlines = [InviteInline]


@admin.register(Invite)
class InviteAdmin(admin.ModelAdmin):
    list_display = ("videographer", "shoot", "rank", "status", "sent_at", "expires_at", "google_drive_permission_id")
    list_filter = ("status",)
    search_fields = ("videographer__name", "shoot__title")


@admin.register(FacebookLead)
class FacebookLeadAdmin(admin.ModelAdmin):
    list_display = ("leadgen_id", "full_name", "email", "status", "pipedrive_lead_id", "created_at")
    list_filter = ("status",)
    search_fields = ("leadgen_id", "full_name", "email", "phone", "pipedrive_lead_id", "form_id")
    readonly_fields = (
        "leadgen_id", "page_id", "form_id", "ad_id", "adgroup_id",
        "facebook_created_time", "field_data", "full_name", "email", "phone",
        "pipedrive_person_id", "pipedrive_lead_id", "pipedrive_note_id",
        "status", "error", "created_at", "updated_at",
    )


@admin.register(GameOpportunitySnapshot)
class GameOpportunitySnapshotAdmin(admin.ModelAdmin):
    list_display = ("generated_at", "updated_at", "created_at")
    readonly_fields = ("created_at", "updated_at")



@admin.register(ScheduleEvent)
class ScheduleEventAdmin(admin.ModelAdmin):
    list_display = ("at", "kind", "shoot", "message", "resolved_at")
    list_filter = ("kind", ("resolved_at", admin.EmptyFieldListFilter))
    search_fields = ("message",)
    raw_id_fields = ("shoot",)
