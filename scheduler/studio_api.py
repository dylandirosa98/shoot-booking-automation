"""Private JSON API for PuckPro Studio → Schedule (contract v1: scheduler/contract/studio_v1/CONTRACT.md).

Studio's Schedule tab is a second set of screens over this app: every endpoint reads or writes through the same
orchestrator / editing / roster functions the Django pages use, so both UIs have exactly the same effect.

Auth: ``Authorization: Bearer <STUDIO_API_SECRET>`` (503 when the secret is unset, 401 when wrong) and the acting
user in ``X-Studio-User: {"id","name","email","role"}`` (400 when missing). Responses mirror the platform's
TypeScript engine (camelCase keys, ``…sssZ`` UTC datetimes); the fixtures next to the contract are the reference.
"""
from __future__ import annotations

import functools
import hmac
import json
import logging
import math
import re
from datetime import datetime, time, timezone as dt_timezone

from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.db.models import Count, Q
from django.http import JsonResponse
from django.urls import re_path
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.views.decorators.csrf import csrf_exempt

from .errors import SchedulingError
from .models import (
    NORTHEAST_STATE_CHOICES, VIDEO_TYPE_CHOICES, Editor, EditorVideoTypeRank, EditJob, FacebookLead, Invite,
    ScheduleEvent, SchedulingSettings, Shoot, ShootReminder, Videographer,
)

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 256 * 1024
ROLES = {"admin", "manager"}

US_STATES = [
    ("AL", "Alabama"), ("AK", "Alaska"), ("AZ", "Arizona"), ("AR", "Arkansas"), ("CA", "California"),
    ("CO", "Colorado"), ("CT", "Connecticut"), ("DE", "Delaware"), ("DC", "District of Columbia"),
    ("FL", "Florida"), ("GA", "Georgia"), ("HI", "Hawaii"), ("ID", "Idaho"), ("IL", "Illinois"),
    ("IN", "Indiana"), ("IA", "Iowa"), ("KS", "Kansas"), ("KY", "Kentucky"), ("LA", "Louisiana"),
    ("ME", "Maine"), ("MD", "Maryland"), ("MA", "Massachusetts"), ("MI", "Michigan"), ("MN", "Minnesota"),
    ("MS", "Mississippi"), ("MO", "Missouri"), ("MT", "Montana"), ("NE", "Nebraska"), ("NV", "Nevada"),
    ("NH", "New Hampshire"), ("NJ", "New Jersey"), ("NM", "New Mexico"), ("NY", "New York"),
    ("NC", "North Carolina"), ("ND", "North Dakota"), ("OH", "Ohio"), ("OK", "Oklahoma"), ("OR", "Oregon"),
    ("PA", "Pennsylvania"), ("RI", "Rhode Island"), ("SC", "South Carolina"), ("SD", "South Dakota"),
    ("TN", "Tennessee"), ("TX", "Texas"), ("UT", "Utah"), ("VT", "Vermont"), ("VA", "Virginia"),
    ("WA", "Washington"), ("WV", "West Virginia"), ("WI", "Wisconsin"), ("WY", "Wyoming"),
]
US_STATE_CODES = {code for code, _ in US_STATES}
VIDEO_TYPES = [code for code, _ in VIDEO_TYPE_CHOICES]

# The two shoot-description templates' default texts (the same strings as templates/shoot_detail.html).
DESCRIPTION_DEFAULTS = {
    "individual": {
        "requirements": "Record (Player name and #) full shifts, keeping the camera framed on them throughout each play. If they pass the puck, take a shot, or create a play, follow the play briefly to capture the result before panning back over to them. Stay aware of where they are at and be prepared to record at all times, ensuring no game action is missed. (For example, if there's a mid play line change the camera should be on them recording before they even hop the bench)",
        "requests": "Record closeup b-roll prior to faceoffs in the near side zone, between whistles ONLY (not during the play). Follow all videographer manual instructions, ensure settings are correct, no flat or Log color profiles. Should be shooting at 4k 60fps.",
    },
    "full_game": {
        "requirements": "Record the full game, following the puck/play from whistle to whistle. Stop your recording between whistles, but ensure no gameplay is missed. Every clip should start 2-3 seconds before the puck is dropped, and all clips should end with a whistle (unless there is a goal or great save, then focus on the celebrations or reactions and stop your recording after that).",
        "requests": "Record warmup b-roll if possible, otherwise, record closeup b-roll prior to faceoffs in the near side zone, between whistles (not during the play) to be used for a hype reel. Follow all videographer manual instructions, ensure settings are correct, no flat or Log color profiles. Should be shooting in 4k 60fps.",
    },
}


# ---------------------------------------------------------------------------
# Small helpers: JS-compatible value handling (the platform's rules are written in TypeScript)
# ---------------------------------------------------------------------------

def iso(dt: datetime | None) -> str | None:
    """JavaScript toISOString(): UTC with milliseconds and Z."""
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, dt_timezone.utc)
    dt = dt.astimezone(dt_timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def js_number(value) -> float:
    """JavaScript Number(value) for JSON values (NaN when it is not a number)."""
    if value is None:
        return 0.0
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return 0.0
        try:
            return float(text)
        except ValueError:
            return math.nan
    return math.nan


def finite(value: float) -> bool:
    return not (math.isnan(value) or math.isinf(value))


def js_truthy(value) -> bool:
    if isinstance(value, float) and math.isnan(value):
        return False
    return bool(value)


def js_string(value) -> str:
    """JavaScript String(value) for JSON values."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (list, dict)):
        return json.dumps(value)
    return str(value)


def text(value, max_len: int = 2000) -> str:
    """The platform's text(): strings kept, null/undefined → "", anything else String()-ed; then cut."""
    if isinstance(value, str):
        out = value
    elif value is None:
        out = ""
    else:
        out = js_string(value)
    return out[:max_len]


def int_param(value, what: str = "id") -> int:
    number = js_number(value) if not isinstance(value, str) or value.strip() else math.nan
    if not finite(number) or not number.is_integer() or number <= 0:
        raise SchedulingError(400, f"Invalid {what}.")
    return int(number)


def parse_when(raw) -> datetime | None:
    """Date.parse() for the inputs the Studio pages send (ISO 8601). A time without a zone is UTC."""
    value = text(raw, 40).strip()
    if not value:
        return None
    try:
        dt = parse_datetime(value)
    except ValueError:
        dt = None
    if dt is None:
        try:
            day = parse_date(value)
        except ValueError:
            day = None
        if day is None:
            return None
        dt = datetime.combine(day, time(0, 0))
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, dt_timezone.utc)
    return dt


def opt_coord(value, name: str, low: float, high: float):
    if value in ("", None):
        return None
    number = js_number(value)
    if not finite(number) or number < low or number > high:
        raise SchedulingError(400, f"{name} must be between {low:g} and {high:g}.")
    return number


def clamp_duration(number: float) -> int:
    """Math.max(15, Math.min(1440, Math.round(finite ? n : 120)))."""
    if not finite(number):
        number = 120.0
    return int(max(15, min(1440, math.floor(number + 0.5))))


def calendar_is_live() -> bool:
    return bool(settings.GOOGLE_OAUTH_REFRESH_TOKEN)


def connection_summary() -> dict:
    import os
    live = calendar_is_live()
    automation = getattr(settings, "SCHEDULER_JOBS", "in-process") == "in-process" or bool(settings.CRON_SECRET)
    reminders = "off"
    if getattr(settings, "SHOOT_REMINDERS_ENABLED", False):
        reminders = "sending" if getattr(settings, "SHOOT_REMINDERS_SEND_ENABLED", False) else "dry-run"
    return {
        "liveWrites": live,
        "testing": False,
        "automation": automation,
        "calendar": "google" if live else "fake",
        "drive": "google" if live and settings.GOOGLE_DRIVE_CREATE_FOLDERS_ON_ACCEPT else "off",
        "clickup": "clickup" if settings.CLICKUP_API_TOKEN else "fake",
        "pipedriveRead": bool(getattr(settings, "SHOOT_REMINDERS_PIPEDRIVE_API_TOKEN", "") or settings.PIPEDRIVE_API_TOKEN),
        "pipedriveWrite": bool(settings.PIPEDRIVE_API_TOKEN),
        "pipedriveWebhook": bool(settings.PIPEDRIVE_WEBHOOK_SECRET),
        "facebookWebhook": bool(settings.FACEBOOK_VERIFY_TOKEN and settings.FACEBOOK_APP_SECRET),
        "ownerEmail": bool(live and (settings.NOTIFY_EMAIL or settings.GOOGLE_CALENDAR_OWNER_EMAIL)),
        "opportunitiesSync": bool(os.getenv("OPPORTUNITIES_SYNC_SECRET") or settings.PIPEDRIVE_WEBHOOK_SECRET),
        "footageFeed": bool(os.getenv("FOOTAGE_FEED_SECRET", "")),
        "reminders": reminders,
    }


# ---------------------------------------------------------------------------
# Serializers (same keys as lib/scheduling/store.ts row mappers)
# ---------------------------------------------------------------------------

def service_states(v: Videographer) -> list[str]:
    codes = sorted(item.state for item in v.service_states.all())
    return codes or ([v.state] if v.state else [])


def roster_json(v: Videographer) -> dict:
    return {
        "id": v.id, "name": v.name, "email": v.email, "phone": v.phone, "city": v.city, "state": v.state,
        "serviceStates": service_states(v), "rating": v.rating, "active": v.active,
        "hasCoords": v.lat is not None and v.lng is not None,
    }


def videographer_json(v: Videographer) -> dict:
    return {
        "id": v.id, "name": v.name, "email": v.email, "phone": v.phone, "state": v.state, "city": v.city,
        "address": v.address, "lat": v.lat, "lng": v.lng, "rating": v.rating, "active": v.active, "notes": v.notes,
        "createdAt": iso(v.created_at) or "", "serviceStates": service_states(v),
    }


def shoot_json(s: Shoot) -> dict:
    return {
        "id": s.id, "pipedriveDealId": s.pipedrive_deal_id, "pipedriveActivityId": s.pipedrive_activity_id,
        "title": s.title, "clientName": s.client_name, "clientNameOverride": s.client_name_override,
        "displayClientName": s.display_client_name, "location": s.location, "lat": s.lat, "lng": s.lng,
        "shootAt": iso(s.shoot_datetime), "durationMinutes": s.duration_minutes, "status": s.status,
        "confirmedVideographerId": s.confirmed_videographer_id, "driveFolderId": s.google_drive_folder_id,
        "driveFolderUrl": s.google_drive_folder_url, "driveError": s.google_drive_error, "notes": s.notes,
        "queueEnabled": s.queue_enabled, "createdAt": iso(s.created_at) or "", "updatedAt": iso(s.updated_at) or "",
    }


def invite_json(i: Invite) -> dict:
    return {
        "id": i.id, "shootId": i.shoot_id, "videographerId": i.videographer_id, "rank": i.rank, "score": i.score,
        "driveMinutes": i.drive_minutes, "driveMiles": i.drive_miles, "eventId": i.google_event_id,
        "calendarError": i.calendar_error, "calendarLastAttemptAt": iso(i.calendar_last_attempt_at),
        "drivePermissionId": i.google_drive_permission_id, "status": i.status, "sentAt": iso(i.sent_at) or "",
        "expiresAt": iso(i.expires_at) or "", "respondedAt": iso(i.responded_at), "queueWaitHours": i.queue_wait_hours,
        "deadlineNotifiedAt": iso(i.deadline_notified_at),
    }


def event_json(e: ScheduleEvent) -> dict:
    return {"id": e.id, "at": iso(e.at), "kind": e.kind, "shootId": e.shoot_id, "message": e.message,
            "resolvedAt": iso(e.resolved_at)}


def reminder_json(r: ShootReminder) -> dict:
    return {
        "id": r.id, "sourceShootId": r.source_shoot_id, "sourceActivityId": r.source_activity_id,
        "recipientId": r.recipient_id, "offsetHours": r.offset_hours, "shootAt": iso(r.shoot_datetime) or "",
        "dueAt": iso(r.due_at) or "", "scheduleVersion": r.schedule_version, "status": r.status, "reason": r.reason,
        "claimedAt": iso(r.claimed_at), "sentAt": iso(r.sent_at), "providerGuid": r.provider_guid,
    }


def editor_json(e: Editor) -> dict:
    return {
        "id": e.id, "name": e.name, "email": e.email,
        "clickupUserId": str(e.clickup_user_id) if e.clickup_user_id is not None else None,
        "maxActiveJobs": e.max_active_jobs, "active": e.active, "notes": e.notes, "createdAt": iso(e.created_at) or "",
    }


def rank_json(r: EditorVideoTypeRank) -> dict:
    return {"id": r.id, "editorId": r.editor_id, "videoType": r.video_type, "rank": r.rank, "active": r.active,
            "notes": r.notes}


def edit_job_json(j: EditJob) -> dict:
    return {
        "id": j.id, "pipedriveDealId": j.pipedrive_deal_id, "pipedriveActivityId": j.pipedrive_activity_id,
        "title": j.title, "videoType": j.video_type, "dueAt": iso(j.due_datetime) or "",
        "durationMinutes": j.duration_minutes, "status": j.status, "assignedEditorId": j.assigned_editor_id,
        "clickupTaskId": j.clickup_task_id, "clickupError": j.clickup_error, "clickupSyncedAt": iso(j.clickup_synced_at),
        "activeJobCountAtAssignment": j.active_job_count_at_assignment, "selectionReason": j.selection_reason,
        "notes": j.notes, "createdAt": iso(j.created_at) or "", "updatedAt": iso(j.updated_at) or "",
    }


def lead_json(lead: FacebookLead) -> dict:
    return {
        "id": lead.id, "leadgenId": lead.leadgen_id, "pageId": lead.page_id, "formId": lead.form_id,
        "adId": lead.ad_id, "adgroupId": lead.adgroup_id, "facebookCreatedAt": iso(lead.facebook_created_time),
        "fieldData": lead.field_data if isinstance(lead.field_data, list) else [], "fullName": lead.full_name,
        "email": lead.email, "phone": lead.phone, "pipedrivePersonId": lead.pipedrive_person_id,
        "pipedriveLeadId": lead.pipedrive_lead_id, "pipedriveNoteId": lead.pipedrive_note_id, "status": lead.status,
        "error": lead.error, "createdAt": iso(lead.created_at) or "", "updatedAt": iso(lead.updated_at) or "",
    }


def settings_json(cfg: SchedulingSettings) -> dict:
    return {
        "scorePenaltyPerMinute": cfg.score_penalty_per_minute, "maxDriveMinutes": cfg.max_drive_minutes,
        "escalationHours": cfg.escalation_hours, "sameStateOnly": cfg.same_state_only,
        "activityTypeFilter": cfg.activity_type_filter, "editActivityTypeFilter": cfg.edit_activity_type_filter,
        "editSubjectFilter": cfg.edit_subject_filter, "updatedAt": iso(cfg.updated_at),
    }


def editors_with_ranks() -> list[dict]:
    active = Count("edit_jobs", filter=Q(edit_jobs__status__in=EditJob.ACTIVE_STATUSES))
    editors = Editor.objects.annotate(active_jobs=active).prefetch_related("video_type_ranks").order_by("name")
    out = []
    for e in editors:
        ranks = sorted(e.video_type_ranks.all(), key=lambda r: (r.video_type, r.rank))
        out.append({**editor_json(e), "ranks": [rank_json(r) for r in ranks], "activeJobCount": e.active_jobs or 0})
    return out


def ordered_videographers(active_only: bool = False):
    qs = Videographer.objects.prefetch_related("service_states").order_by("state", "-rating", "name")
    return qs.filter(active=True) if active_only else qs


def shoot_rows(shoots, current_mode: str) -> list[dict]:
    """List rows: the shoot, its confirmed videographer {id, name}, the current invitee and earlier ones.

    current_mode "last-pending" (dashboard): the last sent invite still pending; "last-sent" (shoots list): the
    last sent invite. Sent = it has a Calendar event (the Django pages' rule).
    """
    rows = []
    for s in shoots:
        sent = sorted((i for i in s.invites.all() if i.google_event_id), key=lambda i: (i.rank, i.id))
        if current_mode == "last-pending":
            current = next((i for i in reversed(sent) if i.status == "pending"), None)
        else:
            current = sent[-1] if sent else None

        def with_name(i):
            return {**invite_json(i), "videographerName": i.videographer.name}

        confirmed = s.confirmed_videographer
        rows.append({
            **shoot_json(s),
            "confirmedVideographer": {"id": confirmed.id, "name": confirmed.name} if confirmed else None,
            "currentInvitee": with_name(current) if current else None,
            "priorInvitees": [with_name(i) for i in sent if i is not current],
        })
    return rows


# ---------------------------------------------------------------------------
# Plumbing: auth, acting user, body, errors
# ---------------------------------------------------------------------------

def _error(status: int, message: str) -> JsonResponse:
    return JsonResponse({"error": message}, status=status)


def _read_user(request):
    raw = request.headers.get("X-Studio-User", "")
    if not raw:
        return None
    try:
        user = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(user, dict) or not isinstance(user.get("role"), str):
        return None
    for key in ("id", "name", "email"):
        if key in user and user[key] is not None and not isinstance(user[key], (str, int)):
            return None
    return user


def studio_view(methods: dict):
    """Wraps one URL: {"GET": fn, "POST": fn, ...}; each fn(request, user, body, **kwargs) returns a dict."""

    @login_not_required
    @csrf_exempt
    def view(request, **kwargs):
        secret = getattr(settings, "STUDIO_API_SECRET", "")
        if not secret:
            return _error(503, "The Studio API is not configured on the scheduler (STUDIO_API_SECRET).")
        provided = request.headers.get("Authorization", "")
        if not hmac.compare_digest(provided.encode(), f"Bearer {secret}".encode()):
            return _error(401, "Unauthorized.")
        handler = methods.get(request.method)
        if handler is None:
            response = _error(405, "Method not allowed.")
            response["Allow"] = ", ".join(methods)
            return response
        user = _read_user(request)
        if user is None:
            return _error(400, "Missing or invalid X-Studio-User header.")
        if user["role"] not in ROLES:
            return _error(403, "Only admins and managers can use the Schedule.")

        body = {}
        if request.method not in {"GET", "HEAD"}:
            try:
                declared = int(request.headers.get("Content-Length") or 0)
            except ValueError:
                declared = 0
            if declared > MAX_BODY_BYTES:
                return _error(413, "Request too large.")
            raw = request.body
            if len(raw) > MAX_BODY_BYTES:
                return _error(413, "Request too large.")
            if raw.strip():
                try:
                    body = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    return _error(400, "Invalid JSON.")
                if not isinstance(body, dict):
                    return _error(400, "Expected a JSON object.")
        try:
            return JsonResponse(handler(request, user, body, **kwargs), safe=False)
        except SchedulingError as exc:
            return _error(exc.status, exc.message)
        except ValueError as exc:  # orchestrator refusals ("That videographer is already the active invitee.")
            return _error(400, str(exc))
        except Exception:  # noqa: BLE001
            logger.exception("Studio API %s %s failed", request.method, request.path)
            return _error(500, "Something went wrong on the scheduler.")

    return view


def require_admin(user: dict, message: str) -> None:
    if user.get("role") != "admin":
        raise SchedulingError(403, message)


def get_shoot(raw_id) -> Shoot:
    shoot = Shoot.objects.filter(id=int_param(raw_id)).first()
    if not shoot:
        raise SchedulingError(404, "Shoot not found.")
    return shoot


# ---------------------------------------------------------------------------
# Pages (GET)
# ---------------------------------------------------------------------------

def overview(request, user, body):
    from .events import open_events
    from .views import _retry_missing_client_names
    _retry_missing_client_names()
    vids = list(ordered_videographers())
    by_state = {code: [] for code, _name in NORTHEAST_STATE_CHOICES}
    for v in vids:
        for code in service_states(v):
            by_state.setdefault(code, []).append(roster_json(v))
    now = timezone.now()
    upcoming = (Shoot.objects.filter(shoot_datetime__gte=now).exclude(status="cancelled")
                .select_related("confirmed_videographer").prefetch_related("invites__videographer")
                .order_by("shoot_datetime"))
    shoots = shoot_rows(upcoming[:500], "last-pending")
    return {
        "stats": {
            "videographersTotal": len(vids),
            "videographersActive": sum(1 for v in vids if v.active),
            "shootsUpcoming": upcoming.count(),
            "shootsPending": sum(1 for s in shoots if s["status"] == "pending"),
            "shootsConfirmed": sum(1 for s in shoots if s["status"] == "confirmed"),
            "shootsTotal": Shoot.objects.count(),
        },
        "shoots": shoots,
        "byState": by_state,
        "attention": [event_json(e) for e in open_events(20)],
        "mode": connection_summary(),
    }


SHOOT_FILTERS = ["all", "upcoming", "past", "pending", "confirmed", "failed", "cancelled"]


def shoots_list(request, user, body):
    key = request.GET.get("filter") or "all"
    if key not in SHOOT_FILTERS:
        key = "all"
    q = (request.GET.get("q") or "").strip()
    now = timezone.now()
    qs = Shoot.objects.select_related("confirmed_videographer").prefetch_related("invites__videographer")
    if key == "upcoming":
        qs = qs.filter(shoot_datetime__gte=now).exclude(status="cancelled").order_by("shoot_datetime")
    elif key == "past":
        qs = qs.filter(shoot_datetime__lt=now).order_by("-shoot_datetime")
    elif key != "all":
        qs = qs.filter(status=key).order_by("-shoot_datetime")
    else:
        qs = qs.order_by("-shoot_datetime")
    if q:
        qs = qs.filter(Q(title__icontains=q) | Q(client_name__icontains=q)
                       | Q(client_name_override__icontains=q) | Q(location__icontains=q))
    upcoming = Shoot.objects.filter(shoot_datetime__gte=now).exclude(status="cancelled")
    counts = {
        "all": Shoot.objects.count(),
        "upcoming": upcoming.count(),
        "past": Shoot.objects.filter(shoot_datetime__lt=now).count(),
        **{status: Shoot.objects.filter(status=status).count() for status in ("pending", "confirmed", "failed", "cancelled")},
    }
    labels = {"all": "All", "upcoming": "Upcoming", "past": "Past", "pending": "Pending", "confirmed": "Confirmed",
              "failed": "Failed", "cancelled": "Cancelled"}
    return {
        "filter": key,
        "shoots": shoot_rows(qs[:2000], "last-sent"),
        "tabs": [[k, labels[k], counts[k]] for k in SHOOT_FILTERS],
    }


def shoot_detail(request, user, body, shoot_id):
    from .orchestrator import _state_from_location
    from .scoring import rank_for_shoot
    shoot = get_shoot(shoot_id)
    invites = list(shoot.invites.select_related("videographer").prefetch_related("videographer__service_states")
                   .order_by("rank", "id"))
    shoot_state = _state_from_location(shoot.location)
    ranked = rank_for_shoot(shoot.lat, shoot.lng, shoot_state=shoot_state) if shoot.lat is not None and shoot.lng is not None else []
    invite_by_vid = {i.videographer_id: i for i in invites}
    eligible = []
    for v in ordered_videographers(active_only=True):
        existing = invite_by_vid.get(v.id)
        eligible.append({
            **roster_json(v),
            "inviteStatus": existing.status if existing else "not_queued",
            "sendDisabled": bool(existing and (existing.status in {"accepted", "expired"}
                                               or (existing.status == "pending" and existing.google_event_id))),
        })

    def with_person(i):
        return {**invite_json(i), "videographer": roster_json(i.videographer)}

    confirmed = None
    if shoot.confirmed_videographer_id:
        cv = ordered_videographers().filter(id=shoot.confirmed_videographer_id).first()
        confirmed = roster_json(cv) if cv else None
    events = ScheduleEvent.objects.filter(shoot=shoot).order_by("-at", "-id")[:30]
    reminders = ShootReminder.objects.filter(source_shoot_id=shoot.id).order_by("due_at")
    return {
        "shoot": shoot_json(shoot),
        "shootState": shoot_state,
        "invites": [with_person(i) for i in invites],
        "eligible": eligible,
        "reorderable": [with_person(i) for i in invites
                        if i.status in {"pending", "cancelled"} and not i.google_event_id],
        "confirmedVideographer": confirmed,
        "manualSendAvailable": shoot.status in {"pending", "failed"} and any(not v["sendDisabled"] for v in eligible),
        "ranked": [{"videographer": roster_json(r.videographer), "score": r.score, "driveMiles": r.drive_miles,
                    "driveMinutes": r.drive_minutes} for r in ranked],
        "events": [event_json(e) for e in events],
        "reminders": [reminder_json(r) for r in reminders],
        "defaults": DESCRIPTION_DEFAULTS,
        "mode": connection_summary(),
    }


def editors_page(request, user, body):
    cfg = SchedulingSettings.get()
    jobs = EditJob.objects.select_related("assigned_editor").exclude(status="cancelled").order_by("due_datetime")[:50]
    return {
        "stats": {
            "editorsTotal": Editor.objects.count(),
            "editorsActive": Editor.objects.filter(active=True).count(),
            "editJobsOpen": EditJob.objects.filter(status__in=EditJob.ACTIVE_STATUSES).count(),
            "editJobsFailed": EditJob.objects.filter(status="failed").count(),
        },
        "trigger": [item.strip() for item in (cfg.edit_activity_type_filter or "").split(",") if item.strip()],
        "editors": editors_with_ranks(),
        "jobs": [{**edit_job_json(j), "editorName": j.assigned_editor.name if j.assigned_editor else None} for j in jobs],
    }


def manage_page(request, user, body):
    from .events import get_state
    counts = {row["status"]: row["n"] for row in ShootReminder.objects.values("status").annotate(n=Count("id"))}
    return {
        "settings": settings_json(SchedulingSettings.get()),
        "videographers": [videographer_json(v) for v in ordered_videographers()],
        "editors": editors_with_ranks(),
        "leads": [lead_json(lead) for lead in FacebookLead.objects.order_by("-created_at")[:50]],
        "reminders": [reminder_json(r) for r in ShootReminder.objects.order_by("-due_at")[:50]],
        "reminderCounts": counts,
        "lastPoll": get_state("poll"),
        "mode": connection_summary(),
        "states": [[code, name] for code, name in NORTHEAST_STATE_CHOICES],
        "usStates": [[code, name] for code, name in US_STATES],
    }


def opportunities(request, user, body):
    from .game_opportunities import filter_report_days, load_saved_report
    from .models import GameOpportunitySnapshot
    report = load_saved_report()
    mode = request.GET.get("filter")
    days, all_rinks, all_dates = filter_report_days(
        report, date=request.GET.get("date") or "", rink=request.GET.get("rink") or "",
        filter_mode=mode if mode in {"with_matches", "open_deals"} else "all", q=request.GET.get("q") or "",
    )
    snap = GameOpportunitySnapshot.objects.order_by("-updated_at").first()
    from_db = bool(snap and isinstance(snap.payload, dict) and snap.payload.get("generated_at") == report.get("generated_at"))
    return {
        "generatedAt": (snap.generated_at if from_db else "") or report.get("generated_at") or "",
        "updatedAt": iso(snap.updated_at) if from_db else None,
        "summary": report.get("summary") or {},
        "sites": report.get("sites") or [],
        "coverage": report.get("coverage"),
        "sourceStatus": report.get("source_status"),
        "sourceWarnings": report.get("source_warnings") or [],
        "complete": bool(report.get("complete")),
        "previousGeneratedAt": report.get("previous_generated_at"),
        "days": days,
        "allRinks": all_rinks,
        "allDates": [{"value": str(value), "label": str(label)} for value, label in all_dates],
    }


# ---------------------------------------------------------------------------
# Shoots (writes)
# ---------------------------------------------------------------------------

def create_shoot(request, user, body):
    from .orchestrator import handle_new_shoot
    title = text(body.get("title"), 255).strip()
    location = text(body.get("location"), 255).strip()
    when = parse_when(body.get("shootAt"))
    if not location:
        raise SchedulingError(400, "Add the rink or address.")
    if when is None:
        raise SchedulingError(400, "Pick the date and time.")
    lat = opt_coord(body.get("lat"), "Latitude", -90, 90)
    lng = opt_coord(body.get("lng"), "Longitude", -180, 180)
    shoot = handle_new_shoot(
        pipedrive_deal_id=None, pipedrive_activity_id=None, title=title or f"Shoot @ {location}", location=location,
        shoot_datetime=when,
        duration_minutes=clamp_duration(120.0 if body.get("durationMinutes") in ("", None) else js_number(body["durationMinutes"])),
        notes=text(body.get("notes"), 5000), prefilled_lat=lat, prefilled_lng=lng,
        client_name=text(body.get("clientName"), 255).strip(),
    )
    shoot.refresh_from_db()
    return {"shoot": shoot_json(shoot)}


def patch_shoot(request, user, body, shoot_id):
    from .orchestrator import _UNSET, cancel_shoot, reopen_shoot, update_shoot_details
    shoot = get_shoot(shoot_id)
    status = body.get("status")
    if "status" in body and status not in {"cancelled", "pending"}:
        raise SchedulingError(400, "Unknown status.")
    changes = {}
    if "clientName" in body:
        changes["client_name"] = text(body["clientName"], 255)
    if "notes" in body:
        changes["notes"] = text(body["notes"], 10000).strip()
    if "title" in body:
        changes["title"] = text(body["title"], 255).strip()
    if "location" in body:
        changes["location"] = text(body["location"], 255).strip()
        if not changes["location"]:
            raise SchedulingError(400, "Add the rink or address.")
    if "durationMinutes" in body:
        changes["duration_minutes"] = clamp_duration(js_number(body["durationMinutes"]))
    if "shootAt" in body:
        when = parse_when(body["shootAt"])
        if when is None:
            raise SchedulingError(400, "Invalid date.")
        changes["shoot_datetime"] = when
    for key, low, high in (("lat", -90, 90), ("lng", -180, 180)):
        if key in body:
            changes[key] = opt_coord(body[key], key, low, high)
    coords = {k: changes.pop(k, _UNSET) for k in ("lat", "lng")}
    update_shoot_details(shoot, **changes, **coords, studio_edit=js_truthy(body.get("studioEdit")))
    if status == "cancelled" and shoot.status != "cancelled":
        shoot = cancel_shoot(shoot)
    elif status == "pending" and shoot.status == "cancelled":
        shoot = reopen_shoot(shoot)
    shoot.refresh_from_db()
    return {"shoot": shoot_json(shoot)}


def delete_shoot(request, user, body, shoot_id):
    from .orchestrator import delete_shoot as delete
    require_admin(user, "Only admins can delete a shoot.")
    delete(get_shoot(shoot_id))
    return {"ok": True}


def send_shoot(request, user, body, shoot_id):
    from .orchestrator import build_invite_notes, manual_send_to_videographer
    shoot = get_shoot(shoot_id)
    description_type = text(body.get("descriptionType"))
    fields = {
        "for": text(body.get("for")), "location": text(body.get("location")),
        "player_info": text(body.get("playerInfo")), "team_info": text(body.get("teamInfo")),
        "rink": text(body.get("rink")), "requirements": text(body.get("requirements")),
        "requests": text(body.get("requests")),
    }
    notes = build_invite_notes(description_type, fields, text(body["notes"]) if "notes" in body else None)
    if notes is not None:
        shoot.notes = notes.strip()
        shoot.save(update_fields=["notes"])
    if body.get("action") == "save_notes":
        return {"ok": True, "message": "Invite notes saved."}
    if not js_truthy(body.get("videographerId")):
        raise SchedulingError(400, "Choose a videographer before sending manually.")
    videographer_id = int_param(body.get("videographerId"), "videographer")
    if shoot.status not in {"pending", "failed"}:
        raise SchedulingError(400, "Manual send is only available for pending or failed shoots.")
    videographer = Videographer.objects.filter(id=videographer_id, active=True).first()
    if not videographer:
        raise SchedulingError(404, "Choose an active videographer.")
    from .cron import TaskBusy, _task_lock
    # One send per shoot at a time (a double-click, or Studio and the old screen together, must not invite twice).
    try:
        with _task_lock(f"send-shoot-{shoot.id}"):
            invite = manual_send_to_videographer(shoot, videographer)
    except TaskBusy:
        raise SchedulingError(409, "An invite for this shoot is being sent right now. Refresh in a moment to see it.") from None
    if invite is None:
        return {"ok": False, "message": f"Saved, but the Calendar invite to {videographer.name} failed. It will be retried automatically."}
    suffix = "" if calendar_is_live() else " (Calendar is in test mode: no email went out.)"
    return {"ok": True, "message": f"Manual invite sent to {videographer.name}.{suffix}"}


def queue_add(request, user, body, shoot_id):
    from .orchestrator import add_to_manual_queue
    shoot_pk = int_param(shoot_id)
    videographer_id = int_param(body.get("videographerId"), "videographer")
    wait = 24.0 if body.get("waitHours") is None else js_number(body["waitHours"])
    if not finite(wait) or not wait.is_integer() or wait < 1 or wait > 168:
        raise SchedulingError(400, "Queue wait time must be between 1 and 168 hours.")
    shoot = get_shoot(shoot_pk)
    videographer = Videographer.objects.filter(id=videographer_id, active=True).first()
    if not videographer:
        raise SchedulingError(404, "Choose an active videographer.")
    add_to_manual_queue(shoot, videographer, int(wait))
    return {"ok": True, "message": f"Added {videographer.name} to the manual queue. Send to the first person when ready to start it."}


def queue_reorder(request, user, body, shoot_id):
    from .orchestrator import reorder_queued_invites
    if not isinstance(body.get("inviteIds"), list):
        raise SchedulingError(400, "Invite order contained an invalid row.")
    ids = [int_param(x, "invite") for x in body["inviteIds"]]
    raw_wait = body.get("waitHours") or {}
    if not isinstance(raw_wait, dict):
        raw_wait = {}
    wait = {}
    for key, value in raw_wait.items():
        hours = js_number(value)
        if not finite(hours) or not hours.is_integer() or hours < 1 or hours > 168:
            raise SchedulingError(400, "Queue wait time must be between 1 and 168 hours.")
        number = js_number(key)
        if finite(number) and number.is_integer():
            wait[int(number)] = int(hours)
    shoot = get_shoot(shoot_id)
    reorder_queued_invites(shoot, ids, wait)
    return {"ok": True, "message": "Queued invite order updated."}


# ---------------------------------------------------------------------------
# Invites
# ---------------------------------------------------------------------------

def get_invite(raw_id) -> Invite:
    invite = Invite.objects.select_related("shoot", "videographer").filter(id=int_param(raw_id)).first()
    if not invite:
        raise SchedulingError(404, "Invite not found.")
    return invite


def invite_remove(request, user, body, invite_id):
    from .orchestrator import remove_from_queue
    remove_from_queue(get_invite(invite_id))
    return {"ok": True, "message": "Removed from the queue."}


def invite_accept(request, user, body, invite_id):
    from .orchestrator import _mark_accepted
    if calendar_is_live():
        raise SchedulingError(403, "Test accept helper is disabled while live writes are on.")
    invite = get_invite(invite_id)
    if invite.status != "pending" or not invite.google_event_id:
        raise SchedulingError(409, "Only a live pending invite can be marked accepted.")
    _mark_accepted(invite)
    return {"ok": True, "message": "Marked accepted."}


def invite_escalate(request, user, body, invite_id):
    from .orchestrator import check_and_escalate
    if calendar_is_live():
        raise SchedulingError(403, "Test deadline helper is disabled while live writes are on.")
    invite = get_invite(invite_id)
    if invite.status != "pending" or not invite.google_event_id:
        raise SchedulingError(409, "Only a live pending invite can be escalated.")
    check_and_escalate(invite.id)
    return {"ok": True, "message": "Deadline check ran."}


# ---------------------------------------------------------------------------
# Editors and edit jobs
# ---------------------------------------------------------------------------

EMAIL_RE = re.compile(r"^\S+@\S+\.\S+$")
PHONE_RE = re.compile(r"^\+?[0-9 ().-]{7,20}$")


def _field(value, max_len: int = 255) -> str:
    return ("" if value is None else js_string(value)).strip()[:max_len]


def read_editor(body: dict, creating: bool) -> tuple[dict, list | None]:
    out = {}
    for key, attr in (("name", "name"), ("email", "email"), ("notes", "notes")):
        if key in body or creating:
            out[attr] = _field(body.get(key), 4000 if key == "notes" else 255)
    if "clickupUserId" in body:
        value = _field(body["clickupUserId"], 40)
        if value and not value.isdigit():
            raise SchedulingError(400, "ClickUp user ID is a number.")
        out["clickup_user_id"] = int(value) if value else None
    if "maxActiveJobs" in body or creating:
        number = js_number(body.get("maxActiveJobs", 5))
        if not finite(number) or not number.is_integer() or number < 0 or number > 100:
            raise SchedulingError(400, "Max active jobs must be 0–100.")
        out["max_active_jobs"] = int(number)
    if "active" in body:
        out["active"] = js_truthy(body["active"])
    ranks = None
    if isinstance(body.get("ranks"), list):
        ranks = []
        for item in body["ranks"]:
            item = item if isinstance(item, dict) else {}
            video_type = js_string(item.get("videoType"))
            rank = js_number(item.get("rank"))
            if video_type not in VIDEO_TYPES:
                raise SchedulingError(400, "Unknown video type.")
            if not finite(rank) or not rank.is_integer() or rank < 1:
                raise SchedulingError(400, "Rank must be 1 or more.")
            ranks.append({"video_type": video_type, "rank": int(rank), "active": item.get("active") is not False})
        if len({r["video_type"] for r in ranks}) != len(ranks):
            raise SchedulingError(400, "Each video type can only be ranked once per editor.")
    if "name" in out and not out["name"]:
        raise SchedulingError(400, "Add their name.")
    if out.get("email") and not EMAIL_RE.match(out["email"]):
        raise SchedulingError(400, "Add a valid email.")
    return out, ranks


def create_editor(request, user, body):
    from .editing import save_editor
    fields, ranks = read_editor(body, True)
    return {"editor": editor_json(save_editor(None, fields, ranks))}


def get_editor(raw_id) -> Editor:
    editor = Editor.objects.filter(id=int_param(raw_id)).first()
    if not editor:
        raise SchedulingError(404, "Editor not found.")
    return editor


def patch_editor(request, user, body, editor_id):
    from .editing import save_editor
    editor = get_editor(editor_id)
    fields, ranks = read_editor(body, False)
    return {"editor": editor_json(save_editor(editor, fields, ranks))}


def remove_editor(request, user, body, editor_id):
    from .editing import delete_editor
    require_admin(user, "Only admins can delete an editor. Mark them inactive instead.")
    editor = Editor.objects.filter(id=int_param(editor_id)).first()
    if editor:
        delete_editor(editor)
    return {"ok": True}


EDIT_JOB_DONE = {"cancel": "Edit job cancelled.", "reopen": "Edit job reopened.", "assign": "Edit job reassigned."}


def patch_edit_job(request, user, body, job_id):
    from .editing import edit_job_action
    job = EditJob.objects.filter(id=int_param(job_id)).first()
    action = "" if body.get("action") is None else js_string(body["action"])
    editor = None
    if js_truthy(body.get("editorId")):
        editor = Editor.objects.filter(id=int_param(body["editorId"], "editor")).first()
    if not job:
        raise SchedulingError(404, "Edit job not found.")
    from .cron import TaskBusy, _task_lock
    # One change per edit job at a time, so a double-click can't create two ClickUp tasks.
    try:
        with _task_lock(f"edit-job-{job.id}"):
            job = edit_job_action(job, action, editor)
    except TaskBusy:
        raise SchedulingError(409, "This edit job is being updated right now. Refresh in a moment.") from None
    job.refresh_from_db()
    if action == "retry_clickup":
        message = "ClickUp task created." if job.clickup_task_id else "ClickUp still failed."
        if job.clickup_error:
            message += f" {job.clickup_error}"
    else:
        message = EDIT_JOB_DONE.get(action, "")
    return {"ok": job.status != "clickup_failed" or action != "retry_clickup", "message": message,
            "job": edit_job_json(job)}


# ---------------------------------------------------------------------------
# Videographers
# ---------------------------------------------------------------------------

def read_videographer(body: dict, creating: bool) -> tuple[dict, list | None]:
    from .geocode import geocode_with_fallback
    out = {}
    for key in ("name", "email", "phone", "city", "address", "notes"):
        if key in body or creating:
            out[key] = _field(body.get(key), 4000 if key == "notes" else 255)
    if "state" in body or creating:
        out["state"] = _field(body.get("state"), 2).upper()
    if "rating" in body or creating:
        rating = js_number(body.get("rating", 0))
        if not finite(rating) or rating < 0 or rating > 5:
            raise SchedulingError(400, "Rating must be between 0 and 5.")
        out["rating"] = rating
    if "active" in body:
        out["active"] = js_truthy(body["active"])
    states = None
    if "serviceStates" in body:
        raw = body["serviceStates"]
        items = raw if isinstance(raw, list) else re.split(r"[,\s]+", js_string(raw))
        states = [js_string(x).strip().upper() for x in items if js_string(x).strip()]
    for key in ("lat", "lng"):
        if key in body:
            value = body[key]
            if value in ("", None):
                out[key] = None
            else:
                number = js_number(value)
                if not finite(number):
                    raise SchedulingError(400, f"{key} must be a number.")
                out[key] = number
    if "name" in out and not out["name"]:
        raise SchedulingError(400, "Add their name.")
    if "email" in out and not EMAIL_RE.match(out["email"]):
        raise SchedulingError(400, "Add a valid email.")
    if "state" in out and out["state"] not in US_STATE_CODES:
        raise SchedulingError(400, "Add their 2-letter home state (e.g. NJ).")
    if states and any(code not in US_STATE_CODES for code in states):
        raise SchedulingError(400, "Unknown state in “Serves”.")
    if out.get("phone") and not PHONE_RE.match(out["phone"]):
        raise SchedulingError(400, "Phone looks wrong (use +1 555 010 0000).")
    # Coordinates rank people for shoots: typed in, or looked up from the address / city when asked.
    if out.get("lat") is None and out.get("lng") is None and js_truthy(body.get("geocode")):
        candidates = [c for c in (out.get("address", ""),
                                  f"{out['city']}, {out['state']}" if out.get("city") and out.get("state") else "") if c]
        found = geocode_with_fallback(candidates) if candidates else None
        if found:
            out["lat"], out["lng"] = found[0]
    return out, states


def videographers_list(request, user, body):
    return {"videographers": [videographer_json(v) for v in ordered_videographers()]}


def create_videographer(request, user, body):
    from .roster import save_videographer
    fields, states = read_videographer(body, True)
    return {"videographer": videographer_json(save_videographer(None, fields, states))}


def patch_videographer(request, user, body, videographer_id):
    from .roster import save_videographer
    v = Videographer.objects.filter(id=int_param(videographer_id)).first()
    if not v:
        raise SchedulingError(404, "Videographer not found.")
    fields, states = read_videographer(body, False)
    return {"videographer": videographer_json(save_videographer(v, fields, states))}


def remove_videographer(request, user, body, videographer_id):
    from .roster import delete_videographer
    require_admin(user, "Only admins can delete a videographer. Mark them inactive instead.")
    v = Videographer.objects.filter(id=int_param(videographer_id)).first()
    if v:
        delete_videographer(v)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Settings, events, automation, leads
# ---------------------------------------------------------------------------

def patch_manage(request, user, body):
    from .roster import update_settings
    require_admin(user, "Only admins change the ranking and Pipedrive settings.")

    def number(key, low, high):
        if key not in body:
            return None
        value = js_number(body[key])
        if not finite(value) or value < low or value > high:
            raise SchedulingError(400, f"{key} must be between {low:g} and {high:g}.")
        return value

    def string(key):
        # The model columns hold 100 characters (the platform allows 200).
        return None if key not in body else js_string(body[key])[:100]

    max_drive = number("maxDriveMinutes", 1, 1440)
    cfg = update_settings({
        "score_penalty_per_minute": number("scorePenaltyPerMinute", 0, 1),
        "max_drive_minutes": int(math.floor(max_drive + 0.5)) if max_drive is not None else None,
        "escalation_hours": number("escalationHours", 1, 168),
        "same_state_only": js_truthy(body["sameStateOnly"]) if "sameStateOnly" in body else None,
        "activity_type_filter": string("activityTypeFilter"),
        "edit_activity_type_filter": string("editActivityTypeFilter"),
        "edit_subject_filter": string("editSubjectFilter"),
    })
    return {"settings": settings_json(cfg)}


def resolve_event(request, user, body, event_id):
    from .events import resolve_event as resolve
    resolve(int_param(event_id))
    return {"ok": True}


def automation(request, user, body):
    """"Check replies now": the invite poll (Calendar replies and deadlines) and client names. Never texts."""
    from .client_names import retry_missing_client_names
    from .cron import TaskBusy, _task_lock
    from .orchestrator import poll_all_pending_invites
    # The same lock as the 5-minute check, so a click can never run alongside it (or itself) and act on an invite twice.
    try:
        with _task_lock("poll-invites"):
            poll = poll_all_pending_invites()
    except TaskBusy:
        raise SchedulingError(409, "The scheduler is checking replies right now (it does every 5 minutes). Refresh in a minute to see what it found.") from None
    try:
        names = retry_missing_client_names(force=True)
    except Exception:  # noqa: BLE001
        logger.exception("Client name retry failed")
        names = 0
    return {"status": "ran", "poll": {k: poll[k] for k in ("checked", "accepted", "declined", "escalated", "retried")},
            "names": names, "reminders": None, "reconcile": None}


def retry_lead(request, user, body, leadgen_id):
    from urllib.parse import unquote
    from .facebook_leads import ingest_facebook_lead
    leadgen_id = unquote(leadgen_id)
    if not re.fullmatch(r"\d{1,40}", leadgen_id) or not FacebookLead.objects.filter(leadgen_id=leadgen_id).exists():
        raise SchedulingError(404, "Lead not found.")
    result = ingest_facebook_lead(leadgen_id=leadgen_id)
    failed = result.get("status") == "failed"
    message = f"Still failing: {result.get('reason')}" if failed else (result.get("note") or "Lead synced.")
    return {"ok": not failed, "message": message}


@login_not_required
@csrf_exempt
def not_found(request, rest=""):
    return studio_view({m: _raise_not_found for m in ("GET", "POST", "PATCH", "DELETE", "PUT")})(request)


def _raise_not_found(request, user, body):
    raise SchedulingError(404, "Not found.")


# ---------------------------------------------------------------------------
# URLs: /api/studio/v1/<platform path>, trailing slash optional
# ---------------------------------------------------------------------------

ID = r"(?P<{}>[^/]+)"


def _p(pattern: str, methods: dict, name: str):
    return re_path(rf"^{pattern}/?$", studio_view(methods), name=f"studio_api_{name}")


urlpatterns = [
    _p("overview", {"GET": overview}, "overview"),
    _p("shoots", {"GET": shoots_list, "POST": create_shoot}, "shoots"),
    _p(f"shoots/{ID.format('shoot_id')}", {"GET": shoot_detail, "PATCH": patch_shoot, "DELETE": delete_shoot}, "shoot"),
    _p(f"shoots/{ID.format('shoot_id')}/send", {"POST": send_shoot}, "shoot_send"),
    _p(f"shoots/{ID.format('shoot_id')}/queue", {"POST": queue_add}, "shoot_queue"),
    _p(f"shoots/{ID.format('shoot_id')}/reorder", {"POST": queue_reorder}, "shoot_reorder"),
    _p(f"invites/{ID.format('invite_id')}/remove", {"POST": invite_remove}, "invite_remove"),
    _p(f"invites/{ID.format('invite_id')}/accept", {"POST": invite_accept}, "invite_accept"),
    _p(f"invites/{ID.format('invite_id')}/escalate", {"POST": invite_escalate}, "invite_escalate"),
    _p("editors", {"GET": editors_page, "POST": create_editor}, "editors"),
    _p(f"editors/{ID.format('editor_id')}", {"PATCH": patch_editor, "DELETE": remove_editor}, "editor"),
    _p(f"edit-jobs/{ID.format('job_id')}", {"PATCH": patch_edit_job}, "edit_job"),
    _p("videographers", {"GET": videographers_list, "POST": create_videographer}, "videographers"),
    _p(f"videographers/{ID.format('videographer_id')}", {"PATCH": patch_videographer, "DELETE": remove_videographer}, "videographer"),
    _p("manage", {"GET": manage_page, "PATCH": patch_manage}, "manage"),
    _p(f"events/{ID.format('event_id')}", {"POST": resolve_event}, "event"),
    _p("automation", {"POST": automation}, "automation"),
    _p(f"leads/{ID.format('leadgen_id')}/retry", {"POST": retry_lead}, "lead_retry"),
    _p("opportunities", {"GET": opportunities}, "opportunities"),
    re_path(r"^(?P<rest>.*)$", not_found, name="studio_api_not_found"),
]
