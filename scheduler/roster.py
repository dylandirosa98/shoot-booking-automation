"""Videographer roster and scheduling settings changes made from a UI (the Studio API; the Django admin
does the same through its forms)."""
from django.db import transaction

from .models import SchedulingSettings, Shoot, Videographer, VideographerServiceState


def save_videographer(videographer: Videographer | None, fields: dict, service_states: list[str] | None = None) -> Videographer:
    """Create (videographer=None) or update. `service_states` (when given) replaces the states they serve."""
    with transaction.atomic():
        if videographer is None:
            videographer = Videographer(name="", email="", state="", rating=0)
        for key, value in fields.items():
            setattr(videographer, key, value)
        videographer.save()
        if service_states is not None:
            VideographerServiceState.objects.filter(videographer=videographer).delete()
            for code in dict.fromkeys(s.strip().upper() for s in service_states if s and s.strip()):
                VideographerServiceState.objects.create(videographer=videographer, state=code)
    return Videographer.objects.prefetch_related("service_states").get(pk=videographer.pk)


def delete_videographer(videographer: Videographer) -> list[int]:
    """Delete them and their invites. Shoots confirmed with them go back to pending. Returns those shoot ids."""
    with transaction.atomic():
        shoot_ids = list(Shoot.objects.filter(confirmed_videographer=videographer).values_list("id", flat=True))
        for shoot in Shoot.objects.filter(id__in=shoot_ids):
            if shoot.status == "confirmed":
                shoot.status = "pending"
            shoot.confirmed_videographer = None
            shoot.save(update_fields=["status", "confirmed_videographer", "updated_at"])
        videographer.delete()  # invites and service states cascade
    return shoot_ids


SETTINGS_FIELDS = {
    "score_penalty_per_minute", "max_drive_minutes", "escalation_hours", "same_state_only",
    "activity_type_filter", "edit_activity_type_filter", "edit_subject_filter",
}


def update_settings(changes: dict) -> SchedulingSettings:
    cfg = SchedulingSettings.get()
    for key, value in changes.items():
        if key in SETTINGS_FIELDS and value is not None:
            setattr(cfg, key, value)
    cfg.save()
    return cfg
