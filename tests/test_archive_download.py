"""GET /files/{job_id}/archive: the ZIP is temporary, so it is always sent whole and then deleted."""
import io
import zipfile
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api import app
from app.core.config import settings
from app.routes import files as files_route


@pytest.fixture
def job(sandbox, monkeypatch):
    audio = sandbox / "download" / "song.mp3"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"x" * 5000)
    metadata = SimpleNamespace(files=[SimpleNamespace(name="song.mp3", path=str(audio))])
    monkeypatch.setattr(files_route.metadata_manager, "read_metadata", lambda job_id: metadata)
    return "job1"


@pytest.mark.parametrize("headers", [
    {},
    {"Range": "bytes=0-9"},
    {"Range": "bytes=99999999-"},
    {"Range": "bytes=nonsense"},
])
def test_archive_is_sent_whole_and_deleted_whatever_the_range(job, headers):
    res = TestClient(app).get(f"/files/{job}/archive", headers=headers)

    assert res.status_code == 200
    assert res.headers["content-type"] == "application/zip"
    assert res.headers["content-length"] == str(len(res.content))
    assert f'filename="{job}.zip"' in res.headers["content-disposition"]
    assert zipfile.ZipFile(io.BytesIO(res.content)).read("song.mp3") == b"x" * 5000
    assert list((settings.TMP_DIR / "archives").iterdir()) == []
