import pytest

from app.config.settings import Settings, get_settings

# Tests never read the developer's .env, as in CI (no .env there). Set at import: app.storage.db
# builds its engine from get_settings() when imported, before any fixture runs. A test that needs
# a file passes `_env_file=` explicitly; environment variables still apply.
Settings.model_config["env_file"] = None


@pytest.fixture(autouse=True)
def _fresh_settings():
    """Each test reads settings from its own environment, never from a cache another test left.

    A test that turned auth on left `get_settings()` cached with it, and a later test on the same
    xdist worker answered 401 instead of 503.
    """
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
