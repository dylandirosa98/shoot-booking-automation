"""Studio API (scheduler/studio_api.py): auth, roles, validation, effects, and response shapes.

The shape tests load the contract fixtures (captured from the platform's TypeScript engine) and check that
every response has the same keys, nesting and JSON types. Values may differ; for lists the first items are compared.
"""
import json
import os
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.db import transaction
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from .calendar_client import FakeCalendarClient
from .events import record_event, set_state
from .models import (
    Editor, EditorVideoTypeRank, EditJob, FacebookLead, GameOpportunitySnapshot, Invite, ScheduleEvent,
    SchedulerState, SchedulingSettings, Shoot, ShootReminder, Videographer, VideographerServiceState,
)

FIXTURES = Path(__file__).parent / "contract" / "studio_v1" / "fixtures"
SECRET = "test-studio-secret"
ADMIN = {"id": "u-admin", "name": "Jordan Demo", "email": "jordan@example.com", "role": "admin"}
MANAGER = {"id": "u-manager", "name": "Morgan Manager", "email": "morgan@example.com", "role": "manager"}
BASE = "/api/studio/v1/"


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


def action_fixture(name):
    for item in fixture("actions.json"):
        if item["name"] == name:
            return item
    raise KeyError(name)


def json_kind(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


# Objects whose keys are data (state codes, reminder statuses), not part of the shape.
DYNAMIC_KEY_PATHS = {"$.byState", "$.reminderCounts", "$.summary", "$.coverage"}


def shape_diffs(expected, actual, path="$"):
    """Differences in keys / JSON types between a fixture value and a response value."""
    if expected is None or actual is None:
        return []  # null is a valid value of any optional field (e.g. updatedAt before the first save)
    ek, ak = json_kind(expected), json_kind(actual)
    if ek != ak:
        return [f"{path}: expected {ek}, got {ak} ({actual!r:.80})"]
    if ek == "array":
        if expected and actual:
            return shape_diffs(expected[0], actual[0], f"{path}[0]")
        return []
    if ek == "object":
        if path in DYNAMIC_KEY_PATHS:
            sample_e = next(iter(expected.values()), None)
            sample_a = next(iter(actual.values()), None)
            return shape_diffs(sample_e, sample_a, f"{path}.*") if sample_e is not None and sample_a is not None else []
        diffs = []
        missing = set(expected) - set(actual)
        extra = set(actual) - set(expected)
        if missing:
            diffs.append(f"{path}: missing keys {sorted(missing)}")
        if extra:
            diffs.append(f"{path}: extra keys {sorted(extra)}")
        for key in set(expected) & set(actual):
            diffs.extend(shape_diffs(expected[key], actual[key], f"{path}.{key}"))
        return diffs
    return []


STUDIO_SETTINGS = dict(
    STUDIO_API_SECRET=SECRET,
    GOOGLE_OAUTH_REFRESH_TOKEN="",
    CLICKUP_API_TOKEN="",
    PIPEDRIVE_API_TOKEN="",
    SHOOT_REMINDERS_PIPEDRIVE_API_TOKEN="",
    SHOOT_REMINDERS_ENABLED=False,
    FACEBOOK_PAGE_ACCESS_TOKEN="",
    NOTIFY_EMAIL="",
    GOOGLE_CALENDAR_OWNER_EMAIL="",
    GOOGLE_DRIVE_CREATE_FOLDERS_ON_ACCEPT=False,
    SCHEDULER_JOBS="external",
)


@override_settings(**STUDIO_SETTINGS)
class StudioApiTestCase(TestCase):
    """Demo data close to the platform's (fixtures were captured on the same kind of data)."""

    def setUp(self):
        # No network: geocoding finds nothing unless a test says otherwise; Pipedrive name retries do nothing.
        for target, kwargs in (
            ("scheduler.geocode.geocode", {"return_value": None}),
            ("scheduler.client_names.retry_missing_client_names", {"return_value": 0}),
            ("scheduler.jobs.schedule_escalation_check", {}),
        ):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = Client()
        self.now = timezone.now()
        self.build_demo()

    # --- data ---
    def build_demo(self):
        # Migration 0011 seeds real editor rankings; start from an empty roster.
        for model in (EditJob, EditorVideoTypeRank, Editor, Invite, Shoot, VideographerServiceState, Videographer):
            model.objects.all().delete()
        cfg = SchedulingSettings.get()
        cfg.same_state_only = True
        cfg.save()

        def vid(name, state, city, lat, lng, rating, serves, active=True, phone="+15550100000"):
            v = Videographer.objects.create(name=name, email=f"{name.split()[0].lower()}@example.com", phone=phone,
                                            state=state, city=city, lat=lat, lng=lng, rating=rating, active=active)
            for code in serves:
                VideographerServiceState.objects.create(videographer=v, state=code)
            return v

        self.avery = vid("Avery Collins", "NJ", "Cherry Hill", 39.9348, -75.0307, 4.9, ["NJ", "PA"])
        self.marcus = vid("Marcus Bell", "NJ", "Toms River", 39.9537, -74.1979, 4.6, ["NJ"])
        self.owen = vid("Owen Sullivan", "PA", "King of Prussia", 40.0893, -75.3963, 4.8, ["DE", "NJ", "PA"])
        self.caleb = vid("Caleb Nguyen", "DE", "Newark", 39.6837, -75.7497, 3.6, ["DE", "PA"])
        self.inactive = vid("Retired Person", "NJ", "Camden", 39.9259, -75.1196, 3.0, ["NJ"], active=False)

        # 1: pending, one declined, one live pending invite, one queued (unsent) entry, an open attention item.
        self.shoot1 = Shoot.objects.create(
            pipedrive_deal_id="4100", pipedrive_activity_id="31000500", title="Ellis Hartman — Hollydell",
            client_name="Dana Hartman", location="Hollydell Ice Arena, 601 Hollydell Dr, Sewell, NJ 08080",
            lat=39.7461, lng=-75.0782, shoot_datetime=self.now + timedelta(days=2), status="pending",
            notes="<strong>For:</strong> Avery Collins", queue_enabled=True,
        )
        self.declined = Invite.objects.create(
            shoot=self.shoot1, videographer=self.marcus, rank=0, score=3.75, drive_minutes=84.6, drive_miles=63.5,
            google_event_id="fake-old", status="declined", expires_at=self.now - timedelta(hours=10),
            responded_at=self.now - timedelta(hours=20))
        self.live = Invite.objects.create(
            shoot=self.shoot1, videographer=self.avery, rank=1, score=4.67, drive_minutes=23.0, drive_miles=17.2,
            google_event_id="fake-live", status="pending", expires_at=self.now + timedelta(hours=12))
        self.queued = Invite.objects.create(
            shoot=self.shoot1, videographer=self.caleb, rank=2, score=2.97, drive_minutes=62.3, drive_miles=46.7,
            status="pending", expires_at=self.now, queue_wait_hours=12)
        self.attention = record_event("booking_needed", "Marcus Bell declined the shoot.", self.shoot1)
        ShootReminder.objects.create(
            shoot=self.shoot1, source_shoot_id=self.shoot1.id, source_activity_id="31000500",
            recipient_id=self.avery.id, offset_hours=48, shoot_datetime=self.shoot1.shoot_datetime,
            due_at=self.shoot1.shoot_datetime - timedelta(hours=48), status="pending")

        # 2: pending, nobody contacted yet.
        self.shoot2 = Shoot.objects.create(
            pipedrive_deal_id="4101", pipedrive_activity_id="31000501", title="Mason Reyes — Flyers Training Center",
            client_name="Carla Reyes", location="Flyers Training Center, 601 Laurel Oak Rd, Voorhees Township, NJ 08043",
            lat=39.8459, lng=-74.9645, shoot_datetime=self.now + timedelta(days=3), status="pending")

        # 3: confirmed with Owen.
        self.shoot3 = Shoot.objects.create(
            pipedrive_deal_id="4103", pipedrive_activity_id="31000503", title="Jr Flyers — Oaks",
            client_name="Rita Moran", location="Oaks Center Ice, 100 Arena Dr, Oaks, PA 19456",
            lat=40.1307, lng=-75.4588, shoot_datetime=self.now + timedelta(days=4), status="confirmed",
            confirmed_videographer=self.owen, google_drive_folder_url="https://drive.google.com/drive/folders/x")
        self.accepted = Invite.objects.create(
            shoot=self.shoot3, videographer=self.owen, rank=0, score=4.5, drive_minutes=10.0, drive_miles=6.0,
            google_event_id="fake-accepted", status="accepted", expires_at=self.now,
            responded_at=self.now - timedelta(hours=1))
        record_event("confirmed", "Confirmed with Owen Sullivan.", self.shoot3)

        # 4: past and cancelled.
        self.shoot4 = Shoot.objects.create(
            title="Old shoot", location="Somewhere, NJ", shoot_datetime=self.now - timedelta(days=5), status="cancelled")

        # Editors and edit jobs.
        self.jamie = Editor.objects.create(name="Jamie Foster", email="jamie@example.com", max_active_jobs=3)
        self.riley = Editor.objects.create(name="Riley Park", email="riley@example.com", clickup_user_id=81234500)
        EditorVideoTypeRank.objects.create(editor=self.jamie, video_type="Hype", rank=1)
        EditorVideoTypeRank.objects.create(editor=self.riley, video_type="Highlight", rank=1)
        self.job_open = EditJob.objects.create(
            pipedrive_activity_id="31000516", title="Recap", video_type="Highlight",
            due_datetime=self.now + timedelta(days=2), status="created", assigned_editor=self.riley,
            clickup_task_id="fake-clickup-1", selection_reason="Highlight editor rankings are checked in rank order.")
        self.job_failed = EditJob.objects.create(
            pipedrive_activity_id="31000517", title="Jr Titans 14U hype video", video_type="Hype",
            due_datetime=self.now + timedelta(days=4), status="clickup_failed", assigned_editor=self.jamie,
            clickup_error="ClickUp create task failed (500)")
        self.job_unassigned = EditJob.objects.create(
            pipedrive_activity_id="31000518", title="No editor", video_type="Recruiting",
            due_datetime=self.now + timedelta(days=5), status="failed")

        self.lead = FacebookLead.objects.create(
            leadgen_id="120342887766", form_id="99887766", full_name="Facebook Lead", status="failed",
            error="Graph lead fetch failed (400)", facebook_created_time=self.now - timedelta(days=2),
            field_data=[{"name": "full_name", "values": ["Facebook Lead"]}])
        set_state("poll", {"at": "2026-12-01T01:44:39.089Z", "checked": 6, "accepted": 0, "declined": 0,
                           "escalated": 0, "retried": 0})

        report = fixture("opportunities.json")
        GameOpportunitySnapshot.objects.create(generated_at=report["generatedAt"], payload={
            "generated_at": report["generatedAt"], "summary": report["summary"], "sites": report["sites"],
            "coverage": report["coverage"], "source_status": report["sourceStatus"],
            "source_warnings": report["sourceWarnings"], "complete": report["complete"],
            "previous_generated_at": report["previousGeneratedAt"], "days": report["days"],
        })

    # --- requests ---
    def call(self, method, path, body=None, user=ADMIN, secret=SECRET, headers=None, raw=None):
        extra = {}
        if secret is not None:
            extra["HTTP_AUTHORIZATION"] = f"Bearer {secret}"
        if user is not None:
            extra["HTTP_X_STUDIO_USER"] = json.dumps(user)
        for key, value in (headers or {}).items():
            extra[key] = value
        data = raw if raw is not None else (json.dumps(body) if body is not None else "")
        fn = getattr(self.client, method.lower())
        if method == "GET":
            return fn(BASE + path, **extra)
        return fn(BASE + path, data=data, content_type="application/json", **extra)

    def ok(self, method, path, body=None, user=ADMIN, status=200):
        response = self.call(method, path, body, user=user)
        self.assertEqual(response.status_code, status, response.content[:500])
        return response.json()

    def assertShape(self, expected, actual):
        diffs = shape_diffs(expected, actual)
        self.assertEqual(diffs, [], "\n".join(diffs))

    def assertError(self, response, status, message=None):
        self.assertEqual(response.status_code, status, response.content[:500])
        if message is not None:
            self.assertEqual(response.json(), {"error": message})


class AuthTests(StudioApiTestCase):
    def test_unconfigured_secret_is_503(self):
        with override_settings(STUDIO_API_SECRET=""):
            self.assertEqual(self.call("GET", "overview").status_code, 503)

    def test_missing_or_wrong_secret_is_401(self):
        self.assertError(self.call("GET", "overview", secret=None), 401, "Unauthorized.")
        self.assertError(self.call("GET", "overview", secret="nope"), 401, "Unauthorized.")
        self.assertError(self.call("POST", "automation", {}, secret="nope"), 401)

    def test_user_header_required(self):
        self.assertError(self.call("GET", "overview", user=None), 400, "Missing or invalid X-Studio-User header.")
        self.assertError(self.call("GET", "overview", user=None, headers={"HTTP_X_STUDIO_USER": "not json"}), 400)
        self.assertError(self.call("GET", "overview", user=None, headers={"HTTP_X_STUDIO_USER": '"admin"'}), 400)

    def test_other_roles_refused(self):
        self.assertError(self.call("GET", "overview", user={**ADMIN, "role": "videographer"}), 403)

    def test_admin_only_actions(self):
        cases = [
            ("DELETE", f"shoots/{self.shoot2.id}", None, "Only admins can delete a shoot."),
            ("DELETE", f"videographers/{self.caleb.id}", None, "Only admins can delete a videographer. Mark them inactive instead."),
            ("DELETE", f"editors/{self.jamie.id}", None, "Only admins can delete an editor. Mark them inactive instead."),
            ("PATCH", "manage", {"maxDriveMinutes": 100}, "Only admins change the ranking and Pipedrive settings."),
        ]
        for method, path, body, message in cases:
            with self.subTest(path=path):
                self.assertError(self.call(method, path, body, user=MANAGER), 403, message)
        self.assertTrue(Shoot.objects.filter(id=self.shoot2.id).exists())
        self.assertEqual(SchedulingSettings.get().max_drive_minutes, 180)
        # Managers can do everything else.
        self.ok("PATCH", f"shoots/{self.shoot2.id}", {"notes": "Manager note"}, user=MANAGER)

    def test_body_limits_and_json(self):
        big = json.dumps({"notes": "x" * (256 * 1024)})
        self.assertError(self.call("PATCH", f"shoots/{self.shoot2.id}", raw=big), 413, "Request too large.")
        self.assertError(self.call("PATCH", f"shoots/{self.shoot2.id}", raw="{nope"), 400, "Invalid JSON.")
        self.assertError(self.call("PATCH", f"shoots/{self.shoot2.id}", raw="[1]"), 400)

    def test_method_path_and_slash_rules(self):
        self.assertError(self.call("DELETE", "overview"), 405)
        self.assertError(self.call("GET", "nothing/here"), 404, "Not found.")
        self.assertError(self.call("GET", "shoots/abc"), 400, "Invalid id.")
        self.assertError(self.call("GET", "shoots/999999"), 404, "Shoot not found.")
        self.assertEqual(self.call("GET", "overview/").status_code, 200)
        self.assertEqual(self.call("GET", "overview").status_code, 200)

    def test_works_with_login_required_middleware(self):
        from django.conf import settings as dj
        middleware = [*dj.MIDDLEWARE]
        middleware.insert(middleware.index("django.contrib.auth.middleware.AuthenticationMiddleware") + 1,
                          "django.contrib.auth.middleware.LoginRequiredMiddleware")
        with override_settings(MIDDLEWARE=middleware):
            self.assertEqual(self.call("GET", "overview").status_code, 200)
            self.assertEqual(self.call("GET", "no-such-endpoint").status_code, 404)
            # The Django pages themselves still require a login.
            self.assertEqual(self.client.get("/").status_code, 302)


class ShapeTests(StudioApiTestCase):
    """Every GET response has the fixture's keys, nesting and JSON types."""

    def test_overview(self):
        body = self.ok("GET", "overview")
        self.assertShape(fixture("overview.json"), body)
        self.assertEqual(list(body["byState"])[:10], ["CT", "DE", "MA", "ME", "NH", "NJ", "NY", "PA", "RI", "VT"])
        self.assertEqual([s["id"] for s in body["shoots"]], [self.shoot1.id, self.shoot2.id, self.shoot3.id])
        row = body["shoots"][0]
        self.assertEqual(row["currentInvitee"]["id"], self.live.id)
        self.assertEqual([i["id"] for i in row["priorInvitees"]], [self.declined.id])
        self.assertEqual([e["id"] for e in body["attention"]], [self.attention.id])
        self.assertEqual(body["stats"], {"videographersTotal": 5, "videographersActive": 4, "shootsUpcoming": 3,
                                         "shootsPending": 2, "shootsConfirmed": 1, "shootsTotal": 4})
        self.assertRegex(row["shootAt"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")

    def test_shoots_all_and_filtered(self):
        body = self.ok("GET", "shoots?filter=all")
        self.assertShape(fixture("shoots-all.json"), body)
        self.assertEqual(body["tabs"][0], ["all", "All", 4])
        filtered = self.ok("GET", "shoots?filter=pending")
        self.assertShape(fixture("shoots-filtered.json"), filtered)
        self.assertEqual({s["id"] for s in filtered["shoots"]}, {self.shoot1.id, self.shoot2.id})
        self.assertEqual(self.ok("GET", "shoots?filter=bogus")["filter"], "all")
        searched = self.ok("GET", "shoots?q=carla")
        self.assertEqual([s["id"] for s in searched["shoots"]], [self.shoot2.id])
        # The list's current invitee is the last sent one (Django list rule).
        row = next(s for s in body["shoots"] if s["id"] == self.shoot1.id)
        self.assertEqual(row["currentInvitee"]["id"], self.live.id)

    def test_shoot_detail_pending(self):
        body = self.ok("GET", f"shoots/{self.shoot1.id}")
        self.assertShape(fixture("shoot-1.json"), body)
        self.assertEqual(body["defaults"], fixture("shoot-1.json")["defaults"])
        self.assertEqual([i["id"] for i in body["reorderable"]], [self.queued.id])
        self.assertTrue(body["manualSendAvailable"])
        by_id = {v["id"]: v for v in body["eligible"]}
        self.assertNotIn(self.inactive.id, by_id)
        self.assertTrue(by_id[self.avery.id]["sendDisabled"])  # live pending invite
        self.assertEqual(by_id[self.owen.id]["inviteStatus"], "not_queued")
        self.assertEqual(body["shootState"], "NJ")
        self.assertEqual(len(body["reminders"]), 1)
        self.assertEqual(set(body["reminders"][0]), {
            "id", "sourceShootId", "sourceActivityId", "recipientId", "offsetHours", "shootAt", "dueAt",
            "scheduleVersion", "status", "reason", "claimedAt", "sentAt", "providerGuid"})

    def test_shoot_detail_confirmed(self):
        body = self.ok("GET", f"shoots/{self.shoot3.id}")
        self.assertShape(fixture("shoot-4-confirmed.json"), body)
        self.assertEqual(body["confirmedVideographer"]["id"], self.owen.id)
        self.assertFalse(body["manualSendAvailable"])

    def test_editors(self):
        body = self.ok("GET", "editors")
        self.assertShape(fixture("editors.json"), body)
        self.assertEqual(body["trigger"], ["Recruiting Highlight Video", "Hype Video", "Highlight Recap"])
        jamie = next(e for e in body["editors"] if e["id"] == self.jamie.id)
        self.assertEqual(jamie["activeJobCount"], 0)
        riley = next(e for e in body["editors"] if e["id"] == self.riley.id)
        self.assertEqual(riley["clickupUserId"], "81234500")
        self.assertEqual(riley["activeJobCount"], 1)

    def test_videographers(self):
        body = self.ok("GET", "videographers")
        self.assertShape(fixture("videographers.json"), body)
        owen = next(v for v in body["videographers"] if v["id"] == self.owen.id)
        self.assertEqual(owen["serviceStates"], ["DE", "NJ", "PA"])

    def test_manage(self):
        body = self.ok("GET", "manage")
        self.assertShape(fixture("manage.json"), body)
        self.assertEqual(body["usStates"], fixture("manage.json")["usStates"])
        self.assertEqual(body["states"], fixture("manage.json")["states"])
        self.assertEqual(body["reminderCounts"], {"pending": 1})
        self.assertEqual(body["lastPoll"]["checked"], 6)

    def test_mode(self):
        self.assertEqual(self.ok("GET", "overview")["mode"], {**fixture("overview.json")["mode"], "automation": False})
        with override_settings(SCHEDULER_JOBS="in-process"):
            self.assertTrue(self.ok("GET", "overview")["mode"]["automation"])

    def test_opportunities(self):
        body = self.ok("GET", "opportunities")
        self.assertShape(fixture("opportunities.json"), body)
        self.assertEqual(body["days"], fixture("opportunities.json")["days"])
        open_deals = self.ok("GET", "opportunities?filter=open_deals")
        self.assertShape(fixture("opportunities-open-deals.json"), open_deals)
        self.assertEqual(open_deals["days"], fixture("opportunities-open-deals.json")["days"])
        self.assertEqual(self.ok("GET", "opportunities?date=2099-01-01")["days"], [])


class ShootActionTests(StudioApiTestCase):
    def test_create_shoot_by_hand(self):
        item = action_fixture("create shoot by hand")
        body = self.ok("POST", "shoots", item["request"])
        self.assertShape(item["response"], body)
        shoot = Shoot.objects.get(id=body["shoot"]["id"])
        self.assertIsNone(shoot.pipedrive_activity_id)
        self.assertEqual((shoot.client_name, shoot.duration_minutes, shoot.status), ("Pat Lee", 90, "pending"))
        self.assertEqual((shoot.lat, shoot.lng), (39.7461, -75.0782))
        self.assertEqual(body["shoot"]["shootAt"], "2026-12-12T23:00:00.000Z")
        self.assertFalse(shoot.invites.exists())  # nobody contacted
        self.assertTrue(ScheduleEvent.objects.filter(shoot=shoot, kind="booking_needed", resolved_at=None).exists())

    def test_create_shoot_geocodes_without_coords_and_validates(self):
        with patch("scheduler.orchestrator.geocode_with_fallback", return_value=((39.9, -75.0), "x")) as geo:
            body = self.ok("POST", "shoots", {"location": "Hollydell Ice Arena, Sewell, NJ", "shootAt": "2026-12-12T23:00:00.000Z"})
        geo.assert_called_once()
        self.assertEqual((body["shoot"]["lat"], body["shoot"]["title"], body["shoot"]["durationMinutes"]),
                         (39.9, "Shoot @ Hollydell Ice Arena, Sewell, NJ", 120))
        self.assertError(self.call("POST", "shoots", {"shootAt": "2026-12-12T23:00:00Z"}), 400, "Add the rink or address.")
        self.assertError(self.call("POST", "shoots", {"location": "X", "shootAt": "soon"}), 400, "Pick the date and time.")
        self.assertError(self.call("POST", "shoots", {"location": "X", "shootAt": "2026-12-12T23:00:00Z", "lat": 91}),
                         400, "Latitude must be between -90 and 90.")
        self.assertError(self.call("POST", "shoots", {"location": "X", "shootAt": "2026-12-12T23:00:00Z", "lng": "abc"}),
                         400, "Longitude must be between -180 and 180.")
        clamped = self.ok("POST", "shoots", {"location": "Y", "shootAt": "2026-12-12", "durationMinutes": 5, "lat": 1, "lng": 1})
        self.assertEqual(clamped["shoot"]["durationMinutes"], 15)

    def test_edit_client_name_notes_and_details(self):
        body = self.ok("PATCH", f"shoots/{self.shoot2.id}", {"clientName": "  The   Reyes Family "})
        self.assertShape(action_fixture("edit client name")["response"], body)
        self.assertEqual(body["shoot"]["displayClientName"], "The Reyes Family")
        body = self.ok("PATCH", f"shoots/{self.shoot2.id}", {"clientName": "Carla Reyes"})
        self.assertEqual(body["shoot"]["clientNameOverride"], "")  # same as Pipedrive = cleared
        self.ok("PATCH", f"shoots/{self.shoot2.id}", {"notes": "  Bring a tripod. "})
        self.assertEqual(Shoot.objects.get(id=self.shoot2.id).notes, "Bring a tripod.")
        details = action_fixture("edit details")["request"]
        body = self.ok("PATCH", f"shoots/{self.shoot2.id}", details)
        shoot = Shoot.objects.get(id=self.shoot2.id)
        self.assertEqual((shoot.title, shoot.duration_minutes, shoot.lat, shoot.lng), (details["title"], 150, 40.1709, -74.0817))
        self.assertEqual(body["shoot"]["shootAt"], "2026-12-04T16:00:00.000Z")
        self.assertFalse(ScheduleEvent.objects.filter(shoot=shoot, kind="studio_edit").exists())

    def test_new_location_is_geocoded_again(self):
        with patch("scheduler.orchestrator.geocode_with_fallback", return_value=None):
            body = self.ok("PATCH", f"shoots/{self.shoot2.id}", {"location": "Nowhere special"})
        self.assertIsNone(body["shoot"]["lat"])
        with patch("scheduler.orchestrator.geocode_with_fallback", return_value=((40.0, -74.0), "q")):
            body = self.ok("PATCH", f"shoots/{self.shoot2.id}", {"location": "Wall Sports Arena, Wall, NJ"})
        self.assertEqual((body["shoot"]["lat"], body["shoot"]["lng"]), (40.0, -74.0))

    def test_patch_validation(self):
        path = f"shoots/{self.shoot2.id}"
        self.assertError(self.call("PATCH", path, {"status": "confirmed"}), 400, "Unknown status.")
        self.assertError(self.call("PATCH", path, {"location": "  "}), 400, "Add the rink or address.")
        self.assertError(self.call("PATCH", path, {"shootAt": "garbage"}), 400, "Invalid date.")
        self.assertError(self.call("PATCH", path, {"lat": 100}), 400, "lat must be between -90 and 90.")
        self.assertEqual(self.ok("PATCH", path, {"durationMinutes": None})["shoot"]["durationMinutes"], 15)

    def test_studio_edit_flag_records_event(self):
        self.ok("PATCH", f"shoots/{self.shoot2.id}", {"title": "New title", "shootAt": "2026-12-20T00:00:00Z", "studioEdit": True})
        event = ScheduleEvent.objects.get(shoot=self.shoot2, kind="studio_edit")
        self.assertEqual(event.message, "Changed in Studio: date/time, title.")

    def test_cancel_and_reopen(self):
        with patch.object(FakeCalendarClient, "cancel_event") as cancel:
            body = self.ok("PATCH", f"shoots/{self.shoot1.id}", {"status": "cancelled"})
        self.assertShape(action_fixture("cancel shoot")["response"], body)
        cancel.assert_called_once_with("fake-live")
        self.assertEqual(body["shoot"]["status"], "cancelled")
        live = Invite.objects.get(id=self.live.id)
        self.assertEqual(live.status, "cancelled")
        self.assertIsNotNone(live.responded_at)
        self.assertEqual(live.google_event_id, "fake-live")  # kept as history, like a Pipedrive delete
        self.assertEqual(Invite.objects.get(id=self.queued.id).status, "cancelled")
        self.assertEqual(Invite.objects.get(id=self.declined.id).status, "declined")
        self.assertIsNotNone(ScheduleEvent.objects.get(id=self.attention.id).resolved_at)
        self.assertTrue(ScheduleEvent.objects.filter(shoot=self.shoot1, kind="cancelled", message="Shoot cancelled in Studio.").exists())

        body = self.ok("PATCH", f"shoots/{self.shoot1.id}", {"status": "pending"})
        self.assertEqual((body["shoot"]["status"], body["shoot"]["confirmedVideographerId"]), ("pending", None))
        self.assertTrue(ScheduleEvent.objects.filter(shoot=self.shoot1, kind="reopened").exists())

    def test_cancel_confirmed_withdraws_accepted_invite(self):
        with patch.object(FakeCalendarClient, "cancel_event") as cancel:
            self.ok("PATCH", f"shoots/{self.shoot3.id}", {"status": "cancelled"})
        cancel.assert_called_once_with("fake-accepted")
        self.assertEqual(Invite.objects.get(id=self.accepted.id).status, "cancelled")
        body = self.ok("PATCH", f"shoots/{self.shoot3.id}", {"status": "pending"})
        self.assertIsNone(body["shoot"]["confirmedVideographerId"])

    def test_delete_shoot_admin(self):
        with patch.object(FakeCalendarClient, "cancel_event") as cancel:
            self.assertEqual(self.ok("DELETE", f"shoots/{self.shoot1.id}"), action_fixture("delete shoot (admin)")["response"])
        cancel.assert_called_once_with("fake-live")
        self.assertFalse(Shoot.objects.filter(id=self.shoot1.id).exists())
        reminder = ShootReminder.objects.get(source_shoot_id=self.shoot1.id)
        self.assertEqual((reminder.status, reminder.reason), ("cancelled", "source_deleted"))
        self.assertEqual(self.call("DELETE", f"shoots/{self.shoot1.id}").status_code, 404)

    def test_save_notes_from_template(self):
        item = action_fixture("save notes (template)")
        body = self.ok("POST", f"shoots/{self.shoot2.id}/send", item["request"])
        self.assertEqual(body, item["response"])
        self.assertEqual(Shoot.objects.get(id=self.shoot2.id).notes, (
            "<strong>For:</strong> Avery Collins\n\n<strong>Location:</strong> Flyers Training Center\n\n"
            "<strong>Shoot type:</strong> Individual Video\n\n<strong>Player info:</strong> Mason Reyes #9\n\n"
            "<strong>Rink:</strong> Rink 1\n\n<strong>Requirements:</strong> Record full shifts.\n\n"
            "<strong>Specific requests:</strong> B-roll before faceoffs."))

    def test_manual_send(self):
        item = action_fixture("manual send")
        request = {**item["request"], "videographerId": self.avery.id}
        body = self.ok("POST", f"shoots/{self.shoot2.id}/send", request)
        self.assertEqual(body, {"ok": True, "message": "Manual invite sent to Avery Collins. (Calendar is in test mode: no email went out.)"})
        invite = Invite.objects.get(shoot=self.shoot2, videographer=self.avery)
        self.assertTrue(invite.google_event_id.startswith("fake-"))
        self.assertEqual(Shoot.objects.get(id=self.shoot2.id).notes, "Arrive early.")
        again = self.call("POST", f"shoots/{self.shoot2.id}/send", request)
        self.assertError(again, 400, action_fixture("manual send error: already active")["response"]["error"])

    def test_manual_send_resolves_attention_and_validates(self):
        path = f"shoots/{self.shoot1.id}/send"
        self.assertError(self.call("POST", path, {"action": "send"}), 400, "Choose a videographer before sending manually.")
        self.assertError(self.call("POST", path, {"action": "send", "videographerId": self.inactive.id}), 404, "Choose an active videographer.")
        self.assertError(self.call("POST", f"shoots/{self.shoot3.id}/send", {"action": "send", "videographerId": self.caleb.id}),
                         400, "Manual send is only available for pending or failed shoots.")
        self.ok("POST", path, {"action": "send", "videographerId": self.owen.id})
        self.assertIsNotNone(ScheduleEvent.objects.get(id=self.attention.id).resolved_at)
        self.assertEqual(Invite.objects.get(id=self.live.id).status, "cancelled")

    def test_manual_send_calendar_failure(self):
        class Failing(FakeCalendarClient):
            def replace_event_attendee(self, **kwargs):
                raise RuntimeError("Calendar down")
        with patch("scheduler.orchestrator.get_client", return_value=Failing()):
            body = self.ok("POST", f"shoots/{self.shoot1.id}/send", {"action": "send", "videographerId": self.owen.id})
        self.assertEqual(body, {"ok": False, "message": "Saved, but the Calendar invite to Owen Sullivan failed. It will be retried automatically."})

    def test_queue_reorder_remove(self):
        item = action_fixture("add to queue")
        body = self.ok("POST", f"shoots/{self.shoot2.id}/queue", {**item["request"], "videographerId": self.owen.id})
        self.assertEqual(body, item["response"])
        first = Invite.objects.get(shoot=self.shoot2, videographer=self.owen)
        self.assertEqual((first.queue_wait_hours, first.google_event_id), (12, ""))
        self.assertTrue(Shoot.objects.get(id=self.shoot2.id).queue_enabled)
        self.ok("POST", f"shoots/{self.shoot2.id}/queue", {"videographerId": self.caleb.id})
        second = Invite.objects.get(shoot=self.shoot2, videographer=self.caleb)
        self.assertEqual(second.queue_wait_hours, 24)

        self.assertError(self.call("POST", f"shoots/{self.shoot2.id}/queue", {"videographerId": self.inactive.id, "waitHours": 6}),
                         404, action_fixture("add to queue error: inactive videographer (404)")["response"]["error"])
        self.assertError(self.call("POST", f"shoots/{self.shoot2.id}/queue", {"videographerId": self.owen.id}),
                         400, "That videographer is already in this shoot's invite history or queue.")
        self.assertError(self.call("POST", f"shoots/{self.shoot2.id}/queue", {"videographerId": self.avery.id, "waitHours": 200}),
                         400, "Queue wait time must be between 1 and 168 hours.")

        body = self.ok("POST", f"shoots/{self.shoot2.id}/reorder",
                       {"inviteIds": [second.id, first.id], "waitHours": {str(first.id): 8}})
        self.assertEqual(body, action_fixture("reorder queue")["response"])
        first.refresh_from_db(); second.refresh_from_db()
        self.assertEqual((second.rank, first.rank, first.queue_wait_hours), (0, 1, 8))
        self.assertError(self.call("POST", f"shoots/{self.shoot2.id}/reorder", {"inviteIds": [first.id]}),
                         400, "Queued invite list does not match the shoot's reorderable invites.")
        self.assertError(self.call("POST", f"shoots/{self.shoot2.id}/reorder", {"inviteIds": "x"}),
                         400, "Invite order contained an invalid row.")

        self.assertEqual(self.ok("POST", f"invites/{second.id}/remove", {}), action_fixture("remove from queue")["response"])
        first.refresh_from_db()
        self.assertEqual(first.rank, 0)
        self.assertTrue(Shoot.objects.get(id=self.shoot2.id).queue_enabled)
        self.ok("POST", f"invites/{first.id}/remove", {})
        self.assertFalse(Shoot.objects.get(id=self.shoot2.id).queue_enabled)

    def test_remove_refuses_sent_invites(self):
        self.assertError(self.call("POST", f"invites/{self.live.id}/remove", {}), 400,
                         "Only queued people who were never sent the invite can be removed.")
        self.assertError(self.call("POST", "invites/999999/remove", {}), 404, "Invite not found.")

    def test_test_helpers(self):
        Shoot.objects.filter(id=self.shoot1.id).update(queue_enabled=False)  # deadline only tells the owner
        with patch.object(FakeCalendarClient, "get_attendee_status", return_value="needsAction"):
            self.assertEqual(self.ok("POST", f"invites/{self.live.id}/escalate", {}), action_fixture("test: run deadline check")["response"])
        self.assertTrue(ScheduleEvent.objects.filter(shoot=self.shoot1, kind="booking_needed", message__contains="booking deadline").exists())
        self.assertEqual(self.ok("POST", f"invites/{self.live.id}/accept", {}), action_fixture("test: mark accepted")["response"])
        shoot = Shoot.objects.get(id=self.shoot1.id)
        self.assertEqual((shoot.status, shoot.confirmed_videographer_id), ("confirmed", self.avery.id))
        self.assertTrue(ScheduleEvent.objects.filter(shoot=shoot, kind="confirmed", message="Confirmed with Avery Collins.").exists())
        self.assertIsNotNone(ScheduleEvent.objects.get(id=self.attention.id).resolved_at)
        self.assertError(self.call("POST", f"invites/{self.live.id}/accept", {}), 409,
                         action_fixture("test: mark accepted error (not pending)")["response"]["error"])
        self.assertError(self.call("POST", f"invites/{self.queued.id}/escalate", {}), 409, "Only a live pending invite can be escalated.")
        with override_settings(GOOGLE_OAUTH_REFRESH_TOKEN="live-token"):
            self.assertError(self.call("POST", f"invites/{self.live.id}/accept", {}), 403,
                             "Test accept helper is disabled while live writes are on.")
            self.assertError(self.call("POST", f"invites/{self.live.id}/escalate", {}), 403,
                             "Test deadline helper is disabled while live writes are on.")


class RosterAndSettingsTests(StudioApiTestCase):
    def test_videographer_crud(self):
        item = action_fixture("add videographer")
        body = self.ok("POST", "videographers", item["request"])
        self.assertShape(item["response"], body)
        vid = Videographer.objects.get(id=body["videographer"]["id"])
        self.assertEqual((vid.rating, vid.lat, body["videographer"]["serviceStates"]), (4.2, 39.9259, ["NJ", "PA"]))

        edit = action_fixture("edit videographer")
        body = self.ok("PATCH", f"videographers/{vid.id}", edit["request"])
        self.assertShape(edit["response"], body)
        self.assertEqual((body["videographer"]["rating"], body["videographer"]["active"], body["videographer"]["serviceStates"]),
                         (4.4, False, ["NJ"]))
        self.assertEqual(self.ok("DELETE", f"videographers/{vid.id}"), {"ok": True})
        self.assertFalse(Videographer.objects.filter(id=vid.id).exists())

    def test_videographer_validation_and_geocode(self):
        base = {"name": "A", "email": "a@example.com", "state": "NJ", "rating": 4}
        for patch_body, message in (
            ({"name": ""}, "Add their name."),
            ({"email": "nope"}, "Add a valid email."),
            ({"state": "XX"}, "Add their 2-letter home state (e.g. NJ)."),
            ({"rating": 6}, "Rating must be between 0 and 5."),
            ({"serviceStates": ["NJ", "ZZ"]}, "Unknown state in “Serves”."),
            ({"phone": "call me"}, "Phone looks wrong (use +1 555 010 0000)."),
            ({"lat": "north"}, "lat must be a number."),
        ):
            with self.subTest(message=message):
                self.assertError(self.call("POST", "videographers", {**base, **patch_body}), 400, message)
        with patch("scheduler.geocode.geocode_with_fallback", return_value=((40.1, -74.9), "Camden, NJ")) as geo:
            body = self.ok("POST", "videographers", {**base, "city": "Camden", "geocode": True})
        geo.assert_called_once_with(["Camden, NJ"])
        self.assertEqual((body["videographer"]["lat"], body["videographer"]["lng"]), (40.1, -74.9))
        self.assertEqual(self.call("PATCH", "videographers/999999", {"rating": 1}).status_code, 404)

    def test_deleting_videographer_reopens_confirmed_shoots(self):
        self.ok("DELETE", f"videographers/{self.owen.id}")
        shoot = Shoot.objects.get(id=self.shoot3.id)
        self.assertEqual((shoot.status, shoot.confirmed_videographer_id), ("pending", None))
        self.assertFalse(Invite.objects.filter(id=self.accepted.id).exists())

    def test_editor_crud_and_rank_clash(self):
        item = action_fixture("add editor")
        body = self.ok("POST", "editors", item["request"])
        self.assertEqual(set(body["editor"]), set(item["response"]["editor"]))
        self.assertShape(item["response"], body)
        editor = Editor.objects.get(id=body["editor"]["id"])
        self.assertEqual((editor.clickup_user_id, editor.max_active_jobs, body["editor"]["clickupUserId"]), (81234599, 3, "81234599"))
        self.assertEqual(list(editor.video_type_ranks.values_list("video_type", "rank")), [("Hype", 3)])

        edit = action_fixture("edit editor")
        body = self.ok("PATCH", f"editors/{editor.id}", edit["request"])
        self.assertShape(edit["response"], body)
        self.assertEqual(sorted(editor.video_type_ranks.values_list("video_type", "rank")), [("Highlight", 3), ("Hype", 3)])

        clash = self.call("PATCH", f"editors/{editor.id}", {"ranks": [{"videoType": "Hype", "rank": 1}]})
        self.assertError(clash, 409, "Jamie Foster is already #1 for Hype.")
        self.assertEqual(editor.video_type_ranks.count(), 2)  # unchanged
        self.assertError(self.call("POST", "editors", {"name": "B", "ranks": [{"videoType": "Vlog", "rank": 1}]}), 400, "Unknown video type.")
        self.assertError(self.call("POST", "editors", {"name": "B", "ranks": [{"videoType": "Hype", "rank": 0}]}), 400, "Rank must be 1 or more.")
        self.assertError(self.call("POST", "editors", {"name": "B", "ranks": [{"videoType": "Hype", "rank": 4}, {"videoType": "Hype", "rank": 5}]}),
                         400, "Each video type can only be ranked once per editor.")
        self.assertError(self.call("POST", "editors", {"name": "B", "clickupUserId": "abc"}), 400, "ClickUp user ID is a number.")
        self.assertError(self.call("POST", "editors", {"name": "B", "maxActiveJobs": 101}), 400, "Max active jobs must be 0–100.")
        self.assertError(self.call("POST", "editors", {"name": ""}), 400, "Add their name.")

        self.assertEqual(self.ok("DELETE", f"editors/{editor.id}"), {"ok": True})
        self.assertFalse(Editor.objects.filter(id=editor.id).exists())

    def test_edit_job_actions(self):
        assign = action_fixture("edit job: assign")
        body = self.ok("PATCH", f"edit-jobs/{self.job_unassigned.id}", {"action": "assign", "editorId": self.jamie.id})
        self.assertShape(assign["response"], body)
        self.assertEqual(body["message"], "Edit job reassigned.")
        job = EditJob.objects.get(id=self.job_unassigned.id)
        self.assertEqual((job.assigned_editor_id, job.status), (self.jamie.id, "created"))
        self.assertTrue(job.clickup_task_id.startswith("fake-clickup-"))
        self.assertTrue(job.selection_reason.endswith("Reassigned to Jamie Foster in Studio."))

        body = self.ok("PATCH", f"edit-jobs/{self.job_failed.id}", {"action": "retry_clickup"})
        self.assertShape(action_fixture("edit job: retry clickup")["response"], body)
        self.assertEqual((body["ok"], body["message"]), (True, "ClickUp task created."))
        self.assertError(self.call("PATCH", f"edit-jobs/{self.job_failed.id}", {"action": "retry_clickup"}), 400,
                         "This job already has a ClickUp task.")

        body = self.ok("PATCH", f"edit-jobs/{self.job_open.id}", {"action": "cancel"})
        self.assertShape(action_fixture("edit job: cancel")["response"], body)
        self.assertEqual(body["job"]["status"], "cancelled")
        body = self.ok("PATCH", f"edit-jobs/{self.job_open.id}", {"action": "reopen"})
        self.assertEqual((body["job"]["status"], body["message"]), ("updated", "Edit job reopened."))

        self.assertError(self.call("PATCH", f"edit-jobs/{self.job_open.id}", {"action": "fly"}), 400, "Unknown action.")
        self.assertError(self.call("PATCH", f"edit-jobs/{self.job_open.id}", {"action": "assign"}), 404, "Choose an editor.")
        self.assertError(self.call("PATCH", "edit-jobs/999999", {"action": "cancel"}), 404, "Edit job not found.")

    def test_retry_clickup_failure_message(self):
        class Failing:
            def create_edit_task(self, job):
                raise RuntimeError("ClickUp create task failed (500)")
        with patch("scheduler.editing.get_clickup_client", return_value=Failing()):
            body = self.ok("PATCH", f"edit-jobs/{self.job_failed.id}", {"action": "retry_clickup"})
        self.assertEqual((body["ok"], body["message"], body["job"]["status"]),
                         (False, "ClickUp still failed. ClickUp create task failed (500)", "clickup_failed"))
        unassigned = self.call("PATCH", f"edit-jobs/{self.job_unassigned.id}", {"action": "retry_clickup"})
        self.assertError(unassigned, 400, "Assign an editor first.")

    def test_save_settings(self):
        item = action_fixture("save settings (admin)")
        body = self.ok("PATCH", "manage", item["request"])
        self.assertShape(item["response"], body)
        cfg = SchedulingSettings.get()
        self.assertEqual((cfg.score_penalty_per_minute, cfg.max_drive_minutes, cfg.same_state_only), (0.012, 170, True))
        self.assertIsNotNone(body["settings"]["updatedAt"])
        self.assertError(self.call("PATCH", "manage", {"maxDriveMinutes": 0}), 400, "maxDriveMinutes must be between 1 and 1440.")
        self.assertError(self.call("PATCH", "manage", {"scorePenaltyPerMinute": "lots"}), 400, "scorePenaltyPerMinute must be between 0 and 1.")
        self.ok("PATCH", "manage", {"sameStateOnly": False})
        self.assertFalse(SchedulingSettings.get().same_state_only)


class EventsAutomationLeadsTests(StudioApiTestCase):
    def test_dismiss_event(self):
        self.assertEqual(self.ok("POST", f"events/{self.attention.id}", {}), action_fixture("dismiss needs-attention item")["response"])
        self.assertIsNotNone(ScheduleEvent.objects.get(id=self.attention.id).resolved_at)
        self.assertEqual(self.ok("GET", "overview")["attention"], [])
        self.assertEqual(self.ok("POST", "events/999999", {}), {"ok": True})

    def test_check_replies_now_records_last_poll(self):
        self.live.expires_at = self.now - timedelta(hours=1)
        self.live.save()
        with patch.object(FakeCalendarClient, "get_attendee_status", return_value="needsAction"):
            body = self.ok("POST", "automation", {})
        self.assertShape(action_fixture("check replies now")["response"], body)
        self.assertEqual(body["poll"], {"checked": 2, "accepted": 0, "declined": 0, "escalated": 1, "retried": 0})
        state = SchedulerState.objects.get(key="poll").value
        self.assertEqual({k: state[k] for k in body["poll"]}, body["poll"])
        self.assertRegex(state["at"], r"Z$")
        self.assertEqual(self.ok("GET", "manage")["lastPoll"], state)

    def test_check_replies_now_waits_for_the_5_minute_check(self):
        from .cron import _task_lock
        with patch("scheduler.orchestrator.poll_all_pending_invites") as poll:
            with _task_lock("poll-invites"):  # the 5-minute check is running
                self.assertError(self.call("POST", "automation", {}), 409,
                                 "The scheduler is checking replies right now (it does every 5 minutes). Refresh in a minute to see what it found.")
            poll.assert_not_called()

    def test_one_send_per_shoot_at_a_time(self):
        from .cron import _task_lock
        with patch("scheduler.orchestrator.manual_send_to_videographer") as send:
            with _task_lock(f"send-shoot-{self.shoot1.id}"):   # another send for this shoot is in flight
                r = self.call("POST", f"shoots/{self.shoot1.id}/send", {"action": "send", "videographerId": self.shoot1.invites.first().videographer_id})
            self.assertEqual(r.status_code, 409, r.content)
            send.assert_not_called()

    def test_poll_counts_acceptances(self):
        with patch.object(FakeCalendarClient, "get_attendee_status", return_value="accepted"):
            body = self.ok("POST", "automation", {})
        self.assertEqual(body["poll"]["accepted"], 1)  # the live pending invite; the accepted one stays accepted
        self.assertEqual(Shoot.objects.get(id=self.shoot1.id).status, "confirmed")

    def test_retry_lead(self):
        body = self.ok("POST", f"leads/{self.lead.leadgen_id}/retry", {})
        self.assertEqual(body, action_fixture("retry facebook lead")["response"])
        self.assertError(self.call("POST", "leads/555/retry", {}), 404, "Lead not found.")
        self.assertError(self.call("POST", "leads/abc/retry", {}), 404, "Lead not found.")
        with patch("scheduler.facebook_leads.fetch_lead", return_value={"field_data": []}), \
                patch("scheduler.facebook_leads._sync_to_pipedrive", return_value={"status": "synced"}):
            self.assertEqual(self.ok("POST", f"leads/{self.lead.leadgen_id}/retry", {}), {"ok": True, "message": "Lead synced."})


class EquivalenceTests(StudioApiTestCase):
    """The Studio API and the Django form make the same change."""

    def snapshot(self):
        def stamp(value):
            return "set" if value else value

        return {
            "shoots": [
                (s.id, s.status, s.confirmed_videographer_id, s.notes, s.queue_enabled)
                for s in Shoot.objects.order_by("id")
            ],
            "invites": [
                (i.shoot_id, i.videographer_id, i.rank, round(i.score, 6), i.status, "event" if i.google_event_id else "",
                 i.calendar_error, stamp(i.responded_at), i.queue_wait_hours, stamp(i.deadline_notified_at))
                for i in Invite.objects.order_by("shoot_id", "rank", "videographer_id")
            ],
            "events": [(e.shoot_id, e.kind, e.message, stamp(e.resolved_at)) for e in ScheduleEvent.objects.order_by("id")],
        }

    def run_and_rollback(self, fn):
        class Rollback(Exception):
            pass
        result = {}
        try:
            with transaction.atomic():
                fn()
                result.update(self.snapshot())
                raise Rollback
        except Rollback:
            pass
        return result

    def test_manual_send_api_equals_django_form(self):
        def via_api():
            self.ok("POST", f"shoots/{self.shoot1.id}/send", {
                "action": "send", "videographerId": self.owen.id, "descriptionType": "full_game",
                "for": "Jr Flyers", "teamInfo": "White jerseys", "rink": "Rink 2", "requirements": "Full game",
                "requests": "Warmups",
            })

        def via_form():
            response = self.client.post(f"/shoots/{self.shoot1.id}/manual-send/", {
                "action": "send", "videographer_id": self.owen.id, "shoot_description_type": "full_game",
                "full_game_for": "Jr Flyers", "full_game_team_info": "White jerseys", "full_game_rink": "Rink 2",
                "full_game_requirements": "Full game", "full_game_requests": "Warmups",
            })
            self.assertEqual(response.status_code, 302)

        before = self.snapshot()
        api_state = self.run_and_rollback(via_api)
        self.assertEqual(self.snapshot(), before)
        form_state = self.run_and_rollback(via_form)
        self.assertNotEqual(api_state, before)
        self.assertEqual(api_state, form_state)

    def test_queue_add_api_equals_django_form(self):
        api_state = self.run_and_rollback(lambda: self.ok(
            "POST", f"shoots/{self.shoot2.id}/queue", {"videographerId": self.owen.id, "waitHours": 6}))
        form_state = self.run_and_rollback(lambda: self.client.post(
            f"/shoots/{self.shoot2.id}/queue/add/", {"videographer_id": self.owen.id, "wait_hours": "6"}))
        self.assertEqual(api_state, form_state)


class DjangoSideTests(StudioApiTestCase):
    def test_dashboard_shows_needs_attention_and_dismiss(self):
        response = self.client.get("/")
        self.assertContains(response, "Needs attention")
        self.assertContains(response, "Marcus Bell declined the shoot.")
        self.client.post(f"/events/{self.attention.id}/resolve/")
        self.assertIsNotNone(ScheduleEvent.objects.get(id=self.attention.id).resolved_at)
        self.assertNotContains(self.client.get("/"), "Needs attention")

    def test_booking_needed_records_event_and_keeps_email(self):
        from . import notify
        with patch("scheduler.notify.send_email", return_value=True) as send, \
                override_settings(NOTIFY_EMAIL="owner@example.com"):
            notify.booking_needed(self.shoot2, "Needs a hand.")
        send.assert_called_once()
        self.assertTrue(ScheduleEvent.objects.filter(shoot=self.shoot2, kind="booking_needed", message="Needs a hand.").exists())

    def test_footage_feed_ids_filter(self):
        with patch.dict(os.environ, {"FOOTAGE_FEED_SECRET": "feed"}):
            auth = {"HTTP_AUTHORIZATION": "Bearer feed"}
            body = self.client.get(f"/api/footage/shoots/?ids={self.shoot2.id},{self.shoot4.id}", **auth).json()
            self.assertEqual({s["id"] for s in body["shoots"]}, {self.shoot2.id, self.shoot4.id})
            full = self.client.get("/api/footage/shoots/", **auth).json()
            self.assertEqual(set(full["shoots"][0]), set(body["shoots"][0]))
            self.assertEqual(self.client.get("/api/footage/shoots/?ids=1,x", **auth).status_code, 400)
            many = ",".join(str(n) for n in range(1, 102))
            self.assertEqual(self.client.get(f"/api/footage/shoots/?ids={many}", **auth).status_code, 400)

    def test_dumpdata_loaddata_round_trip(self):
        counts = {model: model.objects.count() for model in (
            Shoot, Invite, Videographer, VideographerServiceState, Editor, EditorVideoTypeRank, EditJob,
            FacebookLead, ShootReminder, ScheduleEvent, SchedulerState, SchedulingSettings, GameOpportunitySnapshot)}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "scheduler.json")
            call_command("dumpdata", "scheduler", output=path, verbosity=0)
            for model in (Invite, ShootReminder, ScheduleEvent, Shoot, EditorVideoTypeRank, EditJob, Editor,
                          VideographerServiceState, Videographer, FacebookLead, SchedulerState, SchedulingSettings,
                          GameOpportunitySnapshot):
                model.objects.all().delete()
            call_command("loaddata", path, verbosity=0)
        self.assertEqual({model: model.objects.count() for model in counts}, counts)
        # dumpdata keeps milliseconds (the API's precision too).
        at = self.attention.at
        self.assertEqual(ScheduleEvent.objects.get(id=self.attention.id).at, at.replace(microsecond=at.microsecond // 1000 * 1000))
