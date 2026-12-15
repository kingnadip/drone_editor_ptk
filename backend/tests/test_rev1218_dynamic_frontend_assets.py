from pathlib import Path

from fastapi.testclient import TestClient

from app import main


def _assets_mount():
    return next(route for route in main.app.routes
                if getattr(route, "path", None) == "/assets"
                and getattr(route, "name", None) == "assets")


def test_assets_mount_resolves_dist_created_after_backend_import(tmp_path, monkeypatch):
    """Regression: startup imports FastAPI before background Vite build creates dist/."""
    public = tmp_path / "frontend" / "public" / "assets"
    dist = tmp_path / "frontend" / "dist" / "assets"
    public.mkdir(parents=True)
    monkeypatch.setattr(main, "PUBLIC_ASSETS", public)
    monkeypatch.setattr(main, "FRONTEND_DIST", dist.parent)

    mount = _assets_mount()
    # At app import time dist/assets did not exist. It appears only after Vite builds.
    assert not dist.exists()
    client = TestClient(main.app)
    try:
        fallback = public / "favicon-mark.svg"
        fallback.write_text("<svg>public-fallback</svg>", encoding="utf-8")
        response = client.get("/assets/favicon-mark.svg")
        assert response.status_code == 200
        assert "public-fallback" in response.text

        dist.mkdir(parents=True)
        bundle = dist / "main-abc123.js"
        bundle.write_text("console.log('built-vite-bundle')", encoding="utf-8")
        response = client.get("/assets/main-abc123.js")
        assert response.status_code == 200
        assert "built-vite-bundle" in response.text

        # The dist version wins over a stale public file with the same name.
        (public / "same.js").write_text("public-old", encoding="utf-8")
        (dist / "same.js").write_text("dist-new", encoding="utf-8")
        response = client.get("/assets/same.js")
        assert response.status_code == 200
        assert response.text == "dist-new"
    finally:
        client.close()


def test_assets_mount_rejects_path_traversal(tmp_path, monkeypatch):
    public = tmp_path / "public"
    dist = tmp_path / "dist"
    public.mkdir()
    dist.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    monkeypatch.setattr(main, "PUBLIC_ASSETS", public)
    monkeypatch.setattr(main, "FRONTEND_DIST", dist)

    mount = _assets_mount()
    path, stat = mount.app.lookup_path("../secret.txt")
    assert path == ""
    assert stat is None
