import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings

FAKE_SECRET = "FAKEalpacaSECRETforTESTS0000"
FAKE_TOKEN = "shpat_FAKEtokenFORtests1111"


@pytest.fixture
def alpaca_settings() -> Settings:
    return Settings(
        _env_file=None,
        alpaca_api_key_id="PKFAKEKEYID000",
        alpaca_api_secret_key=FAKE_SECRET,
    )


@pytest.fixture
def empty_settings() -> Settings:
    return Settings(_env_file=None)


TEST_DB_URL = os.environ.get(
    "ATLAS_TEST_DATABASE_URL",
    "postgresql+psycopg://atlas:atlas_dev_local@localhost:5432/atlas_test",
)


def _available() -> bool:
    try:
        with create_engine(TEST_DB_URL).connect() as c:
            c.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


requires_test_db = pytest.mark.skipif(not _available(), reason="atlas_test database not reachable")


@pytest.fixture(scope="session")
def engine():
    from alembic import command
    from alembic.config import Config

    from app.core import config as cfg

    os.environ["DATABASE_URL"] = TEST_DB_URL
    cfg.get_settings.cache_clear()
    alembic_cfg = Config(os.path.join(os.path.dirname(__file__), "..", "alembic.ini"))
    alembic_cfg.set_main_option(
        "script_location", os.path.join(os.path.dirname(__file__), "..", "migrations")
    )
    command.downgrade(alembic_cfg, "base")
    command.upgrade(alembic_cfg, "head")
    del os.environ["DATABASE_URL"]
    cfg.get_settings.cache_clear()
    eng = create_engine(TEST_DB_URL)
    yield eng
    eng.dispose()


@pytest.fixture
def factory(engine):
    with engine.begin() as c:
        c.execute(
            text(
                "TRUNCATE market.cache, market.watchlists, market.watchlist_items, "
                "market.research_reports, paper.accounts, paper.trades, "
                "core.app_settings RESTART IDENTITY"
            )
        )
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture(autouse=True)
def _no_live_news_feeds(monkeypatch, tmp_path):
    """Tests never reach Yahoo/Google or Claude; tests that need them turn them on."""
    monkeypatch.setenv("ATLAS_RSS_SOURCES", "none")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ATLAS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ATLAS_BUZZ_FILE", str(tmp_path / "buzz" / "buzz.json"))
    monkeypatch.setenv("ATLAS_PREDICT_MODE", "off")  # prediction tests pass their own config


@pytest.fixture(autouse=True)
def _no_embedding_model(monkeypatch):
    """Tests never download the embedding model; tests that need meaning-based search
    install a fake one with embeddings.set_embedder()."""
    monkeypatch.setenv("ATLAS_BRAIN_EMBEDDINGS", "off")
