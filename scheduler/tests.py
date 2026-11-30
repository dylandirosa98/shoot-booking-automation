import json
from datetime import timedelta
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.utils import timezone

from .clickup_client import ClickUpTaskResult
from .drive_client import DriveFolder
from .editing import rank_editors
from .models import Editor, EditorVideoTypeRank, EditJob, Invite, SchedulingSettings, Shoot, Videographer, VideographerServiceState
from .orchestrator import _mark_accepted, _send_invite, check_and_escalate, poll_all_pending_invites
from .scoring import rank_for_shoot


def activity_payload(*, action="create", activity_id="act-1", deal_id="deal-1", type_name="Highlight Recap", subject="Test highlight edit"):
    return {
        "meta": {"action": action, "entity": "activity"},
        "data": {
            "id": activity_id,
            "deal_id": deal_id,
            "type": type_name,
            "subject": subject,
            "due_date": "2026-07-01",
            "due_time": "15:30:00",
            "duration": "01:00:00",
            "note": "<p>Fallback note</p>",
            "description": "<p>Fallback description</p>",
            "public_description": "<p>Edit description</p>",
            "done": False,
        },
    }


class EditorSelectionTests(TestCase):
    def setUp(self):
        EditJob.objects.all().delete()
        EditorVideoTypeRank.objects.all().delete()
        Editor.objects.all().delete()
        cfg = SchedulingSettings.get()
        cfg.activity_type_filter = "Shoot Booking"
        cfg.edit_activity_type_filter = "Recruiting Highlight Video,Hype Video,Highlight Recap"
        cfg.edit_subject_filter = ""
        cfg.save()

    def test_rank_editors_uses_video_type_rank_and_skips_capacity(self):
        first_choice = Editor.objects.create(name="First Choice", email="a@example.com", max_active_jobs=2)
        second_choice = Editor.objects.create(name="Second Choice", email="b@example.com", max_active_jobs=2)
        third_choice = Editor.objects.create(name="Third Choice", email="c@example.com", max_active_jobs=5)
        EditorVideoTypeRank.objects.create(editor=first_choice, video_type="Highlight", rank=1)
        EditorVideoTypeRank.objects.create(editor=second_choice, video_type="Highlight", rank=2)
        EditorVideoTypeRank.objects.create(editor=third_choice, video_type="Highlight", rank=3)
        EditorVideoTypeRank.objects.create(editor=third_choice, video_type="Hype", rank=1)
        for editor in [first_choice, second_choice]:
            for idx in range(2):
                EditJob.objects.create(
                    pipedrive_activity_id=f"existing-{editor.id}-{idx}",
                    title="Existing",
                    due_datetime=timezone.now() + timedelta(days=idx + 1),
                    assigned_editor=editor,
                    status="created",
                )

        ranked = rank_editors("Highlight")

        self.assertEqual(ranked[0].editor, third_choice)
        self.assertEqual(ranked[0].rank, 3)

    def test_edit_activity_webhook_creates_local_edit_job(self):
        editor = Editor.objects.create(name="Editor One", email="editor@example.com", max_active_jobs=5, clickup_user_id=12345)
        EditorVideoTypeRank.objects.create(editor=editor, video_type="Highlight", rank=1)

        class FakeClickUp:
            def create_edit_task(self, job):
                self.job = job
                return ClickUpTaskResult(task_id="clickup-123")

        fake_clickup = FakeClickUp()
        with patch("scheduler.editing.get_clickup_client", return_value=fake_clickup):
            response = Client().post(
                "/webhook/pipedrive/",
                data=json.dumps(activity_payload()),
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["action"], "created")
        job = EditJob.objects.get(pipedrive_activity_id="act-1")
        self.assertEqual(job.assigned_editor, editor)
        self.assertEqual(job.status, "created")
        self.assertEqual(job.duration_minutes, 60)
        self.assertEqual(job.clickup_task_id, "clickup-123")
        self.assertEqual(fake_clickup.job.due_datetime, job.due_datetime)
        self.assertEqual(fake_clickup.job.title, "Test highlight edit")
        self.assertEqual(fake_clickup.job.notes, "Edit description")
        self.assertEqual(fake_clickup.job.video_type, "Highlight")

    def test_date_only_activity_keeps_due_date_on_local_day(self):
        editor = Editor.objects.create(name="Editor One", email="editor@example.com", max_active_jobs=5, clickup_user_id=12345)
        EditorVideoTypeRank.objects.create(editor=editor, video_type="Highlight", rank=1)

        payload = activity_payload()
        payload["data"]["due_date"] = "2026-06-22"
        payload["data"]["due_time"] = None

        class FakeClickUp:
            def create_edit_task(self, job):
                self.job = job
                return ClickUpTaskResult(task_id="clickup-123")

        fake_clickup = FakeClickUp()
        with patch("scheduler.editing.get_clickup_client", return_value=fake_clickup):
            response = Client().post(
                "/webhook/pipedrive/",
                data=json.dumps(payload),
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200)
        job = EditJob.objects.get(pipedrive_activity_id="act-1")
        self.assertEqual(timezone.localtime(job.due_datetime).date().isoformat(), "2026-06-22")
        self.assertEqual(timezone.localtime(fake_clickup.job.due_datetime).date().isoformat(), "2026-06-22")

    def test_edit_activity_type_maps_video_types(self):
        cases = [
            ("Highlight Recap", "Highlight"),
            ("Hype Video", "Hype"),
            ("Recruiting Highlight Video", "Recruiting"),
        ]
        for idx, (activity_type, video_type) in enumerate(cases):
            editor = Editor.objects.create(
                name=f"Editor {idx}",
                email=f"editor{idx}@example.com",
                max_active_jobs=5,
                clickup_user_id=1000 + idx,
            )
            EditorVideoTypeRank.objects.create(editor=editor, video_type=video_type, rank=1)

            class FakeClickUp:
                def create_edit_task(self, job):
                    return ClickUpTaskResult(task_id=f"clickup-{idx}")

            with patch("scheduler.editing.get_clickup_client", return_value=FakeClickUp()):
                response = Client().post(
                    "/webhook/pipedrive/",
                    data=json.dumps(activity_payload(activity_id=f"act-{idx}", type_name=activity_type)),
                    content_type="application/json",
                )

            self.assertEqual(response.status_code, 200)
            job = EditJob.objects.get(pipedrive_activity_id=f"act-{idx}")
            self.assertEqual(job.video_type, video_type)
            self.assertEqual(job.assigned_editor, editor)

    def test_editor_dashboard_renders(self):
        Editor.objects.create(name="Editor One", email="editor@example.com", max_active_jobs=5)

        response = Client().get("/edits/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Editor Dashboard")

    def test_non_edit_email_change_does_not_cancel_shoot_on_same_deal(self):
        shoot = Shoot.objects.create(
            pipedrive_deal_id="deal-1",
            pipedrive_activity_id="shoot-1",
            title="Existing shoot",
            location="Boston, MA",
            shoot_datetime=timezone.now() + timedelta(days=10),
            status="pending",
        )

        response = Client().post(
            "/webhook/pipedrive/",
            data=json.dumps(activity_payload(action="change", activity_id="email-1", type_name="Email", subject="Normal email")),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        shoot.refresh_from_db()
        self.assertEqual(shoot.status, "pending")
        self.assertEqual(EditJob.objects.count(), 0)


class VideographerServiceStateTests(TestCase):
    def setUp(self):
        cfg = SchedulingSettings.get()
        cfg.same_state_only = True
        cfg.max_drive_minutes = 10000
        cfg.score_penalty_per_minute = 0.01
        cfg.save()

    def test_service_state_makes_home_state_videographer_eligible_without_changing_address(self):
        videographer = Videographer.objects.create(
            name="Multi State Video",
            email="multi@example.com",
            state="MA",
            city="Boston",
            address="Boston, MA",
            lat=42.3601,
            lng=-71.0589,
            rating=5.0,
            active=True,
        )
        VideographerServiceState.objects.create(videographer=videographer, state="RI")

        ranked = rank_for_shoot(41.8240, -71.4128, shoot_state="RI")

        self.assertEqual([item.videographer for item in ranked], [videographer])
        self.assertEqual(videographer.state, "MA")
        self.assertEqual(videographer.address, "Boston, MA")
        self.assertGreater(ranked[0].drive_minutes, 0)

    def test_same_state_filter_excludes_videographer_without_matching_service_state(self):
        videographer = Videographer.objects.create(
            name="Home State Only",
            email="home@example.com",
            state="MA",
            city="Boston",
            address="Boston, MA",
            lat=42.3601,
            lng=-71.0589,
            rating=5.0,
            active=True,
        )
        VideographerServiceState.objects.create(videographer=videographer, state="MA")

        ranked = rank_for_shoot(41.8240, -71.4128, shoot_state="RI")

        self.assertEqual(ranked, [])

    def test_dashboard_lists_videographer_under_each_service_state_and_empty_states(self):
        videographer = Videographer.objects.create(
            name="Multi State Video",
            email="multi@example.com",
            state="MA",
            city="Boston",
            address="Boston, MA",
            lat=42.3601,
            lng=-71.0589,
            rating=5.0,
            active=True,
        )
        VideographerServiceState.objects.create(videographer=videographer, state="MA")
        VideographerServiceState.objects.create(videographer=videographer, state="CT")

        response = Client().get("/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Multi State Video", count=2)
        self.assertContains(response, "No videographers currently serve DE.")


class VideographerEscalationTests(TestCase):
    def setUp(self):
        cfg = SchedulingSettings.get()
        cfg.escalation_hours = 24
        cfg.save()

    def _shoot_with_invites(self):
        first = Videographer.objects.create(
            name="First Video", email="first@example.com", state="MI", rating=5.0, active=True,
        )
        second = Videographer.objects.create(
            name="Second Video", email="second@example.com", state="MI", rating=4.8, active=True,
        )
        shoot = Shoot.objects.create(
            pipedrive_deal_id="deal-shoot",
            pipedrive_activity_id="shoot-activity",
            title="Test Shoot",
            location="Detroit, MI",
            shoot_datetime=timezone.now() + timedelta(days=5),
            duration_minutes=120,
            status="pending",
            queue_enabled=True,
        )
        first_invite = Invite.objects.create(
            shoot=shoot,
            videographer=first,
            rank=0,
            score=10,
            drive_miles=5,
            drive_minutes=10,
            status="pending",
            google_event_id="event-123",
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        second_invite = Invite.objects.create(
            shoot=shoot,
            videographer=second,
            rank=1,
            score=9,
            drive_miles=6,
            drive_minutes=12,
            status="pending",
            expires_at=timezone.now(),
        )
        return shoot, first_invite, second_invite

    def test_escalation_skips_invite_that_is_already_accepted(self):
        _, first_invite, second_invite = self._shoot_with_invites()
        first_invite.status = "accepted"
        first_invite.save(update_fields=["status"])

        class FakeCalendar:
            def __init__(self):
                self.status_checked = False

            def get_attendee_status(self, event_id, attendee_email):
                self.status_checked = True
                return "needsAction"

        fake_calendar = FakeCalendar()
        with patch("scheduler.orchestrator.get_client", return_value=fake_calendar):
            check_and_escalate(first_invite.id)

        first_invite.refresh_from_db()
        second_invite.refresh_from_db()
        self.assertEqual(first_invite.status, "accepted")
        self.assertEqual(second_invite.google_event_id, "")
        self.assertFalse(fake_calendar.status_checked)

    def test_shoot_detail_renders_manual_controls(self):
        shoot, _first_invite, _second_invite = self._shoot_with_invites()

        response = Client().get(f"/shoots/{shoot.id}/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Manual Send")
        self.assertContains(response, "Optional Manual Queue")

    def test_manual_send_moves_selected_invite_next_and_reuses_event(self):
        shoot, first_invite, second_invite = self._shoot_with_invites()
        third = Videographer.objects.create(
            name="Third Video", email="third@example.com", state="MI", rating=4.6, active=True,
        )
        third_invite = Invite.objects.create(
            shoot=shoot,
            videographer=third,
            rank=2,
            score=8,
            drive_miles=7,
            drive_minutes=14,
            status="pending",
            expires_at=timezone.now(),
        )

        class FakeCalendar:
            def __init__(self):
                self.replacements = []

            def replace_event_attendee(self, *, event_id, description, attendee_email):
                self.replacements.append((event_id, attendee_email))
                return event_id

        fake_calendar = FakeCalendar()
        with patch("scheduler.orchestrator.get_client", return_value=fake_calendar):
            with patch("scheduler.jobs.schedule_escalation_check"):
                response = Client().post(
                    f"/shoots/{shoot.id}/manual-send/",
                    data={"videographer_id": str(third.id)},
                )

        self.assertEqual(response.status_code, 302)
        first_invite.refresh_from_db()
        second_invite.refresh_from_db()
        third_invite.refresh_from_db()
        self.assertEqual(first_invite.status, "cancelled")
        self.assertEqual(first_invite.rank, 0)
        self.assertEqual(third_invite.status, "pending")
        self.assertEqual(third_invite.rank, 1)
        self.assertEqual(third_invite.google_event_id, "event-123")
        self.assertEqual(second_invite.rank, 2)
        self.assertEqual(fake_calendar.replacements, [("event-123", "third@example.com")])

    def test_manual_send_existing_queued_invite_does_not_duplicate_and_rewrites_chain(self):
        shoot, first_invite, second_invite = self._shoot_with_invites()
        third = Videographer.objects.create(
            name="Third Video", email="third@example.com", state="MI", rating=4.6, active=True,
        )
        fourth = Videographer.objects.create(
            name="Fourth Video", email="fourth@example.com", state="MI", rating=4.4, active=True,
        )
        third_invite = Invite.objects.create(
            shoot=shoot, videographer=third, rank=2, score=8,
            drive_miles=7, drive_minutes=14, status="pending", expires_at=timezone.now(),
        )
        fourth_invite = Invite.objects.create(
            shoot=shoot, videographer=fourth, rank=3, score=7,
            drive_miles=8, drive_minutes=16, status="pending", expires_at=timezone.now(),
        )

        class FakeCalendar:
            def __init__(self):
                self.replacements = []

            def replace_event_attendee(self, *, event_id, description, attendee_email):
                self.replacements.append((event_id, attendee_email, "Arrive 15-20 minutes" in description))
                return event_id

        fake_calendar = FakeCalendar()
        with patch("scheduler.orchestrator.get_client", return_value=fake_calendar):
            with patch("scheduler.jobs.schedule_escalation_check") as schedule_check:
                response = Client().post(
                    f"/shoots/{shoot.id}/manual-send/",
                    data={"videographer_id": str(third.id)},
                )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Invite.objects.filter(shoot=shoot).count(), 4)
        first_invite.refresh_from_db()
        second_invite.refresh_from_db()
        third_invite.refresh_from_db()
        fourth_invite.refresh_from_db()
        shoot.refresh_from_db()

        self.assertEqual(shoot.status, "pending")
        self.assertIsNone(shoot.confirmed_videographer)
        self.assertEqual(first_invite.status, "cancelled")
        self.assertIsNotNone(first_invite.responded_at)
        self.assertEqual(first_invite.google_event_id, "event-123")
        self.assertEqual(third_invite.status, "pending")
        self.assertEqual(third_invite.google_event_id, "event-123")
        self.assertGreater(third_invite.expires_at, timezone.now())
        self.assertEqual(second_invite.status, "pending")
        self.assertEqual(second_invite.google_event_id, "")
        self.assertEqual(fourth_invite.status, "pending")
        self.assertEqual(fourth_invite.google_event_id, "")
        self.assertEqual(
            list(shoot.invites.order_by("rank").values_list("videographer__email", "status", "google_event_id")),
            [
                ("first@example.com", "cancelled", "event-123"),
                ("third@example.com", "pending", "event-123"),
                ("second@example.com", "pending", ""),
                ("fourth@example.com", "pending", ""),
            ],
        )
        self.assertEqual(fake_calendar.replacements, [("event-123", "third@example.com", True)])
        schedule_check.assert_called_once_with(third_invite.id)

    def test_manual_send_existing_queued_then_decline_continues_with_original_next_person(self):
        shoot, first_invite, second_invite = self._shoot_with_invites()
        third = Videographer.objects.create(
            name="Third Video", email="third@example.com", state="MI", rating=4.6, active=True,
        )
        fourth = Videographer.objects.create(
            name="Fourth Video", email="fourth@example.com", state="MI", rating=4.4, active=True,
        )
        third_invite = Invite.objects.create(
            shoot=shoot, videographer=third, rank=2, score=8,
            drive_miles=7, drive_minutes=14, status="pending", expires_at=timezone.now(),
        )
        fourth_invite = Invite.objects.create(
            shoot=shoot, videographer=fourth, rank=3, score=7,
            drive_miles=8, drive_minutes=16, status="pending", expires_at=timezone.now(),
        )

        class FakeCalendar:
            def __init__(self):
                self.replacements = []
                self.status_checks = []

            def replace_event_attendee(self, *, event_id, description, attendee_email):
                self.replacements.append((event_id, attendee_email))
                return event_id

            def get_attendee_status(self, event_id, attendee_email):
                self.status_checks.append((event_id, attendee_email))
                return "declined"

            def cancel_event(self, event_id):
                raise AssertionError("Manual decline should move the event to the next queued videographer")

        fake_calendar = FakeCalendar()
        with patch("scheduler.orchestrator.get_client", return_value=fake_calendar):
            with patch("scheduler.jobs.schedule_escalation_check"):
                Client().post(
                    f"/shoots/{shoot.id}/manual-send/",
                    data={"videographer_id": str(third.id)},
                )
                poll_all_pending_invites()

        first_invite.refresh_from_db()
        second_invite.refresh_from_db()
        third_invite.refresh_from_db()
        fourth_invite.refresh_from_db()
        self.assertEqual(first_invite.status, "cancelled")
        self.assertEqual(third_invite.status, "declined")
        self.assertEqual(second_invite.status, "pending")
        self.assertEqual(second_invite.google_event_id, "event-123")
        self.assertEqual(fourth_invite.status, "pending")
        self.assertEqual(fourth_invite.google_event_id, "")
        self.assertEqual(
            list(shoot.invites.order_by("rank").values_list("videographer__email", "status")),
            [
                ("first@example.com", "cancelled"),
                ("third@example.com", "declined"),
                ("second@example.com", "pending"),
                ("fourth@example.com", "pending"),
            ],
        )
        self.assertEqual(fake_calendar.status_checks, [("event-123", "third@example.com")])
        self.assertEqual(
            fake_calendar.replacements,
            [("event-123", "third@example.com"), ("event-123", "second@example.com")],
        )

    def test_decline_after_manual_send_skips_the_person_who_was_replaced(self):
        # Regression: the replaced invitee was ranked twice and, being
        # "cancelled", was treated as next in the queue, so a decline sent the
        # shoot back to the person who had just been taken off it.
        shoot, first_invite, second_invite = self._shoot_with_invites()
        third = Videographer.objects.create(
            name="Third Video", email="third@example.com", state="MI", rating=4.6, active=True,
        )
        Invite.objects.create(
            shoot=shoot, videographer=third, rank=2, score=8,
            drive_miles=7, drive_minutes=14, status="pending", expires_at=timezone.now(),
        )

        class FakeCalendar:
            moved_to = []

            def replace_event_attendee(self, *, event_id, description, attendee_email):
                self.moved_to.append(attendee_email)
                return event_id

            def get_attendee_status(self, event_id, attendee_email):
                return "declined" if attendee_email == "third@example.com" else "needsAction"

        cal = FakeCalendar()
        with patch("scheduler.orchestrator.get_client", return_value=cal):
            with patch("scheduler.jobs.schedule_escalation_check"):
                Client().post(f"/shoots/{shoot.id}/manual-send/", data={"videographer_id": str(third.id), "action": "send"})
                self.assertEqual(
                    list(shoot.invites.order_by("rank").values_list("rank", "videographer__email")),
                    [(0, "first@example.com"), (1, "third@example.com"), (2, "second@example.com")],
                )
                poll_all_pending_invites()

        self.assertEqual(cal.moved_to, ["third@example.com", "second@example.com"])
        first_invite.refresh_from_db()
        self.assertEqual(first_invite.status, "cancelled")

    def test_reorder_invites_changes_only_unsent_queue(self):
        shoot, first_invite, second_invite = self._shoot_with_invites()
        third = Videographer.objects.create(
            name="Third Video", email="third@example.com", state="MI", rating=4.6, active=True,
        )
        third_invite = Invite.objects.create(
            shoot=shoot,
            videographer=third,
            rank=2,
            score=8,
            drive_miles=7,
            drive_minutes=14,
            status="pending",
            expires_at=timezone.now(),
        )

        response = Client().post(
            f"/shoots/{shoot.id}/reorder-invites/",
            data={"invite_ids": [str(third_invite.id), str(second_invite.id)]},
        )

        self.assertEqual(response.status_code, 302)
        first_invite.refresh_from_db()
        second_invite.refresh_from_db()
        third_invite.refresh_from_db()
        self.assertEqual(first_invite.rank, 0)
        self.assertEqual(third_invite.rank, 1)
        self.assertEqual(second_invite.rank, 2)
        self.assertEqual(first_invite.google_event_id, "event-123")

    def test_escalation_reuses_calendar_event_for_next_videographer(self):
        _, first_invite, second_invite = self._shoot_with_invites()

        class FakeCalendar:
            def __init__(self):
                self.replacements = []
                self.cancelled = []

            def get_attendee_status(self, event_id, attendee_email):
                return "needsAction"

            def replace_event_attendee(self, *, event_id, description, attendee_email):
                self.replacements.append((event_id, attendee_email, description))
                return event_id

            def cancel_event(self, event_id):
                self.cancelled.append(event_id)

        fake_calendar = FakeCalendar()
        with patch("scheduler.orchestrator.get_client", return_value=fake_calendar):
            with patch("scheduler.jobs.schedule_escalation_check"):
                check_and_escalate(first_invite.id)

        first_invite.refresh_from_db()
        second_invite.refresh_from_db()
        self.assertEqual(first_invite.status, "expired")
        self.assertEqual(second_invite.google_event_id, "event-123")
        self.assertEqual(fake_calendar.replacements[0][0], "event-123")
        self.assertEqual(fake_calendar.replacements[0][1], "second@example.com")
        self.assertEqual(fake_calendar.cancelled, [])

    def test_decline_poll_reuses_calendar_event_for_next_videographer(self):
        _, first_invite, second_invite = self._shoot_with_invites()

        class FakeCalendar:
            def __init__(self):
                self.replacements = []

            def get_attendee_status(self, event_id, attendee_email):
                return "declined"

            def replace_event_attendee(self, *, event_id, description, attendee_email):
                self.replacements.append((event_id, attendee_email))
                return event_id

            def cancel_event(self, event_id):
                raise AssertionError("Decline should reuse the event when another videographer is available")

        fake_calendar = FakeCalendar()
        with patch("scheduler.orchestrator.get_client", return_value=fake_calendar):
            with patch("scheduler.jobs.schedule_escalation_check"):
                poll_all_pending_invites()

        first_invite.refresh_from_db()
        second_invite.refresh_from_db()
        self.assertEqual(first_invite.status, "declined")
        self.assertEqual(second_invite.google_event_id, "event-123")
        self.assertEqual(fake_calendar.replacements, [("event-123", "second@example.com")])

    @override_settings(GOOGLE_DRIVE_CREATE_FOLDERS_ON_ACCEPT=True)
    def test_accepted_invite_creates_and_shares_drive_folder_once(self):
        shoot, first_invite, _ = self._shoot_with_invites()

        class FakeDrive:
            def __init__(self):
                self.created = []
                self.shared = []

            def create_folder(self, *, name, shoot_id):
                self.created.append((name, shoot_id))
                return DriveFolder(id="folder-123", url="https://drive.example/folder-123")

            def share_folder(self, *, folder_id, email):
                self.shared.append((folder_id, email))
                return "permission-123"

        fake_drive = FakeDrive()
        with patch("scheduler.orchestrator.get_drive_client", return_value=fake_drive):
            _mark_accepted(first_invite)
            _mark_accepted(first_invite)

        shoot.refresh_from_db()
        first_invite.refresh_from_db()
        self.assertEqual(shoot.status, "confirmed")
        self.assertEqual(shoot.google_drive_folder_id, "folder-123")
        self.assertEqual(shoot.google_drive_folder_url, "https://drive.example/folder-123")
        self.assertEqual(first_invite.google_drive_permission_id, "permission-123")
        self.assertEqual(fake_drive.created[0][1], shoot.id)
        self.assertTrue(fake_drive.created[0][0].startswith("Detroit, MI — "))
        self.assertEqual(fake_drive.shared, [("folder-123", "first@example.com")])

    def test_accepted_invite_skips_drive_folder_when_disabled(self):
        shoot, first_invite, _ = self._shoot_with_invites()

        class FakeDrive:
            def create_folder(self, *, name, shoot_id):
                raise AssertionError("Drive folder creation should be disabled")

            def share_folder(self, *, folder_id, email):
                raise AssertionError("Drive folder sharing should be disabled")

        with patch("scheduler.orchestrator.get_drive_client", return_value=FakeDrive()):
            _mark_accepted(first_invite)

        shoot.refresh_from_db()
        first_invite.refresh_from_db()
        self.assertEqual(shoot.status, "confirmed")
        self.assertEqual(shoot.confirmed_videographer, first_invite.videographer)
        self.assertEqual(shoot.google_drive_folder_id, "")
        self.assertEqual(shoot.google_drive_folder_url, "")
        self.assertEqual(first_invite.google_drive_permission_id, "")

    def test_failed_calendar_send_records_error_without_event(self):
        shoot, _first_invite, second_invite = self._shoot_with_invites()

        class FailingCalendar:
            def create_event(self, **kwargs):
                raise RuntimeError("Calendar credentials rejected")

        with patch("scheduler.orchestrator.get_client", return_value=FailingCalendar()):
            result = _send_invite(shoot, rank=second_invite.rank)

        second_invite.refresh_from_db()
        self.assertIsNone(result)
        self.assertEqual(second_invite.google_event_id, "")
        self.assertIn("Calendar credentials rejected", second_invite.calendar_error)
        self.assertIsNotNone(second_invite.calendar_last_attempt_at)

    def _started_shoot(self, *, hours_ago=10):
        shoot, first_invite, second_invite = self._shoot_with_invites()
        shoot.shoot_datetime = timezone.now() - timedelta(hours=hours_ago)
        shoot.save(update_fields=["shoot_datetime"])
        return shoot, first_invite, second_invite

    class _StatusCalendar:
        def __init__(self, status):
            self.status = status
            self.cancelled = []

        def get_attendee_status(self, event_id, attendee_email):
            return self.status

        def cancel_event(self, event_id):
            self.cancelled.append(event_id)

        def replace_event_attendee(self, **kwargs):
            raise AssertionError("A shoot that already started must not be offered to someone else")

    def test_poll_confirms_invite_accepted_after_shoot_started(self):
        shoot, first_invite, second_invite = self._started_shoot()
        fake_calendar = self._StatusCalendar("accepted")
        with patch("scheduler.orchestrator.get_client", return_value=fake_calendar):
            with patch("scheduler.jobs.schedule_escalation_check"):
                poll_all_pending_invites()

        shoot.refresh_from_db()
        first_invite.refresh_from_db()
        self.assertEqual(first_invite.status, "accepted")
        self.assertEqual(shoot.status, "confirmed")
        self.assertEqual(shoot.confirmed_videographer_id, first_invite.videographer_id)

    def test_poll_ignores_decline_after_shoot_started(self):
        shoot, first_invite, second_invite = self._started_shoot()
        fake_calendar = self._StatusCalendar("declined")
        with patch("scheduler.orchestrator.get_client", return_value=fake_calendar):
            with patch("scheduler.jobs.schedule_escalation_check"):
                poll_all_pending_invites()

        shoot.refresh_from_db()
        first_invite.refresh_from_db()
        second_invite.refresh_from_db()
        self.assertEqual(first_invite.status, "pending")
        self.assertEqual(second_invite.google_event_id, "")
        self.assertEqual(shoot.status, "pending")

    def test_poll_leaves_old_or_already_assigned_started_shoots_alone(self):
        shoot, first_invite, second_invite = self._started_shoot(hours_ago=24 * 4)
        fake_calendar = self._StatusCalendar("accepted")
        with patch("scheduler.orchestrator.get_client", return_value=fake_calendar):
            poll_all_pending_invites()
        first_invite.refresh_from_db()
        self.assertEqual(first_invite.status, "pending")

        shoot.shoot_datetime = timezone.now() - timedelta(hours=2)
        shoot.status = "confirmed"
        shoot.confirmed_videographer = second_invite.videographer
        shoot.save(update_fields=["shoot_datetime", "status", "confirmed_videographer"])
        with patch("scheduler.orchestrator.get_client", return_value=fake_calendar):
            poll_all_pending_invites()
        shoot.refresh_from_db()
        first_invite.refresh_from_db()
        self.assertEqual(first_invite.status, "pending")
        self.assertEqual(shoot.confirmed_videographer_id, second_invite.videographer_id)

    def test_poll_retries_one_unsent_calendar_invite(self):
        shoot, first_invite, second_invite = self._shoot_with_invites()
        first_invite.google_event_id = ""
        first_invite.calendar_error = "Previous Calendar failure"
        first_invite.save(update_fields=["google_event_id", "calendar_error"])

        class FakeCalendar:
            def __init__(self):
                self.created_for = []

            def create_event(self, **kwargs):
                self.created_for.append(kwargs["attendee_email"])
                return "retry-event-123"

            def get_attendee_status(self, event_id, attendee_email):
                return "needsAction"

        fake_calendar = FakeCalendar()
        with patch("scheduler.orchestrator.get_client", return_value=fake_calendar):
            with patch("scheduler.jobs.schedule_escalation_check"):
                poll_all_pending_invites()

        first_invite.refresh_from_db()
        second_invite.refresh_from_db()
        self.assertEqual(first_invite.google_event_id, "retry-event-123")
        self.assertEqual(first_invite.calendar_error, "")
        self.assertEqual(second_invite.google_event_id, "")
        self.assertEqual(fake_calendar.created_for, ["first@example.com"])

    def test_manual_send_allows_an_active_out_of_state_videographer(self):
        shoot, first_invite, _second_invite = self._shoot_with_invites()
        out_of_state = Videographer.objects.create(
            name="Out of State Video", email="outofstate@example.com", state="MA",
            city="Boston", rating=4.7, active=True,
        )

        class FakeCalendar:
            def __init__(self):
                self.replacements = []

            def replace_event_attendee(self, *, event_id, description, attendee_email):
                self.replacements.append((event_id, attendee_email, description))
                return event_id

        fake_calendar = FakeCalendar()
        with patch("scheduler.orchestrator.get_client", return_value=fake_calendar):
            with patch("scheduler.jobs.schedule_escalation_check"):
                response = Client().post(
                    f"/shoots/{shoot.id}/manual-send/",
                    data={
                        "videographer_id": str(out_of_state.id),
                        "notes": "Updated instructions for the out-of-state videographer.",
                        "action": "send",
                    },
                )

        shoot.refresh_from_db()
        first_invite.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(shoot.notes, "Updated instructions for the out-of-state videographer.")
        self.assertEqual(first_invite.status, "cancelled")
        self.assertEqual(fake_calendar.replacements[0][1], "outofstate@example.com")

    def test_manual_send_can_save_notes_without_sending(self):
        shoot, first_invite, _second_invite = self._shoot_with_invites()

        response = Client().post(
            f"/shoots/{shoot.id}/manual-send/",
            data={"notes": "Bring a second camera body.", "action": "save_notes"},
        )

        shoot.refresh_from_db()
        first_invite.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(shoot.notes, "Bring a second camera body.")
        self.assertEqual(first_invite.status, "pending")
        self.assertEqual(first_invite.google_event_id, "event-123")

    def test_manual_send_can_reoffer_to_a_videographer_who_declined(self):
        shoot, first_invite, second_invite = self._shoot_with_invites()
        first_invite.status = "declined"
        first_invite.responded_at = timezone.now()
        first_invite.save(update_fields=["status", "responded_at"])
        second_invite.google_event_id = "event-456"
        second_invite.save(update_fields=["google_event_id"])

        class FakeCalendar:
            def replace_event_attendee(self, *, event_id, description, attendee_email):
                self.replacement = (event_id, attendee_email)
                return event_id

        fake_calendar = FakeCalendar()
        with patch("scheduler.orchestrator.get_client", return_value=fake_calendar):
            with patch("scheduler.jobs.schedule_escalation_check"):
                response = Client().post(
                    f"/shoots/{shoot.id}/manual-send/",
                    data={"videographer_id": str(first_invite.videographer_id), "action": "send"},
                )

        first_invite.refresh_from_db()
        second_invite.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(first_invite.status, "pending")
        self.assertIsNone(first_invite.responded_at)
        self.assertEqual(first_invite.google_event_id, "event-456")
        # Replaced by a manual send (not a decline by them) since ced9b8c.
        self.assertEqual(second_invite.status, "cancelled")
        self.assertEqual(fake_calendar.replacement, ("event-456", "first@example.com"))

    def test_structured_individual_notes_include_only_filled_fields(self):
        shoot, _first_invite, _second_invite = self._shoot_with_invites()

        response = Client().post(
            f"/shoots/{shoot.id}/manual-send/",
            data={
                "action": "save_notes",
                "shoot_description_type": "individual",
                "individual_for": "Video Person",
                "individual_location": "North Shore Ice Arena, 123 Main St",
                "individual_player_info": "",
                "individual_rink": "2",
                "individual_requirements": "Record (Player name and #) full shifts.",
                "individual_requests": "",
            },
        )

        shoot.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            shoot.notes,
            "<strong>For:</strong> Video Person\n\n"
            "<strong>Location:</strong> North Shore Ice Arena, 123 Main St\n\n"
            "<strong>Shoot type:</strong> Individual Video\n\n"
            "<strong>Rink:</strong> 2\n\n"
            "<strong>Requirements:</strong> Record (Player name and #) full shifts.",
        )
        self.assertNotIn("Player info", shoot.notes)
        self.assertNotIn("Specific requests", shoot.notes)

    def test_deadline_without_manual_queue_notifies_without_replacing_invite(self):
        shoot, first_invite, second_invite = self._shoot_with_invites()
        shoot.queue_enabled = False
        shoot.save(update_fields=["queue_enabled"])

        class FakeCalendar:
            def get_attendee_status(self, event_id, attendee_email):
                return "needsAction"

        with patch("scheduler.orchestrator.get_client", return_value=FakeCalendar()):
            with patch("scheduler.orchestrator.notify.booking_needed") as booking_needed:
                check_and_escalate(first_invite.id)

        first_invite.refresh_from_db()
        second_invite.refresh_from_db()
        self.assertEqual(first_invite.status, "pending")
        self.assertEqual(first_invite.google_event_id, "event-123")
        self.assertIsNotNone(first_invite.deadline_notified_at)
        self.assertEqual(second_invite.google_event_id, "")
        booking_needed.assert_called_once()

    def test_adding_manual_queue_member_sets_wait_time_and_does_not_send(self):
        shoot, _first_invite, _second_invite = self._shoot_with_invites()
        shoot.invites.all().delete()
        shoot.queue_enabled = False
        shoot.save(update_fields=["queue_enabled"])
        videographer = Videographer.objects.create(
            name="Queued Video", email="queued@example.com", state="MI", rating=4.6, active=True,
        )

        response = Client().post(
            f"/shoots/{shoot.id}/queue/add/",
            data={"videographer_id": str(videographer.id), "wait_hours": "12"},
        )

        invite = Invite.objects.get(shoot=shoot, videographer=videographer)
        shoot.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertTrue(shoot.queue_enabled)
        self.assertEqual(invite.queue_wait_hours, 12)
        self.assertEqual(invite.google_event_id, "")

    def test_manual_send_search_displays_all_active_videographers(self):
        shoot, _first_invite, _second_invite = self._shoot_with_invites()
        out_of_state = Videographer.objects.create(
            name="Boston Search Result", email="boston@example.com", state="MA",
            city="Boston", rating=4.7, active=True,
        )

        response = Client().get(f"/shoots/{shoot.id}/")

        self.assertContains(response, "videographer-search")
        self.assertContains(response, "Select a videographer")
        self.assertContains(response, "Boston Search Result")
        self.assertContains(response, out_of_state.email)


def facebook_leadgen_payload(*, leadgen_id="444", page_id="111", form_id="222", ad_id="333"):
    return {
        "object": "page",
        "entry": [{
            "id": page_id,
            "time": 1752105600,
            "changes": [{
                "field": "leadgen",
                "value": {
                    "leadgen_id": leadgen_id,
                    "page_id": page_id,
                    "form_id": form_id,
                    "ad_id": ad_id,
                    "adgroup_id": "555",
                    "created_time": 1752105600,
                },
            }],
        }],
    }


def facebook_graph_lead(**overrides):
    data = {
        "created_time": "2026-08-23T12:00:00+0000",
        "id": "444",
        "ad_id": "333",
        "form_id": "222",
        "field_data": [
            {"name": "full_name", "values": ["Joe Example"]},
            {"name": "email", "values": ["joe@example.com"]},
            {"name": "phone_number", "values": ["+14155552671"]},
            {"name": "what_kind_of_video", "values": ["Recruiting highlight"]},
        ],
    }
    data.update(overrides)
    return data


class FacebookLeadWebhookTests(TestCase):
    def _post_webhook(self, payload, secret="fb-secret"):
        import hashlib
        import hmac

        body = json.dumps(payload).encode()
        sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return Client().post(
            "/webhook/facebook/",
            data=body,
            content_type="application/json",
            headers={"X-Hub-Signature-256": sig},
        )

    def test_verify_handshake_returns_challenge(self):
        with override_settings(FACEBOOK_VERIFY_TOKEN="meatyhamhock"):
            response = Client().get("/webhook/facebook/", {
                "hub.mode": "subscribe",
                "hub.verify_token": "meatyhamhock",
                "hub.challenge": "1158201444",
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content.decode(), "1158201444")

    def test_verify_handshake_rejects_bad_token(self):
        with override_settings(FACEBOOK_VERIFY_TOKEN="meatyhamhock"):
            response = Client().get("/webhook/facebook/", {
                "hub.mode": "subscribe",
                "hub.verify_token": "wrong",
                "hub.challenge": "1158201444",
            })
        self.assertEqual(response.status_code, 403)

    def test_webhook_rejects_bad_signature(self):
        with override_settings(FACEBOOK_APP_SECRET="fb-secret"):
            response = Client().post(
                "/webhook/facebook/",
                data=json.dumps(facebook_leadgen_payload()),
                content_type="application/json",
                headers={"X-Hub-Signature-256": "sha256=deadbeef"},
            )
        self.assertEqual(response.status_code, 403)

    def test_webhook_creates_person_lead_and_note(self):
        from .models import FacebookLead
        from .pipedrive_client import FakePipedriveClient

        fake = FakePipedriveClient()
        with override_settings(FACEBOOK_APP_SECRET="fb-secret", FACEBOOK_PAGE_ID=""):
            with patch("scheduler.facebook_leads.fetch_lead", return_value=facebook_graph_lead()):
                with patch("scheduler.facebook_leads.get_pipedrive_client", return_value=fake):
                    response = self._post_webhook(facebook_leadgen_payload())

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["results"][0]["status"], "ok")
        record = FacebookLead.objects.get(leadgen_id="444")
        self.assertEqual(record.status, "synced")
        self.assertEqual(record.full_name, "Joe Example")
        self.assertEqual(record.email, "joe@example.com")
        self.assertEqual(len(fake.persons), 1)
        self.assertEqual(fake.persons[0]["email"], "joe@example.com")
        self.assertEqual(len(fake.leads), 1)
        self.assertIn("Joe Example", fake.leads[0]["title"])
        self.assertEqual(len(fake.notes), 1)
        self.assertIn("Recruiting highlight", fake.notes[0]["content"])
        self.assertIn("Full name", fake.notes[0]["content"])
        self.assertEqual(record.pipedrive_lead_id, fake.leads[0]["id"])

    def test_duplicate_leadgen_id_does_not_create_second_pipedrive_lead(self):
        from .pipedrive_client import FakePipedriveClient

        fake = FakePipedriveClient()
        with override_settings(FACEBOOK_APP_SECRET="fb-secret"):
            with patch("scheduler.facebook_leads.fetch_lead", return_value=facebook_graph_lead()):
                with patch("scheduler.facebook_leads.get_pipedrive_client", return_value=fake):
                    first = self._post_webhook(facebook_leadgen_payload())
                    second = self._post_webhook(facebook_leadgen_payload())

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["results"][0]["status"], "skipped")
        self.assertEqual(len(fake.leads), 1)
        from .models import FacebookLead
        self.assertEqual(FacebookLead.objects.count(), 1)

    def test_existing_person_is_reused(self):
        from .facebook_leads import ingest_facebook_lead
        from .pipedrive_client import FakePipedriveClient

        fake = FakePipedriveClient()
        existing_id = fake.create_person("Joe Example", email="joe@example.com", phone="+14155552671")
        with patch("scheduler.facebook_leads.get_pipedrive_client", return_value=fake):
            result = ingest_facebook_lead(
                leadgen_id="999",
                details=facebook_graph_lead(),
            )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["pipedrive_person_id"], str(existing_id))
        self.assertEqual(len(fake.persons), 1)

    def test_wrong_page_is_ignored(self):
        from .models import FacebookLead

        with override_settings(FACEBOOK_APP_SECRET="fb-secret", FACEBOOK_PAGE_ID="111"):
            response = self._post_webhook(facebook_leadgen_payload(page_id="999"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"], [])
        self.assertEqual(FacebookLead.objects.count(), 0)

    def test_graph_failure_returns_500_so_meta_retries(self):
        from .facebook_client import FacebookLeadFetchError
        from .models import FacebookLead

        with override_settings(FACEBOOK_APP_SECRET="fb-secret"):
            with patch("scheduler.facebook_leads.fetch_lead", side_effect=FacebookLeadFetchError("nope")):
                response = self._post_webhook(facebook_leadgen_payload())
        self.assertEqual(response.status_code, 500)
        record = FacebookLead.objects.get(leadgen_id="444")
        self.assertEqual(record.status, "failed")


class GameOpportunitiesTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model

        self.opportunity_user = get_user_model().objects.create_user(
            username="opportunity-reviewer", is_staff=True,
        )
        self.client.force_login(self.opportunity_user)
        self.sample_report = {
            "generated_at": "2026-10-15 10:00 AM EDT",
            "generated_iso": "2099-10-15T14:00:00+00:00",
            "sites": [
                {"name": "AYHL", "url": "https://atlantichockey.org/ayhl.php"},
                {"name": "GameSheet", "url": "https://www.gamesheetinc.com/"},
                {"name": "AHF", "url": "https://atlantichockeyfederation.com/"},
                {"name": "THF", "url": "https://www.tier1hockeyfederation.com/"},
                {"name": "FedHockey (EHF)", "url": "https://fedhockey.com/"},
            ],
            "summary": {
                "shoot_days": 1,
                "upcoming_shoots": 1,
                "total_games": 2,
                "unique_teams": 4,
                "direct_matches": 1,
                "maybe_matches": 1,
                "crm_records_scanned": 500,
            },
            "days": [
                {
                    "date": "2026-10-17",
                    "date_label": "Saturday, Oct 17, 2026",
                    "rinks": ["Red Bank Armory"],
                    "shoots": [
                        {
                            "activity_id": "17660",
                            "date": "2026-10-17",
                            "time": "11:45 AM",
                            "sort_time": "11:45",
                            "title": "Shoot Booking",
                            "client_name": "Scott Jackson",
                            "client_note": "Mid Fairfield 2012",
                            "location": "The Red Bank Armory Ice Complex, Red Bank, NJ",
                            "rink": "Red Bank Armory",
                            "deal_id": "",
                            "person_id": "2279",
                            "crm_url": "https://example.pipedrive.com/person/2279",
                        }
                    ],
                    "games": [
                        {
                            "date": "2026-10-17",
                            "time": "11:45 AM",
                            "sort_time": "11:45",
                            "away": "Mid Fairfield 14U",
                            "home": "Red Bank Generals 14U",
                            "division": "14U",
                            "rink": "Red Bank Armory",
                            "published_venue": "Red Bank Armory",
                            "site": "THF",
                            "source_url": "https://www.tier1hockeyfederation.com/schedule/?game=1",
                        }
                    ],
                    "teams": [
                        {
                            "name": "Red Bank Generals 14U",
                            "raw_name": "Red Bank Generals 14U",
                            "division": "14U",
                            "rink": "Red Bank Armory",
                            "site": "THF",
                            "club": "Red Bank Generals",
                            "direct_matches_count": 1,
                            "maybe_matches_count": 1,
                            "games": [
                                {
                                    "time": "11:45 AM",
                                    "opponent": "Mid Fairfield 14U",
                                    "rink": "Red Bank Armory",
                                    "published_venue": "Red Bank Armory",
                                    "site": "THF",
                                    "source_url": "https://www.tier1hockeyfederation.com/schedule/?game=1",
                                }
                            ],
                        }
                    ],
                    "direct_matches": [
                        {
                            "match_type": "direct",
                            "reason": "Matches Red Bank Generals + age group (14U)",
                            "club": "Red Bank Generals",
                            "team": "Red Bank Generals 14U",
                            "division": "14U",
                            "rink": "Red Bank Armory",
                            "games": [
                                {
                                    "time": "11:45 AM",
                                    "opponent": "Mid Fairfield 14U",
                                    "rink": "Red Bank Armory",
                                    "published_venue": "Red Bank Armory",
                                    "site": "THF",
                                    "source_url": "https://www.tier1hockeyfederation.com/schedule/?game=1",
                                }
                            ],
                            "crm_kind": "deal",
                            "crm_id": "101",
                            "crm_title": "Zach Rozell",
                            "crm_person": "Zach Rozell",
                            "crm_status": "open",
                            "crm_url": "https://example.pipedrive.com/deal/101",
                            "evidence": "Coaches red bank generals 14aa during the regular season",
                            "our_shoots": [
                                {
                                    "time": "11:45 AM",
                                    "title": "Shoot Booking",
                                    "client_name": "Scott Jackson",
                                    "rink": "Red Bank Armory",
                                    "crm_url": "https://example.pipedrive.com/person/2279",
                                }
                            ],
                        }
                    ],
                    "maybe_matches": [
                        {
                            "match_type": "maybe",
                            "reason": "Club match (Red Bank Generals) — age/level not specified in CRM",
                            "club": "Red Bank Generals",
                            "team": "Red Bank Generals 14U",
                            "division": "14U",
                            "rink": "Red Bank Armory",
                            "games": [],
                            "crm_kind": "deal",
                            "crm_id": "102",
                            "crm_title": "Generals Inquiry",
                            "crm_person": "Alex Smith",
                            "crm_status": "lost",
                            "crm_url": "https://example.pipedrive.com/deal/102",
                            "evidence": "Interested in Red Bank Generals team package",
                            "our_shoots": [],
                        }
                    ],
                }
            ],
        }

    def test_opportunities_requires_staff_login(self):
        self.client.logout()
        response = self.client.get("/opportunities/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login/", response.url)

    def test_unconfigured_sync_rejects_uploads(self):
        with override_settings(PIPEDRIVE_WEBHOOK_SECRET=""):
            with patch.dict("os.environ", {"OPPORTUNITIES_SYNC_SECRET": ""}):
                with patch("scheduler.game_opportunities.save_report_locally"):
                    response = self.client.post(
                        "/api/opportunities/sync/", data=json.dumps(self.sample_report),
                        content_type="application/json",
                    )
        self.assertEqual(response.status_code, 403)

    def test_snapshot_storage_failure_is_not_reported_as_success(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from django.db import DatabaseError
        from .game_opportunities import save_report_locally

        with TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            path.write_text('{"previous": true}')
            with patch("scheduler.game_opportunities.DATA_FILE", path):
                with patch("scheduler.models.GameOpportunitySnapshot.objects.update_or_create", side_effect=DatabaseError("unavailable")):
                    with self.assertRaises(DatabaseError):
                        save_report_locally(self.sample_report)
            self.assertEqual(path.read_text(), '{"previous": true}')

    def test_snapshot_display_name_accepts_string_timestamp(self):
        from .models import GameOpportunitySnapshot

        snapshot = GameOpportunitySnapshot(generated_at="2026-10-18 8:33 PM EDT")
        self.assertIn("2026-10-18", str(snapshot))

    def test_opportunities_page_renders_days_games_teams_and_crm_matches(self):
        from .models import GameOpportunitySnapshot

        GameOpportunitySnapshot.objects.create(
            generated_at=self.sample_report["generated_at"],
            payload=self.sample_report,
        )
        response = self.client.get("/opportunities/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Game Opportunities")
        self.assertContains(response, "Saturday, Oct 17, 2026")
        self.assertContains(response, "Red Bank Armory")
        self.assertContains(response, "Mid Fairfield 14U")
        self.assertContains(response, "Red Bank Generals 14U")
        self.assertContains(response, "Zach Rozell")
        self.assertContains(response, "Generals Inquiry")

        # Filter to open deals only
        open_resp = self.client.get("/opportunities/", {"filter": "open_deals"})
        self.assertEqual(open_resp.status_code, 200)
        self.assertContains(open_resp, "Zach Rozell")
        self.assertNotContains(open_resp, "Generals Inquiry")

    def test_sync_endpoint_saves_snapshot_and_checks_secret(self):
        from pathlib import Path
        from .models import GameOpportunitySnapshot

        with override_settings(PIPEDRIVE_WEBHOOK_SECRET="sync-secret"), patch.dict("os.environ", {"OPPORTUNITIES_SYNC_SECRET": "sync-secret"}):
            forbidden = self.client.post(
                "/api/opportunities/sync/",
                data=json.dumps(self.sample_report),
                content_type="application/json",
            )
            self.assertEqual(forbidden.status_code, 403)

            with patch("scheduler.game_opportunities.DATA_FILE", Path("/tmp/opencode/test_game_opp.json")):
                ok = self.client.post(
                    "/api/opportunities/sync/",
                    data=json.dumps(self.sample_report),
                    content_type="application/json",
                    HTTP_X_SYNC_SECRET="sync-secret",
                )
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(GameOpportunitySnapshot.objects.count(), 1)

    def test_rink_and_age_helpers(self):
        from .game_opportunities import canonical_rink, extract_ages, resolve_club_rule

        self.assertEqual(
            canonical_rink("Bridgewater Sports Arena, Frontier Road, Bridgewater, NJ, USA"),
            "Bridgewater Sports Arena (NJ)",
        )
        self.assertEqual(
            canonical_rink("RSG Arenas at Bridgewater Red Rink", "THF"),
            "Bridgewater Sports Arena (NJ)",
        )
        self.assertIsNone(canonical_rink("Bridgewater Ice Arena East Rink", "FedHockey (EHF)"))
        self.assertIn("14u", extract_ages("Hollydell Hurricanes 14UAA"))
        self.assertIn("12u", extract_ages("NJ Rockets 2014 AAA Major"))
        self.assertEqual(resolve_club_rule("Rocket Hockey Clubs 14GRY")[0], "New Jersey Rockets")
