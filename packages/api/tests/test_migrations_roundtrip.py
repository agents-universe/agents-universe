"""Live SQLite upgrade → downgrade → upgrade roundtrip.

CI's PostgreSQL job resets a server DB with a full downgrade before every
run, and the offline test only compiles DDL — neither exercises SQLite's
downgrade branches. Locally the SQLite file is just deleted, so a downgrade
missing its ``batch_alter_table`` guard (SQLite has no ALTER COLUMN / cannot
drop an index as a constraint) survived until someone actually ran
``alembic downgrade`` on a file DB. This test pins the whole chain both ways
on SQLite.
"""
from pathlib import Path

from alembic import command
from alembic.config import Config
from api.config import get_settings

_ALEMBIC_INI = Path(__file__).parent.parent / "alembic.ini"


def test_sqlite_downgrade_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "TEST_DATABASE_URL",
        f"sqlite+aiosqlite:///{(tmp_path / 'roundtrip.db').as_posix()}",
    )
    get_settings.cache_clear()
    cfg = Config(str(_ALEMBIC_INI))
    cfg.set_main_option("script_location", str(_ALEMBIC_INI.parent / "alembic"))
    cfg.attributes["configure_logger"] = False
    try:
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")
    finally:
        get_settings.cache_clear()
