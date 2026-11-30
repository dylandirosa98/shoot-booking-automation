"""
Copy this app's whole database to a new, empty database and prove the copy is identical.

Used to move off Railway: the source is the current DATABASE_URL (Railway Postgres), the target a
fresh SQLite file that then becomes the Cloudflare database. The same command copies back to a new
Postgres for a rollback.

    DATABASE_URL=<railway postgres url> python manage.py copy_database --target sqlite:////tmp/scheduler.sqlite3

Steps: dump the source (full-precision JSON) -> migrate + flush the empty target -> loaddata -> compare a
fingerprint (row count + SHA-256 of every row) of every copied table on both sides. Any difference
fails the command. The source is only read.

Not copied: Django's content types and permissions (the target's migrate recreates them; foreign keys
to them are written by natural key) and APScheduler's job store/history (`django_apscheduler`), which
only the Railway in-process scheduler uses. Pass --include-job-store to copy those too.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import datetime

from django.apps import apps
from django.core import serializers
from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder

ALWAYS_EXCLUDED = ["contenttypes", "auth.permission"]
JOB_STORE = "django_apscheduler"


def copied_models(include_job_store: bool):
    """Every concrete model whose rows the copy carries, in a stable order."""
    excluded_apps = {"contenttypes"} | (set() if include_job_store else {JOB_STORE})
    out = []
    for model in apps.get_models():
        meta = model._meta
        if meta.proxy or not meta.managed or meta.app_label in excluded_apps:
            continue
        if meta.label_lower == "auth.permission":
            continue
        out.append(model)
    return sorted(out, key=lambda m: m._meta.label_lower)


class ExactJSONEncoder(DjangoJSONEncoder):
    """DjangoJSONEncoder rounds times to milliseconds (so does `dumpdata`); keep microseconds."""

    def default(self, o):
        if isinstance(o, (datetime.datetime, datetime.time)):
            return o.isoformat()
        return super().default(o)


def write_dump(path: Path, include_job_store: bool, using: str = "default") -> int:
    """Write every copied row as a loaddata-compatible JSON fixture. Returns the row count."""
    by_app: dict = {}
    for model in copied_models(include_job_store):
        by_app.setdefault(apps.get_app_config(model._meta.app_label), []).append(model)
    ordered = serializers.sort_dependencies(by_app.items(), allow_cycles=True)
    count = 0
    with open(path, "w", encoding="utf-8") as out:
        out.write("[")
        for model in ordered:
            rows = model._default_manager.using(using).order_by("pk").iterator(chunk_size=500)
            for obj in serializers.serialize("python", rows, use_natural_foreign_keys=True):
                out.write(("," if count else "") + json.dumps(obj, cls=ExactJSONEncoder, ensure_ascii=False))
                count += 1
        out.write("]")
    return count


def fingerprint(include_job_store: bool, using: str = "default") -> dict[str, list]:
    """{model label: [row count, sha256 of the rows]} for the given database alias."""
    result = {}
    for model in copied_models(include_job_store):
        digest = hashlib.sha256()
        count = 0
        rows = model._default_manager.using(using).order_by("pk").iterator(chunk_size=500)
        for obj in serializers.serialize("python", rows, use_natural_foreign_keys=True):
            digest.update(json.dumps(obj, sort_keys=True, default=str).encode())
            count += 1
        result[model._meta.label_lower] = [count, digest.hexdigest()]
    return result


class Command(BaseCommand):
    help = "Copy the whole database (DATABASE_URL) into a new empty database and verify every row."

    def add_arguments(self, parser):
        parser.add_argument("--target", help="Database URL of the new, empty target, e.g. sqlite:////tmp/new.sqlite3")
        parser.add_argument("--overwrite", action="store_true", help="Replace an existing SQLite target file.")
        parser.add_argument("--include-job-store", action="store_true",
                            help="Also copy APScheduler's jobs and run history (only useful when staying on in-process jobs).")
        parser.add_argument("--keep-dump", help="Also save the JSON dump to this path.")
        parser.add_argument("--fingerprint", action="store_true",
                            help="(internal) Print this database's fingerprint as JSON and exit.")

    def handle(self, *args, **opts):
        include_job_store = opts["include_job_store"]
        if opts["fingerprint"]:
            self.stdout.write(json.dumps(fingerprint(include_job_store)))
            return

        target = (opts.get("target") or "").strip()
        if not target:
            raise CommandError("--target is required")
        source = os.getenv("DATABASE_URL", "").strip()
        if source and source == target:
            raise CommandError("--target is the same database as DATABASE_URL")

        target_file = self._sqlite_path(target)
        if target_file is not None:
            if target_file.exists():
                if not opts["overwrite"]:
                    raise CommandError(f"{target_file} already exists (use --overwrite to replace it)")
                for suffix in ("", "-wal", "-shm"):
                    Path(f"{target_file}{suffix}").unlink(missing_ok=True)
            target_file.parent.mkdir(parents=True, exist_ok=True)

        excludes = list(ALWAYS_EXCLUDED) + ([] if include_job_store else [JOB_STORE])
        with tempfile.TemporaryDirectory(prefix="copy-database-") as tmp:
            dump = Path(tmp) / "dump.json"
            self.stdout.write(f"1/4 Reading the source database (excluding {', '.join(excludes)})...")
            write_dump(dump, include_job_store)
            if opts.get("keep_dump"):
                Path(opts["keep_dump"]).write_bytes(dump.read_bytes())
                os.chmod(opts["keep_dump"], 0o600)

            self.stdout.write("2/4 Creating the tables in the target...")
            if self._target_table_count(target):
                raise CommandError("The target already has tables; copy only into a new, empty database.")
            self._manage(target, "migrate", "--noinput", "-v", "0")
            # Data migrations (e.g. 0011's seeded editors) put rows in a new database; empty it so the
            # target ends up exactly like the source, including rows the source has since deleted.
            self._manage(target, "flush", "--noinput", "-v", "0")

            self.stdout.write("3/4 Writing the rows into the target...")
            self._manage(target, "loaddata", str(dump), "-v", "0")
            if not target.startswith("sqlite"):
                # Postgres keeps id counters separately; move them past the copied ids.
                labels = sorted({m._meta.app_label for m in copied_models(include_job_store)})
                sql = self._manage(target, "sqlsequencereset", *labels, capture=True)
                self._manage(target, "dbshell", stdin=sql)

        self.stdout.write("4/4 Comparing every row of every table...")
        expected = fingerprint(include_job_store)
        actual = json.loads(self._manage(target, "copy_database", "--fingerprint",
                                         *(["--include-job-store"] if include_job_store else []), capture=True))
        problems = [f"{label}: source {expected[label][0]} rows, target {actual.get(label, [0])[0]} rows"
                    + ("" if expected[label][0] != actual.get(label, [0])[0] else " (contents differ)")
                    for label in expected if actual.get(label) != expected[label]]
        for label, (count, _) in expected.items():
            if count:
                self.stdout.write(f"   {label:<45} {count:>7} rows  {'OK' if actual.get(label) == expected[label] else 'MISMATCH'}")
        if problems:
            raise CommandError("Copy does not match the source:\n  " + "\n  ".join(problems))
        total = sum(c for c, _ in expected.values())
        self.stdout.write(self.style.SUCCESS(f"Copied and verified {total} rows in {len(expected)} tables."))

    @staticmethod
    def _sqlite_path(url: str) -> Path | None:
        if not url.startswith("sqlite"):
            return None
        import dj_database_url
        name = dj_database_url.parse(url)["NAME"]
        if not name or name == ":memory:":
            raise CommandError("The SQLite target must be a file path, e.g. sqlite:////tmp/new.sqlite3")
        return Path(name)

    def _target_table_count(self, target: str) -> int:
        code = "from django.db import connection; print(len(connection.introspection.table_names()))"
        out = self._manage(target, "shell", "--no-imports", "-v", "0", "-c", code, capture=True)
        return int(out.strip().splitlines()[-1])

    def _manage(self, target: str, *args: str, capture: bool = False, stdin: str | None = None) -> str:
        """Run manage.py against the target database in a child process."""
        env = {**os.environ, "DATABASE_URL": target, "SCHEDULER_JOBS": "external"}
        manage = Path(__file__).resolve().parents[3] / "manage.py"
        proc = subprocess.run([sys.executable, str(manage), *args], env=env, text=True, input=stdin,
                              stdout=subprocess.PIPE if capture else None, stderr=subprocess.PIPE)
        if proc.returncode != 0:
            raise CommandError(f"manage.py {args[0]} on the target failed:\n{proc.stderr[-2000:]}")
        return proc.stdout or ""
