"""Client (Pipedrive contact) names for shoots, so the dashboard can show who
each shoot is for without opening Pipedrive. Read-only; every lookup fails soft."""
import logging
import threading
import time

from django.utils import timezone

from .models import Shoot

logger = logging.getLogger(__name__)


def client_name_from_activity(activity: dict | None) -> str:
    """Pipedrive v1 activities carry person_name (and deal_title). v2 webhook
    payloads only carry ids, so they return "" here and need a lookup."""
    if not isinstance(activity, dict):
        return ""
    name = activity.get("person_name") or activity.get("deal_title") or ""
    return name.strip() if isinstance(name, str) else ""


def lookup_client_name(activity_id: str | None, *, source=None) -> str:
    """Fetch the activity from Pipedrive and return its contact name, or ""."""
    if not activity_id:
        return ""
    try:
        if source is None:
            from .reminder_integration import get_reminder_source
            source = get_reminder_source()
        return client_name_from_activity(source.get_activity(str(activity_id)))
    except Exception as exc:  # noqa: BLE001 — a missing name must never block a booking
        logger.warning("Could not look up client name for activity %s: %s: %s",
                       activity_id, type(exc).__name__, exc)
        return ""


def apply_client_name(shoot: Shoot, payload_activity: dict | None, *, source=None) -> None:
    """Set shoot.client_name from the webhook payload, falling back to an API lookup."""
    name = client_name_from_activity(payload_activity) or lookup_client_name(
        shoot.pipedrive_activity_id, source=source
    )
    if name and name != shoot.client_name:
        shoot.client_name = name
        Shoot.objects.filter(pk=shoot.pk).update(client_name=name)


def set_client_name_override(shoot: Shoot, value: str) -> Shoot:
    """Save a typed client name. Blank (or the Pipedrive name itself) clears the edit so the
    Pipedrive name shows again. Used by the dashboard form and the Studio API."""
    value = " ".join((value or "").split())[:255]
    override = "" if value == shoot.client_name else value
    if override != shoot.client_name_override:
        shoot.client_name_override = override
        shoot.save(update_fields=["client_name_override", "updated_at"])
    return shoot


def backfill_client_names(*, source=None, include_past: bool = False) -> tuple[int, int]:
    """Fill client_name on shoots that don't have one. Returns (checked, filled)."""
    qs = Shoot.objects.filter(client_name="").exclude(pipedrive_activity_id__isnull=True).exclude(pipedrive_activity_id="")
    if not include_past:
        qs = qs.filter(shoot_datetime__gte=timezone.now())
    if source is None:
        try:
            from .reminder_integration import get_reminder_source
            source = get_reminder_source()
        except Exception:  # noqa: BLE001
            logger.warning("Pipedrive is not configured; skipping client name backfill")
            return 0, 0
    checked = filled = 0
    for shoot in qs.order_by("shoot_datetime"):
        checked += 1
        name = lookup_client_name(shoot.pipedrive_activity_id, source=source)
        if name:
            Shoot.objects.filter(pk=shoot.pk).update(client_name=name)
            filled += 1
    return checked, filled


# Railway has no scheduled jobs, so a lookup that failed when the shoot was booked
# is retried from normal traffic: each Pipedrive webhook and each dashboard view
# re-checks a few blank upcoming shoots, at most once every few minutes per worker.
RETRY_INTERVAL_SECONDS = 5 * 60
RETRY_BATCH_SIZE = 10
_retry_lock = threading.Lock()
_last_retry_at: float | None = None


def retry_missing_client_names(*, source=None, force: bool = False) -> int:
    """Fill a small batch of blank upcoming client names. Returns how many were filled.

    Stops at the first failed lookup (Pipedrive down or the token is wrong), so a
    request never waits on more than one failing call."""
    global _last_retry_at
    blank = (Shoot.objects.filter(client_name="", shoot_datetime__gte=timezone.now())
             .exclude(pipedrive_activity_id__isnull=True).exclude(pipedrive_activity_id="")
             .exclude(status="cancelled"))
    if not blank.exists():
        return 0
    with _retry_lock:
        now = time.monotonic()
        if not force and _last_retry_at is not None and now - _last_retry_at < RETRY_INTERVAL_SECONDS:
            return 0
        _last_retry_at = now
    try:
        if source is None:
            from .reminder_integration import get_reminder_source
            source = get_reminder_source()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Client name retry skipped, Pipedrive is not configured: %s", exc)
        return 0
    filled = 0
    for shoot in blank.order_by("shoot_datetime")[:RETRY_BATCH_SIZE]:
        try:
            name = client_name_from_activity(source.get_activity(str(shoot.pipedrive_activity_id)))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Client name retry stopped at activity %s: %s: %s",
                           shoot.pipedrive_activity_id, type(exc).__name__, exc)
            break
        if name:
            filled += Shoot.objects.filter(pk=shoot.pk, client_name="").update(client_name=name)
    if filled:
        logger.info("Client name retry filled %d shoot(s)", filled)
    return filled
