"""Test settings for Smart Telework (supports PostgreSQL via TEST_DATABASE_URL / DATABASE_URL)."""
import os
import dj_database_url
from .base import *  # noqa: F401, F403

DEBUG = False
SECRET_KEY = os.environ.get("SECRET_KEY", "test-secret-key-for-automated-suite-only")
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "testserver"]

TEST_DATABASE_URL = (
    os.environ.get("TEST_DATABASE_URL", "").strip()
    or os.environ.get("DATABASE_URL", "").strip()
)

if TEST_DATABASE_URL:
    DATABASES = {
        "default": dj_database_url.parse(TEST_DATABASE_URL, conn_max_age=0)
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "test_db.sqlite3",
        }
    }

PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.MD5PasswordHasher",
]

STORAGES["staticfiles"] = {
    "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
}

EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
SECURE_SSL_REDIRECT = False
