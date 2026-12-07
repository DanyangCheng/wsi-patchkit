from __future__ import annotations

import argparse
import asyncio
import threading
import time
from io import BytesIO
from pathlib import Path

import numpy as np
import pytest
import tifffile
from PIL import Image

pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx2")

from wsi_patchkit import LevelInfo, SlideMetadata, TiffReader  # noqa: E402
from wsi_patchkit.web import SlideRegistry, TileWorkerPool, create_app  # noqa: E402
from wsi_patchkit.web.__main__ import (  # noqa: E402
    SlideDirectoryScanner,
    _source_mpp,
    discover_overlays,
    discover_slides,
)


@pytest.fixture(autouse=True)
def isolate_default_upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def _write_slide(path: Path) -> None:
    image = np.arange(16 * 20 * 3, dtype=np.uint8).reshape(16, 20, 3)
    tifffile.imwrite(
        path,
        image,
        photometric="rgb",
        tile=(16, 16),
        resolution=(40_000, 40_000),
        resolutionunit="CENTIMETER",
        metadata=None,
    )


async def _wait_for_slides(client, expected: set[str]) -> list[dict]:
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        records = (await client.get("/api/slides")).json()
        if {record["id"] for record in records} == expected:
            return records
        await asyncio.sleep(0.05)
    pytest.fail(f"slide list did not converge to {expected}: {records}")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "filename,mode,size,expected_size",
    [
        ("wide.jpg", "RGB", (1600, 800), (480, 240)),
        ("tall.png", "RGBA", (800, 1600), (240, 480)),
        ("small.png", "RGB", (80, 40), (80, 40)),
    ],
)
async def test_crop_thumbnail(tmp_path, filename, mode, size, expected_size):
    directory = tmp_path / "crops"
    directory.mkdir()
    path = directory / filename
    color = (20, 40, 60, 128) if mode == "RGBA" else (20, 40, 60)
    Image.new(mode, size, color).save(path)
    original = path.read_bytes()
    app = create_app({}, crop_output_dir=directory)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
    ) as client:
        record = (await client.get("/api/crops")).json()[0]
        response = await client.get(record["thumbnail_url"])
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.headers["cache-control"] == "private, no-store"
        with Image.open(BytesIO(response.content)) as thumbnail:
            assert thumbnail.size == expected_size
            if mode == "RGBA":
                assert thumbnail.getpixel((0, 0))[3] == 128
        assert (await client.get(record["image_url"])).content == original
        assert (await client.get(record["download_url"])).content == original
        assert (await client.get("/api/crops/missing.png/thumbnail")).status_code == 404
        (directory / "linked.png").symlink_to(path)
        assert (await client.get("/api/crops/linked.png/thumbnail")).status_code == 404
    assert path.read_bytes() == original


def test_registry_rejects_unsafe_ids(tmp_path: Path) -> None:
    path = tmp_path / "slide.tif"
    _write_slide(path)

    with pytest.raises(ValueError, match="slide IDs"):
        SlideRegistry({"../private": path})


@pytest.mark.parametrize("value,expected", [("0.25", (0.25, 0.25)),
                                           ("0.25,0.5", (0.25, 0.5))])
def test_cli_source_mpp(value, expected):
    assert _source_mpp(value) == expected


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "", "1,2,3"])
def test_cli_source_mpp_rejects_invalid_values(value):
    with pytest.raises(argparse.ArgumentTypeError):
        _source_mpp(value)


@pytest.mark.anyio
async def test_default_mpp_survives_scans_and_applies_to_uploads(tmp_path: Path):
    directory = tmp_path / "images"
    directory.mkdir()
    image = directory / "ordinary.png"
    Image.new("RGB", (8, 8)).save(image)
    native = directory / "native.tif"
    _write_slide(native)
    scanner = SlideDirectoryScanner([directory], interval=0)
    app = create_app(
        scanner.refresh(), slide_scanner=scanner, source_mpp=(0.25, 0.5),
        upload_dir=tmp_path / "uploads",
    )
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver",
    ) as client:
        for _ in range(2):
            await client.get("/api/slides")
            result = await client.get("/api/slides/ordinary.png")
            assert result.status_code == 200
            assert result.json()["mpp"] == [0.25, 0.5]
            result = await client.get("/api/slides/native.tif")
            assert result.status_code == 200
            assert result.json()["mpp"] == [0.25, 0.25]
        for slide_id in ("ordinary.png", "native.tif"):
            info = await client.get(f"/iiif/3/{slide_id}/info.json")
            assert info.status_code == 200
            assert (
                await client.get(f"/iiif/3/{slide_id}/full/8,/0/default.jpg")
            ).status_code == 200
        for path, expected_mpp in ((image, [0.25, 0.5]), (native, [0.25, 0.25])):
            result = await client.post(
                "/api/slides/upload", params={"filename": f"uploaded{path.suffix}"},
                content=path.read_bytes(),
            )
            assert result.status_code == 201
            slide_id = result.json()["id"]
            metadata = (await client.get(f"/api/slides/{slide_id}")).json()
            assert metadata["mpp"] == expected_mpp


def test_discover_slides_recurses_filters_and_creates_unique_ids(
    tmp_path: Path,
) -> None:
    nested = tmp_path / "nested folder"
    nested.mkdir()
    first = tmp_path / "case 1.SVS"
    second = nested / "case 1.SVS"
    ignored = tmp_path / "notes.txt"
    first.touch()
    second.touch()
    ignored.touch()

    slides = discover_slides([tmp_path])

    assert list(slides) == ["case_1.SVS", "nested_folder_case_1.SVS"]
    assert set(slides.values()) == {first, second}


def test_discover_slides_disambiguates_ids_across_directories(tmp_path: Path) -> None:
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    (first_dir / "case.svs").touch()
    (second_dir / "case.svs").touch()

    slides = discover_slides([first_dir, second_dir])

    assert list(slides) == ["case.svs", "case.svs-2"]


@pytest.mark.anyio
async def test_slide_directory_hot_scan_adds_and_removes_stable_files(
    tmp_path: Path,
) -> None:
    scanner = SlideDirectoryScanner([tmp_path], interval=0)
    app = create_app({}, reader=TiffReader(), slide_scanner=scanner)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        assert (await client.get("/api/slides")).json() == []
        first = tmp_path / "first.tif"
        _write_slide(first)
        assert await _wait_for_slides(client, {"first.tif"}) == [
            {"id": "first.tif", "path": "first.tif", "has_predictions": False}
        ]
        assert (await client.get("/api/slides/first.tif")).status_code == 200
        first.unlink()
        await _wait_for_slides(client, set())
        assert (await client.get("/api/slides/first.tif")).status_code == 404
        nested = tmp_path / "group" / "nested"
        nested.mkdir(parents=True)
        second = nested / "second.tif"
        _write_slide(second)
        assert await _wait_for_slides(client, {"group_nested_second.tif"}) == [
            {
                "id": "group_nested_second.tif",
                "path": "group/nested/second.tif",
                "has_predictions": False}
        ]


@pytest.mark.anyio
async def test_upload_slide_is_available_immediately_and_after_restart(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.tif"
    _write_slide(source)
    uploads = tmp_path / "uploads"
    app = create_app({}, reader=TiffReader(), upload_dir=uploads)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        first = await client.post(
            "/api/slides/upload", params={"filename": "case 1.tif"},
            content=source.read_bytes(),
        )
        second = await client.post(
            "/api/slides/upload", params={"filename": "case 1.tif"},
            content=source.read_bytes(),
        )
        slides = await client.get("/api/slides")
        metadata = await client.get("/api/slides/upload_case_1.tif")
        tile = await client.get(
            "/iiif/3/upload_case_1.tif/full/max/0/default.jpg"
        )

    assert first.status_code == 201
    assert first.json() == {"id": "upload_case_1.tif", "path": "上传切片/case_1.tif"}
    assert second.status_code == 201
    assert second.json()["id"] == "upload_case_1-2.tif"
    assert [item["id"] for item in slides.json()] == [
        "upload_case_1.tif", "upload_case_1-2.tif"
    ]
    assert metadata.status_code == 200
    assert metadata.json()["width"] == 20
    assert tile.status_code == 200

    restarted = create_app({}, reader=TiffReader(), upload_dir=uploads)
    transport = httpx.ASGITransport(app=restarted)
    async with restarted.router.lifespan_context(restarted), httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        assert {item["id"] for item in (await client.get("/api/slides")).json()} == {
            "upload_case_1-2.tif", "upload_case_1.tif"
        }


@pytest.mark.anyio
async def test_upload_remains_registered_after_directory_refresh(
    tmp_path: Path,
) -> None:
    slide_directory = tmp_path / "slides"
    slide_directory.mkdir()
    original = slide_directory / "existing.tif"
    _write_slide(original)
    scanner = SlideDirectoryScanner([tmp_path], interval=0)
    app = create_app(
        scanner.refresh(), reader=TiffReader(), slide_scanner=scanner,
        upload_dir=tmp_path / "uploads",
    )
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        uploaded = await client.post(
            "/api/slides/upload", params={"filename": "new.tif"},
            content=original.read_bytes(),
        )
        assert uploaded.status_code == 201
        for _ in range(2):
            records = (await client.get("/api/slides")).json()
            assert {record["id"] for record in records} == {
                "slides_existing.tif", "upload_new.tif"
            }


@pytest.mark.anyio
async def test_upload_rejects_invalid_files_and_cleans_up(tmp_path: Path) -> None:
    uploads = tmp_path / "uploads"
    sixteen_bit = tmp_path / "sixteen.tif"
    tifffile.imwrite(sixteen_bit, np.ones((4, 4), dtype=np.uint16))
    app = create_app(
        {}, reader=TiffReader(), upload_dir=uploads, max_upload_bytes=10000
    )
    async def oversized_chunks():
        yield b"x" * 5000
        yield b"x" * 5001

    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        unsafe = await client.post(
            "/api/slides/upload", params={"filename": "../slide.tif"}, content=b"x"
        )
        unsupported = await client.post(
            "/api/slides/upload", params={"filename": "notes.txt"}, content=b"x"
        )
        oversized = await client.post(
            "/api/slides/upload", params={"filename": "big.tif"},
            content=b"x" * 10001,
        )
        streamed_oversized = await client.post(
            "/api/slides/upload", params={"filename": "streamed.tif"},
            content=oversized_chunks(),
        )
        empty = await client.post(
            "/api/slides/upload", params={"filename": "empty.tif"}, content=b""
        )
        invalid = await client.post(
            "/api/slides/upload", params={"filename": "invalid.tif"},
            content=b"not a tiff",
        )
        unsupported_pixels = await client.post(
            "/api/slides/upload", params={"filename": "sixteen.tif"},
            content=sixteen_bit.read_bytes(),
        )
        assert (await client.get("/api/slides")).json() == []
        assert not list(uploads.iterdir())
        valid = tmp_path / "valid.tif"
        _write_slide(valid)
        retried = await client.post(
            "/api/slides/upload", params={"filename": "sixteen.tif"},
            content=valid.read_bytes(),
        )
    assert unsafe.status_code == 400
    assert unsupported.status_code == 400
    assert oversized.status_code == 413
    assert streamed_oversized.status_code == 413
    assert empty.status_code == 400
    assert invalid.status_code == 422
    assert unsupported_pixels.status_code == 422
    assert retried.status_code == 201
    assert [path.name for path in uploads.iterdir()] == ["sixteen.tif"]


def test_hot_scan_keeps_ids_when_a_new_file_sorts_first(tmp_path: Path) -> None:
    original = tmp_path / "case.tif"
    original.touch()
    scanner = SlideDirectoryScanner([tmp_path], interval=0)
    assert scanner.refresh() == {"case.tif": original}

    nested = tmp_path / "a"
    nested.mkdir()
    (nested / "case.tif").touch()
    scanner.refresh()
    assert scanner.refresh() == {
        "case.tif": original,
        "a_case.tif": nested / "case.tif",
    }


def test_discover_overlays_uses_manifest_ids_and_source_stem_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    overlay_root = tmp_path / "output"
    matching = overlay_root / "Result-404_prediction"
    unmatched = overlay_root / "other_prediction"
    matching.mkdir(parents=True)
    unmatched.mkdir()
    for directory in (matching, unmatched):
        (directory / "prediction.json").write_text(
            '{"schema":"wsi-patchkit-overlay/v1"}', encoding="utf-8"
        )

    # Discovery reads the schema discriminator. Full raster loading is mocked:
    # routing is tested here and validation is covered in test_overlays.
    import wsi_patchkit.web.overlays as overlay_module

    class Manifest:
        def __init__(self, slide_id: str) -> None:
            self.slide_id = slide_id
            self.overlay_id = "prediction"

    def load_manifest(path: str | Path, **kwargs) -> Manifest:
        slide_id = "Result-404" if Path(path).parent == matching else "other"
        return Manifest(slide_id)

    monkeypatch.setattr(overlay_module, "load_indexed_overlay_manifest", load_manifest)

    assert discover_overlays(
        [overlay_root],
        slide_ids=["Result-404.svs"],
        slide_id_aliases={"Result-404": "Result-404.svs"},
    ) == {
        "Result-404.svs": {"prediction": matching / "prediction.json"}
    }


@pytest.mark.anyio
async def test_slide_list_does_not_open_slides(tmp_path: Path) -> None:
    path = tmp_path / "unreadable.svs"
    path.touch()
    app = create_app({"unreadable.svs": path}, reader=TiffReader())

    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        response = await client.get("/api/slides")

    assert response.status_code == 200
    assert response.json() == [{"id": "unreadable.svs", "has_predictions": False}]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def _wait_for_crop(client, slide_id: str, job_id: str) -> dict[str, object]:
    for _ in range(200):
        response = await client.get(f"/api/slides/{slide_id}/crops/{job_id}")
        assert response.status_code == 200
        result = response.json()
        if result["status"] in ("completed", "failed"):
            return result
        await asyncio.sleep(0.01)
    pytest.fail("crop job did not finish")


@pytest.mark.anyio
@pytest.mark.parametrize("extension", ["png", "jpg", "bmp", "webp"])
async def test_ordinary_image_upload_view_and_crop(
    tmp_path: Path, extension: str,
) -> None:
    path = tmp_path / f"ordinary.{extension}"
    pixels = np.arange(16 * 20 * 3, dtype=np.uint8).reshape(16, 20, 3)
    Image.fromarray(pixels).save(path)
    with Image.open(path) as image:
        expected = np.array(image.convert("RGB"))
    assert path in discover_slides([tmp_path]).values()
    uploads = tmp_path / "uploads"
    output = tmp_path / "crops"
    app = create_app({}, upload_dir=uploads, crop_output_dir=output)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport, base_url="http://testserver",
    ) as client:
        response = await client.post(
            "/api/slides/upload", params={"filename": path.name},
            content=path.read_bytes(),
        )
        assert response.status_code == 201
        slide_id = response.json()["id"]
        metadata = (await client.get(f"/api/slides/{slide_id}")).json()
        assert (metadata["width"], metadata["height"]) == (20, 16)
        assert metadata["mpp"] is None
        assert len(metadata["levels"]) == 1
        info = await client.get(f"/iiif/3/{slide_id}/info.json")
        assert info.status_code == 200
        tile = await client.get(f"/iiif/3/{slide_id}/full/max/0/default.png")
        assert tile.status_code == 200
        with Image.open(BytesIO(tile.content)) as image:
            np.testing.assert_array_equal(np.array(image), expected)
        response = await client.post(
            f"/api/slides/{slide_id}/crops",
            json={"x": 3, "y": 4, "width": 6, "height": 5,
                  "format": "png", "filename": "ordinary-crop.png"},
        )
        assert response.status_code == 202
        completed = await _wait_for_crop(client, slide_id, response.json()["job_id"])
        assert completed["status"] == "completed"
    with Image.open(output / "ordinary-crop.png") as image:
        np.testing.assert_array_equal(np.array(image), expected[4:9, 3:9])

    restarted = create_app({}, upload_dir=uploads)
    transport = httpx.ASGITransport(app=restarted)
    async with restarted.router.lifespan_context(restarted), httpx.AsyncClient(
        transport=transport, base_url="http://testserver",
    ) as client:
        assert (await client.get(f"/api/slides/{slide_id}")).status_code == 200


@pytest.mark.anyio
async def test_viewer_serves_metadata_tiles_and_frontend(tmp_path: Path) -> None:
    path = tmp_path / "slide.tif"
    _write_slide(path)
    app = create_app({"case-001": path}, reader=TiffReader(), tile_size=8)

    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        slides = await client.get("/api/slides")
        metadata = await client.get("/api/slides/case-001")
        info = await client.get("/iiif/3/case-001/info.json")
        tile = await client.get(
            "/iiif/3/case-001/0,0,8,8/8,8/0/default.png"
        )
        cached = await client.get(
            "/iiif/3/case-001/0,0,8,8/8,8/0/default.png",
            headers={"If-None-Match": tile.headers["etag"]},
        )
        index = await client.get("/")
        script = await client.get("/static/app.js")
        analyses_script = await client.get("/static/analyses.js")
        annotations = await client.get("/static/annotations.js")
        annotation_styles = await client.get("/static/annotations.css")

    assert slides.status_code == 200
    assert slides.json() == [{"id": "case-001", "has_predictions": False}]
    assert metadata.status_code == 200
    assert metadata.json()["mpp"] == [0.25, 0.25]
    assert info.status_code == 200
    assert info.headers["cache-control"] == "no-store"
    assert info.json()["width"] == 20
    assert info.json()["tiles"][0]["scaleFactors"] == [1, 2, 4]
    assert tile.status_code == 200
    assert tile.headers["content-type"] == "image/png"
    assert tile.content.startswith(b"\x89PNG")
    assert cached.status_code == 304
    assert index.status_code == 200
    assert "WSI PatchKit Viewer" in index.text
    assert "/static/styles.css?v=20" in index.text
    assert "/static/app.js?v=31" in index.text
    assert "/static/analyses.js?v=1" in index.text
    assert "/static/annotations.js?v=11" in index.text
    assert 'data-annotation-tool="erase"' in index.text
    assert "/static/annotations.css?v=9" in index.text
    assert (
        analyses_script.status_code
        == annotations.status_code
        == annotation_styles.status_code
        == 200
    )
    toolbar, _, workspace = index.text.partition("</header>")
    assert 'id="overlay-tool"' not in toolbar
    assert 'id="annotation-toggle"' not in toolbar
    assert 'id="annotation-toggle"' in workspace
    assert 'id="annotation-panel" class="is-collapsed"' in workspace
    before_mask_tools, mask_tools_marker, mask_tools = workspace.partition(
        'id="annotation-mask-tools" class="annotation-strip" role="group" aria-label="掩码工具" hidden'
    )
    assert mask_tools_marker
    assert 'id="annotation-class"' not in before_mask_tools
    strip_controls, status_marker, _ = mask_tools.partition('id="annotation-status"')
    assert 'id="annotation-tools" class="annotation-strip-content"' in strip_controls
    assert '<select id="annotation-class" aria-label="编辑类别">' in strip_controls
    assert 'id="annotation-submit"' in strip_controls
    assert 'id="annotation-discard"' in strip_controls
    assert 'for="annotation-class"' not in strip_controls
    assert status_marker
    assert 'id="overlay-dock-toggle"' in workspace
    assert 'id="overlay-dock-body"' in workspace
    assert 'id="analysis-section"' in workspace
    assert 'id="analysis-list"' in workspace
    assert 'id="overlay-section"' in workspace
    assert "/static/viewer-crops.js?v=2" in index.text
    assert 'href="/personal"' in index.text
    assert 'href="/crops"' not in index.text
    assert script.status_code == 200
    assert "dragToPan" in script.text
    assert "renderSlideCatalog" in script.text
    assert "saveCrop" in script.text
    assert "pollCropJob" in script.text
    assert "wsi-patchkit.crop-size" in script.text
    assert "crop-level" in script.text
    assert "displayOverlays" in script.text
    assert "refreshOverlays" in script.text
    assert "overlayTileSource" in script.text
    assert "makePanelMovable" in script.text


@pytest.mark.anyio
async def test_level0_crop_is_saved_on_server(tmp_path: Path) -> None:
    path = tmp_path / "slide.tif"
    output_dir = tmp_path / "saved-crops"
    _write_slide(path)
    app = create_app(
        {"case-001": path},
        reader=TiffReader(),
        crop_output_dir=output_dir,
    )

    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        response = await client.post(
            "/api/slides/case-001/crops",
            json={
                "x": 3,
                "y": 4,
                "width": 6,
                "height": 5,
                "format": "png",
                "filename": "manual-crop.png",
            },
        )
        assert response.status_code == 202
        submitted = response.json()
        completed = await _wait_for_crop(client, "case-001", submitted["job_id"])

    assert submitted == {
        "job_id": submitted["job_id"],
        "status": "queued",
        "slide_id": "case-001",
        "filename": "manual-crop.png",
        "format": "png",
        "level": 0,
        "region": {"x": 3, "y": 4, "width": 6, "height": 5},
        "overlay_ids": [],
    }
    assert completed["status"] == "completed"
    destination = output_dir / "manual-crop.png"
    assert destination.is_file()
    expected = np.arange(16 * 20 * 3, dtype=np.uint8).reshape(16, 20, 3)
    np.testing.assert_array_equal(
        np.asarray(Image.open(destination)),
        expected[4:9, 3:9],
    )


@pytest.mark.anyio
async def test_crop_uses_selected_native_level_resolution(tmp_path: Path) -> None:
    path = tmp_path / "slide.tif"
    output_dir = tmp_path / "saved-crops"
    _write_slide(path)
    level0 = np.arange(16 * 20 * 3, dtype=np.uint8).reshape(16, 20, 3)

    class PyramidReader:
        def metadata(self, value, *, source_mpp=None):
            return SlideMetadata(
                value,
                (
                    LevelInfo(0, (20, 16), (1, 1)),
                    LevelInfo(1, (10, 8), (2, 2)),
                ),
            )

        def read_region(self, value, location, level, size):
            image = level0 if level == 0 else level0[::2, ::2]
            downsample = 1 if level == 0 else 2
            x, y = location[0] // downsample, location[1] // downsample
            width, height = size
            return image[y : y + height, x : x + width]

        def close(self) -> None:
            pass

    app = create_app(
        {"case-001": path},
        reader=PyramidReader(),
        crop_output_dir=output_dir,
    )
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        response = await client.post(
            "/api/slides/case-001/crops",
            json={
                "x": 1,
                "y": 2,
                "width": 4,
                "height": 3,
                "level": 1,
                "filename": "level-1.png",
            },
        )
        assert response.status_code == 202
        submitted = response.json()
        completed = await _wait_for_crop(client, "case-001", submitted["job_id"])

    assert submitted["level"] == 1
    assert completed["status"] == "completed"
    image = np.asarray(Image.open(output_dir / "level-1.png"))
    assert image.shape == (3, 4, 3)
    np.testing.assert_array_equal(image, level0[::2, ::2][2:5, 1:5])


@pytest.mark.anyio
async def test_crop_requests_queue_without_waiting_for_previous_save(
    tmp_path: Path,
) -> None:
    path = tmp_path / "slide.tif"
    output_dir = tmp_path / "saved-crops"
    _write_slide(path)
    started = threading.Event()
    release = threading.Event()

    class BlockingReader:
        def __init__(self) -> None:
            self.delegate = TiffReader()

        def metadata(self, value, *, source_mpp=None):
            return self.delegate.metadata(value, source_mpp=source_mpp)

        def read_region(self, value, location, level, size):
            started.set()
            if not release.wait(timeout=2):
                raise TimeoutError("test did not release crop reader")
            return self.delegate.read_region(value, location, level, size)

        def close(self) -> None:
            self.delegate.close()

    app = create_app(
        {"case-001": path},
        reader=BlockingReader(),
        crop_output_dir=output_dir,
        crop_workers=1,
    )
    transport = httpx.ASGITransport(app=app)
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            first = await client.post(
                "/api/slides/case-001/crops",
                json={
                    "x": 0,
                    "y": 0,
                    "width": 3,
                    "height": 3,
                    "filename": "first.png",
                },
            )
            assert first.status_code == 202
            for _ in range(100):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert started.is_set()

            second = await client.post(
                "/api/slides/case-001/crops",
                json={
                    "x": 3,
                    "y": 3,
                    "width": 3,
                    "height": 3,
                    "filename": "second.png",
                },
            )
            assert second.status_code == 202
            first_status = await client.get(
                f"/api/slides/case-001/crops/{first.json()['job_id']}"
            )
            second_status = await client.get(
                f"/api/slides/case-001/crops/{second.json()['job_id']}"
            )
            assert first_status.json()["status"] == "running"
            assert second_status.json()["status"] == "queued"

            release.set()
            first_done = await _wait_for_crop(
                client,
                "case-001",
                first.json()["job_id"],
            )
            second_done = await _wait_for_crop(
                client,
                "case-001",
                second.json()["job_id"],
            )
            assert first_done["status"] == "completed"
            assert second_done["status"] == "completed"
    finally:
        release.set()

    assert {path.name for path in output_dir.iterdir()} == {
        "first.png", "second.png", "first.png.labels", "second.png.labels"
    }


@pytest.mark.anyio
async def test_crop_rejects_out_of_bounds_and_unsafe_filenames(tmp_path: Path) -> None:
    path = tmp_path / "slide.tif"
    output_dir = tmp_path / "saved-crops"
    _write_slide(path)
    app = create_app(
        {"case-001": path},
        reader=TiffReader(),
        crop_output_dir=output_dir,
    )

    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        outside = await client.post(
            "/api/slides/case-001/crops",
            json={"x": 18, "y": 0, "width": 3, "height": 3},
        )
        unsafe = await client.post(
            "/api/slides/case-001/crops",
            json={
                "x": 0,
                "y": 0,
                "width": 3,
                "height": 3,
                "filename": "../escape.png",
            },
        )

    assert outside.status_code == 400
    assert "fully inside" in outside.json()["detail"]
    assert unsafe.status_code == 400
    assert not output_dir.exists()


@pytest.mark.anyio
async def test_backend_render_errors_are_not_reported_as_bad_requests(
    tmp_path: Path,
) -> None:
    path = tmp_path / "slide.tif"
    _write_slide(path)

    class BrokenReader:
        def __init__(self) -> None:
            self.delegate = TiffReader()

        def metadata(self, value, *, source_mpp=None):
            return self.delegate.metadata(value, source_mpp=source_mpp)

        def read_region(self, value, location, level, size):
            raise ValueError("JPEG decoding requires imagecodecs")

        def close(self) -> None:
            self.delegate.close()

    app = create_app({"case-001": path}, reader=BrokenReader(), tile_size=8)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        backend_failure = await client.get(
            "/iiif/3/case-001/0,0,8,8/8,8/0/default.png"
        )
        invalid_region = await client.get(
            "/iiif/3/case-001/20,0,8,8/8,8/0/default.png"
        )

    assert backend_failure.status_code == 422
    assert backend_failure.json()["detail"] == (
        "registered slide tile could not be rendered"
    )
    assert invalid_region.status_code == 400
    assert invalid_region.json()["detail"] == "region starts outside the image"


@pytest.mark.anyio
async def test_tile_worker_pool_runs_blocking_jobs_concurrently() -> None:
    lock = threading.Lock()
    active = 0
    max_active = 0

    def work(value: int) -> int:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.03)
            return value * 2
        finally:
            with lock:
                active -= 1

    workers = TileWorkerPool(3)
    try:
        results = await asyncio.gather(
            *(workers.run(work, value) for value in range(3))
        )
    finally:
        workers.close()

    assert results == [0, 2, 4]
    assert max_active == 3


@pytest.mark.anyio
async def test_tile_worker_pool_skips_cancelled_queued_work() -> None:
    started = threading.Event()
    release = threading.Event()
    queued_ran = False

    def blocking_work() -> None:
        started.set()
        release.wait(timeout=2)

    def queued_work() -> None:
        nonlocal queued_ran
        queued_ran = True

    workers = TileWorkerPool(1)
    first = asyncio.create_task(workers.run(blocking_work))
    try:
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        second = asyncio.create_task(workers.run(queued_work))
        await asyncio.sleep(0.01)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        release.set()
        await first
    finally:
        release.set()
        workers.close()

    assert not queued_ran

@pytest.mark.anyio
async def test_worker_backpressure_can_be_cancelled_before_enqueuing() -> None:
    started = threading.Event()
    release = threading.Event()
    workers = TileWorkerPool(1, max_pending=1)

    def blocking():
        started.set()
        release.wait(timeout=3)

    first = asyncio.create_task(workers.run(blocking))
    try:
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        second = asyncio.create_task(workers.run(lambda: "obsolete"))
        await asyncio.sleep(0.02)
        assert workers._queue.qsize() == 0
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        release.set()
        await first
        assert await workers.run(lambda: "current") == "current"
    finally:
        release.set()
        workers.close()


@pytest.mark.anyio
async def test_directory_scan_does_not_block_tile_or_metadata_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "slide.tif"
    _write_slide(path)
    scanner = SlideDirectoryScanner([tmp_path], interval=0)
    started = threading.Event()
    release = threading.Event()
    original = scanner.refresh

    def blocked_scan(**kwargs):
        started.set()
        release.wait(timeout=3)
        return original(**kwargs)

    monkeypatch.setattr(scanner, "refresh", blocked_scan)
    app = create_app(
        {"slide.tif": path},
        reader=TiffReader(),
        tile_workers=1,
        slide_scanner=scanner,
    )
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client,
    ):
        try:
            for _ in range(200):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert started.is_set()
            listing = await asyncio.wait_for(client.get("/api/slides"), timeout=1)
            assert listing.status_code == 200
            tile = await asyncio.wait_for(
                client.get(
                    "/iiif/3/slide.tif/0,0,8,8/8,8/0/default.png",
                ),
                timeout=1,
            )
            assert tile.status_code == 200
        finally:
            release.set()


@pytest.mark.anyio
async def test_cancelled_running_read_retains_queue_capacity() -> None:
    started = threading.Event()
    release = threading.Event()
    workers = TileWorkerPool(1, max_pending=1)

    def blocking():
        started.set()
        release.wait(timeout=3)

    first = asyncio.create_task(workers.run(blocking))
    try:
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(workers.run(lambda: "new view"))
        await asyncio.sleep(0.02)
        assert workers._queue.qsize() == 0
        assert not second.done()
        release.set()
        assert await second == "new view"
    finally:
        release.set()
        workers.close()
