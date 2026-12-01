"""The activity log / "needs attention" list (ScheduleEvent) and small saved run results (SchedulerState).

Shared by the orchestrator, notify, the Django dashboard and the Studio API so both UIs show the same list.
"""
from django.utils import timezone

from .models import ScheduleEvent, SchedulerState

OPEN_KIND = "booking_needed"


def record_event(kind: str, message: str, shoot=None) -> ScheduleEvent:
    shoot_id = getattr(shoot, "pk", shoot)
    return ScheduleEvent.objects.create(kind=kind, message=message or "", shoot_id=shoot_id)


def resolve_shoot_events(shoot) -> int:
    """Resolve every unresolved event of this shoot (manual send, confirmed, cancelled)."""
    shoot_id = getattr(shoot, "pk", shoot)
    if not shoot_id:
        return 0
    return ScheduleEvent.objects.filter(shoot_id=shoot_id, resolved_at__isnull=True).update(resolved_at=timezone.now())


def resolve_event(event_id: int) -> int:
    """Dismiss one item (no-op when it is unknown or already resolved)."""
    return ScheduleEvent.objects.filter(id=event_id, resolved_at__isnull=True).update(resolved_at=timezone.now())


def open_events(limit: int = 20):
    return (ScheduleEvent.objects.filter(kind=OPEN_KIND, resolved_at__isnull=True)
            .select_related("shoot").order_by("-at", "-id")[:limit])


def get_state(key: str):
    row = SchedulerState.objects.filter(key=key).first()
    return row.value if row else None


def set_state(key: str, value) -> None:
    SchedulerState.objects.update_or_create(key=key, defaults={"value": value})
