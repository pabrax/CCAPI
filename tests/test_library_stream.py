"""GET /library/tracks/{id}/stream: inline audio with HTTP Range (spec library/track-streaming)."""
import pytest
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.testclient import TestClient

from app.api import app
from app.core.http_range import parse_range
from app.repositories import track_repo

DATA = bytes(range(256)) * 40  # 10240 bytes


@pytest.fixture
def client(sandbox):
    return TestClient(app)


@pytest.fixture
def track(sandbox):
    audio = sandbox / "download" / "audio" / "song.mp3"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(DATA)
    return track_repo.upsert(path=audio, job_id="job1", fmt="mp3", size_bytes=len(DATA))


def test_installed_fileresponse_supports_range(tmp_path):
    """Characterization (design decision 7): starlette 1.x FileResponse answers Range requests.

    Starlette 0.27 ignored them, which is why the custom streamer exists; it can now shrink to
    headers + MIME. File downloads use FileResponse, so they accept partial requests too.
    """
    audio = tmp_path / "a.mp3"
    audio.write_bytes(DATA)
    plain = FastAPI()
    plain.get("/f")(lambda: FileResponse(audio, media_type="audio/mpeg"))

    res = TestClient(plain).get("/f", headers={"Range": "bytes=1000-1999"})

    assert res.status_code == 206
    assert res.content == DATA[1000:2000]
    assert res.headers["content-range"] == f"bytes 1000-1999/{len(DATA)}"


def test_full_response_headers(client, track):
    res = client.get(f"/library/tracks/{track}/stream")

    assert res.status_code == 200
    assert res.content == DATA
    assert res.headers["content-type"] == "audio/mpeg"
    assert res.headers["accept-ranges"] == "bytes"
    assert res.headers["content-length"] == str(len(DATA))
    assert res.headers["content-disposition"].startswith("inline")


@pytest.mark.parametrize("ext,mime", [
    ("m4a", "audio/mp4"), ("ogg", "audio/ogg"), ("opus", "audio/ogg; codecs=opus"),
    ("flac", "audio/flac"), ("wav", "audio/wav"),
])
def test_mime_type_follows_the_extension(client, sandbox, ext, mime):
    audio = sandbox / "download" / "audio" / f"song.{ext}"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(DATA)
    track_id = track_repo.upsert(path=audio, fmt=ext, size_bytes=len(DATA))

    assert client.get(f"/library/tracks/{track_id}/stream").headers["content-type"] == mime


def test_unknown_or_missing_file_404(client, sandbox, track):
    assert client.get(f"/library/tracks/{'0' * 16}/stream").status_code == 404

    (sandbox / "download" / "audio" / "song.mp3").unlink()
    assert client.get(f"/library/tracks/{track}/stream").status_code == 404


def test_range_middle_206(client, track):
    res = client.get(f"/library/tracks/{track}/stream", headers={"Range": "bytes=1000-1999"})

    assert res.status_code == 206
    assert res.headers["content-range"] == "bytes 1000-1999/10240"
    assert res.headers["content-length"] == "1000"
    assert res.content == DATA[1000:2000]


def test_range_open_ended_and_suffix(client, track):
    url = f"/library/tracks/{track}/stream"

    open_ended = client.get(url, headers={"Range": "bytes=9240-"})
    suffix = client.get(url, headers={"Range": "bytes=-500"})

    assert (open_ended.status_code, open_ended.content) == (206, DATA[9240:])
    assert open_ended.headers["content-range"] == "bytes 9240-10239/10240"
    assert (suffix.status_code, suffix.content) == (206, DATA[-500:])
    assert suffix.headers["content-range"] == "bytes 9740-10239/10240"


def test_range_end_beyond_size_is_clamped(client, track):
    res = client.get(f"/library/tracks/{track}/stream", headers={"Range": "bytes=10000-99999"})

    assert res.status_code == 206
    assert res.headers["content-range"] == "bytes 10000-10239/10240"


def test_range_unsatisfiable_416(client, track):
    res = client.get(f"/library/tracks/{track}/stream", headers={"Range": "bytes=10240-"})

    assert res.status_code == 416
    assert res.headers["content-range"] == "bytes */10240"


@pytest.mark.parametrize("header", ["bytes=0-1,5-9", "items=0-5", "bytes=abc", "bytes=5-2"])
def test_unsupported_or_malformed_range_serves_the_whole_file(client, track, header):
    res = client.get(f"/library/tracks/{track}/stream", headers={"Range": header})

    assert res.status_code == 200 and res.content == DATA


def test_record_outside_downloads_403(client, sandbox):
    outside = sandbox / "outside" / "secret.mp3"
    outside.parent.mkdir()
    outside.write_bytes(b"secret")
    track_id = track_repo.upsert(path=outside, fmt="mp3", size_bytes=6)

    res = client.get(f"/library/tracks/{track_id}/stream")

    assert res.status_code == 403
    assert b"secret" not in res.content


@pytest.mark.parametrize("bad_id", ["..%2F..%2Fetc%2Fpasswd", "..", "A" * 16, "abc"])
def test_id_with_separators_404(client, bad_id):
    assert client.get(f"/library/tracks/{bad_id}/stream").status_code == 404


@pytest.mark.parametrize("header,size,expected", [
    (None, 100, None),
    ("bytes=0-0", 100, (0, 0)),
    ("bytes=10-", 100, (10, 99)),
    ("bytes=-10", 100, (90, 99)),
    ("bytes=-500", 100, (0, 99)),
    ("bytes=90-500", 100, (90, 99)),
    ("bytes=100-", 100, "unsatisfiable"),
    ("bytes=-0", 100, "unsatisfiable"),
    ("bytes=0-", 0, "unsatisfiable"),
    ("BYTES=1-2", 100, (1, 2)),
])
def test_parse_range(header, size, expected):
    assert parse_range(header, size) == expected


# --- GET /library/tracks/{id}/cover ---

import subprocess

from app.core.process import find_binary, resolve_binary
from app.services import library_service

needs_ffmpeg = pytest.mark.skipif(
    not (find_binary("ffmpeg") and find_binary("ffprobe")), reason="ffmpeg/ffprobe not installed"
)


def _audio_with_cover(folder, with_cover=True):
    folder.mkdir(parents=True, exist_ok=True)
    jpg, out = folder / "cover.jpg", folder / "song.mp3"
    ff = [resolve_binary("ffmpeg"), "-v", "error", "-y"]
    subprocess.run([*ff, "-f", "lavfi", "-i", "color=c=red:s=64x64:d=1", "-frames:v", "1", str(jpg)], check=True)
    tone = ["-f", "lavfi", "-i", "sine=frequency=440:duration=1"]
    if with_cover:
        subprocess.run([*ff, *tone, "-i", str(jpg), "-map", "0", "-map", "1", "-c:a", "libmp3lame", "-c:v", "copy",
                        "-id3v2_version", "3", "-disposition:v", "attached_pic", str(out)], check=True)
    else:
        subprocess.run([*ff, *tone, str(out)], check=True)
    return out


@needs_ffmpeg
def test_cover_served_with_image_type(client, sandbox):
    audio = _audio_with_cover(sandbox / "download" / "audio")
    track_id = library_service.register_track(audio, fmt="mp3")

    res = client.get(f"/library/tracks/{track_id}/cover")

    assert res.status_code == 200
    assert res.headers["content-type"] == "image/jpeg"
    assert res.content[:3] == b"\xff\xd8\xff"
    assert client.get(f"/library/tracks/{track_id}/cover").content == res.content  # cached copy


@needs_ffmpeg
def test_cover_404_when_none(client, sandbox):
    audio = _audio_with_cover(sandbox / "download" / "audio", with_cover=False)
    track_id = library_service.register_track(audio, fmt="mp3")

    assert client.get(f"/library/tracks/{track_id}/cover").status_code == 404
    assert client.get(f"/library/tracks/{'0' * 16}/cover").status_code == 404
