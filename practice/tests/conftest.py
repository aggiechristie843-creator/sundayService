from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from practice.mocksite.app import create_app

DAY = date(2026, 12, 6)
BASE = "http://mock.test"


@pytest.fixture
def streams_dir(tmp_path: Path) -> Path:
    bars = tmp_path / "bars"
    bars.mkdir()
    (bars / "index.m3u8").write_text("#EXTM3U\n#EXT-X-ENDLIST\n")
    (bars / "seg000.ts").write_bytes(b"\x47" * 188)
    return tmp_path


@pytest.fixture
def client(streams_dir: Path) -> Iterator[TestClient]:
    app = create_app(today=lambda: DAY, streams_dir=streams_dir)
    with TestClient(app, base_url=BASE) as c:
        yield c
