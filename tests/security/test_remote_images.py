"""Images from other sites load only when a signed-in reader asks, and only as images."""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
from agent_core.tools import safe_http
from api.main import app
from api.routers import remote_images
from api.services.settings import save_org_config
from fastapi.testclient import TestClient

HEADERS = {"X-Tenant-Org-Id": "test_org", "X-Tenant-User-Id": "reader", "X-User-Role": "viewer"}
PIXEL = b"\x89PNG\r\n\x1a\n"


def _typed(content_type: str) -> httpx.Response:
    return httpx.Response(200, content=b"<svg/>", headers={"content-type": content_type})


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """Every public address answers through a stub; name resolution and its checks are real."""
    monkeypatch.setattr(remote_images, "MAX_IMAGE_BYTES", 64)
    real_client = httpx.AsyncClient

    def answer(request: httpx.Request) -> httpx.Response:
        kinds = {
            "/shot.png": httpx.Response(200, content=PIXEL, headers={"content-type": "image/png"}),
            "/page": httpx.Response(200, html="<script>steal()</script>"),
            "/huge.png": httpx.Response(
                200, content=b"x" * 65, headers={"content-type": "image/png"}
            ),
            "/badge.svg": _typed("image/svg+xml"),
            "/any.xml": _typed("image/x+xml"),
            # A browser takes the last type of a list.
            "/two-types.png": _typed("image/png;a=b, image/svg+xml"),
            "/moved": httpx.Response(302, headers={"location": "http://93.184.215.15/shot.png"}),
            "/inside": httpx.Response(302, headers={"location": "http://169.254.169.254/x.png"}),
        }
        return kinds.get(request.url.path, httpx.Response(404))

    with TestClient(app, headers=HEADERS) as c:
        monkeypatch.setattr(
            safe_http.httpx,
            "AsyncClient",
            lambda **_: real_client(transport=httpx.MockTransport(answer)),
        )
        yield c


@pytest.mark.parametrize(
    ("url", "status"),
    [
        ("http://93.184.215.14/shot.png", 200),
        ("http://93.184.215.14/page", 415),
        ("http://93.184.215.14/huge.png", 413),
        ("http://93.184.215.14/moved", 200),
        ("http://93.184.215.14/missing", 502),
        ("http://93.184.215.14/inside", 502),
        ("http://127.0.0.1:8000/shot.png", 502),
        ("http://169.254.169.254/shot.png", 502),
        ("file:///etc/passwd", 502),
        ("http://[broken/shot.png", 502),
    ],
)
def test_only_an_image_of_a_public_site_comes_back(
    client: TestClient, url: str, status: int
) -> None:
    got = client.post("/v1/remote-images", json={"url": url})

    assert got.status_code == status, got.text
    if status == 200:
        assert got.content == PIXEL and got.headers["content-security-policy"] == "sandbox"
    else:
        assert "content" not in got.json() and "steal" not in got.text


def test_nobody_loads_an_image_without_signing_in(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEV_AUTH_BYPASS", "false")
    monkeypatch.setenv("MAJORDOME_TRUST_PROXY_HEADERS", "false")
    got = client.post("/v1/remote-images", json={"url": "http://93.184.215.14/shot.png"})
    assert got.status_code == 401
    assert client.get("/v1/remote-images/hosts").status_code == 401


@pytest.mark.setting("general.image_hosts")
def test_the_organization_says_which_hosts_need_no_click(client: TestClient) -> None:
    assert client.get("/v1/remote-images/hosts").json() == {"hosts": []}

    trusted = {"image_hosts": [" IMG.shields.io ", "", "*.acme.test"]}
    db_manager = getattr(app.state, "db_manager", None)
    client.portal.call(save_org_config, db_manager, "test_org", "general", trusted, [])  # type: ignore[union-attr]

    hosts = client.get("/v1/remote-images/hosts").json()["hosts"]
    assert hosts == ["img.shields.io", "*.acme.test"]
    other = {**HEADERS, "X-Tenant-Org-Id": "usage_org"}
    assert client.get("/v1/remote-images/hosts", headers=other).json() == {"hosts": []}


@pytest.mark.parametrize("path", ["badge.svg", "any.xml", "two-types.png"])
def test_no_document_that_runs_script_is_handed_to_the_cockpit(
    client: TestClient, path: str
) -> None:
    """The cockpit shows the bytes from a ``blob:`` address, which is a page of its own origin
    when opened in a tab: no header of this answer protects it there, only its type."""
    got = client.post("/v1/remote-images", json={"url": f"http://93.184.215.14/{path}"})

    if got.status_code == 200:
        assert got.headers["content-type"] == "image/png"
    else:
        assert got.status_code == 415


def test_a_trusted_host_cannot_pass_a_load_nobody_asked_for_on_to_another(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    reached: list[str] = []
    resolve = safe_http.resolve_public_target

    async def record(url: str) -> safe_http.ResolvedTarget:
        reached.append(url)
        return await resolve(url)

    monkeypatch.setattr(safe_http, "resolve_public_target", record)
    db_manager = getattr(app.state, "db_manager", None)
    trusted = {"image_hosts": ["93.184.215.14"]}
    client.portal.call(save_org_config, db_manager, "test_org", "general", trusted, [])  # type: ignore[union-attr]

    def load(path: str, automatic: bool) -> int:
        body = {"url": f"http://93.184.215.14/{path}", "automatic": automatic}
        return client.post("/v1/remote-images", json=body).status_code

    try:
        assert load("shot.png", automatic=True) == 200
        reached.clear()
        assert load("moved", automatic=True) == 502
        assert reached == ["http://93.184.215.14/moved"], "the other host hears nothing"
        assert load("moved", automatic=False) == 200
    finally:
        client.portal.call(save_org_config, db_manager, "test_org", "general", {}, [])  # type: ignore[union-attr]
