from django.db import models
from django.utils.timezone import now as timezone_now

NORTHEAST_STATE_CHOICES = [
    ("CT", "Connecticut"),
    ("DE", "Delaware"),
    ("MA", "Massachusetts"),
    ("ME", "Maine"),
    ("NH", "New Hampshire"),
    ("NJ", "New Jersey"),
    ("NY", "New York"),
    ("PA", "Pennsylvania"),
    ("RI", "Rhode Island"),
    ("VT", "Vermont"),
]


class SchedulingSettings(models.Model):
    """
    Singleton settings row, editable from the admin.
    Always use SchedulingSettings.get() to access — never query directly.
    """
    score_penalty_per_minute = models.FloatField(
        default=0.01,
        help_text="Rating points deducted per minute of estimated drive time. "
                  "0.01 = balanced. 0.02 = distance matters a lot. 0.005 = rating wins almost always.",
    )
    max_drive_minutes = models.IntegerField(
        default=180,
        help_text="Hard cap: skip any videographer whose drive time exceeds this.",
    )
    escalation_hours = models.FloatField(
        default=24.0,
        help_text="How long to wait for a videographer to accept before escalating to next ranked person.",
    )
    same_state_only = models.BooleanField(
        default=True,
        help_text="If checked, only consider videographers from the same state as the shoot.",
    )
    activity_type_filter = models.CharField(
        max_length=100,
        default="Shoot Booking",
        blank=True,
        help_text="Only Pipedrive activities whose type name CONTAINS this string will trigger a booking. "
                  "Leave blank to trigger on all activities.",
    )
    edit_activity_type_filter = models.CharField(
        max_length=100,
        default="Recruiting Highlight Video,Hype Video,Highlight Recap",
        blank=True,
        help_text="Comma-separated Pipedrive activity type names that trigger edit jobs.",
    )
    edit_subject_filter = models.CharField(
        max_length=100,
        default="",
        blank=True,
        help_text="Optional extra subject filter for edit jobs. Leave blank when using dedicated edit activity types.",
    )
    updated_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        verbose_name = "Scheduling Settings"
        verbose_name_plural = "Scheduling Settings"

    def __str__(self):
        return "Scheduling Settings"

    def save(self, *args, **kwargs):
        # enforce singleton: always pk=1
        self.pk = 1
        from django.utils import timezone
        self.updated_at = timezone.now()
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "updated_at" not in update_fields:
            kwargs["update_fields"] = [*update_fields, "updated_at"]
        super().save(*args, **kwargs)

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class Videographer(models.Model):
    name = models.CharField(max_length=100)
    email = models.EmailField()
    phone = models.CharField(max_length=30, blank=True)
    state = models.CharField(max_length=2, help_text="2-letter home/base state, e.g. MA")
    city = models.CharField(max_length=100, blank=True)
    address = models.CharField(max_length=255, blank=True, help_text="Full address used for geocoding")
    lat = models.FloatField(null=True, blank=True)
    lng = models.FloatField(null=True, blank=True)
    rating = models.FloatField(help_text="0.0 - 5.0")
    active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["state", "-rating"]

    @property
    def service_state_codes(self) -> list[str]:
        codes = [item.state for item in self.service_states.all()]
        return codes or ([self.state] if self.state else [])

    def __str__(self):
        return f"{self.name} ({self.state} - {self.rating} stars)"


class VideographerServiceState(models.Model):
    videographer = models.ForeignKey(
        Videographer,
        on_delete=models.CASCADE,
        related_name="service_states",
    )
    state = models.CharField(max_length=2, choices=NORTHEAST_STATE_CHOICES)

    class Meta:
        ordering = ["state", "videographer__name"]
        unique_together = [("videographer", "state")]

    def __str__(self):
        return f"{self.videographer.name} serves {self.state}"


VIDEO_TYPE_CHOICES = [
    ("Highlight", "Highlight"),
    ("Hype", "Hype"),
    ("Recruiting", "Recruiting"),
]


class Editor(models.Model):
    name = models.CharField(max_length=100)
    email = models.EmailField()
    clickup_user_id = models.BigIntegerField(
        null=True,
        blank=True,
        help_text="ClickUp user ID used when assigning edit tasks.",
    )
    max_active_jobs = models.PositiveIntegerField(default=5)
    active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class EditorVideoTypeRank(models.Model):
    editor = models.ForeignKey(Editor, on_delete=models.CASCADE, related_name="video_type_ranks")
    video_type = models.CharField(max_length=30, choices=VIDEO_TYPE_CHOICES)
    rank = models.PositiveIntegerField(help_text="1 is the first choice for this video type.")
    active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["video_type", "rank", "editor__name"]
        unique_together = [("editor", "video_type"), ("video_type", "rank")]

    def __str__(self):
        return f"{self.video_type}: #{self.rank} {self.editor.name}"


class Shoot(models.Model):
    STATUS_CHOICES = [
        ("pending", "Pending - looking for videographer"),
        ("confirmed", "Confirmed"),
        ("failed", "Failed - no one accepted"),
        ("cancelled", "Cancelled"),
    ]

    pipedrive_deal_id = models.CharField(max_length=50, db_index=True, null=True, blank=True,
        help_text="Pipedrive deal id (a deal can have multiple shoot activities — NOT unique)")
    pipedrive_activity_id = models.CharField(max_length=50, unique=True, null=True, blank=True,
        help_text="Pipedrive activity id — the actual unique identifier for one shoot")
    title = models.CharField(max_length=255, blank=True)
    client_name = models.CharField(max_length=255, blank=True,
        help_text="Pipedrive contact (person) linked to the shoot activity")
    client_name_override = models.CharField(max_length=255, blank=True,
        help_text="Name typed on the dashboard; shown instead of the Pipedrive name. Blank = use Pipedrive.")
    location = models.CharField(max_length=255)
    lat = models.FloatField(null=True, blank=True)
    lng = models.FloatField(null=True, blank=True)
    shoot_datetime = models.DateTimeField()
    duration_minutes = models.IntegerField(default=120)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    confirmed_videographer = models.ForeignKey(
        Videographer, null=True, blank=True, on_delete=models.SET_NULL, related_name="confirmed_shoots"
    )
    google_drive_folder_id = models.CharField(max_length=200, blank=True)
    google_drive_folder_url = models.URLField(blank=True)
    google_drive_error = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    queue_enabled = models.BooleanField(
        default=False,
        help_text="Automatically progress a manually created queue after each member's deadline.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-shoot_datetime"]

    @property
    def display_client_name(self) -> str:
        return self.client_name_override or self.client_name

    def __str__(self):
        return f"{self.title or 'Shoot'} @ {self.location} ({self.shoot_datetime:%Y-%m-%d %H:%M})"


class EditJob(models.Model):
    STATUS_CHOICES = [
        ("created", "Created"),
        ("updated", "Updated"),
        ("failed", "Failed - no editor available"),
        ("clickup_failed", "Failed - ClickUp task not created"),
        ("cancelled", "Cancelled"),
    ]
    ACTIVE_STATUSES = {"created", "updated"}

    pipedrive_deal_id = models.CharField(max_length=50, db_index=True, null=True, blank=True)
    pipedrive_activity_id = models.CharField(
        max_length=50,
        unique=True,
        null=True,
        blank=True,
        help_text="Pipedrive activity id - the unique identifier for one edit job",
    )
    title = models.CharField(max_length=255, blank=True)
    video_type = models.CharField(max_length=30, choices=VIDEO_TYPE_CHOICES, blank=True)
    due_datetime = models.DateTimeField()
    duration_minutes = models.IntegerField(default=0)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="created")
    assigned_editor = models.ForeignKey(
        Editor, null=True, blank=True, on_delete=models.SET_NULL, related_name="edit_jobs"
    )
    clickup_task_id = models.CharField(max_length=80, blank=True)
    clickup_error = models.TextField(blank=True)
    clickup_synced_at = models.DateTimeField(null=True, blank=True)
    active_job_count_at_assignment = models.PositiveIntegerField(default=0)
    selection_reason = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["due_datetime"]

    def __str__(self):
        return f"{self.title or 'Edit'} ({self.due_datetime:%Y-%m-%d %H:%M})"


class Invite(models.Model):
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("accepted", "Accepted"),
        ("declined", "Declined"),
        ("expired", "Expired (no response in 24h)"),
        ("cancelled", "Cancelled (someone else accepted)"),
    ]

    shoot = models.ForeignKey(Shoot, on_delete=models.CASCADE, related_name="invites")
    videographer = models.ForeignKey(Videographer, on_delete=models.CASCADE, related_name="invites")
    rank = models.IntegerField(help_text="Order in the ranked list (0 = top pick)")
    score = models.FloatField(help_text="Score at time of ranking (rating - penalty*drive_min)")
    drive_minutes = models.FloatField(null=True, blank=True)
    drive_miles = models.FloatField(null=True, blank=True)
    google_event_id = models.CharField(max_length=200, blank=True)
    calendar_error = models.TextField(blank=True)
    calendar_last_attempt_at = models.DateTimeField(null=True, blank=True)
    google_drive_permission_id = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    sent_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    responded_at = models.DateTimeField(null=True, blank=True)
    queue_wait_hours = models.PositiveIntegerField(default=24)
    deadline_notified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["shoot", "rank"]
        unique_together = [("shoot", "videographer")]

    def __str__(self):
        return f"{self.videographer.name} -> {self.shoot} (#{self.rank}, {self.status})"


class FacebookLead(models.Model):
    """One Instant Form submission. Deduped on Meta's leadgen_id."""

    STATUS_CHOICES = [
        ("received", "Received"),
        ("synced", "Synced to Pipedrive"),
        ("failed", "Failed"),
    ]

    leadgen_id = models.CharField(max_length=64, unique=True)
    page_id = models.CharField(max_length=64, blank=True)
    form_id = models.CharField(max_length=64, blank=True)
    ad_id = models.CharField(max_length=64, blank=True)
    adgroup_id = models.CharField(max_length=64, blank=True)
    facebook_created_time = models.DateTimeField(null=True, blank=True)
    field_data = models.JSONField(default=list, blank=True)
    full_name = models.CharField(max_length=255, blank=True)
    email = models.CharField(max_length=255, blank=True)
    phone = models.CharField(max_length=50, blank=True)
    pipedrive_person_id = models.CharField(max_length=50, blank=True)
    pipedrive_lead_id = models.CharField(max_length=64, blank=True)
    pipedrive_note_id = models.CharField(max_length=50, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="received")
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        who = self.full_name or self.email or self.leadgen_id
        return f"Facebook lead {who} ({self.status})"


class GameOpportunitySnapshot(models.Model):
    """
    Stores the latest day-by-day game opportunity research generated locally
    and displayed on the frontend (/opportunities/).
    """

    generated_at = models.CharField(max_length=100, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]
        verbose_name = "Game Opportunity Snapshot"
        verbose_name_plural = "Game Opportunity Snapshots"

    def __str__(self):
        timestamp = self.generated_at or (self.updated_at.strftime("%Y-%m-%d %H:%M") if self.updated_at else "unsaved")
        return f"Game Opportunity Snapshot ({timestamp})"


class ShootReminder(models.Model):
    """Durable milestone ledger. Terminal delivery states must never be rearmed.

    Scalar source identifiers intentionally survive source deletion. One row per
    shoot/recipient/milestone means moving a shoot cannot resend a sent milestone.
    Phone and rendered body are deliberately not persisted here.
    """
    shoot = models.ForeignKey(Shoot, null=True, on_delete=models.SET_NULL,
                              related_name="sms_reminders")
    source_shoot_id = models.PositiveBigIntegerField()
    source_activity_id = models.CharField(max_length=50, blank=True)
    recipient_id = models.PositiveBigIntegerField()
    offset_hours = models.PositiveSmallIntegerField()
    shoot_datetime = models.DateTimeField()
    due_at = models.DateTimeField(db_index=True)
    schedule_version = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=20, default="pending", db_index=True,
        choices=[(s, s) for s in ("pending", "sending", "sent", "cancelled", "skipped", "manual_review")])
    reason = models.CharField(max_length=50, blank=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    provider_guid = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["source_shoot_id", "recipient_id", "offset_hours"],
                                    name="unique_shoot_recipient_milestone"),
            models.CheckConstraint(condition=models.Q(offset_hours__in=[48, 24, 3]),
                                   name="valid_shoot_reminder_offset"),
        ]


class ScheduleEvent(models.Model):
    """Activity log and the "needs attention" list (what the owner is emailed about).

    Open = kind "booking_needed" and not resolved. A shoot's events are resolved when it is
    sent manually, confirmed or cancelled; one can also be dismissed by hand.
    """
    KIND_CHOICES = [
        ("booking_needed", "Booking needed"),
        ("confirmed", "Confirmed"),
        ("cancelled", "Cancelled"),
        ("reopened", "Reopened"),
        ("studio_edit", "Changed in Studio"),
    ]

    at = models.DateTimeField(default=timezone_now, db_index=True)
    kind = models.CharField(max_length=30, choices=KIND_CHOICES)
    # No database-level constraint: if the app is ever rolled back to a version without this model, deleting a shoot
    # must still work (Django does SET_NULL in Python, which older code can't do for a model it doesn't know).
    shoot = models.ForeignKey(Shoot, null=True, blank=True, on_delete=models.SET_NULL, related_name="events", db_constraint=False)
    message = models.TextField(blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-at", "-id"]
        indexes = [models.Index(fields=["kind", "resolved_at"], name="sched_event_open_idx")]

    def __str__(self):
        return f"{self.kind} {self.at:%Y-%m-%d %H:%M}: {self.message[:60]}"


class SchedulerState(models.Model):
    """Small key/value store for run results (e.g. key "poll" = the last invite poll's counts)."""
    key = models.CharField(max_length=50, unique=True)
    value = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.key}"
