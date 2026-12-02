"""pytest 全局配置：每个测试会话使用独立临时 SQLite 库。"""

import os
import tempfile

import pytest

_tmp = tempfile.NamedTemporaryFile(prefix="huozi-test-", suffix=".db", delete=False)
_tmp.close()
os.environ["HUOZI_DB"] = _tmp.name

from app import db  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _prepared_db():
    db.init_db()
    yield
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(_tmp.name + suffix)
        except OSError:
            pass
