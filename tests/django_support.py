"""Django for the popoto.utils.django tests: real when installed, else a stub.

Django is not a popoto dependency. When it is installed, settings are
configured once for the process (no database; signed-cookie sessions), so the
helper's backend and session hashes run against real Django. When it is not,
a stand-in ``django.contrib.auth.backends.BaseBackend`` is installed through
``monkeypatch`` so the backend module still imports.
"""

import sys
import types

SECRET_KEY = "popoto-tests-current-secret-key-not-for-production"
FALLBACK_KEY = "popoto-tests-fallback-secret-key-not-for-production"
BACKEND_PATH = "popoto.utils.django.auth_backend.PopotoAuthBackend"


def django_available() -> bool:
    try:
        import django  # noqa: F401
    except ImportError:
        return False
    return True


def configure_django() -> None:
    """Configure Django settings once per process (idempotent)."""
    import django
    from django.conf import settings

    if not settings.configured:
        settings.configure(
            SECRET_KEY=SECRET_KEY,
            SECRET_KEY_FALLBACKS=[FALLBACK_KEY],
            INSTALLED_APPS=[
                "django.contrib.contenttypes",
                "django.contrib.auth",
                "django.contrib.sessions",
            ],
            AUTHENTICATION_BACKENDS=[BACKEND_PATH],
            SESSION_ENGINE="django.contrib.sessions.backends.signed_cookies",
            DATABASES={},
            USE_TZ=False,
        )
        django.setup()


def install_django(monkeypatch) -> bool:
    """Make the backend importable; True when real Django is in use."""
    if django_available():
        configure_django()
        return True
    mods = {}
    for name in (
        "django",
        "django.contrib",
        "django.contrib.auth",
        "django.contrib.auth.backends",
    ):
        mods[name] = types.ModuleType(name)
    mods["django.contrib.auth.backends"].BaseBackend = type("BaseBackend", (), {})
    for name, mod in mods.items():
        monkeypatch.setitem(sys.modules, name, mod)
    return False
