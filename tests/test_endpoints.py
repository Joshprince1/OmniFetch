from fastapi.testclient import TestClient

from main import app


def test_favicon_endpoint_returns_ok_and_image():
    with TestClient(app) as client:
        response = client.get("/favicon.ico")

    assert response.status_code == 200
    content_type = response.headers.get("content-type", "").lower()
    assert any(
        mime in content_type
        for mime in ("image/x-icon", "image/png", "image/svg+xml")
    )
    assert len(response.content) > 0


def test_logo_svg_endpoint_returns_svg():
    with TestClient(app) as client:
        response = client.get("/logo.svg")

    assert response.status_code == 200
    assert "image/svg+xml" in response.headers.get("content-type", "").lower()
    body = response.text
    assert "<svg" in body
    assert "OmniFetch" in body


def test_health_endpoint_returns_expected_fields():
    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    data = response.json()
    assert data.get("status") == "ok"
    assert isinstance(data.get("index_exists"), bool)
    assert isinstance(data.get("index_bytes"), int)
    assert isinstance(data.get("favicon_exists"), bool)
    assert isinstance(data.get("logo_exists"), bool)
    assert isinstance(data.get("ffmpeg_installed"), bool)
    assert isinstance(data.get("cookies_file_active"), bool)