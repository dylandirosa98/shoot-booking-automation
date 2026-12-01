"""
Django settings for videographer-scheduling-automation.

Environment-driven: all secrets / per-env config come from .env (local)
or Railway env vars (production). See .env.example for the full list.
"""
from pathlib import Path
import os
import dj_database_url
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


# --- Core ---
SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-change-me")
DEBUG = os.getenv("DEBUG", "True").lower() == "true"
ALLOWED_HOSTS = [h.strip() for h in os.getenv("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h.strip()]

CSRF_TRUSTED_ORIGINS: list[str] = []

# Railway sets RAILWAY_PUBLIC_DOMAIN automatically — trust it.
RAILWAY_DOMAIN = os.getenv("RAILWAY_PUBLIC_DOMAIN")
if RAILWAY_DOMAIN:
    ALLOWED_HOSTS.append(RAILWAY_DOMAIN)
    CSRF_TRUSTED_ORIGINS.append(f"https://{RAILWAY_DOMAIN}")

# Anywhere else (Cloudflare): the public host names, comma-separated, e.g.
# PUBLIC_HOSTS=scheduler.puckpromedia.com,puckpro-scheduler.<account>.workers.dev
PUBLIC_HOSTS = [h.strip() for h in os.getenv("PUBLIC_HOSTS", "").split(",") if h.strip()]
for _host in PUBLIC_HOSTS:
    ALLOWED_HOSTS.append(_host)
    CSRF_TRUSTED_ORIGINS.append(f"https://{_host}")

# Behind an HTTPS proxy that always sets X-Forwarded-Proto (the Cloudflare Worker does, and the
# container is reachable only through it): treat those requests as HTTPS and keep cookies HTTPS-only.
BEHIND_HTTPS_PROXY = os.getenv("BEHIND_HTTPS_PROXY", "false").lower() == "true"
if BEHIND_HTTPS_PROXY:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

# Require a signed-in staff login for every page except the webhooks, machine APIs and health check
# (those are marked @login_not_required and keep their own secrets). Off by default so Railway is unchanged.
REQUIRE_LOGIN = os.getenv("REQUIRE_LOGIN", "false").lower() == "true"


# --- Apps ---
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django_apscheduler",
    "scheduler",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    *(["django.contrib.auth.middleware.LoginRequiredMiddleware"] if REQUIRE_LOGIN else []),
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"


# --- Database ---
# Local: SQLite by default. Production: Postgres via DATABASE_URL on Railway.
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if DATABASE_URL:
    DATABASES = {"default": dj_database_url.parse(DATABASE_URL, conn_max_age=600)}
    if DATABASES["default"]["ENGINE"] == "django.db.backends.sqlite3":
        # A SQLite file as the production database (Cloudflare: one container, the file continuously
        # copied to R2 by Litestream). WAL lets page reads run while a job writes; IMMEDIATE takes the
        # write lock up front instead of failing mid-transaction; Litestream needs WAL.
        DATABASES["default"].setdefault("OPTIONS", {}).update({
            "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON;",
            "transaction_mode": "IMMEDIATE",
            "timeout": 20,
        })
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }


# --- Auth ---
LOGIN_URL = "/admin/login/"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]


# --- i18n / time ---
LANGUAGE_CODE = "en-us"
TIME_ZONE = "America/New_York"
USE_I18N = True
USE_TZ = True


# --- Static files ---
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"


DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# --- App-specific config (read from env) ---
GOOGLE_OAUTH_CLIENT_ID = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "")
GOOGLE_OAUTH_CLIENT_SECRET = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "")
GOOGLE_OAUTH_REFRESH_TOKEN = os.getenv("GOOGLE_OAUTH_REFRESH_TOKEN", "")
GOOGLE_CALENDAR_OWNER_EMAIL = os.getenv("GOOGLE_CALENDAR_OWNER_EMAIL", "")
# Optional destination folder. Leave blank to create shoot folders in My Drive.
GOOGLE_DRIVE_PARENT_FOLDER_ID = os.getenv("GOOGLE_DRIVE_PARENT_FOLDER_ID", "")
# Auto-create/share a Drive folder when a videographer accepts a shoot.
# Currently off. Set GOOGLE_DRIVE_CREATE_FOLDERS_ON_ACCEPT=true to turn it back on.
GOOGLE_DRIVE_CREATE_FOLDERS_ON_ACCEPT = os.getenv(
    "GOOGLE_DRIVE_CREATE_FOLDERS_ON_ACCEPT", "false"
).lower() == "true"

# The PuckPro video site (e.g. https://video.puckpromedia.com), for when footage moves off Google Drive.
# Blank (the default) = today's process, nothing changes. Once set, each shoot's calendar invite and its
# 48h reminder include "<site>/shoot/<shoot id>": the videographer signs in and lands on that shoot's
# upload page. (Leave GOOGLE_DRIVE_CREATE_FOLDERS_ON_ACCEPT off at the same time.)
FOOTAGE_SITE_URL = os.getenv("FOOTAGE_SITE_URL", "").strip().rstrip("/")

PIPEDRIVE_WEBHOOK_SECRET = os.getenv("PIPEDRIVE_WEBHOOK_SECRET", "")
PIPEDRIVE_API_TOKEN = os.getenv("PIPEDRIVE_API_TOKEN", "")
PIPEDRIVE_COMPANY_DOMAIN = os.getenv("PIPEDRIVE_COMPANY_DOMAIN", "")
PIPEDRIVE_LEAD_OWNER_ID = os.getenv("PIPEDRIVE_LEAD_OWNER_ID", "")
PIPEDRIVE_FACEBOOK_LABEL_ID = os.getenv("PIPEDRIVE_FACEBOOK_LABEL_ID", "")

FACEBOOK_VERIFY_TOKEN = os.getenv("FACEBOOK_VERIFY_TOKEN", "")
FACEBOOK_APP_SECRET = os.getenv("FACEBOOK_APP_SECRET", "")
FACEBOOK_PAGE_ACCESS_TOKEN = os.getenv("FACEBOOK_PAGE_ACCESS_TOKEN", "")
FACEBOOK_PAGE_ID = os.getenv("FACEBOOK_PAGE_ID", "")
FACEBOOK_GRAPH_API_VERSION = os.getenv("FACEBOOK_GRAPH_API_VERSION", "v22.0")

CLICKUP_API_TOKEN = os.getenv("CLICKUP_API_TOKEN", "")

ESCALATION_HOURS = int(os.getenv("ESCALATION_HOURS", "24"))
SCORE_PENALTY_PER_MINUTE = float(os.getenv("SCORE_PENALTY_PER_MINUTE", "0.01"))
MAX_DRIVE_MINUTES = int(os.getenv("MAX_DRIVE_MINUTES", "180"))

NOTIFY_EMAIL = os.getenv("NOTIFY_EMAIL", "")

# Reminders are installed separately from permission to send live messages.
# Do not reuse the sales automation's BlueBubbles credentials: this is Jack's Mac.
SHOOT_REMINDERS_ENABLED = os.getenv("SHOOT_REMINDERS_ENABLED", "false").lower() == "true"
SHOOT_REMINDERS_SEND_ENABLED = os.getenv("SHOOT_REMINDERS_SEND_ENABLED", "false").lower() == "true"
SHOOT_REMINDERS_PIPEDRIVE_API_TOKEN = os.getenv("SHOOT_REMINDERS_PIPEDRIVE_API_TOKEN", "")
SHOOT_REMINDERS_BLUEBUBBLES_URL = os.getenv("SHOOT_REMINDERS_BLUEBUBBLES_URL", "")
SHOOT_REMINDERS_BLUEBUBBLES_PASSWORD = os.getenv("SHOOT_REMINDERS_BLUEBUBBLES_PASSWORD", "")
SHOOT_REMINDERS_EXPECTED_SENDER_NUMBER = os.getenv("SHOOT_REMINDERS_EXPECTED_SENDER_NUMBER", "")
SHOOT_REMINDERS_VERIFIED_SENDER_NUMBER = os.getenv("SHOOT_REMINDERS_VERIFIED_SENDER_NUMBER", "")
SHOOT_REMINDERS_SENDER_VERIFIED = os.getenv("SHOOT_REMINDERS_SENDER_VERIFIED", "false").lower() == "true"


# PuckPro Studio → Schedule calls the private JSON API under /api/studio/v1/ with
# "Authorization: Bearer <STUDIO_API_SECRET>". Unset = the API answers 503 (switched off).
STUDIO_API_SECRET = os.getenv("STUDIO_API_SECRET", "").strip()


# --- Timed jobs ---
# "in-process" (default, Railway): APScheduler runs inside the web process (poll every 5 min + a
#     one-off escalation job per invite).
# "external" (Cloudflare): no APScheduler; a timer outside the app calls POST /internal/cron/<task>/
#     with X-Cron-Secret. The 5-minute invite poll already escalates invites whose deadline has
#     passed, so the one-off escalation jobs are not needed.
SCHEDULER_JOBS = os.getenv("SCHEDULER_JOBS", "in-process").strip().lower()
CRON_SECRET = os.getenv("CRON_SECRET", "")
