"""
Django settings for pandabackup project.
"""

# Build paths inside the project like this: os.path.join(BASE_DIR, ...)
import os
import sys
from typing import Any
import typing

from core.base.log_context import set_default_log_source
from core.base.secret_key import resolve_secret_key
from core.base.setup import Settings
from core.base.utilities import module_exists

if typing.TYPE_CHECKING:
    from core.base.providers import ProviderContext
    from core.workers.holder import WorkerContext

if "PANDA_BASE_DIR" in os.environ:
    BASE_DIR = os.environ["PANDA_BASE_DIR"]
else:
    BASE_DIR = os.path.dirname(os.path.dirname(__file__))

if "PANDA_CONFIG_DIR" in os.environ:
    crawler_settings = Settings(load_from_disk=True, default_dir=os.environ["PANDA_CONFIG_DIR"])
else:
    crawler_settings = Settings(load_from_disk=True)

MAIN_LOGGER = crawler_settings.log_location

if MAIN_LOGGER and not os.path.exists(os.path.dirname(MAIN_LOGGER)):
    os.makedirs(os.path.dirname(MAIN_LOGGER))

# SECURITY WARNING: keep the secret key used in production secret!
# Publicly known/empty keys are rejected and replaced with a generated key persisted in the config dir.
SECRET_KEY = resolve_secret_key(crawler_settings.django_secret_key, crawler_settings.default_dir)
crawler_settings.django_secret_key = SECRET_KEY

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = crawler_settings.django_debug_mode

# Might want to limit it here.
# ALLOWED_HOSTS = ["*"]
ALLOWED_HOSTS = os.environ.get("DJANGO_ALLOWED_HOSTS", "*").split(",")

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

if crawler_settings.urls.behind_proxy:
    USE_X_FORWARDED_HOST = True
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

if DEBUG:
    log_level = "DEBUG"
elif crawler_settings.log_level in ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"):
    log_level = crawler_settings.log_level
else:
    log_level = "INFO"


LOGGING: dict[str, Any] = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {"format": "%(levelname)s %(asctime)-.19s %(module)s %(process)d %(thread)d %(message)s[0m"},
        "simple": {"format": "%(levelname)s %(message)s[0m"},
        "console": {"format": "%(asctime)-.19s %(levelname)s [%(name)s] %(message)s"},
        "standard": {
            "()": "core.base.utilities.StandardFormatter",
            "format": "%(asctime)-.19s %(levelname)s [%(name)s] %(message)s",
        },
    },
    "filters": {
        "require_debug_true": {
            "()": "django.utils.log.RequireDebugTrue",
        },
    },
    "handlers": {
        "console": {
            "level": "DEBUG",
            "filters": ["require_debug_true"],
            "class": "logging.StreamHandler",
            "formatter": "console",
        },
    },
}

if MAIN_LOGGER:
    LOGGING["handlers"]["viewer"] = {
        "level": "DEBUG",
        "class": "logging.handlers.RotatingFileHandler",
        "filename": MAIN_LOGGER,
        "maxBytes": 1024 * 1024 * 2,  # 2 MB
        "backupCount": 5,
        "encoding": "utf8",
        "formatter": "standard",
    }
    LOGGING["loggers"] = {
        "viewer": {"handlers": ["viewer", "console"], "level": log_level},
        "workers": {"handlers": ["viewer", "console"], "level": log_level},
        "core": {"handlers": ["viewer", "console"], "level": log_level},
        "django": {
            "handlers": ["viewer", "console"],
            "propagate": True,
            "level": "ERROR",
        },
    }
else:
    LOGGING["loggers"] = {
        "viewer": {"handlers": ["console"], "level": log_level},
        "workers": {"handlers": ["console"], "level": log_level},
        "core": {"handlers": ["console"], "level": log_level},
        "django": {
            "handlers": ["console"],
            "propagate": True,
            "level": "ERROR",
        },
    }


# Application definition

INSTALLED_APPS = [
    "dal",
    "dal_alight",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    # Before django.contrib.staticfiles, so its collectstatic (static overrides) replaces Django's.
    "core.static_overrides",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    "django_vite",
]

if (
    getattr(crawler_settings, "is_worker_process", False)
    or os.environ.get("MODE") == "worker"
    or os.environ.get("CONTAINER_ROLE") == "worker"
    or (len(sys.argv) > 1 and sys.argv[1] in ("run_workers", "worker"))
):
    set_default_log_source("worker")
elif os.path.basename(sys.argv[0] or "") == "manage.py" and (len(sys.argv) <= 1 or sys.argv[1] != "runserver"):
    set_default_log_source("cli")
else:
    set_default_log_source("web")

if not crawler_settings.disable_sql_log:
    raw_sql_log_level = str(getattr(crawler_settings, "sql_log_level", "INFO") or "INFO").upper()
    sql_log_level = (
        raw_sql_log_level
        if raw_sql_log_level in ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET")
        else "INFO"
    )
    LOGGING["handlers"]["db_log"] = {
        "level": sql_log_level,
        "class": "core.base.db_log_handler.BatchedDatabaseLogHandler",
        "batch_size": int(getattr(crawler_settings, "sql_log_batch_size", 50)),
        "flush_interval_ms": int(getattr(crawler_settings, "sql_log_flush_interval_ms", 250)),
        "max_queue_size": int(getattr(crawler_settings, "sql_log_max_queue_size", 5000)),
        "synchronous_commit": bool(getattr(crawler_settings, "sql_log_synchronous_commit", False)),
    }
    LOGGING["loggers"]["viewer"]["handlers"].append("db_log")
    LOGGING["loggers"]["workers"]["handlers"].append("db_log")
    LOGGING["loggers"]["core"]["handlers"].append("db_log")
    LOGGING["loggers"]["django"]["handlers"].append("db_log")

CORS_ALLOW_CREDENTIALS = False
CORS_ALLOW_ALL_ORIGINS = False
CORS_ALLOWED_ORIGINS = []

if module_exists("corsheaders"):
    INSTALLED_APPS += ["corsheaders"]
    if DEBUG:
        CORS_ALLOW_ALL_ORIGINS = True
        CORS_ALLOW_CREDENTIALS = True
    else:
        CORS_ALLOWED_ORIGINS = crawler_settings.urls.cors_allowed_origins
        CORS_ALLOW_ALL_ORIGINS = crawler_settings.urls.cors_allow_all_origins


DATA_UPLOAD_MAX_NUMBER_FIELDS = 10000

INSTALLED_APPS += ["viewer", "workers"]

if module_exists("compressor"):
    INSTALLED_APPS += ["compressor"]

if module_exists("django_unused_media"):
    INSTALLED_APPS += ["django_unused_media"]

TESTING = (
    sys.argv[1:2] == ["test"]
    or "pytest" in sys.modules
    or os.environ.get("TESTING") == "true"
    or any("test" in arg for arg in sys.argv)
)

if TESTING:
    PASSWORD_HASHERS = [
        "django.contrib.auth.hashers.MD5PasswordHasher",
    ]

if DEBUG and not TESTING and module_exists("debug_toolbar"):
    INSTALLED_APPS += ["debug_toolbar"]


MIDDLEWARE = [
    "viewer.middleware.LogContextMiddleware",
    "viewer.middleware.ConfigReloadMiddleware",
    "viewer.middleware.HeadNoBodyMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "viewer.middleware.NonHtmlDebugToolbarMiddleware",
]

STATICFILES_FINDERS = [
    "django.contrib.staticfiles.finders.FileSystemFinder",
    "django.contrib.staticfiles.finders.AppDirectoriesFinder",
]

DJANGO_VITE = {
    "image_viewer": {
        "manifest_path": os.path.join(BASE_DIR, "viewer/assets/image-viewer/.vite/manifest.json"),
        "static_url_prefix": "image-viewer",
    },
    "compare_archives": {
        "manifest_path": os.path.join(BASE_DIR, "viewer/assets/compare-archives/.vite/manifest.json"),
        "static_url_prefix": "compare-archives",
    },
    "compare_archives_public": {
        "manifest_path": os.path.join(BASE_DIR, "viewer/assets/compare-archives-lite/.vite/manifest.json"),
        "static_url_prefix": "compare-archives-lite",
    },
    "archive_groups": {
        "manifest_path": os.path.join(BASE_DIR, "viewer/assets/archive-groups/.vite/manifest.json"),
        "static_url_prefix": "archive-groups",
    },
    "archive_manager": {
        "manifest_path": os.path.join(BASE_DIR, "viewer/assets/archive-manager/.vite/manifest.json"),
        "static_url_prefix": "archive-manager",
    },
    "explorer": {
        "manifest_path": os.path.join(BASE_DIR, "viewer/assets/explorer/.vite/manifest.json"),
        "static_url_prefix": "explorer",
    },
    "constellation": {
        "manifest_path": os.path.join(BASE_DIR, "viewer/assets/constellation/.vite/manifest.json"),
        "static_url_prefix": "constellation",
    },
    "admin_widgets": {
        "manifest_path": os.path.join(BASE_DIR, "viewer/assets/admin-widgets/.vite/manifest.json"),
        "static_url_prefix": "admin-widgets",
    },
}


STATICFILES_DIRS: tuple[str, ...] = (os.path.join(BASE_DIR, "viewer/assets"),)

# Files in this folder replace the bundled static files at the same path (a custom favicon, for instance).
# It goes first, so its files win over viewer/assets and the apps' static folders. The collectstatic in
# core.static_overrides copies them even when they're older than the collected copy, and restores the
# bundled file when an override is removed.
STATIC_OVERRIDES_DIR: str = os.path.abspath(
    crawler_settings.STATIC_OVERRIDES_DIR or os.path.join(crawler_settings.default_dir, "static_overrides")
)
if os.path.isdir(STATIC_OVERRIDES_DIR):
    STATICFILES_DIRS = (STATIC_OVERRIDES_DIR, *STATICFILES_DIRS)
else:
    STATIC_OVERRIDES_DIR = ""

if module_exists("compressor"):
    STATICFILES_FINDERS += ["compressor.finders.CompressorFinder"]
    COMPRESS_FILTERS = {
        "css": ["compressor.filters.css_default.CssAbsoluteFilter", "compressor.filters.cssmin.rCSSMinFilter"],
        "js": ["compressor.filters.jsmin.JSMinFilter"],
    }
    COMPRESS_ENABLED = not DEBUG and not TESTING
    COMPRESS_OFFLINE = True

ROOT_URLCONF = "pandabackup.urls"

WSGI_APPLICATION = "pandabackup.wsgi.application"

# Debug Toolbar
if DEBUG and not TESTING and module_exists("debug_toolbar"):
    INTERNAL_IPS = ["127.0.0.1"]
    DEBUG_TOOLBAR_PATCH_SETTINGS = False
    MIDDLEWARE = ["debug_toolbar.middleware.DebugToolbarMiddleware"] + MIDDLEWARE


# # Profiling
# if DEBUG and module_exists('django_cprofile_middleware'):
#     MIDDLEWARE = ['django_cprofile_middleware.middleware.ProfilerMiddleware'] + \
#         MIDDLEWARE

if (CORS_ALLOW_ALL_ORIGINS or CORS_ALLOWED_ORIGINS) and module_exists("corsheaders"):
    MIDDLEWARE = ["corsheaders.middleware.CorsMiddleware"] + MIDDLEWARE


_NO_STATEMENT_TIMEOUT_COMMANDS = frozenset(
    {
        "migrate",
        "makemigrations",
        "sqlmigrate",
        "showmigrations",
        "flush",
        "loaddata",
        "dumpdata",
        "dbshell",
        "prune_db",
        "createcachetable",
        "web_crawler",
        "folder_crawler",
        "push_to_index",
        "push-to-index",
        "archive_processing",
        "image_hashing",
    }
)


def get_database_config(settings_obj: Any = None) -> dict[str, Any]:
    """Build the DATABASES configuration dictionary from crawler Settings,

    tuning connection pooling, CONN_MAX_AGE, and statement_timeout for web server vs worker environments.
    """
    if settings_obj is None:
        settings_obj = crawler_settings

    engine = getattr(settings_obj, "db_engine", "postgresql")
    if engine != "postgresql":
        raise ValueError(f"Unsupported database engine '{engine}'. PostgreSQL is the only supported database backend.")

    db_dict = getattr(settings_obj, "database", {}) or {}

    is_worker = bool(
        getattr(settings_obj, "is_worker_process", False)
        or os.environ.get("MODE") == "worker"
        or os.environ.get("CONTAINER_ROLE") == "worker"
        or (len(sys.argv) > 1 and sys.argv[1] in ("run_workers", "worker"))
    )

    pooling = bool(db_dict.get("pooling", False))
    conn_health_checks = bool(db_dict.get("conn_health_checks", True))

    default_config: dict[str, Any] = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": db_dict.get("postgresql_name", "pandaweb"),
        "USER": db_dict.get("postgresql_user", "pandaadmin"),
        "PASSWORD": db_dict.get("postgresql_password", "pandaadmin"),
        "HOST": db_dict.get("postgresql_host", "localhost"),
        "PORT": db_dict.get("postgresql_port", "5432"),
        "CONN_HEALTH_CHECKS": conn_health_checks,
        "TIME_ZONE": None,
        "AUTOCOMMIT": True,
    }

    if pooling:
        # Django 5.1+ native connection pooling (psycopg_pool) requires CONN_MAX_AGE = 0
        default_config["CONN_MAX_AGE"] = 0
        pool_options: dict[str, Any] = {}
        if db_dict.get("pool_min_size") is not None:
            pool_options["min_size"] = int(db_dict["pool_min_size"])
        if db_dict.get("pool_max_size") is not None:
            pool_options["max_size"] = int(db_dict["pool_max_size"])
        if db_dict.get("pool_timeout") is not None:
            pool_options["timeout"] = float(db_dict["pool_timeout"])
        if db_dict.get("pool_max_lifetime") is not None:
            pool_options["max_lifetime"] = float(db_dict["pool_max_lifetime"])
        if db_dict.get("pool_max_idle") is not None:
            pool_options["max_idle"] = float(db_dict["pool_max_idle"])

        default_config["OPTIONS"] = {"pool": pool_options or True}
    else:
        # Tune connection reuse via CONN_MAX_AGE
        if is_worker and db_dict.get("worker_conn_max_age") is not None:
            raw_age = db_dict.get("worker_conn_max_age")
        else:
            raw_age = db_dict.get("conn_max_age", 600)

        if raw_age is None or str(raw_age).lower() in ("none", "null", ""):
            max_age = None
        else:
            max_age = int(raw_age)

        default_config["CONN_MAX_AGE"] = max_age
        default_config["OPTIONS"] = {}

    is_maintenance_command = len(sys.argv) > 1 and sys.argv[1] in _NO_STATEMENT_TIMEOUT_COMMANDS
    if is_maintenance_command:
        raw_statement_timeout = None
    elif is_worker:
        raw_statement_timeout = db_dict.get("worker_statement_timeout")
    else:
        raw_statement_timeout = db_dict.get("statement_timeout", 30000)

    if raw_statement_timeout is not None and str(raw_statement_timeout).lower() not in ("none", "null", ""):
        statement_timeout_ms = int(raw_statement_timeout)
        if statement_timeout_ms > 0:
            default_config["OPTIONS"]["options"] = f"-c statement_timeout={statement_timeout_ms}"

    return {"default": default_config}


def configure_database(settings_obj: Any = None) -> None:
    """Update DATABASES and runtime connection handler for the active settings."""
    global DATABASES
    new_config = get_database_config(settings_obj)
    for key in ("CONN_MAX_AGE", "CONN_HEALTH_CHECKS", "OPTIONS"):
        if key in new_config["default"]:
            DATABASES["default"][key] = new_config["default"][key]
    try:
        from django.db import connections

        if hasattr(connections, "databases") and "default" in connections.databases:
            for key in ("CONN_MAX_AGE", "CONN_HEALTH_CHECKS", "OPTIONS"):
                if key in new_config["default"]:
                    connections.databases["default"][key] = new_config["default"][key]
            if hasattr(connections, "ensure_defaults"):
                connections.ensure_defaults("default")
    except Exception:
        pass


DATABASES = get_database_config(crawler_settings)

# Internationalization

LANGUAGE_CODE = "en-us"

TIME_ZONE = "UTC"

USE_I18N = False

USE_TZ = True

# File uploads

FILE_UPLOAD_PERMISSIONS = 0o755

# Static files (CSS, JavaScript, Images)

MAIN_URL = crawler_settings.urls.viewer_main_url

if crawler_settings.STATIC_ROOT:
    STATIC_ROOT: str = crawler_settings.STATIC_ROOT
else:
    STATIC_ROOT = os.path.join(BASE_DIR, "static/")
MEDIA_ROOT: str = crawler_settings.MEDIA_ROOT

if crawler_settings.urls.static_url.startswith("https://"):
    STATIC_URL = crawler_settings.urls.static_url
else:
    STATIC_URL = MAIN_URL.replace("/", "") + crawler_settings.urls.static_url

if crawler_settings.urls.media_url.startswith("https://"):
    MEDIA_URL = crawler_settings.urls.media_url
else:
    MEDIA_URL = MAIN_URL.replace("/", "") + crawler_settings.urls.media_url

if MAIN_URL != "":
    if not STATIC_URL.startswith("https://"):
        STATIC_URL = "/" + STATIC_URL
    if not MEDIA_URL.startswith("https://"):
        MEDIA_URL = "/" + MEDIA_URL
    CSRF_COOKIE_PATH = "/" + MAIN_URL
    SESSION_COOKIE_PATH = "/" + MAIN_URL

LOGIN_URL = "viewer:login"
LOGOUT_URL = "viewer:logout"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [os.path.join(BASE_DIR, "templates")],
        "APP_DIRS": True,
        "OPTIONS": {
            "debug": crawler_settings.django_debug_mode,
            "context_processors": [
                "django.contrib.messages.context_processors.messages",
                "django.contrib.auth.context_processors.auth",
                "django.template.context_processors.media",
                "django.template.context_processors.request",
            ],
        },
    },
]

# Mail settings
MAILERS: dict[str, dict[str, Any]]
if crawler_settings.mail_logging.enable:
    MAILERS = {
        "default": {
            "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
            "OPTIONS": {
                "host": crawler_settings.mail_logging.mailhost,
                "port": 587,
                "username": crawler_settings.mail_logging.username,
                "password": crawler_settings.mail_logging.password,
                "use_tls": True,
            },
        },
    }
    EMAIL_SUBJECT_PREFIX = crawler_settings.mail_logging.subject + " "
    SERVER_EMAIL = crawler_settings.mail_logging.from_
    ADMINS = [crawler_settings.mail_logging.to] if crawler_settings.mail_logging.to else []

    LOGGING["handlers"]["mail_admins"] = {
        "level": "ERROR",
        "class": "django.utils.log.AdminEmailHandler",
        "formatter": "standard",
    }

    LOGGING["handlers"]["mail_admins_urgent"] = {
        "level": "CRITICAL",
        "class": "django.utils.log.AdminEmailHandler",
        "formatter": "standard",
    }

    LOGGING["loggers"]["viewer"]["handlers"].append("mail_admins_urgent")
    LOGGING["loggers"]["workers"]["handlers"].append("mail_admins_urgent")
    LOGGING["loggers"]["core"]["handlers"].append("mail_admins_urgent")
    LOGGING["loggers"]["django"]["handlers"].append("mail_admins")
else:
    MAILERS = {
        "default": {
            "BACKEND": "django.core.mail.backends.dummy.EmailBackend",
        },
    }

if (
    crawler_settings.elasticsearch.enable
    or crawler_settings.elasticsearch.enable_match
    or crawler_settings.elasticsearch.enable_content
):
    from elasticsearch import Elasticsearch

    ES_CLIENT: Elasticsearch | None = Elasticsearch(
        [crawler_settings.elasticsearch.url], request_timeout=crawler_settings.elasticsearch.timeout
    )
    ES_ENABLED = bool(crawler_settings.elasticsearch.enable)
    ES_MATCH_ENABLED = bool(crawler_settings.elasticsearch.enable_match)
    ES_CONTENT_ENABLED = bool(crawler_settings.elasticsearch.enable_content)
else:
    ES_CLIENT = None
    ES_ENABLED = False
    ES_MATCH_ENABLED = False
    ES_CONTENT_ENABLED = False

MAX_RESULT_WINDOW: int = crawler_settings.elasticsearch.max_result_window
ES_NUMBER_OF_REPLICAS: int | None = crawler_settings.elasticsearch.number_of_replicas
ES_AUTOREFRESH: bool = crawler_settings.elasticsearch.auto_refresh
ES_AUTOREFRESH_GALLERY: bool = crawler_settings.elasticsearch.auto_refresh_gallery
ES_INDEX_NAME: str = crawler_settings.elasticsearch.index_name
ES_GALLERY_INDEX_NAME: str = crawler_settings.elasticsearch.gallery_index_name
ES_ONLY_INDEX_PUBLIC: bool = crawler_settings.elasticsearch.only_index_public
ES_MATCH_INDEX_NAME: str = crawler_settings.elasticsearch.match_index_name
ES_CONTENT_INDEX_NAME: str = crawler_settings.elasticsearch.content_index_name

# These are the default providers, you could register more after the program starts, but that's not supported
# If for each new provider, you need to call this method to register it.
# For now, the problem is that if you disable a provider entirely, you can't reconstruct the original URL, since it's
# not stored on the database.
PROVIDERS = [
    "core.providers.generic",
    "core.providers.fakku",
    "core.providers.mugimugi",
    "core.providers.doujinshi_mirror",
    "core.providers.nhentai",
    "core.providers.panda",
    "core.providers.chaika",
    "core.providers.mega",
    "core.providers.nexus",
    "core.providers.twodmarket",
    "core.providers.nyaa",
    "core.providers.irodori",
    "core.providers.wanimagazine",
    "core.providers.j18",
]

PROVIDER_CONTEXT: "ProviderContext" = crawler_settings.provider_context
CRAWLER_SETTINGS: "Settings" = crawler_settings
WORKERS: "WorkerContext" = crawler_settings.workers
