from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx2")

from wsi_patchkit.web import create_app  # noqa: E402
from wsi_patchkit.web.__main__ import SlideDirectoryScanner  # noqa: E402
from wsi_patchkit.web.slide_events import SlideEvents  # noqa: E402


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def event_stream(app):
    """Drive streaming ASGI messages without an HTTP transport buffering SSE."""
    incoming = asyncio.Queue()
    outgoing = asyncio.Queue()
    await incoming.put({"type": "http.request", "body": b""})
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": "/api/slide-events",
        "raw_path": b"/api/slide-events", "query_string": b"", "headers": [],
        "server": ("testserver", 80), "client": ("127.0.0.1", 1234),
        "root_path": "",
    }
    task = asyncio.create_task(app(scope, incoming.get, outgoing.put))

    async def next_event():
        while True:
            message = await asyncio.wait_for(outgoing.get(), timeout=6)
            if message["type"] == "http.response.body":
                body = message.get("body", b"").decode()
                if body.startswith("event:"):
                    return body

    try:
        response = await asyncio.wait_for(outgoing.get(), timeout=2)
        assert response["status"] == 200
        headers = dict(response["headers"])
        assert headers[b"content-type"].startswith(b"text/event-stream")
        assert headers[b"x-accel-buffering"] == b"no"
        yield next_event
    finally:
        await incoming.put({"type": "http.disconnect"})
        await asyncio.wait_for(task, timeout=2)


def test_stability_requires_elapsed_time_after_last_write(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(
        "wsi_patchkit.web.__main__.time",
        SimpleNamespace(monotonic=lambda: clock[0]),
    )
    existing = tmp_path / "existing.tif"
    existing.touch()
    scanner = SlideDirectoryScanner([tmp_path], interval=1)
    assert scanner.refresh(force=True) == {"existing.tif": existing}
    incoming = tmp_path / "copying.tif"
    incoming.touch()
    scanner.refresh(force=True)
    clock[0] = 0.8
    incoming.write_bytes(b"still copying")
    scanner.refresh(force=True)
    clock[0] = 1.1
    assert "copying.tif" not in scanner.refresh(force=True)
    assert scanner.pending
    clock[0] = 1.9
    assert scanner.refresh(force=True)["copying.tif"] == incoming
    assert not scanner.pending


@pytest.mark.anyio
async def test_notifications_coalesce_and_connections_cleanup():
    events = SlideEvents()
    first = events.stream()
    second = events.stream()
    assert await anext(first) == await anext(second)
    for _ in range(100):
        events.notify()
    assert await anext(first) == "event: slides-changed\ndata: {}\n\n"
    assert await anext(second) == "event: slides-changed\ndata: {}\n\n"
    await first.aclose()
    await second.aclose()
    assert not events._subscribers


@pytest.mark.anyio
async def test_filesystem_changes_publish_sse_without_list_requests(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "slides"
    directory.mkdir()
    scanner = SlideDirectoryScanner([directory], interval=0.05)
    scans = []
    original = scanner.refresh

    def counted_scan(**kwargs):
        scans.append(None)
        return original(**kwargs)

    monkeypatch.setattr(scanner, "refresh", counted_scan)
    app = create_app({}, slide_scanner=scanner)
    async with app.router.lifespan_context(app), event_stream(app) as next_event:
        assert await next_event() == "event: slides-changed\ndata: {}\n\n"
        path = directory / "new.png"
        Image.new("RGB", (8, 8)).save(path)
        await next_event()
        assert set(app.state.slide_registry) == {"new.png"}
        renamed = directory / "renamed.png"
        path.rename(renamed)
        while set(app.state.slide_registry) != {"renamed.png"}:
            await next_event()
        renamed.unlink()
        await next_event()
        assert not app.state.slide_registry
        # Let any pending stability check finish before checking idle scans.
        await asyncio.sleep(1.2)
        count = len(scans)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            for _ in range(3):
                assert (await client.get("/api/slides")).json() == []
        await asyncio.sleep(1.2)
        assert len(scans) == count
    async with event_stream(app) as next_event:
        assert await next_event() == "event: slides-changed\ndata: {}\n\n"


@pytest.mark.anyio
async def test_upload_trash_restore_notify_other_browsers(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = create_app({})
    image = BytesIO()
    Image.new("RGB", (8, 8)).save(image, format="PNG")
    async with (
        app.router.lifespan_context(app),
        event_stream(app) as next_event,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        await next_event()
        response = await client.post(
            "/api/slides/upload?filename=new.png", content=image.getvalue()
        )
        assert response.status_code == 201
        slide_id = response.json()["id"]
        await next_event()
        assert (await client.get("/api/slides")).json()[0]["id"] == slide_id
        for action, expected_count in (("trash", 0), ("restore", 1)):
            response = await client.post(f"/api/personal/slides/{slide_id}/{action}")
            assert response.status_code == 200
            await next_event()
            assert len((await client.get("/api/slides")).json()) == expected_count
