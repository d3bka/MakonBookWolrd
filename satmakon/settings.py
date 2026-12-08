from pathlib import Path
import os
from urllib.parse import urlparse, parse_qs, unquote
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
dotenv_path = BASE_DIR / '.env'
load_dotenv(dotenv_path)



def env_bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def env_list(name: str, default: str = "") -> list[str]:
    value = os.getenv(name, default)
    return [item.strip() for item in value.split(",") if item.strip()]


def env_str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip() or default


SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    config_path = BASE_DIR / "satmakon" / "config.ini"
    if config_path.exists():
        with open(config_path, "r", encoding="utf-8") as file:
            SECRET_KEY = file.readline().strip()
    else:
        raise RuntimeError("SECRET_KEY env var not set and config.ini not found")


DEBUG = env_bool("DEBUG", False)

# Keep the canonical production hosts available even when an older .env is
# accidentally mounted during deployment. A stale host/origin list causes
# valid authenticated POST requests to fail before they reach the view.
_CANONICAL_ALLOWED_HOSTS = [
    "makonbook.uz",
    "www.makonbook.uz",
    "makonbook.satmakon.com",
    "makonbook-sat.ondigitalocean.app",
    "127.0.0.1",
    "localhost",
]
ALLOWED_HOSTS = list(dict.fromkeys(
    env_list("ALLOWED_HOSTS") + _CANONICAL_ALLOWED_HOSTS
))

_CANONICAL_CSRF_ORIGINS = [
    "https://makonbook.uz",
    "https://www.makonbook.uz",
    "https://makonbook.satmakon.com",
    "https://makonbook-sat.ondigitalocean.app",
]
CSRF_TRUSTED_ORIGINS = list(dict.fromkeys(
    env_list("CSRF_TRUSTED_ORIGINS") + _CANONICAL_CSRF_ORIGINS
))
# The one hostname search engines and social-card scrapers should see. The app
# answers on several names, so sitemap.xml, robots.txt and the og: tags all
# build their absolute URLs from this rather than from the request host --
# otherwise every alias advertises itself as a separate copy of the site.
SITE_DOMAIN = env_str("SITE_DOMAIN", "makonbook.uz")
SITE_PROTOCOL = env_str("SITE_PROTOCOL", "http" if DEBUG else "https")
SITE_URL = f"{SITE_PROTOCOL}://{SITE_DOMAIN}"

# The release shown in Settings → Platform version. Bump it with every release commit.
MAKONBOOK_VERSION = "V138.1"

# MakonBook World is temporarily hidden while the next game release is prepared.
# Set MAKONBOOK_WORLD_ENABLED=1 to reopen all /world/ routes and the live sidebar link.
MAKONBOOK_WORLD_ENABLED = env_bool("MAKONBOOK_WORLD_ENABLED", False)

# V5581: anonymous guest signup is replaced by verified event registration.
MAKONBOOK_GUEST_MODE_ENABLED = env_bool("MAKONBOOK_GUEST_MODE_ENABLED", False)

# V77: classroom membership comes from Hollihop. Manual 6-digit join codes stay off
# unless re-enabled here (students cannot request a classroom, teachers cannot issue codes).
MAKONBOOK_CLASSROOM_JOIN_CODES = env_bool("MAKONBOOK_CLASSROOM_JOIN_CODES", False)
# Practice tests open to students who are not current SATMakon students: the first N of the library.
MAKONBOOK_FREE_PRACTICE_TESTS = int(env_str("MAKONBOOK_FREE_PRACTICE_TESTS", "5") or 5)


INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "django.contrib.sitemaps",
    "storages",

    "django.contrib.sites",
    "allauth",
    "allauth.account",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",

    "apps.base.apps.BaseConfig",
    "apps.sat.apps.SatConfig",
    "apps.apclasses.apps.ApClassesConfig",
    "apps.ratings.apps.RatingsConfig",
    "apps.gamification.apps.GamificationConfig",
    "apps.world.apps.WorldConfig",
    "apps.integrations.apps.IntegrationsConfig",
    "apps.content_sync.apps.ContentSyncConfig",
    "apps.sat_results.apps.SatResultsConfig",
    "apps.telegram_bot",
]


MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "apps.base.middleware.MakonErrorPageMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.base.middleware_language.UserLanguageMiddleware",
    "apps.base.middleware.TemporaryPasswordChangeMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "apps.ratings.activity_middleware.UserActivityMiddleware",
    "apps.sat.middleware.ClientSoftwareMiddleware",
    "apps.sat.middleware.RequestTimeoutMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "apps.world.middleware.WorldAvailabilityMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "apps.base.middleware.SystemHealthWatchMiddleware",
]


ROOT_URLCONF = "satmakon.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.base.context_processors.site_meta",
                "apps.base.context_processors.test_import_meta",
                "apps.base.context_processors.staff_workspace_meta",
                "apps.base.context_processors.season_meta",
                "apps.gamification.context_processors.friends_meta",
            ],
        },
    },
]

WSGI_APPLICATION = "satmakon.wsgi.application"


def database_from_url(db_url: str) -> dict:
    parsed = urlparse(db_url)
    scheme = parsed.scheme.lower()

    if scheme in ("postgres", "postgresql", "pgsql"):
        engine = "django.db.backends.postgresql"
    elif scheme in ("sqlite", "sqlite3"):
        engine = "django.db.backends.sqlite3"
    else:
        raise ValueError(f"Unsupported database scheme: {scheme}")

    if engine == "django.db.backends.sqlite3":
        db_name = parsed.path.lstrip("/") or str(BASE_DIR / "db.sqlite3")
        return {
            "ENGINE": engine,
            "NAME": db_name,
        }

    query = parse_qs(parsed.query)
    options = {}

    if "sslmode" in query:
        options["sslmode"] = query["sslmode"][0]
    elif not DEBUG:
        options["sslmode"] = os.getenv("DB_SSLMODE", "require")

    db_config = {
        "ENGINE": engine,
        "NAME": parsed.path.lstrip("/"),
        "USER": unquote(parsed.username or ""),
        "PASSWORD": unquote(parsed.password or ""),
        "HOST": parsed.hostname or "",
        "PORT": str(parsed.port or ""),
        "CONN_MAX_AGE": int(os.getenv("DB_CONN_MAX_AGE", "600")),
    }

    if options:
        db_config["OPTIONS"] = options

    return db_config


DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

if DATABASE_URL:
    DATABASES = {
        "default": database_from_url(DATABASE_URL)
    }
else:
    DB_ENGINE = os.getenv("DB_ENGINE", "django.db.backends.sqlite3")

    if DB_ENGINE == "django.db.backends.postgresql":
        db_options = {}
        db_sslmode = os.getenv("DB_SSLMODE", "").strip()
        if db_sslmode:
            db_options["sslmode"] = db_sslmode
        elif not DEBUG:
            db_options["sslmode"] = "require"

        DATABASES = {
            "default": {
                "ENGINE": os.getenv("DB_ENGINE"),
                "NAME": os.getenv("DB_NAME"),
                "USER": os.getenv("DB_USER"),
                "PASSWORD": os.getenv("DB_PASSWORD"),
                "HOST": os.getenv("DB_HOST"),
                "PORT": os.getenv("DB_PORT"),
                "CONN_MAX_AGE": 0,
                "CONN_HEALTH_CHECKS": True,
                "OPTIONS": db_options,
            }
        }
    else:
        DATABASES = {
            "default": {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": BASE_DIR / "db.sqlite3",
            }
        }


# -----------------------------------------------------------------------------
# makonbook-api's database (read only)
# -----------------------------------------------------------------------------
# Practice tests and vocabulary come from makonbook-api's own database on the
# same PostgreSQL server (apps.content_sync). Django only reads it with raw
# SELECTs; every session is read only, nothing is migrated there
# (apps.content_sync.routers), and makonbook-api never notices.
#
# MAKONBOOK_API_DATABASE_URL names it explicitly. Without it, the same server
# and login as the default database are used with the database name
# MAKONBOOK_API_DB_NAME (default makonbook_api) — on the VPS Django logs in as
# the postgres superuser, so no new role or grant is needed.
def _makonbook_api_database():
    url = os.getenv("MAKONBOOK_API_DATABASE_URL", "").strip()
    if url:
        config = database_from_url(url)
    else:
        default = DATABASES["default"]
        if default.get("ENGINE") != "django.db.backends.postgresql":
            return None
        config = {key: value for key, value in default.items() if key != "TEST"}
        config["OPTIONS"] = dict(default.get("OPTIONS") or {})
        config["NAME"] = os.getenv("MAKONBOOK_API_DB_NAME", "makonbook_api").strip() or "makonbook_api"
    if config.get("ENGINE") != "django.db.backends.postgresql":
        return None
    options = dict(config.get("OPTIONS") or {})
    options["options"] = (options.get("options", "") + " -c default_transaction_read_only=on").strip()
    config["OPTIONS"] = options
    config["CONN_MAX_AGE"] = 0
    config["TEST"] = {"MIRROR": None}
    return config


_makonbook_api_db = _makonbook_api_database() if env_bool("MAKONBOOK_API_SYNC_ENABLED", True) else None
if _makonbook_api_db:
    DATABASES["makonbook_api"] = _makonbook_api_db
DATABASE_ROUTERS = ["apps.content_sync.routers.MakonbookApiRouter"]

MAKONBOOK_API_SYNC_ENABLED = env_bool("MAKONBOOK_API_SYNC_ENABLED", True)
MAKONBOOK_API_SYNC_INTERVAL_MINUTES = max(1, int(os.getenv("MAKONBOOK_API_SYNC_INTERVAL_MINUTES", "10")))
# makonbook-api's private R2 bucket, read only: published question images
# (p/img/) and vocabulary pictures (v/img/) are copied from it into this
# site's public bucket. Use an R2 API token with Object Read on that bucket only.
MAKONBOOK_API_R2_BUCKET = env_str("MAKONBOOK_API_R2_BUCKET", "")
MAKONBOOK_API_R2_ACCESS_KEY_ID = env_str("MAKONBOOK_API_R2_ACCESS_KEY_ID", "")
MAKONBOOK_API_R2_SECRET_ACCESS_KEY = env_str("MAKONBOOK_API_R2_SECRET_ACCESS_KEY", "")
MAKONBOOK_API_R2_ENDPOINT_URL = env_str("MAKONBOOK_API_R2_ENDPOINT_URL", "") or (os.getenv("R2_ENDPOINT_URL") or "")
MAKONBOOK_API_R2_REGION = env_str("MAKONBOOK_API_R2_REGION", "auto")


AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]


LANGUAGE_CODE = "en"
# V126: the student's interface language (Settings); see apps/base/i18n.py.
LANGUAGES = [("en", "English"), ("ru", "Русский"), ("uz", "Oʻzbekcha")]
LOCALE_PATHS = [BASE_DIR / "locale"]
FORMAT_MODULE_PATH = ["satmakon.formats"]  # V127: ru/uz keep a decimal point and ISO date inputs
TIME_ZONE = "Asia/Tashkent"
USE_I18N = True
USE_TZ = True


STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

STATICFILES_DIRS = []
project_static_dir = BASE_DIR / "static"
if project_static_dir.exists():
    STATICFILES_DIRS.append(project_static_dir)


MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# V81: premium SATMakon Admissions videos (encrypted HLS) and PDF page images.
# Never inside MEDIA_ROOT (nginx serves /media publicly) and never in R2 (its r2.dev domain is public).
# Production: a private Docker volume mounted at /premium; nginx reads it only through the
# internal location named by MAKONBOOK_PREMIUM_ACCEL_PREFIX after Django has checked access.
MAKONBOOK_PREMIUM_ROOT = Path(env_str("MAKONBOOK_PREMIUM_ROOT", "") or (BASE_DIR / "private_content"))
MAKONBOOK_PREMIUM_ACCEL_PREFIX = env_str("MAKONBOOK_PREMIUM_ACCEL_PREFIX", "")
MAKONBOOK_FREE_ADMISSIONS_LESSONS = int(env_str("MAKONBOOK_FREE_ADMISSIONS_LESSONS", "3") or 3)

# V82: encrypted video segments can live in a SEPARATE, PRIVATE R2 bucket (no r2.dev, no custom
# domain). Django still checks every request, then redirects to a presigned URL that lives
# MAKONBOOK_PREMIUM_R2_URL_TTL seconds. Unset = segments stay on the server volume.
MAKONBOOK_PREMIUM_R2_BUCKET = env_str("MAKONBOOK_PREMIUM_R2_BUCKET", "")
MAKONBOOK_PREMIUM_R2_ENDPOINT_URL = env_str("MAKONBOOK_PREMIUM_R2_ENDPOINT_URL", "")
MAKONBOOK_PREMIUM_R2_ACCESS_KEY_ID = env_str("MAKONBOOK_PREMIUM_R2_ACCESS_KEY_ID", "")
MAKONBOOK_PREMIUM_R2_SECRET_ACCESS_KEY = env_str("MAKONBOOK_PREMIUM_R2_SECRET_ACCESS_KEY", "")
MAKONBOOK_PREMIUM_R2_URL_TTL = int(env_str("MAKONBOOK_PREMIUM_R2_URL_TTL", "60") or 60)
# V86: upload lessons from a PC (manage.py upload_admissions_media). The same long random
# token is set on the site and on the PC; the site's media API is off while it is empty.
# MAKONBOOK_MEDIA_UPLOAD_SITE is only read on the PC: the site the command registers with.
MAKONBOOK_MEDIA_UPLOAD_TOKEN = env_str("MAKONBOOK_MEDIA_UPLOAD_TOKEN", "")
MAKONBOOK_MEDIA_UPLOAD_SITE = env_str("MAKONBOOK_MEDIA_UPLOAD_SITE", "https://makonbook.uz")
MAKONBOOK_PREMIUM_R2_ALLOWED_ORIGINS = [
    origin.strip() for origin in env_str(
        "MAKONBOOK_PREMIUM_R2_ALLOWED_ORIGINS", f"https://{SITE_DOMAIN},https://www.{SITE_DOMAIN}"
    ).split(",") if origin.strip()
]
# V82: premium content plays on at most this many devices (browser sessions) per student.
MAKONBOOK_PREMIUM_MAX_DEVICES = int(env_str("MAKONBOOK_PREMIUM_MAX_DEVICES", "2") or 2)
# V82: keys for more than this many different videos in one hour look like a downloader.
MAKONBOOK_PREMIUM_MAX_VIDEOS_PER_HOUR = int(env_str("MAKONBOOK_PREMIUM_MAX_VIDEOS_PER_HOUR", "25") or 25)


DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Email settings for verification/password reset codes
EMAIL_BACKEND = env_str("EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = env_str("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = int(env_str("EMAIL_PORT", "587"))
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", True)
EMAIL_USE_SSL = env_bool("EMAIL_USE_SSL", False)
EMAIL_HOST_USER = env_str("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = env_str("EMAIL_HOST_PASSWORD", env_str("EMAIL_PASSWORD", ""))
DEFAULT_FROM_EMAIL = env_str("DEFAULT_FROM_EMAIL", EMAIL_HOST_USER or "webmaster@localhost")
SERVER_EMAIL = env_str("SERVER_EMAIL", DEFAULT_FROM_EMAIL)


# File upload and request size limits for test submissions
DATA_UPLOAD_MAX_MEMORY_SIZE = 50 * 1024 * 1024  # 50MB
DATA_UPLOAD_MAX_NUMBER_FIELDS = 10000
DATA_UPLOAD_MAX_NUMBER_FILES = 100
FILE_UPLOAD_MAX_MEMORY_SIZE = 50 * 1024 * 1024  # 50MBs

# Request timeout settings
REQUEST_TIMEOUT = 60  # seconds

# Public registration throttling. These defaults are intentionally tolerant of
# school NATs while still stopping repeated automated submissions.
REGISTRATION_RATE_LIMIT_ENABLED = env_bool("REGISTRATION_RATE_LIMIT_ENABLED", True)
REGISTRATION_RATE_LIMIT_IP_MAX = int(os.getenv("REGISTRATION_RATE_LIMIT_IP_MAX", "20"))
REGISTRATION_RATE_LIMIT_IP_WINDOW_SECONDS = int(os.getenv("REGISTRATION_RATE_LIMIT_IP_WINDOW_SECONDS", "600"))
REGISTRATION_RATE_LIMIT_IDENTIFIER_MAX = int(os.getenv("REGISTRATION_RATE_LIMIT_IDENTIFIER_MAX", "5"))
REGISTRATION_RATE_LIMIT_IDENTIFIER_WINDOW_SECONDS = int(os.getenv("REGISTRATION_RATE_LIMIT_IDENTIFIER_WINDOW_SECONDS", "1800"))

# Test Import Center upload/queue throttling. The short cooldown is primarily
# an idempotency guard against double-clicks; the wider window protects the
# expensive upload + background-audit pipeline from repeated requests.
TEST_IMPORT_RATE_LIMIT_ENABLED = env_bool("TEST_IMPORT_RATE_LIMIT_ENABLED", True)
TEST_IMPORT_SUBMIT_COOLDOWN_SECONDS = int(os.getenv("TEST_IMPORT_SUBMIT_COOLDOWN_SECONDS", "15"))
TEST_IMPORT_RATE_LIMIT_MAX = int(os.getenv("TEST_IMPORT_RATE_LIMIT_MAX", "6"))
TEST_IMPORT_RATE_LIMIT_WINDOW_SECONDS = int(os.getenv("TEST_IMPORT_RATE_LIMIT_WINDOW_SECONDS", "600"))

# Classroom join-code throttling. Per-user limits stop brute force without
# locking an entire school behind one NAT/public IP.
CLASSROOM_JOIN_USER_MAX_ATTEMPTS = max(3, int(os.getenv("CLASSROOM_JOIN_USER_MAX_ATTEMPTS", "10")))
CLASSROOM_JOIN_IP_MAX_ATTEMPTS = max(20, int(os.getenv("CLASSROOM_JOIN_IP_MAX_ATTEMPTS", "100")))
# V93: how many times a student may start each SAT practice test (teachers/staff: unlimited).
SAT_ATTEMPTS_SATMAKON_STUDENT = max(1, int(os.getenv("SAT_ATTEMPTS_SATMAKON_STUDENT", "5")))
SAT_ATTEMPTS_PUBLIC = max(1, int(os.getenv("SAT_ATTEMPTS_PUBLIC", "3")))
CLASSROOM_JOIN_RATE_WINDOW_SECONDS = max(60, int(os.getenv("CLASSROOM_JOIN_RATE_WINDOW_SECONDS", "600")))

# Shared Redis counters in production; zero-setup in-memory counters in local
# DEBUG mode. Set REGISTRATION_RATE_LIMIT_CACHE_URL explicitly to use Redis
# while running Django directly from a local virtualenv.
REGISTRATION_RATE_LIMIT_CACHE_URL = os.getenv("REGISTRATION_RATE_LIMIT_CACHE_URL", "").strip()
if REGISTRATION_RATE_LIMIT_CACHE_URL:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REGISTRATION_RATE_LIMIT_CACHE_URL,
            "KEY_PREFIX": "makonbook",
        }
    }
elif DEBUG:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "makonbook-dev",
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            # MakonBook production currently runs without Docker. Override
            # REGISTRATION_RATE_LIMIT_CACHE_URL when Redis is remote.
            "LOCATION": os.getenv("MAKONBOOK_CACHE_URL", "redis://127.0.0.1:6379/3"),
            "KEY_PREFIX": "makonbook",
        }
    }


# Logging configuration for monitoring large requests


SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True

SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG

# V50.2.5: localhost commonly hosts several Django projects and the default
# ``sessionid`` cookie is shared by host (not port). A second localhost app can
# therefore overwrite MakonBook's session and make a student appear randomly
# logged out. Production keeps the historical cookie name unless overridden;
# DEBUG uses an isolated name.
SESSION_COOKIE_NAME = env_str(
    "SESSION_COOKIE_NAME",
    "makonbook_sessionid_v525" if DEBUG else "sessionid",
)
SESSION_COOKIE_PATH = "/"
SESSION_COOKIE_AGE = int(os.getenv("SESSION_COOKIE_AGE", str(60 * 60 * 24 * 30)))
SESSION_EXPIRE_AT_BROWSER_CLOSE = env_bool("SESSION_EXPIRE_AT_BROWSER_CLOSE", False)

# v35 deliberately uses a new cookie name. Browsers can retain an old host-only
# and an old domain-wide ``csrftoken`` at the same time; Django may then receive
# the wrong value and reject an otherwise valid form. A versioned name starts
# with one unambiguous cookie without weakening CSRF protection.
CSRF_COOKIE_NAME = env_str("CSRF_COOKIE_NAME", "makonbook_csrftoken_v35")
CSRF_COOKIE_PATH = "/"
CSRF_COOKIE_HTTPONLY = False
CSRF_COOKIE_SAMESITE = env_str("CSRF_COOKIE_SAMESITE", "Lax")
SESSION_COOKIE_SAMESITE = env_str("SESSION_COOKIE_SAMESITE", "Lax")

SECURE_SSL_REDIRECT = env_bool("SECURE_SSL_REDIRECT", not DEBUG)

SECURE_HSTS_SECONDS = int(os.getenv("SECURE_HSTS_SECONDS", "0" if DEBUG else "31536000"))
SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool("SECURE_HSTS_INCLUDE_SUBDOMAINS", not DEBUG)
SECURE_HSTS_PRELOAD = env_bool("SECURE_HSTS_PRELOAD", not DEBUG)


R2_ACCESS_KEY_ID = os.getenv("R2_ACCESS_KEY_ID")
R2_SECRET_ACCESS_KEY = os.getenv("R2_SECRET_ACCESS_KEY")
R2_BUCKET_NAME = os.getenv("R2_BUCKET_NAME")
R2_ENDPOINT_URL = os.getenv("R2_ENDPOINT_URL")

AWS_ACCESS_KEY_ID = R2_ACCESS_KEY_ID
AWS_SECRET_ACCESS_KEY = R2_SECRET_ACCESS_KEY
AWS_STORAGE_BUCKET_NAME = R2_BUCKET_NAME
AWS_S3_ENDPOINT_URL = R2_ENDPOINT_URL
AWS_S3_REGION_NAME = os.getenv("R2_REGION", "auto")

AWS_S3_SIGNATURE_VERSION = "s3v4"
AWS_S3_ADDRESSING_STYLE = "virtual"
AWS_S3_USE_SSL = True
AWS_S3_VERIFY = True
AWS_S3_CUSTOM_DOMAIN = os.getenv(
    "AWS_S3_CUSTOM_DOMAIN",
    "pub-2967bfd7582a441fa07820ea020c1616.r2.dev"
)
AWS_S3_URL_PROTOCOL = "https:"
AWS_QUERYSTRING_AUTH = False
AWS_DEFAULT_ACL = None
AWS_S3_FILE_OVERWRITE = False

STORAGES = {
    "default": {
        "BACKEND": "apps.sat.storages.PublicStorage",
    },
    "staticfiles": {
        # V99: like whitenoise's manifest storage, but a missing manifest never crashes
        # the Celery worker / beat / Telegram bot (they do not run collectstatic).
        "BACKEND": "apps.base.static_storage.ForgivingManifestStaticFilesStorage",
    },
}

PRIVATE_MEDIA_STORAGE = "apps.sat.storages.PrivateStorage"


LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "simple": {
            "format": "{levelname} {message}",
            "style": "{",
        },
        "verbose": {
            "format": "{levelname} {asctime} {module} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose" if not DEBUG else "simple",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        "django.request": {
            "handlers": ["console"],
            "level": "ERROR",
            "propagate": False,
        },
        "apps": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
    },
}

LOGOUT_REDIRECT_URL = '/login/'

AUTHENTICATION_BACKENDS = [
    "apps.base.auth_backends.EmailOrPhoneModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

SITE_ID = int(os.getenv("SITE_ID", "1"))

LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/dashboard/"
ACCOUNT_LOGOUT_REDIRECT_URL = "/login/"

ACCOUNT_EMAIL_VERIFICATION = "none"
# V5580: student self-registration is closed; Hollihop is the provisioning source.
ACCOUNT_ADAPTER = "apps.base.adapters.HollihopOnlyAccountAdapter"
SOCIALACCOUNT_ADAPTER = "apps.base.adapters.HollihopOnlySocialAccountAdapter"
# ACCOUNT_EMAIL_REQUIRED = True
ACCOUNT_SIGNUP_FIELDS = ["email*", "username*", "password1*", "password2*"]

SOCIALACCOUNT_EMAIL_REQUIRED = True
SOCIALACCOUNT_EMAIL_VERIFICATION = "none"

GOOGLE_OAUTH_CLIENT_ID = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "")
GOOGLE_OAUTH_CLIENT_SECRET = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "")

SOCIALACCOUNT_PROVIDERS = {
    "google": {
        "VERIFIED_EMAIL": True,
        "EMAIL_AUTHENTICATION": True,
        "EMAIL_AUTHENTICATION_AUTO_CONNECT": True,
        "APPS": [
            {
                "client_id": GOOGLE_OAUTH_CLIENT_ID,
                "secret": GOOGLE_OAUTH_CLIENT_SECRET,
                "key": "",
                "settings": {
                    "scope": ["profile", "email"],
                    "auth_params": {"access_type": "online"},
                },
            }
        ],
        "OAUTH_PKCE_ENABLED": True,
    }
}


# Hollihop administrative-data integration.
# `holihop` is accepted as an alias because it is commonly typed that way.
SCHOOL_DATA_PROVIDER = env_str("SCHOOL_DATA_PROVIDER", "local").lower()
if SCHOOL_DATA_PROVIDER == "holihop":
    SCHOOL_DATA_PROVIDER = "hollihop"
if SCHOOL_DATA_PROVIDER not in {"local", "hollihop"}:
    raise RuntimeError("SCHOOL_DATA_PROVIDER must be local, holihop, or hollihop.")

HOLLIHOP_MODE = env_str("HOLLIHOP_MODE", "users").lower()
if HOLLIHOP_MODE not in {"users", "corporative", "all"}:
    raise RuntimeError("HOLLIHOP_MODE must be users, corporative, or all.")
HOLLIHOP_ENABLED = env_bool("HOLLIHOP_ENABLED", True)
HOLLIHOP_API_URL = env_str("HOLLIHOP_API_URL", "")
HOLLIHOP_AUTH_KEY = env_str("HOLLIHOP_AUTH_KEY", "")
HOLLIHOP_WEBHOOK_SECRET = env_str("HOLLIHOP_WEBHOOK_SECRET", "")
HOLLIHOP_TIMEOUT_SECONDS = max(3, int(os.getenv("HOLLIHOP_TIMEOUT_SECONDS", "20")))
HOLLIHOP_MAX_RETRIES = max(0, min(5, int(os.getenv("HOLLIHOP_MAX_RETRIES", "3"))))
HOLLIHOP_PAGE_SIZE = max(1, min(10000, int(os.getenv("HOLLIHOP_PAGE_SIZE", "1000"))))
HOLLIHOP_MAX_PAGES = max(5, min(1000, int(os.getenv("HOLLIHOP_MAX_PAGES", "100"))))
# Hollihop support reported a hard limit of 600 requests / 30 seconds. 0.10s
# keeps one MakonBook sync worker comfortably below that ceiling, including
# targeted dependency fetches after a delta is discovered.
HOLLIHOP_MIN_REQUEST_INTERVAL = max(0.05, float(os.getenv("HOLLIHOP_MIN_REQUEST_INTERVAL", "0.20")))
HOLLIHOP_RECENT_ATTENDANCE_DAYS = max(1, int(os.getenv("HOLLIHOP_RECENT_ATTENDANCE_DAYS", "30")))
HOLLIHOP_ATTENDANCE_CHUNK_DAYS = max(1, min(90, int(os.getenv("HOLLIHOP_ATTENDANCE_CHUNK_DAYS", "30"))))
HOLLIHOP_SYNC_LOCK_MINUTES = max(5, int(os.getenv("HOLLIHOP_SYNC_LOCK_MINUTES", "30")))
HOLLIHOP_WEBHOOK_RATE_LIMIT = max(10, int(os.getenv("HOLLIHOP_WEBHOOK_RATE_LIMIT", "120")))

# Smart reconciliation. There is deliberately NO sync-on-startup. The first
# import is started explicitly from Manager Panel; only after it succeeds does
# the lightweight 5-minute reconciliation become active for that database.
HOLLIHOP_SYNC_INTERVAL_MINUTES = max(1, int(os.getenv("HOLLIHOP_SYNC_INTERVAL_MINUTES", "5")))
HOLLIHOP_TEACHER_POLL_MINUTES = max(5, int(os.getenv("HOLLIHOP_TEACHER_POLL_MINUTES", "5")))
HOLLIHOP_MANAGER_POLL_MINUTES = max(10, int(os.getenv("HOLLIHOP_MANAGER_POLL_MINUTES", "15")))
# GetEdUnitStudents is Hollihop's heavy endpoint. The automatic full relation
# sweep is intentionally limited to several times/day and always queryDays=False.
HOLLIHOP_MEMBERSHIP_SWEEP_MINUTES = max(60, int(os.getenv("HOLLIHOP_MEMBERSHIP_SWEEP_MINUTES", "360")))
HOLLIHOP_STUDENT_PROFILE_SWEEP_MINUTES = max(120, int(os.getenv("HOLLIHOP_STUDENT_PROFILE_SWEEP_MINUTES", "360")))
HOLLIHOP_EDUNIT_CATALOG_SWEEP_MINUTES = max(120, int(os.getenv("HOLLIHOP_EDUNIT_CATALOG_SWEEP_MINUTES", "360")))
HOLLIHOP_ATTENDANCE_DELTA_DAYS = max(1, min(30, int(os.getenv("HOLLIHOP_ATTENDANCE_DELTA_DAYS", "7"))))
HOLLIHOP_ATTENDANCE_SWEEP_MINUTES = max(360, int(os.getenv("HOLLIHOP_ATTENDANCE_SWEEP_MINUTES", "1440")))
HOLLIHOP_CHECKPOINT_OVERLAP_SECONDS = max(0, min(600, int(os.getenv("HOLLIHOP_CHECKPOINT_OVERLAP_SECONDS", "120"))))
# Full-sweep deletion circuit breaker. A truncated Hollihop response must not
# mass-remove otherwise valid classroom memberships.
HOLLIHOP_MAX_AUTOMATIC_MEMBERSHIP_REMOVALS = max(1, int(os.getenv("HOLLIHOP_MAX_AUTOMATIC_MEMBERSHIP_REMOVALS", "500")))
HOLLIHOP_MAX_AUTOMATIC_MEMBERSHIP_REMOVAL_RATIO = max(0.01, min(1.0, float(os.getenv("HOLLIHOP_MAX_AUTOMATIC_MEMBERSHIP_REMOVAL_RATIO", "0.35"))))
HOLLIHOP_MEMBERSHIP_REMOVAL_GUARD_MIN_POPULATION = max(1, int(os.getenv("HOLLIHOP_MEMBERSHIP_REMOVAL_GUARD_MIN_POPULATION", "50")))
# A student row failing this many smart-sync cycles in a row stops blocking the
# delta cursor and becomes a "student_sync" conflict on the Hollihop dashboard.
HOLLIHOP_DELTA_ROW_MAX_FAILURES = max(1, int(os.getenv("HOLLIHOP_DELTA_ROW_MAX_FAILURES", "3")))
# Same protection for bulk classroom deactivation after a catalog read.
HOLLIHOP_MAX_AUTOMATIC_CLASSROOM_DEACTIVATIONS = max(1, int(os.getenv("HOLLIHOP_MAX_AUTOMATIC_CLASSROOM_DEACTIVATIONS", "100")))
HOLLIHOP_MAX_AUTOMATIC_CLASSROOM_DEACTIVATION_RATIO = max(0.01, min(1.0, float(os.getenv("HOLLIHOP_MAX_AUTOMATIC_CLASSROOM_DEACTIVATION_RATIO", "0.35"))))
HOLLIHOP_CLASSROOM_DEACTIVATION_GUARD_MIN_POPULATION = max(1, int(os.getenv("HOLLIHOP_CLASSROOM_DEACTIVATION_GUARD_MIN_POPULATION", "10")))

# Data synchronization and credential delivery are intentionally separated.
# Keep the automatic gate false while Eskiz is in test mode.
HOLLIHOP_SEND_CREDENTIALS = env_bool("HOLLIHOP_SEND_CREDENTIALS", False)
HOLLIHOP_AUTO_SEND_CREDENTIALS = env_bool("HOLLIHOP_AUTO_SEND_CREDENTIALS", False)

# Controlled Hollihop pilot. This is deliberately separate from the full
# Hollihop provider switch: keep SCHOOL_DATA_PROVIDER=local while testing.
# V5574 accepts one or many comma-separated IDs. The plural variable is
# canonical, while HOLLIHOP_PILOT_USER_ID remains backwards-compatible and
# may also contain a comma-separated list.
def _parse_positive_int_list(raw_value: str, setting_name: str) -> tuple[int, ...]:
    values: list[int] = []
    seen: set[int] = set()
    for token in str(raw_value or "").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            value = int(token)
        except ValueError as exc:
            raise RuntimeError(
                f"{setting_name} must contain positive integer Hollihop IDs separated by commas."
            ) from exc
        if value <= 0:
            continue
        if value not in seen:
            seen.add(value)
            values.append(value)
    return tuple(values)


HOLLIHOP_PILOT_ENABLED = env_bool("HOLLIHOP_PILOT_ENABLED", False)
# V5576: optional typed pilot targets. Examples:
#   HOLLIHOP_PILOT_TARGETS=student:37,manager:12557,teacher:4
# This resolves legitimate numeric-ID collisions between Hollihop namespaces.
HOLLIHOP_PILOT_TARGETS = env_str("HOLLIHOP_PILOT_TARGETS", "")
_pilot_ids_raw = os.getenv("HOLLIHOP_PILOT_USER_IDS", "").strip()
if not _pilot_ids_raw:
    _pilot_ids_raw = os.getenv("HOLLIHOP_PILOT_USER_ID", "").strip()
HOLLIHOP_PILOT_USER_IDS = _parse_positive_int_list(
    _pilot_ids_raw,
    "HOLLIHOP_PILOT_USER_IDS/HOLLIHOP_PILOT_USER_ID",
)
# Legacy scalar remains available to older code/tests.
HOLLIHOP_PILOT_USER_ID = HOLLIHOP_PILOT_USER_IDS[0] if HOLLIHOP_PILOT_USER_IDS else 0
HOLLIHOP_PILOT_KIND = env_str("HOLLIHOP_PILOT_KIND", "auto").lower()
if HOLLIHOP_PILOT_KIND not in {"auto", "student", "teacher", "manager"}:
    raise RuntimeError("HOLLIHOP_PILOT_KIND must be auto, student, teacher, or manager.")
HOLLIHOP_PILOT_SEND_SMS = env_bool("HOLLIHOP_PILOT_SEND_SMS", False)

# Hollihop LearningType is separate from Type=Group/MiniGroup. Only ordinary
# GROUP units enter MakonBook; ONLINE / IV ONLINE / IV OFFLINE are ignored.
HOLLIHOP_ALLOWED_LEARNING_TYPES = tuple(env_list("HOLLIHOP_ALLOWED_LEARNING_TYPES", "GROUP"))

# Backwards-compatible names for older settings/schedules. They no longer imply
# an automatic full reconciliation; the beat normalization below removes legacy
# Hollihop schedule entries and installs only the smart task.
HOLLIHOP_RECONCILE_MINUTES = HOLLIHOP_SYNC_INTERVAL_MINUTES
HOLLIHOP_FULL_RECONCILE_MINUTES = max(60, int(os.getenv("HOLLIHOP_FULL_RECONCILE_MINUTES", "360")))
HOLLIHOP_CLASSROOM_TYPE = env_str("HOLLIHOP_CLASSROOM_TYPE", "sat").lower()
if HOLLIHOP_CLASSROOM_TYPE not in {"sat", "ap"}:
    raise RuntimeError("HOLLIHOP_CLASSROOM_TYPE must be sat or ap.")
HOLLIHOP_FALLBACK_TEACHER_USERNAME = env_str("HOLLIHOP_FALLBACK_TEACHER_USERNAME", "")
# GetEmployees does not document a dedicated permission field, so MakonBook
# accepts the commonly returned role/type/position fields and only promotes
# employees matching these explicit markers. This avoids making every employee
# a Manager. Override the list if your Hollihop tenant uses a custom label.
HOLLIHOP_MANAGER_TYPES = {
    item.casefold() for item in env_list(
        "HOLLIHOP_MANAGER_TYPES",
        "Admin,Administrator,CEO,Chief Executive Officer,Админ,Администратор",
    )
}
def _status_set(values):
    """V112: case-insensitive, and "Ушёл" also matches "Ушел" (Hollihop writes е)."""
    result = set()
    for item in values:
        key = item.casefold().replace("ё", "е")
        result.update({key, key.replace("ушел", "ушёл")})
    return result


HOLLIHOP_ACTIVE_STUDENT_STATUSES = _status_set(env_list("HOLLIHOP_ACTIVE_STUDENT_STATUSES", "Занимается,Active,Working"))
# V112: the statuses Hollihop uses for students who left or paused.
HOLLIHOP_INACTIVE_STUDENT_STATUSES_DEFAULT = (
    "Inactive,Archived,Stopped studying,Не занимается,Архив,Закончил обучение,"
    "Ушел (после пробного урока),Ушел (старый ученик),Отложил обучение"
)
HOLLIHOP_INACTIVE_STUDENT_STATUSES = _status_set(env_list(
    "HOLLIHOP_INACTIVE_STUDENT_STATUSES", HOLLIHOP_INACTIVE_STUDENT_STATUSES_DEFAULT,
))

# SMS provider abstraction. Keep disabled until the provider account, sender and
# operator-approved templates are ready. Supported: disabled, generic_http,
# eskiz, playmobile.
MAKONBOOK_SMS_PROVIDER = env_str("MAKONBOOK_SMS_PROVIDER", "disabled").lower()
# V84: SMS that proves a self-registered student owns the phone of a SATMakon account.
# Must match the text approved at the SMS provider (PlayMobile) exactly; {code} is the
# 6-digit code. With PlayMobile templates, set PLAYMOBILE_VERIFICATION_TEMPLATE_ID (and the
# name of its code variable) instead: the gateway then sends its registered text.
MAKONBOOK_SATMAKON_LINK_SMS_TEXT = env_str(
    "MAKONBOOK_SATMAKON_LINK_SMS_TEXT",
    "MakonBook: Your verification code for MakonBook is {code}",
)
# Only for local testing while SMS is off: show the link code on screen. Never in production.
MAKONBOOK_SATMAKON_LINK_TEST_CODES = env_bool("MAKONBOOK_SATMAKON_LINK_TEST_CODES", False)
MAKONBOOK_SMS_API_URL = env_str("MAKONBOOK_SMS_API_URL", "")
MAKONBOOK_SMS_API_TOKEN = env_str("MAKONBOOK_SMS_API_TOKEN", "")
MAKONBOOK_SMS_SENDER = env_str("MAKONBOOK_SMS_SENDER", "MakonBook")
MAKONBOOK_SMS_TIMEOUT_SECONDS = max(3, int(os.getenv("MAKONBOOK_SMS_TIMEOUT_SECONDS", "15")))

# Native PlayMobile (smsxabar.uz) adapter. The HTTP API uses Basic Auth and an
# approved originator. SATMAKON can be reused only when it is enabled for this
# PlayMobile account by the operator/provider.
PLAYMOBILE_API_URL = env_str("PLAYMOBILE_API_URL", "https://send.smsxabar.uz/broker-api/send")
PLAYMOBILE_LOGIN = env_str("PLAYMOBILE_LOGIN", "")
PLAYMOBILE_PASSWORD = env_str("PLAYMOBILE_PASSWORD", "")
PLAYMOBILE_ORIGINATOR = env_str("PLAYMOBILE_ORIGINATOR", "SATMAKON")
PLAYMOBILE_TEMPLATE_ID = env_str("PLAYMOBILE_TEMPLATE_ID", "")
# V84: the separate approved template for the verification-code SMS.
PLAYMOBILE_VERIFICATION_TEMPLATE_ID = env_str("PLAYMOBILE_VERIFICATION_TEMPLATE_ID", "")
PLAYMOBILE_VERIFICATION_TEMPLATE_VARIABLE = env_str("PLAYMOBILE_VERIFICATION_TEMPLATE_VARIABLE", "code")

# Native Eskiz.uz adapter. Credentials stay in environment variables only.
ESKIZ_API_BASE_URL = env_str("ESKIZ_API_BASE_URL", "https://notify.eskiz.uz/api").rstrip("/")
ESKIZ_AUTH_URL = env_str("ESKIZ_AUTH_URL", f"{ESKIZ_API_BASE_URL}/auth/login")
ESKIZ_SEND_URL = env_str("ESKIZ_SEND_URL", f"{ESKIZ_API_BASE_URL}/message/sms/send")
ESKIZ_EMAIL = env_str("ESKIZ_EMAIL", "")
ESKIZ_PASSWORD = env_str("ESKIZ_PASSWORD", "")
ESKIZ_SENDER = env_str("ESKIZ_SENDER", "4546")
ESKIZ_CALLBACK_URL = env_str("ESKIZ_CALLBACK_URL", "")
# Shared Django cache (Redis in production) prevents authenticating before each SMS.
# A 6-hour cache is deliberately conservative; HTTP 401 triggers one forced refresh.
ESKIZ_TOKEN_CACHE_SECONDS = max(60, int(os.getenv("ESKIZ_TOKEN_CACHE_SECONDS", "21600")))

# Celery / Redis remain available for unrelated background tasks (for example video conversion).
# Structured Test Import does NOT enqueue Celery jobs and does not require Redis.
CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://127.0.0.1:6379/1")
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", "redis://127.0.0.1:6379/2")
CELERY_TASK_TRACK_STARTED = True
# No task may run forever: a hung HTTP read or loop would otherwise keep its
# lease alive (heartbeat) and silently stop every later beat run. The soft limit
# raises SoftTimeLimitExceeded inside the task so it can release locks; the hard
# limit kills the worker child. Long jobs set their own limits on the task.
CELERY_TASK_SOFT_TIME_LIMIT = max(30, int(os.getenv("CELERY_TASK_SOFT_TIME_LIMIT", "600")))
CELERY_TASK_TIME_LIMIT = max(
    CELERY_TASK_SOFT_TIME_LIMIT + 30,
    int(os.getenv("CELERY_TASK_TIME_LIMIT", str(CELERY_TASK_SOFT_TIME_LIMIT + 120))),
)
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_RESULT_EXPIRES = int(os.getenv("CELERY_RESULT_EXPIRES", "86400"))
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = TIME_ZONE

CELERY_BEAT_SCHEDULE = {
    "hollihop-periodic-reconciliation": {
        "task": "apps.integrations.hollihop.tasks.reconcile_hollihop",
        "schedule": HOLLIHOP_RECONCILE_MINUTES * 60.0,
    },
}

# BEGIN MAKONBOOK HOLLIHOP SMART BEAT
# Preserve unrelated Celery Beat jobs, remove only legacy Hollihop schedules,
# then install the single low-load smart reconciliation task.
for _hollihop_beat_key in list(CELERY_BEAT_SCHEDULE):
    if _hollihop_beat_key.startswith("hollihop-"):
        CELERY_BEAT_SCHEDULE.pop(_hollihop_beat_key, None)
CELERY_BEAT_SCHEDULE["hollihop-smart-reconciliation"] = {
    "task": "apps.integrations.hollihop.tasks.smart_reconcile_hollihop",
    "schedule": HOLLIHOP_SYNC_INTERVAL_MINUTES * 60.0,
}
# END MAKONBOOK HOLLIHOP SMART BEAT

# V128: the Hollihop archive (past groups, teachers by period, students with dates) for SAT results.
# The key does not start with "hollihop-", so the block above never removes it.
from celery.schedules import crontab  # noqa: E402
CELERY_BEAT_SCHEDULE["makon-hollihop-sat-history"] = {
    "task": "apps.integrations.hollihop.tasks.sync_hollihop_history",
    "schedule": crontab(hour=4, minute=40),
}

# V129: real SAT results from the private Telegram results chat (the bot must be its admin).
# V134: the link of the topic with the score reports (right-click the topic → Copy link),
# e.g. https://t.me/c/1987654321/5 — it names both the group and the topic.
# V137: several links (one topic per city) separated by commas or spaces; the group alone
# (-1001987654321) means every topic of that group, so new cities need no change here.
SAT_RESULTS_TELEGRAM_TOPIC_ID = env_str("SAT_RESULTS_TELEGRAM_TOPIC_ID", "")
SAT_RESULTS_DEEPSEEK_MODEL = env_str("SAT_RESULTS_DEEPSEEK_MODEL", "deepseek-flash")
# After the Hollihop history (04:40): incomplete results are checked again.
CELERY_BEAT_SCHEDULE["makon-sat-results-refresh"] = {
    "task": "apps.sat_results.tasks.refresh_incomplete_sat_results",
    "schedule": crontab(hour=5, minute=20),
}
# V130: 12:00 Tashkent, while anything is left: "N SAT results are not finished" to managers.
CELERY_BEAT_SCHEDULE["makon-sat-results-reminder-1200"] = {
    "task": "apps.sat_results.tasks.send_sat_results_reminder",
    "schedule": crontab(hour=12, minute=0),
}

# makonbook-api content: new published tests and vocabulary (apps.content_sync).
CELERY_BEAT_SCHEDULE["makonbook-api-content-sync"] = {
    "task": "apps.content_sync.tasks.sync_makonbook_api_content",
    "schedule": MAKONBOOK_API_SYNC_INTERVAL_MINUTES * 60.0,
}

# The Desmos graphing calculator (SAT Math and AP exams). A key from
# desmos.com/api, allowed for this site's domain. Without one the calculator
# still works on Desmos's demo key, with a "Desmos Trial Key" notice.
DESMOS_API_KEY = env_str("DESMOS_API_KEY", "")

# V61: every 10 minutes (day rollover + first activity of the day).
CELERY_BEAT_SCHEDULE["makon-assessment-compliance"] = {
    "task": "apps.ratings.tasks.settle_assessments",
    "schedule": 600.0,
}


# V62: precise local-time reminder at 21:00 Asia/Tashkent, not a drifting interval.
# Requires Celery Beat + Worker; job is idempotent at the database level.
from celery.schedules import crontab
CELERY_BEAT_SCHEDULE["makon-teacher-assessment-reminders-2100"] = {
    "task": "apps.ratings.tasks.remind_teachers_evening",
    "schedule": crontab(hour=21, minute=0),
}

# AI is used for administrator/manager-run question-bank audits.
# Structured-PDF imports themselves are deterministic and do not require an AI provider.
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")

# Prefer DeepSeek automatically when its key is configured; set QUESTION_AUDIT_PROVIDER explicitly to override.
QUESTION_AUDIT_PROVIDER = os.getenv(
    "QUESTION_AUDIT_PROVIDER",
    "deepseek" if DEEPSEEK_API_KEY else "openai",
).strip().lower()
_default_question_audit_model = "deepseek-v4-flash" if QUESTION_AUDIT_PROVIDER == "deepseek" else "gpt-5.6-terra"
QUESTION_AUDIT_MODEL = os.getenv("QUESTION_AUDIT_MODEL", _default_question_audit_model).strip()
# Ignore stale model names when switching providers (for example an old gpt-* value in .env).
if QUESTION_AUDIT_PROVIDER == "deepseek" and not QUESTION_AUDIT_MODEL.startswith("deepseek-"):
    QUESTION_AUDIT_MODEL = "deepseek-v4-flash"
elif QUESTION_AUDIT_PROVIDER == "openai" and QUESTION_AUDIT_MODEL.startswith("deepseek-"):
    QUESTION_AUDIT_MODEL = "gpt-5.6-terra"
QUESTION_AUDIT_TIMEOUT_SECONDS = int(os.getenv("QUESTION_AUDIT_TIMEOUT_SECONDS", "90"))
QUESTION_AUDIT_BATCH_SIZE = max(1, min(30, int(os.getenv("QUESTION_AUDIT_BATCH_SIZE", "12"))))
QUESTION_AUDIT_MAX_TOKENS = max(1000, int(os.getenv("QUESTION_AUDIT_MAX_TOKENS", "12000")))
QUESTION_AUDIT_JSON_RETRIES = max(1, min(4, int(os.getenv("QUESTION_AUDIT_JSON_RETRIES", "2"))))
QUESTION_AUDIT_DEEPSEEK_THINKING = os.getenv("QUESTION_AUDIT_DEEPSEEK_THINKING", "0").strip().lower() in {"1", "true", "yes", "on"}
QUESTION_AUDIT_DEEPSEEK_REASONING_EFFORT = os.getenv("QUESTION_AUDIT_DEEPSEEK_REASONING_EFFORT", "low")

# V97: written placement answers are checked by DeepSeek (the same DEEPSEEK_API_KEY).
AI_WRITTEN_GRADING_PROVIDER = os.getenv("AI_WRITTEN_GRADING_PROVIDER", "deepseek").strip().lower()
AI_WRITTEN_GRADING_MODEL = os.getenv("AI_WRITTEN_GRADING_MODEL", "deepseek-v4-flash").strip()
AI_WRITTEN_GRADING_TIMEOUT_SECONDS = int(os.getenv("AI_WRITTEN_GRADING_TIMEOUT_SECONDS", "40"))

# Legacy arbitrary-PDF AI extraction remains OpenAI-only for old import records.
# New MakonBook Structured PDF v1/v2 imports never call TEST_IMPORT_MODEL.
TEST_IMPORT_MODEL = os.getenv("TEST_IMPORT_MODEL", "gpt-5.6-terra")
TEST_IMPORT_AUDIT_MODEL = os.getenv("TEST_IMPORT_AUDIT_MODEL", QUESTION_AUDIT_MODEL).strip()
if QUESTION_AUDIT_PROVIDER == "deepseek" and not TEST_IMPORT_AUDIT_MODEL.startswith("deepseek-"):
    TEST_IMPORT_AUDIT_MODEL = QUESTION_AUDIT_MODEL
elif QUESTION_AUDIT_PROVIDER == "openai" and TEST_IMPORT_AUDIT_MODEL.startswith("deepseek-"):
    TEST_IMPORT_AUDIT_MODEL = QUESTION_AUDIT_MODEL
TEST_IMPORT_TIMEOUT_SECONDS = int(os.getenv("TEST_IMPORT_TIMEOUT_SECONDS", "180"))
# V97: the AI solves every imported question; publishing waits for a clean check (or a manager-confirmed key).
TEST_IMPORT_REQUIRE_AI_AUDIT = env_bool("TEST_IMPORT_REQUIRE_AI_AUDIT", True)
TEST_IMPORT_RUN_AI_AUDIT = os.getenv("TEST_IMPORT_RUN_AI_AUDIT", "1").strip().lower() not in {"0", "false", "no", "off"}  # CLI/legacy opt-in only; web import never auto-audits.


# V50.7: pay World event rewards once events end; create the seasonal cup.
CELERY_BEAT_SCHEDULE["world-events-settlement"] = {
    "task": "apps.world.tasks.settle_world_events",
    "schedule": 3600.0,
}

# V102: system health. Every part of MakonBook writes a heartbeat; the website and
# the Telegram bot watch each other and alert by Telegram and e-mail when one goes quiet.
# Alerts are on in production (DEBUG=False) and off for local development.
# V125: new notices pushed to phones and browsers that turned notifications on.
CELERY_BEAT_SCHEDULE["makonbook-web-push"] = {
    "task": "apps.base.tasks.push_recent_notifications",
    "schedule": 60.0,
    "options": {"expires": 55},
}
CELERY_BEAT_SCHEDULE["makonbook-system-heartbeat"] = {
    "task": "apps.base.tasks.system_heartbeat",
    "schedule": 60.0,
    "options": {"expires": 50},
}
SYSTEM_HEALTH_WATCH_ENABLED = env_bool("SYSTEM_HEALTH_WATCH_ENABLED", not DEBUG)
# Comma-separated Telegram chat ids (a group or people). Empty: the bot's active Telegram admins.
MONITORING_TELEGRAM_CHAT_ID = env_str("MONITORING_TELEGRAM_CHAT_ID", "")
# V103: Telegram user ids (comma-separated) of the bot's super admins. They give and take
# away access to the MakonBook Telegram bot, in the bot ("👥 Access") and on the website.
TELEGRAM_SUPERADMIN_IDS = env_str("TELEGRAM_SUPERADMIN_IDS", "")
# V122: where students download the MakonBook Exam app (Windows installer from GitHub Releases).
MAKONBOOK_EXAM_APP_URL = env_str("MAKONBOOK_EXAM_APP_URL", "https://github.com/d3bka/MakonBookWolrd/releases/latest")
# V119: Mid/Final results published at the time the manager chose.
CELERY_BEAT_SCHEDULE["makon-publish-exam-results"] = {
    "task": "apps.sat.tasks.publish_due_exam_sessions",
    "schedule": 300.0,
    "options": {"expires": 240},
}
# V133: Mid/Final app sessions close by themselves 10 minutes after the time is over.
CELERY_BEAT_SCHEDULE["makon-close-exam-sessions"] = {
    "task": "apps.sat.tasks.close_due_exam_sessions",
    "schedule": 120.0,
    "options": {"expires": 110},
}
# V120: Mid/Final reminders the day before and an hour before.
CELERY_BEAT_SCHEDULE["makon-exam-reminders"] = {
    "task": "apps.sat.tasks.send_exam_reminders",
    "schedule": 600.0,
    "options": {"expires": 540},
}
# V115: the parents' bot (a separate bot from @BotFather). It runs in the telegram-bot container
# next to the staff bot when the token is set, and sends the weekly report on Sundays at 19:00.
TELEGRAM_PARENT_BOT_TOKEN = env_str("TELEGRAM_PARENT_BOT_TOKEN", "")
TELEGRAM_PARENT_BOT_USERNAME = env_str("TELEGRAM_PARENT_BOT_USERNAME", "").lstrip("@")
# 19:00 sends; the runs until 23:30 only retry what failed (each report is sent once a week).
CELERY_BEAT_SCHEDULE["makon-parent-weekly-reports"] = {
    "task": "apps.ratings.tasks.send_parent_weekly_reports",
    "schedule": crontab(day_of_week="sun", hour="19-23", minute="0,30"),
    "options": {"expires": 25 * 60},
}
# Comma-separated e-mail addresses. Empty: every active superuser with an e-mail.
MONITORING_ALERT_EMAILS = env_str("MONITORING_ALERT_EMAILS", "")
# The bot fetches this page every minute to know the website answers. Empty turns the check off.
MONITORING_SITE_CHECK_URL = env_str("MONITORING_SITE_CHECK_URL", f"{SITE_URL}/healthz/")
