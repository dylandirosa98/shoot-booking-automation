"""
One-shot bootstrap for fresh deployments (Railway etc.).

Runs on every deploy via the Procfile `release` phase. All operations are
idempotent — safe to run repeatedly.

Steps:
1. Seed videographer roster (only adds new, updates existing).
2. Ensure an admin superuser exists for /admin login.
   Reads creds from env (with sensible defaults):
       BOOTSTRAP_ADMIN_USERNAME (default: info@puckpromedia.com)
       BOOTSTRAP_ADMIN_EMAIL    (default: info@puckpromedia.com)
       BOOTSTRAP_ADMIN_PASSWORD (no default: without it the account is created with no usable
                                 password; set one with `manage.py changepassword <username>`)
"""
import os
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Idempotent first-time bootstrap for a fresh deployment"

    def handle(self, *args, **opts):
        from scheduler.models import Videographer

        # Seed videographers ONLY if the table is empty. After first deploy,
        # the admin is the source of truth and we never touch existing rows.
        if Videographer.objects.count() == 0:
            self.stdout.write("Videographer table is empty — running one-time seed...")
            call_command("seed_videographers")
        else:
            self.stdout.write(f"Videographers already exist ({Videographer.objects.count()}), "
                              "skipping seed (admin edits are preserved).")

        # Fill in client names on upcoming shoots booked before that field existed.
        try:
            call_command("backfill_client_names")
        except Exception as exc:  # noqa: BLE001 — never block a deploy on this
            self.stdout.write(f"Client name backfill skipped: {type(exc).__name__}")

        # 2. Ensure superuser exists
        username = os.getenv("BOOTSTRAP_ADMIN_USERNAME", "info@puckpromedia.com")
        email    = os.getenv("BOOTSTRAP_ADMIN_EMAIL",    "info@puckpromedia.com")
        password = os.getenv("BOOTSTRAP_ADMIN_PASSWORD", "")

        u, created = User.objects.get_or_create(
            username=username,
            defaults={"email": email, "is_staff": True, "is_superuser": True, "is_active": True},
        )
        if created:
            if password:
                u.set_password(password)
            else:
                # No built-in default password: set one with changepassword.
                u.set_unusable_password()
                self.stdout.write(f"No BOOTSTRAP_ADMIN_PASSWORD: run `manage.py changepassword {username}` to sign in.")
            u.save()
            self.stdout.write(self.style.SUCCESS(f"Created superuser: {username}"))
        else:
            self.stdout.write(f"Superuser {username} already exists, skipping")

        self.stdout.write(self.style.SUCCESS("Bootstrap complete."))
