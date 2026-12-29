from pathlib import Path
import importlib
import pytest
from fastapi.testclient import TestClient

main = importlib.import_module("main")
client = TestClient(main.app)


def test_sanitize_filename_repairs_mojibake_and_ellipses():
    raw = (
        "Scramble up ur name & I\u00e2ll try to guess it"
        "\u00f0\u00e2 #foryoupage..._9d3e3c.mp4"
    )
    cleaned = main.sanitize_filename(raw, fallback="tiktok_9d3e3c")
    assert "\u00e2" not in cleaned
    assert "\u00f0" not in cleaned
    assert "..." not in cleaned
    assert "\u2026" not in cleaned
    assert len(cleaned) > 0


def test_download_job_file_404_for_missing_job():
    resp = client.get("/api/download/nonexistent-job-id/file")
    assert resp.status_code == 404


def test_download_job_file_409_when_not_completed():
    jobs = getattr(main, "jobs", None)
    if not isinstance(jobs, dict):
        pytest.skip("main.jobs dict not exposed")

    job_id = "test-job-queued"
    jobs[job_id] = {"id": job_id, "status": "converting", "filename": "clip.mp3"}
    try:
        resp = client.get(f"/api/download/{job_id}/file")
        assert resp.status_code == 409
    finally:
        jobs.pop(job_id, None)


def test_download_job_file_blocks_path_traversal(tmp_path):
    jobs = getattr(main, "jobs", None)
    if not isinstance(jobs, dict):
        pytest.skip("main.jobs dict not exposed")

    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("do not serve", encoding="utf-8")

    job_id = "test-job-traversal"
    jobs[job_id] = {
        "id": job_id,
        "status": "completed",
        "filename": "secret.txt",
        "file_path": str(outside_file),
        "output_dir": str(tmp_path / "downloads"),
    }
    try:
        resp = client.get(f"/api/download/{job_id}/file")
        assert resp.status_code in (403, 404)
    finally:
        jobs.pop(job_id, None)


def test_download_job_file_serves_completed_file():
    jobs = getattr(main, "jobs", None)
    if not isinstance(jobs, dict):
        pytest.skip("main.jobs dict not exposed")

    download_root = getattr(main, "DOWNLOAD_DIR", Path("downloads"))
    download_root.mkdir(parents=True, exist_ok=True)
    payload_file = download_root / "pytest_sample_5ffdfc.mp3"
    payload_file.write_bytes(b"ID3\x03\x00\x00\x00")

    job_id = "test-job-ok"
    jobs[job_id] = {
        "id": job_id,
        "status": "completed",
        "filename": "Rick\u00e2..._5ffdfc.mp3",
        "file_path": str(payload_file),
        "output_dir": str(download_root),
    }
    try:
        resp = client.get(f"/api/download/{job_id}/file")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("audio/mpeg")
        disposition = resp.headers.get("content-disposition", "")
        assert "..." not in disposition
    finally:
        jobs.pop(job_id, None)
        if payload_file.exists():
            payload_file.unlink()
