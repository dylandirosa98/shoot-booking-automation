"""
Booking orchestrator: the heart of the app.

Flow:
    1. Webhook calls handle_new_shoot(payload)
    2. Geocode the location
    3. Rank videographers
    4. Save Shoot row + create first Invite
    5. Send calendar invite (via calendar_client)
    6. Schedule a 24h escalation job
    7. When 24h job fires: check acceptance, escalate if needed
"""
import logging
import re
from datetime import datetime, timedelta, timezone as dt_timezone
from html import escape
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from .models import Videographer, Shoot, Invite, SchedulingSettings
from .geocode import geocode, geocode_with_fallback
from . import notify
from .errors import SchedulingError
from .events import record_event, resolve_shoot_events
from .scoring import rank_for_shoot
from .calendar_client import get_client
from .drive_client import get_drive_client
from .distance import estimate_drive

logger = logging.getLogger(__name__)


# --- helpers ---

def _state_from_location(location: str) -> str | None:
    """Best-effort 2-letter state extraction from an address string."""
    parts = [p.strip() for p in location.split(",")]
    for p in reversed(parts):
        token = p.split()[0] if p else ""
        if len(token) == 2 and token.isalpha():
            return token.upper()
    return None


def _invite_message(shoot: Shoot) -> str:
    """Calendar description shown in the invite email.

    Google Calendar renders a small HTML subset, including <b>.
    Notes are already HTML from the shoot-description templates, so they
    are not escaped again.
    """
    sections = ["<b>Arrive 15-20 minutes before game time</b>"]
    notes = (shoot.notes or "").strip()
    if notes:
        sections.append(
            "Shoot details / notes from the team:<br>"
            + notes.replace("\n", "<br>")
        )
    link = footage_link(shoot)
    if link:
        sections.append(
            f'<b>Upload your footage after the game:</b> <a href="{link}">{link}</a><br>'
            "Sign in to the PuckPro video site and it opens this shoot."
        )
    return "<br><br>".join(sections)


def footage_link(shoot: Shoot) -> str:
    """This shoot's page on the PuckPro video site, or "" while footage still goes through Google Drive."""
    base = getattr(settings, "FOOTAGE_SITE_URL", "")
    return f"{base}/shoot/{shoot.id}" if base and shoot.id else ""


def _drive_folder_name(shoot: Shoot) -> str:
    """A human-readable folder name based on the required location and time."""
    local_start = timezone.localtime(shoot.shoot_datetime)
    return f"{shoot.location} — {local_start:%Y-%m-%d %-I:%M %p}"


def _ensure_drive_folder_shared(invite: Invite) -> bool:
    """Create, persist, and share the confirmed shoot folder exactly once."""
    if not settings.GOOGLE_DRIVE_CREATE_FOLDERS_ON_ACCEPT:
        return False
    try:
        with transaction.atomic():
            invite = (Invite.objects.select_for_update()
                      .select_related("shoot", "videographer")
                      .get(id=invite.id))
            shoot = Shoot.objects.select_for_update().get(id=invite.shoot_id)
            if invite.status != "accepted" or shoot.confirmed_videographer_id != invite.videographer_id:
                return False

            drive = get_drive_client()
            if not shoot.google_drive_folder_id:
                folder = drive.create_folder(name=_drive_folder_name(shoot), shoot_id=shoot.id)
                shoot.google_drive_folder_id = folder.id
                shoot.google_drive_folder_url = folder.url
                shoot.google_drive_error = ""
                shoot.save(update_fields=[
                    "google_drive_folder_id", "google_drive_folder_url", "google_drive_error",
                ])

            if not invite.google_drive_permission_id:
                invite.google_drive_permission_id = drive.share_folder(
                    folder_id=shoot.google_drive_folder_id,
                    email=invite.videographer.email,
                )
                invite.save(update_fields=["google_drive_permission_id"])
            return True
    except Exception as exc:
        logger.exception("Failed to create/share Drive folder for accepted invite %s", invite.id)
        Shoot.objects.filter(id=invite.shoot_id).update(google_drive_error=str(exc)[:2000])
        return False


def _remove_drive_access(invite: Invite) -> None:
    """Remove the direct share when an accepted videographer later declines."""
    if not invite.google_drive_permission_id or not invite.shoot.google_drive_folder_id:
        return
    try:
        get_drive_client().remove_permission(
            folder_id=invite.shoot.google_drive_folder_id,
            permission_id=invite.google_drive_permission_id,
        )
        invite.google_drive_permission_id = ""
        invite.save(update_fields=["google_drive_permission_id"])
    except Exception:
        logger.exception("Failed to remove Drive access for invite %s", invite.id)


# --- main entry point ---

def handle_updated_shoot(
    *,
    pipedrive_deal_id: str,
    pipedrive_activity_id: str | None = None,
    title: str,
    location: str,
    shoot_datetime: datetime,
    duration_minutes: int = 120,
    notes: str = "",
    prefilled_lat: float | None = None,
    prefilled_lng: float | None = None,
    prefilled_state: str | None = None,
    location_city: str | None = None,
    location_street: str | None = None,
) -> tuple[Shoot, str]:
    """
    Pipedrive activity 'change' event. Returns (shoot, action_taken).
    action_taken is one of: 'created', 'updated_in_place', 'restarted', 'confirmed_warning', 'noop'
    """
    existing = None
    if pipedrive_activity_id:
        existing = Shoot.objects.filter(pipedrive_activity_id=pipedrive_activity_id).first()

    # Never seen → treat like create (e.g. activity type just changed to Shoot Booking)
    if not existing:
        shoot = handle_new_shoot(
            pipedrive_deal_id=pipedrive_deal_id, pipedrive_activity_id=pipedrive_activity_id,
            title=title, location=location,
            shoot_datetime=shoot_datetime, duration_minutes=duration_minutes, notes=notes,
            prefilled_lat=prefilled_lat, prefilled_lng=prefilled_lng, prefilled_state=prefilled_state,
            location_city=location_city, location_street=location_street,
        )
        return shoot, "created"

    # Detect material changes (location or datetime)
    location_changed = (existing.location or "").strip() != (location or "").strip()
    time_changed = existing.shoot_datetime != shoot_datetime

    # Always patch shallow fields
    existing.title = title or existing.title
    existing.notes = notes
    existing.duration_minutes = duration_minutes or existing.duration_minutes
    if pipedrive_activity_id and not existing.pipedrive_activity_id:
        existing.pipedrive_activity_id = pipedrive_activity_id

    if existing.status in {"confirmed", "failed", "cancelled"}:
        # Don't reshuffle; just update fields. If time/location changed, log a warning.
        if location_changed or time_changed:
            existing.location = location
            existing.shoot_datetime = shoot_datetime
            logger.warning(
                "Shoot %s is %s but location/time changed in Pipedrive. "
                "Manual follow-up may be needed (will be auto-handled once real calendar is wired).",
                existing.id, existing.status,
            )
        existing.save()
        if location_changed or time_changed:
            notify.booking_needed(existing, "A confirmed shoot's date, time, or location changed in Pipedrive. Confirm the change with its videographer.")
        return existing, "confirmed_warning" if (location_changed or time_changed) else "noop"

    # Still pending - if nothing material changed, just save the patch and move on
    if not (location_changed or time_changed):
        existing.save()
        return existing, "updated_in_place"

    # A Pipedrive change must never pull back a live invite. Update the shoot and
    # let the owner decide whether to manually send updated details elsewhere.
    if prefilled_lat is not None and prefilled_lng is not None:
        lat, lng = prefilled_lat, prefilled_lng
    else:
        result = geocode_with_fallback(
            _geocode_candidates(location, location_city, location_street, prefilled_state)
        )
        if not result:
            existing.save()
            notify.booking_needed(existing, "The shoot changed in Pipedrive, but its updated location could not be geocoded.")
            return existing, "updated_in_place"
        (lat, lng), _used = result
    state = prefilled_state or _state_from_location(location)

    existing.location = location
    existing.lat = lat
    existing.lng = lng
    existing.shoot_datetime = shoot_datetime
    existing.save()
    notify.booking_needed(existing, "A pending shoot's date, time, or location changed in Pipedrive. Review its active invite before making another send.")
    return existing, "updated_in_place"


def handle_deleted_shoot(pipedrive_activity_id: str | None = None,
                         pipedrive_deal_id: str | None = None) -> Shoot | None:
    """
    Pipedrive activity 'delete' event. Cancel all pending invites + mark shoot cancelled.
    Look up by activity_id (primary), fall back to deal_id only if needed.
    """
    shoot = None
    if pipedrive_activity_id:
        shoot = Shoot.objects.filter(pipedrive_activity_id=pipedrive_activity_id).first()
    if not shoot and pipedrive_deal_id:
        shoot = Shoot.objects.filter(pipedrive_deal_id=pipedrive_deal_id).first()
    if not shoot:
        logger.info("Delete webhook for unknown shoot (activity=%s deal=%s), ignoring",
                    pipedrive_activity_id, pipedrive_deal_id)
        return None

    cal = get_client()
    cancelled_count = 0
    for inv in shoot.invites.filter(status="pending"):
        if inv.google_event_id:
            cal.cancel_event(inv.google_event_id)
        inv.status = "cancelled"
        inv.save(update_fields=["status"])
        cancelled_count += 1

    if shoot.status != "confirmed":
        shoot.status = "cancelled"
        shoot.save(update_fields=["status"])
    logger.info("Shoot %s deleted in Pipedrive; cancelled %d pending invites", shoot.id, cancelled_count)
    return shoot


_CITY_STATE_RE = re.compile(r",\s*([A-Za-z][A-Za-z .'\-]+?),\s*([A-Z]{2})(?:\s+\d{5}(?:-\d{4})?)?(?:,\s*USA)?\s*$")


def _parse_city_state(location: str) -> tuple[str, str] | None:
    """Pull trailing 'City, ST' out of a Pipedrive-formatted address string."""
    if not location:
        return None
    m = _CITY_STATE_RE.search(location.strip())
    if not m:
        return None
    return m.group(1).strip(), m.group(2).upper()


def _geocode_candidates(location: str, city: str | None, street: str | None, state: str | None) -> list[str]:
    """Build a cascade: full address → street+city+state → city+state. Skips empties + dupes."""
    candidates = [location]
    if street and city and state:
        candidates.append(f"{street}, {city}, {state}")
    elif street and city:
        candidates.append(f"{street}, {city}")
    if city and state:
        candidates.append(f"{city}, {state}")
    elif city:
        candidates.append(city)

    # Last-resort fallback: when Pipedrive doesn't send structured city/state,
    # parse the trailing "City, ST" out of the raw location string. Prefer the
    # caller-supplied state if it disagrees — it's more authoritative.
    parsed = _parse_city_state(location)
    if parsed:
        parsed_city, parsed_state = parsed
        final_state = state or parsed_state
        candidates.append(f"{parsed_city}, {final_state}")

    seen: set[str] = set()
    deduped: list[str] = []
    for c in candidates:
        key = c.strip().lower()
        if key and key not in seen:
            seen.add(key)
            deduped.append(c)
    return deduped


def handle_new_shoot(
    *,
    pipedrive_deal_id: str,
    pipedrive_activity_id: str | None = None,
    title: str,
    location: str,
    shoot_datetime: datetime,
    duration_minutes: int = 120,
    notes: str = "",
    prefilled_lat: float | None = None,
    prefilled_lng: float | None = None,
    prefilled_state: str | None = None,
    location_city: str | None = None,
    location_street: str | None = None,
    client_name: str = "",
) -> Shoot:
    """
    Called by the Pipedrive webhook (and by the Studio API for a shoot added by hand,
    with no Pipedrive ids). Idempotent on pipedrive_activity_id
    (each Pipedrive activity = one shoot; a single deal can have multiple shoots).
    """
    # Dedupe by activity_id — the actual unique key
    if pipedrive_activity_id:
        existing = Shoot.objects.filter(pipedrive_activity_id=pipedrive_activity_id).first()
        if existing:
            logger.info("Shoot for activity %s already exists (id=%s), skipping",
                        pipedrive_activity_id, existing.id)
            return existing

    # Coords: prefer Pipedrive's lat/lng, then cascade geocode (full -> street+city -> city+state)
    if prefilled_lat is not None and prefilled_lng is not None:
        lat, lng = prefilled_lat, prefilled_lng
        logger.info("Using Pipedrive-provided coords for %r: (%s, %s)", location, lat, lng)
    else:
        candidates = _geocode_candidates(location, location_city, location_street, prefilled_state)
        result = geocode_with_fallback(candidates)
        if not result:
            logger.error("Could not geocode any candidate for shoot: %s (tried %s)", location, candidates)
            shoot = Shoot.objects.create(
                pipedrive_deal_id=pipedrive_deal_id, pipedrive_activity_id=pipedrive_activity_id,
                title=title, location=location,
                shoot_datetime=shoot_datetime, duration_minutes=duration_minutes,
                notes=notes, status="failed", client_name=client_name,
            )
            return shoot
        (lat, lng), used = result
        if used != location:
            logger.warning("Couldn't geocode %r directly; fell back to %r", location, used)

    # State: prefer Pipedrive's structured admin_area_level_1, fall back to text parsing
    state = prefilled_state or _state_from_location(location)

    shoot = Shoot.objects.create(
        pipedrive_deal_id=pipedrive_deal_id, pipedrive_activity_id=pipedrive_activity_id,
        title=title, location=location,
        lat=lat, lng=lng, shoot_datetime=shoot_datetime, duration_minutes=duration_minutes,
        notes=notes, status="pending", client_name=client_name,
    )

    # Rankings are suggestions only. A new shoot creates neither a queue nor a
    # Calendar invite; the owner decides who to contact from the detail page.
    ranked = rank_for_shoot(lat, lng, shoot_state=state)
    if not ranked:
        logger.warning("No eligible videographers for shoot %s", shoot.id)
        notify.booking_needed(shoot, "A new shoot arrived with no ranked videographer suggestions.")
        return shoot
    notify.booking_needed(shoot, "A new shoot arrived and needs a videographer booked manually.")
    return shoot


def _send_invite(shoot: Shoot, rank: int, reuse_event_id: str | None = None) -> Invite | None:
    """Send the calendar invite to the videographer at this rank."""
    invite = shoot.invites.filter(rank=rank).first()
    if not invite:
        return None

    description = _invite_message(shoot)
    try:
        cal = get_client()
        if reuse_event_id:
            event_id = cal.replace_event_attendee(
                event_id=reuse_event_id,
                description=description,
                attendee_email=invite.videographer.email,
            )
        else:
            end = shoot.shoot_datetime + timedelta(minutes=shoot.duration_minutes)
            event_id = cal.create_event(
                summary=f"Hockey shoot - {shoot.title or shoot.location}",
                description=description,
                location=shoot.location,
                start=shoot.shoot_datetime,
                end=end,
                attendee_email=invite.videographer.email,
            )
    except Exception as exc:
        invite.calendar_error = str(exc)[:2000]
        invite.calendar_last_attempt_at = timezone.now()
        invite.save(update_fields=["calendar_error", "calendar_last_attempt_at"])
        logger.exception("Calendar invite send failed for invite %s", invite.id)
        return None

    invite.google_event_id = event_id
    invite.expires_at = timezone.now() + timedelta(hours=invite.queue_wait_hours)
    invite.calendar_error = ""
    invite.calendar_last_attempt_at = timezone.now()
    invite.deadline_notified_at = None
    invite.save(update_fields=[
        "google_event_id", "expires_at", "calendar_error", "calendar_last_attempt_at", "deadline_notified_at",
    ])

    # Schedule the escalation check
    from .jobs import schedule_escalation_check
    schedule_escalation_check(invite.id)

    logger.info("Invite sent to %s for shoot %s (rank %d, event %s)",
                invite.videographer.name, shoot.id, rank, event_id)
    return invite


def check_and_escalate(invite_id: int) -> str | None:
    """
    Runs when an invite's deadline passes. Unqueued invites remain active and
    notify the owner; an enabled manual queue progresses to its next member.

    Returns what happened: "accepted", "declined", "moved" (queue advanced),
    "notified" (owner told), "already_notified", or None (nothing to do).
    """
    try:
        invite = Invite.objects.select_related("shoot", "videographer").get(id=invite_id)
    except Invite.DoesNotExist:
        return None

    if invite.status != "pending":
        logger.info("Escalation check: invite %s is %s, skipping", invite.id, invite.status)
        return None

    cal = get_client()
    status = cal.get_attendee_status(invite.google_event_id, invite.videographer.email)
    logger.info("Escalation check: invite %s, attendee status=%s", invite.id, status)

    if status == "accepted":
        _mark_accepted(invite)
        return "accepted"

    if status == "declined":
        _handle_decline(invite, cal)
        return "declined"
    if invite.shoot.queue_enabled and _next_available_invite(invite.shoot, invite.rank):
        _move_event_to_next_invite(invite, cal, "expired")
        return "moved"
    return "notified" if _notify_deadline(invite) else "already_notified"


def poll_all_pending_invites() -> dict:
    """
    Runs every few minutes. Looks at:
      - PENDING invites (videographer hasn't responded yet)
      - ACCEPTED invites for shoots that haven't started yet (in case they flip to decline)

    For pending invites:
      accepted   -> confirm the shoot, cancel other invites
      declined   -> mark declined, escalate to next rank immediately
      needsAction-> nothing (wait for 24h timer)

    For accepted invites (already-confirmed shoots in the future):
      accepted   -> nothing (still good)
      declined   -> reset shoot to pending, recover the next available videographer
      needsAction-> nothing (treat as still accepted until they explicitly decline)

    Returns and saves (SchedulerState "poll") the run's counts:
    {at, checked, accepted, declined, escalated, retried}.
    """
    now = timezone.now()
    result = {"checked": 0, "accepted": 0, "declined": 0, "escalated": 0, "retried": 0}
    # A failed Calendar create has no event ID, so it is invisible to the
    # response-status poll below. Only retry records with an actual failure;
    # normal unsent manual-queue entries must never be sent by the poller.
    unsent_invites = (Invite.objects
                      .filter(status="pending", google_event_id="", calendar_error__gt="", shoot__status="pending",
                              shoot__shoot_datetime__gte=now)
                      .select_related("shoot")
                      .order_by("shoot_id", "rank"))
    shoots_with_active_event = set(
        Invite.objects.filter(status="pending", google_event_id__gt="", shoot__shoot_datetime__gte=now)
        .values_list("shoot_id", flat=True)
    )
    retried_shoot_ids: set[int] = set()
    for invite in unsent_invites:
        if invite.shoot_id in shoots_with_active_event or invite.shoot_id in retried_shoot_ids:
            continue
        logger.warning("Retrying Calendar invite %s after prior failure: %s", invite.id, invite.calendar_error)
        _send_invite(invite.shoot, rank=invite.rank)
        retried_shoot_ids.add(invite.shoot_id)
        result["retried"] += 1

    # Anything we still care about: pending OR accepted, and shoot hasn't started
    invites = (Invite.objects
               .filter(status__in=["pending", "accepted"],
                       shoot__shoot_datetime__gte=now)
               .exclude(google_event_id="")
               .select_related("shoot", "videographer"))

    cal = get_client()
    for invite in invites:
        try:
            status = cal.get_attendee_status(invite.google_event_id, invite.videographer.email)
        except Exception as e:
            logger.exception("poll: failed to read status for invite %s: %s", invite.id, e)
            continue
        result["checked"] += 1

        # --- Pending invite paths ---
        if invite.status == "pending":
            if status == "accepted":
                logger.info("poll: invite %s ACCEPTED by %s", invite.id, invite.videographer.email)
                _mark_accepted(invite)
                result["accepted"] += 1
            elif status == "declined":
                logger.info("poll: invite %s DECLINED by %s", invite.id, invite.videographer.email)
                _handle_decline(invite, cal)
                result["declined"] += 1
            elif timezone.now() >= invite.expires_at:
                did = check_and_escalate(invite.id)
                if did in {"moved", "notified"}:
                    result["escalated"] += 1
                elif did == "accepted":
                    result["accepted"] += 1
                elif did == "declined":
                    result["declined"] += 1

        # --- Accepted invite paths (watch for reversals) ---
        elif invite.status == "accepted":
            if status == "declined":
                logger.warning(
                    "poll: previously-accepted invite %s now DECLINED by %s; reopening shoot",
                    invite.id, invite.videographer.email,
                )
                _handle_post_acceptance_decline(invite, cal)
                result["declined"] += 1
            else:
                # Retry a transient Drive error without sending a duplicate share.
                _ensure_drive_folder_shared(invite)

    result["accepted"] += _record_late_acceptances(cal, now)

    from .events import set_state
    record = {"at": now.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z", **result}
    set_state("poll", record)
    return record


# How long after a shoot starts we still look for a "yes" on its invite. Videographers
# sometimes accept on the day (or after filming), and they need the shoot confirmed to upload.
LATE_ACCEPT_WINDOW = timedelta(days=3)


def _record_late_acceptances(cal, now) -> int:
    """Confirm shoots that already started whose invite was accepted after the start time.

    Only an acceptance counts here: a decline or no answer after the start changes nothing,
    and nobody new is invited. A shoot someone was already put on is left alone.
    """
    late = (Invite.objects
            .filter(status="pending",
                    shoot__shoot_datetime__lt=now,
                    shoot__shoot_datetime__gte=now - LATE_ACCEPT_WINDOW,
                    shoot__status__in=["pending", "failed"],
                    shoot__confirmed_videographer__isnull=True)
            .exclude(google_event_id="")
            .select_related("shoot", "videographer")
            .order_by("shoot_id", "rank"))
    confirmed: set[int] = set()
    for invite in late:
        if invite.shoot_id in confirmed:
            continue
        try:
            status = cal.get_attendee_status(invite.google_event_id, invite.videographer.email)
        except Exception as e:
            logger.exception("poll: failed to read late status for invite %s: %s", invite.id, e)
            continue
        if status == "accepted":
            logger.info("poll: invite %s ACCEPTED by %s after the shoot started", invite.id, invite.videographer.email)
            _mark_accepted(invite)
            confirmed.add(invite.shoot_id)
    return len(confirmed)


def _notify_deadline(invite: Invite) -> bool:
    if invite.deadline_notified_at:
        return False
    invite.deadline_notified_at = timezone.now()
    invite.save(update_fields=["deadline_notified_at"])
    notify.booking_needed(
        invite.shoot,
        f"{invite.videographer.name} has not responded by their {invite.queue_wait_hours}-hour booking deadline. Their Calendar invite remains active until you send it to someone else.",
    )
    return True


def _handle_decline(invite: Invite, cal) -> None:
    """Progress only an explicitly enabled queue; otherwise leave the event alone."""
    if invite.shoot.queue_enabled and _next_available_invite(invite.shoot, invite.rank):
        _move_event_to_next_invite(invite, cal, "declined")
        return
    invite.status = "declined"
    invite.responded_at = timezone.now()
    invite.save(update_fields=["status", "responded_at"])
    notify.booking_needed(
        invite.shoot,
        f"{invite.videographer.name} declined the shoot. Their Calendar invite remains in place until you manually send it to someone else.",
    )


def manual_send_to_videographer(shoot: Shoot, videographer: Videographer) -> Invite:
    """
    Move the currently-active invite out of the way and send the shoot to the
    selected videographer next. The rest of the queued chain keeps its order.
    """
    with transaction.atomic():
        shoot = Shoot.objects.select_for_update().get(id=shoot.id)
        invites = list(
            Invite.objects.select_for_update()
            .filter(shoot=shoot)
            .select_related("videographer")
            .order_by("rank", "id")
        )

        # A decline and an unanswered deadline deliberately leave the event on
        # the original calendar. Treat either as current until a manual send
        # explicitly replaces that attendee.
        current = next(
            (invite for invite in reversed(invites)
             if invite.google_event_id and invite.status in {"pending", "declined", "expired"}),
            None,
        )
        event_id = current.google_event_id if current else None

        existing = next((invite for invite in invites if invite.videographer_id == videographer.id), None)
        if existing and existing.status in {"accepted", "expired"}:
            raise ValueError("That videographer already has a completed invite for this shoot.")
        if existing and existing == current and existing.status == "pending":
            raise ValueError("That videographer is already the active invitee.")

        if current and current != existing:
            # The event is only removed from their calendar because another
            # person is being sent it now, not because a deadline elapsed.
            current.status = "cancelled"
            current.responded_at = timezone.now()
            current.save(update_fields=["status", "responded_at"])

        if existing:
            selected = existing
            if selected.status == "declined":
                selected.status = "pending"
                selected.responded_at = None
                selected.save(update_fields=["status", "responded_at"])
        else:
            cfg = SchedulingSettings.get()
            drive_miles = None
            drive_minutes = None
            score = videographer.rating
            if shoot.lat is not None and shoot.lng is not None and videographer.lat is not None and videographer.lng is not None:
                drive_miles, drive_minutes = estimate_drive(shoot.lat, shoot.lng, videographer.lat, videographer.lng)
                score = videographer.rating - (drive_minutes * cfg.score_penalty_per_minute)
            selected = Invite.objects.create(
                shoot=shoot,
                videographer=videographer,
                rank=len(invites),
                score=score,
                drive_miles=drive_miles,
                drive_minutes=drive_minutes,
                status="pending",
                expires_at=timezone.now(),
            )
            invites.append(selected)

        # Each invite goes in exactly one bucket. A cancelled invite that was
        # actually sent (has a Calendar event) is history; an unsent cancelled
        # entry is still part of the queue.
        others = [invite for invite in invites if invite.id != selected.id]
        queued_after = [invite for invite in others if _is_queued_entry(invite)]
        completed_before = [invite for invite in others if not _is_queued_entry(invite)]
        active_position = len(completed_before)
        ordered = completed_before + [selected] + queued_after
        for rank, invite in enumerate(ordered):
            if invite.rank != rank:
                invite.rank = rank
                invite.save(update_fields=["rank"])

        shoot.status = "pending"
        shoot.confirmed_videographer = None
        shoot.save(update_fields=["status", "confirmed_videographer"])
        # The owner acted on this shoot: its "needs attention" items are done.
        resolve_shoot_events(shoot)

    return _send_invite(shoot, rank=active_position, reuse_event_id=event_id)


def add_to_manual_queue(shoot: Shoot, videographer: Videographer, wait_hours: int) -> Invite:
    """Add a person to the opt-in queue without sending them an invite yet."""
    with transaction.atomic():
        shoot = Shoot.objects.select_for_update().get(id=shoot.id)
        existing = Invite.objects.filter(shoot=shoot, videographer=videographer).first()
        if existing:
            raise ValueError("That videographer is already in this shoot's invite history or queue.")
        drive_miles = drive_minutes = None
        score = videographer.rating
        if shoot.lat is not None and shoot.lng is not None and videographer.lat is not None and videographer.lng is not None:
            drive_miles, drive_minutes = estimate_drive(shoot.lat, shoot.lng, videographer.lat, videographer.lng)
            score = videographer.rating - (drive_minutes * SchedulingSettings.get().score_penalty_per_minute)
        invite = Invite.objects.create(
            shoot=shoot,
            videographer=videographer,
            rank=shoot.invites.count(),
            score=score,
            drive_miles=drive_miles,
            drive_minutes=drive_minutes,
            status="pending",
            expires_at=timezone.now(),
            queue_wait_hours=wait_hours,
        )
        shoot.queue_enabled = True
        shoot.save(update_fields=["queue_enabled"])
        return invite


def reorder_queued_invites(shoot: Shoot, invite_ids: list[int], wait_hours: dict[int, int] | None = None) -> None:
    """
    Reorder only unsent queued invites. Sent history and the active invite stay
    fixed so the audit trail remains readable.
    """
    with transaction.atomic():
        invites = list(
            Invite.objects.select_for_update()
            .filter(shoot=shoot)
            .order_by("rank", "id")
        )
        queued = [invite for invite in invites if invite.status in {"pending", "cancelled"} and not invite.google_event_id]
        queued_ids = [invite.id for invite in queued]
        if sorted(queued_ids) != sorted(invite_ids):
            raise ValueError("Queued invite list does not match the shoot's reorderable invites.")

        by_id = {invite.id: invite for invite in queued}
        ordered_queued = [by_id[invite_id] for invite_id in invite_ids]
        ordered = []
        queue_iter = iter(ordered_queued)
        for invite in invites:
            if invite.id in by_id:
                ordered.append(next(queue_iter))
            else:
                ordered.append(invite)

        for rank, invite in enumerate(ordered):
            if invite.rank != rank:
                invite.rank = rank
                invite.save(update_fields=["rank"])
            if wait_hours and invite.id in wait_hours and invite.queue_wait_hours != wait_hours[invite.id]:
                invite.queue_wait_hours = wait_hours[invite.id]
                invite.save(update_fields=["queue_wait_hours"])


def _move_event_to_next_invite(invite: Invite, cal, final_status: str) -> Invite | None:
    invite.status = final_status
    invite.responded_at = timezone.now()
    invite.save(update_fields=["status", "responded_at"])

    next_invite = _next_available_invite(invite.shoot, after_rank=invite.rank)
    if next_invite:
        return _send_invite(invite.shoot, rank=next_invite.rank, reuse_event_id=invite.google_event_id)

    notify.booking_needed(invite.shoot, "The manual queue has no one else to contact. Choose the next videographer manually.")
    return None


def _handle_post_acceptance_decline(invite: Invite, cal) -> None:
    """
    Someone accepted then changed their mind. Roll back the shoot to 'pending'
    and find the next available person. Previously-cancelled people are
    eligible again because their cancellation only happened because we thought
    we had someone.
    """
    _remove_drive_access(invite)
    invite.status = "declined"
    invite.responded_at = timezone.now()
    invite.save(update_fields=["status", "responded_at"])

    shoot = invite.shoot
    shoot.status = "pending"
    shoot.confirmed_videographer = None
    shoot.save(update_fields=["status", "confirmed_videographer"])

    # Only an opted-in queue may advance automatically after an acceptance reversal.
    next_invite = _next_available_invite(shoot, after_rank=invite.rank) if shoot.queue_enabled else None
    if next_invite:
        _send_invite(shoot, rank=next_invite.rank, reuse_event_id=invite.google_event_id)
    else:
        notify.booking_needed(shoot, f"{invite.videographer.name} withdrew after accepting. Choose the next videographer manually.")


def _next_available_invite(shoot: Shoot, after_rank: int) -> Invite | None:
    """
    Find the lowest-rank invite that hasn't already declined / accepted-and-bailed.
    Looks only at the remaining pending manual-queue entries. Previously sent
    invites are never re-offered automatically.
    """
    # The next unsent queue entry after this rank. Someone who was sent the
    # shoot and then replaced (cancelled with a Calendar event) is skipped.
    for n in shoot.invites.filter(rank__gt=after_rank).order_by("rank"):
        if _is_queued_entry(n):
            return n
        if n.status != "cancelled":
            return None  # preserve: a declined/expired/accepted entry ends the chain
    return None


def _is_queued_entry(invite: Invite) -> bool:
    """A queue entry: pending, or cancelled before it was ever sent (no Calendar event)."""
    if invite.status == "pending":
        return True
    return invite.status == "cancelled" and not invite.google_event_id


def _mark_accepted(invite: Invite) -> None:
    invite.status = "accepted"
    invite.responded_at = timezone.now()
    invite.save(update_fields=["status", "responded_at"])

    invite.shoot.status = "confirmed"
    invite.shoot.confirmed_videographer = invite.videographer
    invite.shoot.save(update_fields=["status", "confirmed_videographer"])

    # Cancel any other pending invites for this shoot
    other_pending = invite.shoot.invites.filter(status="pending").exclude(id=invite.id)
    cal = get_client()
    for other in other_pending:
        if other.google_event_id:
            cal.cancel_event(other.google_event_id)
        other.status = "cancelled"
        other.save(update_fields=["status"])

    resolve_shoot_events(invite.shoot_id)
    record_event("confirmed", f"Confirmed with {invite.videographer.name}.", invite.shoot_id)

    _ensure_drive_folder_shared(invite)

    logger.info("Shoot %s confirmed with %s", invite.shoot.id, invite.videographer.name)


# --- owner actions shared by the Django pages and the Studio API ---

def build_invite_notes(description_type: str | None, fields: dict, notes: str | None) -> str | None:
    """The Calendar invite notes from the chosen shoot-description template.

    description_type: "individual" | "full_game" | anything else (custom: `notes` is used as is).
    fields: for, location, player_info, team_info, rink, requirements, requests.
    Returns None when nothing should change (no template and no notes given).
    """
    if description_type not in {"individual", "full_game"}:
        return notes
    get = lambda key: str(fields.get(key) or "")  # noqa: E731
    if description_type == "individual":
        rows = [
            ("For", get("for")),
            ("Location", get("location")),
            ("Shoot type", "Individual Video"),
            ("Player info", get("player_info")),
            ("Rink", get("rink")),
            ("Requirements", get("requirements")),
            ("Specific requests", get("requests")),
        ]
    else:
        rows = [
            ("For", get("for")),
            ("Location", get("location")),
            ("Shoot type", "Full game video"),
            ("Team Info", get("team_info")),
            ("Rink", get("rink")),
            ("Requirements", get("requirements")),
            ("Specific requests", get("requests")),
        ]
    return "\n\n".join(
        f"<strong>{escape(label)}:</strong> {escape(value.strip())}"
        for label, value in rows
        if value.strip()
    )


def withdraw_other_invites(shoot: Shoot, keep_videographer_id: int | None) -> int:
    """PuckPro Studio put someone else on the shoot (or no one): every other live invite is withdrawn.

    Their Calendar event is deleted and an accepted invite loses its Drive share, so a later "no" on an old
    event can never take the shoot away from the person Studio chose. Returns how many were withdrawn.
    """
    cal = get_client()
    withdrawn = 0
    now = timezone.now()
    others = (Invite.objects.filter(shoot=shoot, status__in=["pending", "accepted"])
              .exclude(videographer_id=keep_videographer_id).select_related("shoot", "videographer"))
    for invite in others:
        if invite.status == "accepted":
            _remove_drive_access(invite)
        fields = ["status"]
        # Like cancel_shoot: a sent invite keeps its event id as history with the time it was withdrawn; a queued
        # entry that was never sent just becomes cancelled (so it can still be removed from the queue).
        if invite.google_event_id:
            try:
                cal.cancel_event(invite.google_event_id)
            except Exception:
                logger.exception("Could not withdraw Calendar event %s for invite %s", invite.google_event_id, invite.id)
            invite.responded_at = now
            fields.append("responded_at")
        invite.status = "cancelled"
        invite.save(update_fields=fields)
        withdrawn += 1
    return withdrawn


def cancel_shoot(shoot: Shoot, reason: str = "Shoot cancelled in Studio.") -> Shoot:
    """Cancel a shoot from a UI (any status): every live (pending/accepted) invite's Calendar
    event is withdrawn and the invite marked cancelled; open "needs attention" items are resolved.

    Sent invites keep their event id as history (as a Pipedrive delete does), with the time they
    were withdrawn in responded_at; queued entries that were never sent just become cancelled.
    """
    with transaction.atomic():
        shoot = Shoot.objects.select_for_update().get(id=shoot.id)
        cal = None
        now = timezone.now()
        for inv in shoot.invites.filter(status__in=["pending", "accepted"]):
            fields = ["status"]
            if inv.google_event_id:
                cal = cal or get_client()
                try:
                    cal.cancel_event(inv.google_event_id)
                except Exception:
                    logger.exception("Could not withdraw Calendar event %s for invite %s", inv.google_event_id, inv.id)
                inv.responded_at = now
                fields.append("responded_at")
            inv.status = "cancelled"
            inv.save(update_fields=fields)
        shoot.status = "cancelled"
        shoot.save(update_fields=["status", "updated_at"])
        resolve_shoot_events(shoot)
        record_event("cancelled", reason, shoot)
    return shoot


def reopen_shoot(shoot: Shoot, reason: str = "Shoot reopened in Studio.") -> Shoot:
    """Bring a cancelled shoot back to pending (nobody confirmed, nobody contacted)."""
    if shoot.status != "cancelled":
        return shoot
    shoot.status = "pending"
    shoot.confirmed_videographer = None
    shoot.save(update_fields=["status", "confirmed_videographer", "updated_at"])
    record_event("reopened", reason, shoot)
    return shoot


def delete_shoot(shoot: Shoot) -> None:
    """Withdraw live invites (cancel first), then delete. Pending text reminders stop (the ledger keeps history)."""
    from .models import ShootReminder
    if shoot.status != "cancelled":
        cancel_shoot(shoot)
    shoot_id = shoot.id
    shoot.delete()
    ShootReminder.objects.filter(source_shoot_id=shoot_id, status="pending").update(
        status="cancelled", reason="source_deleted", updated_at=timezone.now())


_UNSET = object()


def update_shoot_details(
    shoot: Shoot,
    *,
    title: str | None = None,
    location: str | None = None,
    shoot_datetime: datetime | None = None,
    duration_minutes: int | None = None,
    notes: str | None = None,
    lat=_UNSET,
    lng=_UNSET,
    client_name: str | None = None,
    studio_edit: bool = False,
) -> Shoot:
    """Edit a shoot's details by hand. A new place without new coordinates is geocoded again
    (stale coordinates would rank the wrong people). Live invites are not touched."""
    from .client_names import set_client_name_override
    changed_labels = []
    fields = []
    if client_name is not None:
        set_client_name_override(shoot, client_name)
    if notes is not None and notes != shoot.notes:
        shoot.notes = notes
        fields.append("notes")
    if shoot_datetime is not None and shoot_datetime != shoot.shoot_datetime:
        shoot.shoot_datetime = shoot_datetime
        fields.append("shoot_datetime")
        changed_labels.append("date/time")
    if location is not None and location != shoot.location:
        shoot.location = location
        fields.append("location")
        changed_labels.append("place")
        if lat is _UNSET and lng is _UNSET:
            found = geocode_with_fallback(_geocode_candidates(location, None, None, None))
            lat, lng = found[0] if found else (None, None)
    if title is not None and title != shoot.title:
        shoot.title = title
        fields.append("title")
        changed_labels.append("title")
    if duration_minutes is not None and duration_minutes != shoot.duration_minutes:
        shoot.duration_minutes = duration_minutes
        fields.append("duration_minutes")
    if lat is not _UNSET and lat != shoot.lat:
        shoot.lat = lat
        fields.append("lat")
    if lng is not _UNSET and lng != shoot.lng:
        shoot.lng = lng
        fields.append("lng")
    if fields:
        shoot.save(update_fields=[*fields, "updated_at"])
    if studio_edit and changed_labels:
        record_event("studio_edit", f"Changed in Studio: {', '.join(changed_labels)}.", shoot)
    return shoot


def remove_from_queue(invite: Invite) -> None:
    """Take someone off a shoot's manual queue: only entries that were never sent (sent history stays)."""
    with transaction.atomic():
        invite = Invite.objects.select_for_update().select_related("shoot").get(id=invite.id)
        if invite.google_event_id or invite.responded_at or invite.status not in {"pending", "cancelled"}:
            raise SchedulingError(400, "Only queued people who were never sent the invite can be removed.")
        shoot = Shoot.objects.select_for_update().get(id=invite.shoot_id)
        invite.delete()
        rest = list(Invite.objects.filter(shoot=shoot).order_by("rank", "id"))
        for rank, other in enumerate(rest):
            if other.rank != rank:
                other.rank = rank
                other.save(update_fields=["rank"])
        still_queued = any(i.status in {"pending", "cancelled"} and not i.google_event_id for i in rest)
        if not still_queued and shoot.queue_enabled:
            shoot.queue_enabled = False
            shoot.save(update_fields=["queue_enabled", "updated_at"])
