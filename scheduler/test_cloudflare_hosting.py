"""Tests for running on Cloudflare: timed-job endpoint, health check, login switch, SQLite settings,
the no-default-password bootstrap, and the Postgres -> SQLite copy command."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from scheduler import cron
from scheduler.models import Invite, Shoot, Videographer

ROOT = Path(__file__).resolve().parents[1]
SECRET = "test-cron-secret"


def _run_manage(*args, env=None, check=True):
    full_env = {**os.environ, "SCHEDULER_JOBS": "external", **(env or {})}
    proc = subprocess.run([sys.executable, str(ROOT / "manage.py"), *args], cwd=ROOT, env=full_env,
                          capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"manage.py {' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}")
    return proc


def _settings_in_child(env: dict, expr: str):
    """Evaluate `expr` against config.settings imported fresh with `env`."""
    code = f"import json, config.settings as s; print(json.dumps({expr}, default=str))"
    clean = {k: v for k, v in os.environ.items()
             if k not in {"DATABASE_URL", "PUBLIC_HOSTS", "RAILWAY_PUBLIC_DOMAIN", "BEHIND_HTTPS_PROXY", "REQUIRE_LOGIN"}}
    proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env={**clean, **env},
                          capture_output=True, text=True, check=True)
    return json.loads(proc.stdout)


@override_settings(CRON_SECRET=SECRET, SCHEDULER_JOBS="external")
class InternalCronTests(TestCase):
    def setUp(self):
        self.client = Client()
        self._dir = tempfile.TemporaryDirectory()
        self._env = patch.dict(os.environ, {"CRON_LOCK_DIR": self._dir.name})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self._dir.cleanup()

    def post(self, task, secret=SECRET, wait=True):
        headers = {"HTTP_X_CRON_SECRET": secret} if secret is not None else {}
        return self.client.post(f"/internal/cron/{task}/" + ("?wait=1" if wait else ""), **headers)

    def test_refuses_without_or_with_wrong_secret(self):
        with patch.dict(cron.TASKS, {"poll-invites": lambda: self.fail("must not run")}):
            self.assertEqual(self.post("poll-invites", secret=None).status_code, 403)
            self.assertEqual(self.post("poll-invites", secret="nope").status_code, 403)

    @override_settings(CRON_SECRET="")
    def test_fails_closed_when_no_secret_configured(self):
        with patch.dict(cron.TASKS, {"poll-invites": lambda: self.fail("must not run")}):
            self.assertEqual(self.post("poll-invites", secret="").status_code, 403)

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get("/internal/cron/poll-invites/", HTTP_X_CRON_SECRET=SECRET).status_code, 405)

    def test_unknown_task(self):
        self.assertEqual(self.post("drop-tables").status_code, 404)

    def test_poll_invites_runs_the_existing_poller(self):
        with patch("scheduler.orchestrator.poll_all_pending_invites") as poll:
            response = self.post("poll-invites")
        self.assertEqual(response.status_code, 200)
        poll.assert_called_once_with()
        body = response.json()
        self.assertEqual(body["task"], "poll-invites")
        self.assertEqual(body["result"], {"status": "ok"})

    def test_poll_escalates_invites_past_their_deadline(self):
        """The per-invite APScheduler date job is gone; the poll must cover overdue invites."""
        vid = Videographer.objects.create(name="V", email="v@example.com", phone="+15555550100",
                                          city="Philadelphia", state="PA", rating=5)
        shoot = Shoot.objects.create(pipedrive_activity_id="1", location="Rink, Philadelphia, PA",
                                     shoot_datetime=timezone.now() + timedelta(days=3), status="pending")
        invite = Invite.objects.create(shoot=shoot, videographer=vid, rank=1, score=4.0, status="pending",
                                       google_event_id="evt-1", expires_at=timezone.now() - timedelta(minutes=1))

        class FakeCalendar:
            def get_attendee_status(self, event_id, email):
                return "needsAction"

        with patch("scheduler.orchestrator.get_client", return_value=FakeCalendar()), \
             patch("scheduler.orchestrator.check_and_escalate") as escalate:
            self.assertEqual(self.post("poll-invites").status_code, 200)
        escalate.assert_called_once_with(invite.id)

    def test_reminders_report_disabled_until_switched_on(self):
        response = self.post("shoot-reminders")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["result"], {"status": "disabled"})

    def test_a_failing_task_returns_500_without_details(self):
        def boom():
            raise RuntimeError("token=abc123 leaked?")
        with patch.dict(cron.TASKS, {"poll-invites": boom}):
            response = self.post("poll-invites")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"task": "poll-invites", "status": "error", "error": "RuntimeError"})
        self.assertNotIn(b"abc123", response.content)

    def test_overlapping_tick_is_skipped(self):
        started, release = threading.Event(), threading.Event()

        def slow():
            started.set()
            release.wait(5)
            return {"status": "ok"}

        with patch.dict(cron.TASKS, {"poll-invites": slow}):
            worker = threading.Thread(target=cron.run_task, args=("poll-invites",))
            worker.start()
            self.assertTrue(started.wait(5))
            response = self.post("poll-invites")
            background = self.post("poll-invites", wait=False)
            release.set()
            worker.join(5)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["status"], "busy")
        self.assertEqual(background.status_code, 409)

    def test_default_is_start_in_background_and_answer_at_once(self):
        started, release = threading.Event(), threading.Event()

        def slow():
            started.set()
            release.wait(5)
            return {"status": "ok"}

        with patch.dict(cron.TASKS, {"poll-invites": slow}), patch.object(cron, "_execute", wraps=cron._execute):
            response = self.post("poll-invites", wait=False)
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json(), {"task": "poll-invites", "status": "started"})
            self.assertTrue(started.wait(5))          # running in the background...
            self.assertEqual(self.post("poll-invites", wait=False).status_code, 409)  # ...holding the lock
            release.set()
            for _ in range(50):                        # finishes and records its run
                if cron.last_runs().get("poll-invites"):
                    break
                threading.Event().wait(0.1)
        run = cron.last_runs()["poll-invites"]
        self.assertEqual(run["status"], "ok")
        # the lock is free again
        with patch.dict(cron.TASKS, {"poll-invites": lambda: {"status": "ok"}}):
            self.assertEqual(self.post("poll-invites").status_code, 200)

    def test_background_failure_is_recorded_and_frees_the_lock(self):
        done = threading.Event()

        def boom():
            done.set()
            raise RuntimeError("Calendar down")

        with patch.dict(cron.TASKS, {"poll-invites": boom}):
            thread = cron.start_task("poll-invites")
            thread.join(5)
        self.assertTrue(done.is_set())
        self.assertEqual(cron.last_runs()["poll-invites"]["status"], "error")
        with patch.dict(cron.TASKS, {"poll-invites": lambda: {"status": "ok"}}):
            self.assertEqual(self.post("poll-invites").status_code, 200)
        self.assertEqual(cron.last_runs()["poll-invites"]["status"], "ok")

    def test_healthz_shows_last_runs(self):
        with patch.dict(cron.TASKS, {"shoot-reminders": lambda: {"status": "disabled"}}):
            self.post("shoot-reminders")
        body = Client().get("/healthz").json()
        self.assertEqual(body["cron"]["shoot-reminders"]["status"], "ok")
        self.assertIn("finished", body["cron"]["shoot-reminders"])


class HealthTests(TestCase):
    def test_healthz(self):
        response = Client().get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])


class ExternalJobsTests(TestCase):
    @override_settings(SCHEDULER_JOBS="external")
    def test_no_escalation_job_is_scheduled(self):
        from scheduler import jobs
        with patch.object(jobs, "get_scheduler") as get_scheduler:
            jobs.schedule_escalation_check(12345)  # would raise DoesNotExist if it looked the invite up
        get_scheduler.assert_not_called()

    @override_settings(SCHEDULER_JOBS="external")
    def test_app_does_not_start_apscheduler(self):
        from django.apps import apps as django_apps
        with patch("scheduler.jobs.start") as start, patch.object(sys, "argv", ["gunicorn"]):
            django_apps.get_app_config("scheduler").ready()
        start.assert_not_called()

    def test_copy_commands_never_start_apscheduler_in_process_mode(self):
        from django.apps import apps as django_apps
        for argv in (["manage.py", "copy_database"], ["manage.py", "dumpdata"], ["manage.py", "changepassword"]):
            with patch("scheduler.jobs.start") as start, patch.object(sys, "argv", argv):
                django_apps.get_app_config("scheduler").ready()
            start.assert_not_called()


LOGIN_MIDDLEWARE = "django.contrib.auth.middleware.LoginRequiredMiddleware"


def _with_login_required():
    from django.conf import settings
    middleware = list(settings.MIDDLEWARE)
    if LOGIN_MIDDLEWARE not in middleware:
        middleware.insert(middleware.index("django.contrib.auth.middleware.AuthenticationMiddleware") + 1,
                          LOGIN_MIDDLEWARE)
    return override_settings(MIDDLEWARE=middleware)


class RequireLoginTests(TestCase):
    def test_pages_redirect_to_admin_login(self):
        with _with_login_required():
            for path in ("/", "/shoots/", "/edits/"):
                response = Client().get(path)
                self.assertEqual(response.status_code, 302, path)
                self.assertTrue(response["Location"].startswith("/admin/login/?next="), response["Location"])
            response = Client().post("/shoots/1/manual-send/")
            self.assertEqual(response.status_code, 302)

    def test_signed_in_staff_see_pages(self):
        user = User.objects.create_user("jack", password="pw-for-tests-only", is_staff=True)
        client = Client()
        client.force_login(user)
        with _with_login_required(), patch("scheduler.views._retry_missing_client_names"):
            self.assertEqual(client.get("/").status_code, 200)

    @override_settings(CRON_SECRET=SECRET, PIPEDRIVE_WEBHOOK_SECRET="pd-secret")
    def test_machine_endpoints_keep_their_own_auth_not_the_login(self):
        with _with_login_required(), patch.dict(os.environ, {"FOOTAGE_FEED_SECRET": "feed", "OPPORTUNITIES_SYNC_SECRET": "sync"}):
            client = Client()
            self.assertEqual(client.get("/healthz").status_code, 200)
            self.assertEqual(client.get("/admin/login/").status_code, 200)
            # Wrong/missing secrets reach the view (401/403), proving the login redirect is not in the way.
            self.assertEqual(client.get("/api/footage/shoots/").status_code, 401)
            self.assertEqual(client.get("/api/footage/shoots/", HTTP_AUTHORIZATION="Bearer feed").status_code, 200)
            self.assertEqual(client.get("/api/footage/recommendations/").status_code, 401)
            self.assertEqual(client.post("/api/footage/shoots/1/assign/").status_code, 401)
            self.assertEqual(client.post("/webhook/pipedrive/", data="{}", content_type="application/json").status_code, 403)
            self.assertEqual(client.get("/webhook/facebook/").status_code, 403)
            self.assertEqual(client.post("/api/opportunities/sync/").status_code, 403)
            self.assertEqual(client.post("/api/shoots/client-names/sync/").status_code, 403)
            self.assertEqual(client.post("/internal/cron/poll-invites/").status_code, 403)


class SettingsTests(SimpleTestCase):
    def test_public_hosts_are_allowed_and_csrf_trusted(self):
        got = _settings_in_child({"PUBLIC_HOSTS": "scheduler.puckpromedia.com, x.workers.dev", "ALLOWED_HOSTS": "localhost"},
                                 "[s.ALLOWED_HOSTS, s.CSRF_TRUSTED_ORIGINS]")
        self.assertEqual(got[0], ["localhost", "scheduler.puckpromedia.com", "x.workers.dev"])
        self.assertEqual(got[1], ["https://scheduler.puckpromedia.com", "https://x.workers.dev"])

    def test_railway_domain_still_trusted(self):
        got = _settings_in_child({"RAILWAY_PUBLIC_DOMAIN": "web-x.up.railway.app"}, "s.CSRF_TRUSTED_ORIGINS")
        self.assertEqual(got, ["https://web-x.up.railway.app"])

    def test_https_proxy_switch(self):
        self.assertEqual(_settings_in_child({}, "hasattr(s, 'SECURE_PROXY_SSL_HEADER')"), False)
        got = _settings_in_child({"BEHIND_HTTPS_PROXY": "true"},
                                 "[s.SECURE_PROXY_SSL_HEADER, s.SESSION_COOKIE_SECURE, s.CSRF_COOKIE_SECURE]")
        self.assertEqual(got, [["HTTP_X_FORWARDED_PROTO", "https"], True, True])

    def test_login_switch_adds_middleware_only_when_on(self):
        self.assertNotIn(LOGIN_MIDDLEWARE, _settings_in_child({}, "s.MIDDLEWARE"))
        self.assertIn(LOGIN_MIDDLEWARE, _settings_in_child({"REQUIRE_LOGIN": "true"}, "s.MIDDLEWARE"))

    def test_sqlite_database_url_gets_wal_and_immediate_transactions(self):
        opts = _settings_in_child({"DATABASE_URL": "sqlite:////data/db.sqlite3"}, "s.DATABASES['default']")
        self.assertEqual(opts["NAME"], "/data/db.sqlite3")
        self.assertIn("journal_mode=WAL", opts["OPTIONS"]["init_command"])
        self.assertEqual(opts["OPTIONS"]["transaction_mode"], "IMMEDIATE")

    def test_postgres_url_is_untouched(self):
        opts = _settings_in_child({"DATABASE_URL": "postgres://u:p@h:5432/d"}, "s.DATABASES['default']")
        self.assertNotIn("init_command", opts.get("OPTIONS", {}))


class BootstrapTests(TestCase):
    def test_no_password_env_means_no_usable_password(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("BOOTSTRAP_ADMIN_")}
        with patch.dict(os.environ, env, clear=True), patch("scheduler.management.commands.bootstrap_prod.call_command"):
            call_command("bootstrap_prod", stdout=open(os.devnull, "w"))
        user = User.objects.get(username="info@puckpromedia.com")
        self.assertTrue(user.is_superuser)
        self.assertFalse(user.has_usable_password())

    def test_existing_admin_is_left_alone(self):
        User.objects.create_superuser("info@puckpromedia.com", "info@puckpromedia.com", "kept-password-123")
        with patch("scheduler.management.commands.bootstrap_prod.call_command"):
            call_command("bootstrap_prod", stdout=open(os.devnull, "w"))
        self.assertTrue(User.objects.get(username="info@puckpromedia.com").check_password("kept-password-123"))


class CopyDatabaseTests(SimpleTestCase):
    """Real child processes and real SQLite files (Postgres is covered by the Docker check script)."""

    SEED = """
from django.contrib.auth.models import User
from django.utils import timezone
from datetime import timedelta
from scheduler.models import Videographer, Shoot, Invite
u = User.objects.create_superuser('info@puckpromedia.com', 'info@puckpromedia.com', 'x-long-test-pw')
v = Videographer.objects.create(name='Ana Ü', email='a@example.com', phone='+15555550101', city='Philadelphia', state='PA', rating=4.5)
for i in range(30):
    s = Shoot.objects.create(pipedrive_activity_id=str(1000 + i), location='Rink %d, Philadelphia, PA' % i,
                             shoot_datetime=timezone.now() + timedelta(days=i), status='pending', notes='línea\\n%d' % i)
    Invite.objects.create(shoot=s, videographer=v, rank=1, score=4.0, status='pending', google_event_id='e%d' % i,
                          expires_at=timezone.now() + timedelta(hours=24))
Shoot.objects.filter(pipedrive_activity_id='1003').delete()
"""

    def test_copy_is_complete_and_verified(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = f"sqlite:///{tmp}/source.sqlite3"
            target = f"sqlite:///{tmp}/target.sqlite3"
            _run_manage("migrate", "--noinput", "-v", "0", env={"DATABASE_URL": source})
            _run_manage("shell", "-c", self.SEED, env={"DATABASE_URL": source})

            out = _run_manage("copy_database", "--target", target, env={"DATABASE_URL": source}).stdout
            self.assertIn("Copied and verified", out)
            self.assertIn("scheduler.shoot", out)

            db = sqlite3.connect(f"{tmp}/target.sqlite3")
            self.assertEqual(db.execute("select count(*) from scheduler_shoot").fetchone()[0], 29)
            self.assertEqual(db.execute("select count(*) from scheduler_invite").fetchone()[0], 29)
            # ids survive (a deleted row leaves a gap) and new rows continue after the highest id
            ids = [r[0] for r in db.execute("select id from scheduler_shoot order by id")]
            self.assertNotIn(4, ids)
            self.assertEqual(db.execute("select journal_mode from pragma_journal_mode").fetchone()[0], "wal")
            db.close()
            _run_manage("shell", "-c", "from scheduler.models import Shoot; from django.utils import timezone; "
                        "s = Shoot.objects.create(pipedrive_activity_id='new', location='x', shoot_datetime=timezone.now()); "
                        "assert s.id == 31, s.id", env={"DATABASE_URL": target})
            # the admin login carries over with its password
            _run_manage("shell", "-c", "from django.contrib.auth.models import User; "
                        "assert User.objects.get(username='info@puckpromedia.com').check_password('x-long-test-pw')",
                        env={"DATABASE_URL": target})

    def test_refuses_existing_target_and_detects_a_bad_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = f"sqlite:///{tmp}/source.sqlite3"
            target = f"sqlite:///{tmp}/target.sqlite3"
            _run_manage("migrate", "--noinput", "-v", "0", env={"DATABASE_URL": source})
            _run_manage("shell", "-c", self.SEED, env={"DATABASE_URL": source})
            _run_manage("copy_database", "--target", target, env={"DATABASE_URL": source})

            again = _run_manage("copy_database", "--target", target, env={"DATABASE_URL": source}, check=False)
            self.assertNotEqual(again.returncode, 0)
            self.assertIn("already exists", again.stderr)

            # Fingerprints differ when a single field differs.
            db = sqlite3.connect(f"{tmp}/target.sqlite3")
            db.execute("update scheduler_shoot set notes = 'changed' where pipedrive_activity_id = '1010'")
            db.commit()
            db.close()
            fp_source = json.loads(_run_manage("copy_database", "--fingerprint", env={"DATABASE_URL": source}).stdout)
            fp_target = json.loads(_run_manage("copy_database", "--fingerprint", env={"DATABASE_URL": target}).stdout)
            self.assertEqual(fp_source["scheduler.shoot"][0], fp_target["scheduler.shoot"][0])
            self.assertNotEqual(fp_source["scheduler.shoot"][1], fp_target["scheduler.shoot"][1])
            self.assertEqual(fp_source["scheduler.invite"], fp_target["scheduler.invite"])


class ShootsListSpeedTests(TestCase):
    """The All shoots page must not make queries per row (it was ~2 per shoot: 1,269 for 693 shoots)."""

    def test_same_rows_with_a_fixed_number_of_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        user = User.objects.create_user("jack", password="pw-for-tests-only", is_staff=True)
        people = [Videographer.objects.create(name=f"V{i}", email=f"v{i}@example.com", state="PA", rating=4) for i in range(3)]
        for n in range(30):
            shoot = Shoot.objects.create(pipedrive_activity_id=str(500 + n), location="Rink, Philadelphia, PA",
                                         shoot_datetime=timezone.now() + timedelta(days=n - 10),
                                         status="confirmed" if n % 3 == 0 else "pending",
                                         confirmed_videographer=people[0] if n % 3 == 0 else None)
            Invite.objects.create(shoot=shoot, videographer=people[1], rank=0, score=4, google_event_id="e1",
                                  status="declined", expires_at=timezone.now())
            Invite.objects.create(shoot=shoot, videographer=people[2], rank=1, score=3, google_event_id="e2" if n % 2 else "",
                                  expires_at=timezone.now())
        client = Client()
        client.force_login(user)
        with CaptureQueriesContext(connection) as queries:
            response = client.get("/shoots/")
        self.assertEqual(response.status_code, 200)
        self.assertLess(len(queries), 25)
        rows = {s.pipedrive_activity_id: s for s in response.context["shoots"]}
        self.assertEqual(len(rows), 30)
        # current invitee = the highest-ranked invite that was actually sent (has a Calendar event)
        self.assertEqual(rows["501"].current_invitee.videographer.name, "V2")   # odd: rank 1 was sent
        self.assertEqual(rows["502"].current_invitee.videographer.name, "V1")   # even: only rank 0 was sent
        self.assertEqual([i.videographer.name for i in rows["501"].prior_invitees], ["V1"])
        self.assertContains(response, "V0")  # confirmed videographer shown


class FacebookWebhookTests(TestCase):
    @override_settings(FACEBOOK_APP_SECRET="", DEBUG=False)
    def test_unsigned_posts_are_refused_when_no_app_secret_is_set(self):
        self.assertEqual(Client().post("/webhook/facebook/", data="{}", content_type="application/json").status_code, 403)

    @override_settings(FACEBOOK_APP_SECRET="fb-secret")
    def test_wrong_signature_is_refused(self):
        response = Client().post("/webhook/facebook/", data="{}", content_type="application/json",
                                 HTTP_X_HUB_SIGNATURE_256="sha256=" + "0" * 64)
        self.assertEqual(response.status_code, 403)
