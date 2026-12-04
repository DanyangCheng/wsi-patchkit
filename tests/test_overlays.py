from __future__ import annotations

import asyncio
import json
import os
from io import BytesIO
from pathlib import Path

import numpy as np
import pytest
import tifffile
from PIL import Image

pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx2")

from wsi_patchkit import LevelInfo, SlideMetadata, TiffReader  # noqa: E402
from wsi_patchkit.web import (  # noqa: E402
    BinaryRasterSource,
    IndexedOverlay,
    OverlayClass,
    OverlayFragment,
    OverlayGeometry,
    OverlayRegistry,
    OverlayRenderer,
    TiffRasterSource,
    create_app,
    load_indexed_overlay_manifest,
)
from wsi_patchkit.web.__main__ import SlideDirectoryScanner  # noqa: E402
from wsi_patchkit.web.auth import AdminAuth, hash_password  # noqa: E402


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _write_gray(path: Path, array: np.ndarray) -> None:
    tifffile.imwrite(path, array, photometric="minisblack", metadata=None)


def _write_slide(path: Path) -> None:
    tifffile.imwrite(
        path,
        np.full((8, 8, 3), 128, dtype=np.uint8),
        photometric="rgb",
        resolution=(40_000, 40_000),
        resolutionunit="CENTIMETER",
        metadata=None,
    )


def _overlay(
    tmp_path: Path,
    *,
    prediction: np.ndarray | None = None,
    coverage: np.ndarray | None = None,
) -> IndexedOverlay:
    prediction_path = tmp_path / "prediction-index.tif"
    coverage_path = tmp_path / "prediction-coverage.tif"
    prediction = (
        np.array(
            [
                [1, 1, 2, 2],
                [1, 9, 2, 2],
                [1, 1, 2, 2],
            ],
            dtype=np.uint8,
        )
        if prediction is None
        else prediction
    )
    coverage = (
        np.array(
            [
                [1, 1, 1, 1],
                [1, 0, 1, 1],
                [1, 1, 1, 1],
            ],
            dtype=np.uint8,
        )
        if coverage is None
        else coverage
    )
    _write_gray(prediction_path, prediction)
    _write_gray(coverage_path, coverage)
    return IndexedOverlay(
        slide_id="case-001",
        overlay_id="prediction",
        display_name="Prediction",
        classes=(
            OverlayClass(0, "Normal", (0, 0, 0, 0)),
            OverlayClass(1, "G3", (255, 0, 0, 160)),
            OverlayClass(2, "G4", (0, 255, 0, 200)),
        ),
        fragments=(
            OverlayFragment(
                source=TiffRasterSource(prediction_path),
                coverage=BinaryRasterSource(coverage_path),
                geometry=OverlayGeometry(
                    origin_um=(1.0, 1.0),
                    mpp=(0.5, 0.5),
                    dimensions=(4, 3),
                ),
                revision="run-1",
            ),
        ),
    )


@pytest.mark.anyio
async def test_mask_edits_persist_for_each_account_and_prediction(tmp_path: Path):
    root = tmp_path / "slides"
    group = root / "shared"
    group.mkdir(parents=True)
    slide = group / "case-001.tif"
    _write_slide(slide)
    overlay = _overlay(tmp_path)
    password = "mask edit test password"
    digest = hash_password(password)
    auth = AdminAuth("admin", digest, database_path=tmp_path / "auth.sqlite3")
    url = "/api/slides/case-001/overlays/prediction/mask-edits"
    params = {"revision": overlay.cache_token}

    def make_app():
        return create_app(
            {"case-001": slide},
            overlays={"case-001": {"prediction": overlay}},
            slide_scanner=SlideDirectoryScanner([root], {"case-001": slide}),
            auth=auth,
            upload_dir=tmp_path / "uploads",
            crop_output_dir=tmp_path / "crops",
        )

    async def login(client, username):
        origin = {"Origin": "http://testserver"}
        response = await client.post(
            "/api/auth/login",
            json={"username": username, "password": password},
            headers=origin,
        )
        assert response.status_code == 200, response.text
        return {**origin, "X-CSRF-Token": response.json()["csrf_token"]}

    polygon = {
        "id": "a" * 32,
        "type": "polygon",
        "class_id": 1,
        "points": [[1, 1], [3, 1], [2, 3]],
    }
    erase = {
        "id": "b" * 32,
        "type": "brush_stroke",
        "class_id": 1,
        "mode": "erase",
        "radius_px": 2,
        "points": [[0, 0], [8, 8]],
    }
    deletion = {
        "id": "c" * 32,
        "type": "delete_polygon",
        "polygon_id": polygon["id"],
    }
    blank = {"version": None, "schema_version": 1, "cursor": 0, "operations": []}
    edit = {
        **blank,
        "cursor": 3,
        "operations": [polygon, {**polygon, "class_id": 2}, erase, deletion],
    }

    app = make_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        assert (await client.get(url, params=params)).status_code == 401
        auth_store = app.state.auth_store
        reviewer = auth_store.create_user("reviewer", digest)
        headers = await login(client, "admin")
        assert (await client.get(url, params=params)).json() == blank
        assert (await client.put(url, params=params, json=edit)).status_code == 403
        assert (
            await client.put(
                url, params={"revision": "stale"}, json=edit, headers=headers
            )
        ).status_code == 409
        oversized = b" " * (4 * 1024 * 1024 + 1)
        assert (
            await client.put(url, params=params, content=oversized, headers=headers)
        ).status_code == 413
        for bad_operation in (
            {**polygon, "class_id": 99},
            {**erase, "points": [[8.5, 0]]},
            deletion,
        ):
            invalid = {**edit, "operations": [bad_operation], "cursor": 1}
            assert (
                await client.put(url, params=params, json=invalid, headers=headers)
            ).status_code == 400
        response = await client.put(url, params=params, json=edit, headers=headers)
        assert response.status_code == 200, response.text
        assert response.headers["x-patchkit-mask-owner"] != reviewer["id"]
        previous = response.json()
        revision = params["revision"]
        version = previous["version"]
        base = f"/iiif/3/case-001/overlays/prediction/revision/{revision}"
        style = "00000000ff0000a000ff00c8"
        edited_url = f"{base}/edit/{version}/style/{style}"
        region = "1,1,1,1/1,1/0/default.png"
        overlay_list = "/api/slides/case-001/overlays"
        for path in ("/api/slides/case-001", overlay_list):
            data = (await client.get(path)).json()
            records = data["overlays"] if isinstance(data, dict) else data
            assert records[0]["mask_edit_version"] == version
        info = await client.get(f"{edited_url}/info.json")
        assert info.status_code == 200
        assert info.json()["id"] == f"http://testserver{edited_url}"
        tile = await client.get(f"{edited_url}/{region}")
        assert tile.status_code == 200, tile.text
        assert tile.headers["cache-control"] == "no-store"
        with Image.open(BytesIO(tile.content)) as image:
            assert image.getpixel((0, 0)) == (0, 255, 0, 200)
        original = await client.get(f"{base}/style/{style}/{region}")
        assert original.status_code == 200, original.text
        with Image.open(BytesIO(original.content)) as image:
            assert image.getpixel((0, 0))[3] == 0
        retry = await client.put(url, params=params, json=edit, headers=headers)
        assert retry.json() == previous

        candidates = [{**previous, "cursor": cursor} for cursor in (2, 4)]
        responses = await asyncio.gather(
            *(
                client.put(url, params=params, json=candidate, headers=headers)
                for candidate in candidates
            )
        )
        assert sorted(response.status_code for response in responses) == [200, 409]
        saved = next(response.json() for response in responses if response.is_success)
        assert saved["operations"] == edit["operations"]

        await login(client, "reviewer")
        assert (await client.get(url, params=params)).status_code == 404
        [shared] = app.state.file_access.refresh_groups()
        auth_store.review_user(reviewer["id"], group_ids=[shared["id"]])
        response = await client.get(url, params=params)
        assert response.headers["x-patchkit-mask-owner"] == reviewer["id"]
        assert response.json() == blank
        assert "mask_edit_version" not in (await client.get(overlay_list)).json()[0]
        assert (await client.get(f"{edited_url}/{region}")).status_code == 404

    app = make_app()
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        await login(client, "admin")
        response = await client.get(url, params=params)
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == saved
        metadata = (await client.get("/api/slides/case-001")).json()
        assert metadata["overlays"][0]["mask_edit_version"] == saved["version"]


def test_overlay_registry_accepts_an_explicit_manifest_slide_id_alias(
    tmp_path: Path,
) -> None:
    overlay = _overlay(tmp_path)

    registry = OverlayRegistry(
        {"case-001.svs": {"prediction": overlay}},
        slide_ids=("case-001.svs",),
        manifest_slide_id_aliases={"case-001": "case-001.svs"},
    )

    assert registry.get("case-001.svs", "prediction") is overlay


def test_manifest_loads_indexed_fragment_and_rejects_escaping_paths(
    tmp_path: Path,
) -> None:
    overlay = _overlay(tmp_path)
    manifest = tmp_path / "prediction.json"
    manifest.write_text(
        json.dumps(
            {
                "schema": "wsi-patchkit-overlay/v1",
                "slide_id": "case-001",
                "overlay_id": "prediction",
                "display_name": "Prediction",
                "encoding": "indexed",
                "classes": [
                    {"id": 0, "name": "Normal", "rgba": [0, 0, 0, 0]},
                    {"id": 1, "name": "G3", "rgba": [255, 0, 0, 160]},
                    {"id": 2, "name": "G4", "rgba": [0, 255, 0, 200]},
                ],
                "fragments": [
                    {
                        "prediction": "prediction-index.tif",
                        "coverage": "prediction-coverage.tif",
                        "full_coverage": False,
                        "origin_um": [1.0, 1.0],
                        "mpp": [0.5, 0.5],
                        "dimensions": [4, 3],
                        "revision": "run-1",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    loaded = load_indexed_overlay_manifest(manifest)

    assert loaded.slide_id == overlay.slide_id
    assert loaded.overlay_id == overlay.overlay_id
    assert loaded.fragments[0].geometry.bounds_um == (1.0, 1.0, 3.0, 2.5)
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["fragments"][0]["prediction"] = "../outside.tif"
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="escapes"):
        load_indexed_overlay_manifest(manifest)


def test_overlay_cache_token_changes_when_prediction_is_replaced(tmp_path: Path):
    overlay = _overlay(tmp_path)
    before = overlay.public_metadata()["revision"]
    prediction = overlay.fragments[0].source.path
    stat = prediction.stat()
    os.utime(prediction, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

    assert overlay.public_metadata()["revision"] != before


def test_manifest_requires_exactly_one_coverage_declaration(tmp_path: Path) -> None:
    _overlay(tmp_path)
    payload = {
        "schema": "wsi-patchkit-overlay/v1",
        "slide_id": "case-001",
        "overlay_id": "prediction",
        "encoding": "indexed",
        "classes": [{"id": 0, "name": "Normal", "rgba": [0, 0, 0, 0]}],
        "fragments": [
            {
                "prediction": "prediction-index.tif",
                "full_coverage": False,
                "origin_um": [0, 0],
                "mpp": [0.5, 0.5],
                "dimensions": [4, 3],
                "revision": "run-1",
            }
        ],
    }
    manifest = tmp_path / "prediction.json"
    manifest.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="provide coverage"):
        load_indexed_overlay_manifest(manifest)

    payload["fragments"][0]["full_coverage"] = True
    payload["fragments"][0]["coverage"] = "prediction-coverage.tif"
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="provide coverage"):
        load_indexed_overlay_manifest(manifest)


def test_renderer_places_partial_prediction_and_applies_coverage(
    tmp_path: Path,
) -> None:
    overlay = _overlay(tmp_path)
    metadata = SlideMetadata(
        tmp_path / "slide.tif",
        (LevelInfo(0, (8, 8), (1, 1), (0.5, 0.5)),),
        mpp=(0.5, 0.5),
    )
    renderer = OverlayRenderer(reader_pool_size=1)
    try:
        encoded = renderer.render_region(overlay, metadata, (0, 0, 8, 8), (8, 8))
    finally:
        renderer.close()

    rgba = np.asarray(Image.open(BytesIO(encoded.content)))
    assert rgba.shape == (8, 8, 4)
    assert not rgba[:2, :, 3].any()
    assert not rgba[:, :2, 3].any()
    np.testing.assert_array_equal(rgba[2, 2], np.array([255, 0, 0, 160]))
    np.testing.assert_array_equal(rgba[2, 4], np.array([0, 255, 0, 200]))
    assert rgba[3, 3, 3] == 0  # Prediction ID 9 is ignored outside coverage.
    assert not rgba[5:, :, 3].any()


def test_empty_coverage_skips_prediction_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    overlay = _overlay(tmp_path, coverage=np.zeros((3, 4), dtype=np.uint8))
    metadata = SlideMetadata(
        tmp_path / "slide.tif",
        (LevelInfo(0, (8, 8), (1, 1), (0.5, 0.5)),),
        mpp=(0.5, 0.5),
    )
    renderer = OverlayRenderer(reader_pool_size=1)
    sampled_paths: list[Path] = []
    original = renderer._read_sampled

    def track_read(reader, path, source_x, source_y, requested_downsample):
        sampled_paths.append(Path(path))
        return original(reader, path, source_x, source_y, requested_downsample)

    monkeypatch.setattr(renderer, "_read_sampled", track_read)
    try:
        encoded = renderer.render_region(overlay, metadata, (0, 0, 8, 8), (8, 8))
    finally:
        renderer.close()

    assert sampled_paths == [overlay.fragments[0].coverage.path]
    assert not np.asarray(Image.open(BytesIO(encoded.content))).any()


def test_renderer_rejects_invalid_coverage_and_unknown_valid_ids(
    tmp_path: Path,
) -> None:
    metadata = SlideMetadata(
        tmp_path / "slide.tif",
        (LevelInfo(0, (8, 8), (1, 1), (0.5, 0.5)),),
        mpp=(0.5, 0.5),
    )
    invalid_coverage = np.ones((3, 4), dtype=np.uint8)
    invalid_coverage[0, 0] = 2
    invalid_directory = tmp_path / "invalid-coverage"
    invalid_directory.mkdir()
    unknown_directory = tmp_path / "unknown-class"
    unknown_directory.mkdir()
    renderer = OverlayRenderer(reader_pool_size=1)
    try:
        with pytest.raises(ValueError, match="outside 0/1"):
            renderer.render_region(
                _overlay(invalid_directory, coverage=invalid_coverage),
                metadata,
                (0, 0, 8, 8),
                (8, 8),
            )
        valid_coverage = np.ones((3, 4), dtype=np.uint8)
        with pytest.raises(ValueError, match="undeclared class IDs"):
            renderer.render_region(
                _overlay(unknown_directory, coverage=valid_coverage),
                metadata,
                (0, 0, 8, 8),
                (8, 8),
            )
    finally:
        renderer.close()


def test_overlay_sampling_uses_a_suitable_native_pyramid_level() -> None:
    metadata = SlideMetadata(
        "mask.tif",
        (
            LevelInfo(0, (8, 8), (1, 1)),
            LevelInfo(1, (2, 2), (4, 4)),
        ),
    )

    class Reader:
        selected_level: int | None = None

        def metadata(self, path):
            return metadata

        def read_region(self, path, location, level, size):
            self.selected_level = level
            assert location == (0, 0)
            assert size == (2, 2)
            return np.array([[1, 2], [3, 4]], dtype=np.uint8)[..., None]

    reader = Reader()
    sampled = OverlayRenderer._read_sampled(
        reader,
        "mask.tif",
        np.array([0, 4], dtype=np.int64),
        np.array([0, 4], dtype=np.int64),
        (4.0, 4.0),
    )

    assert reader.selected_level == 1
    np.testing.assert_array_equal(sampled, np.array([[1, 2], [3, 4]]))


@pytest.mark.anyio
async def test_viewer_serves_registered_overlay_metadata_and_tiles(
    tmp_path: Path,
) -> None:
    slide = tmp_path / "slide.tif"
    _write_slide(slide)
    overlay = _overlay(tmp_path)
    app = create_app(
        {"case-001": slide},
        overlays={"case-001": {"prediction": overlay}},
        reader=TiffReader(),
        upload_dir=tmp_path / "uploads",
        tile_size=4,
    )
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        listing = await client.get("/api/slides")
        assert listing.json() == [{"id": "case-001", "has_predictions": True}]
        metadata = await client.get("/api/slides/case-001")
        overlays = await client.get("/api/slides/case-001/overlays")
        info = await client.get(
            "/iiif/3/case-001/overlays/prediction/info.json"
        )
        tile = await client.get(
            "/iiif/3/case-001/overlays/prediction/full/max/0/default.png"
        )
        cached = await client.get(
            "/iiif/3/case-001/overlays/prediction/full/max/0/default.png",
            headers={"If-None-Match": tile.headers["etag"]},
        )

    assert metadata.status_code == 200
    assert metadata.json()["overlays"][0]["id"] == "prediction"
    assert overlays.status_code == 200
    assert overlays.json()[0]["classes"][1]["name"] == "G3"
    revision = overlays.json()[0]["revision"]
    assert len(revision) == 16
    assert info.status_code == 200
    assert info.json()["width"] == 8
    assert info.json()["preferredFormats"] == ["png"]
    assert tile.status_code == 200
    assert tile.headers["content-type"] == "image/png"
    assert np.asarray(Image.open(BytesIO(tile.content))).shape == (
        8,
        8,
        4,
    )
    assert cached.status_code == 304


@pytest.mark.anyio
async def test_viewer_applies_class_palette_and_visibility_from_style_url(
    tmp_path: Path,
) -> None:
    slide = tmp_path / "slide.tif"
    _write_slide(slide)
    overlay = _overlay(tmp_path)
    app = create_app(
        {"case-001": slide},
        overlays={"case-001": {"prediction": overlay}},
        reader=TiffReader(),
        tile_size=4,
    )
    style = "00000000" "123456a0" "00ff0000"
    revision = overlay.cache_token
    prefix = (
        f"/iiif/3/case-001/overlays/prediction/revision/{revision}/style/{style}"
    )
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
    ) as client:
        info = await client.get(f"{prefix}/info.json")
        tile = await client.get(f"{prefix}/full/max/0/default.png")
        hidden = await client.get(
            "/iiif/3/case-001/overlays/prediction/style/"
            "000000001234560000ff0000/full/max/0/default.png"
        )
        invalid = await client.get(
            "/iiif/3/case-001/overlays/prediction/style/abc/info.json"
        )
        stale = await client.get(
            f"/iiif/3/case-001/overlays/prediction/revision/deadbeef/style/{style}/info.json"
        )

    assert info.status_code == 200
    assert info.json()["id"].endswith(prefix)
    assert tile.status_code == 200
    pixels = np.asarray(Image.open(BytesIO(tile.content)))
    np.testing.assert_array_equal(pixels[5, 5], [0x12, 0x34, 0x56, 0xA0])
    assert np.asarray(Image.open(BytesIO(hidden.content)))[5, 5, 3] == 0
    assert invalid.status_code == 400
    assert stale.status_code == 404


@pytest.mark.parametrize("stem", ["Z2213809 -13-24PILC-HE", "测序病例 (2)"])
def test_discovery_and_registration_resolve_source_stems(
    tmp_path: Path, stem: str
) -> None:
    from wsi_patchkit.web.__main__ import discover_overlays, discover_slides

    slides = tmp_path / "slides"
    slides.mkdir()
    source = slides / f"{stem}.svs"
    source.touch()
    registered = discover_slides([slides])
    public_id = next(iter(registered))
    aliases = {stem: public_id}
    _overlay(tmp_path)
    manifest = tmp_path / "prediction.json"
    manifest.write_text(json.dumps({
        "schema": "wsi-patchkit-overlay/v1",
        "encoding": "indexed",
        "slide_id": stem,
        "overlay_id": "prediction",
        "classes": [{"id": 1, "name": "Nucleus", "rgba": [255, 0, 0, 160]}],
        "fragments": [{
            "prediction": "prediction-index.tif",
            "full_coverage": True,
            "origin_um": [0, 0], "mpp": [0.5, 0.5],
            "dimensions": [4, 3], "revision": "test",
        }],
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="slide ID"):
        load_indexed_overlay_manifest(manifest)
    discovered = discover_overlays(
        [tmp_path], slide_ids=registered, slide_id_aliases=aliases
    )
    registry = OverlayRegistry(
        discovered, slide_ids=tuple(registered), manifest_slide_id_aliases=aliases
    )
    assert registry.get(public_id, "prediction").slide_id == public_id
    assert json.loads(manifest.read_text(encoding="utf-8"))["slide_id"] == stem


@pytest.mark.anyio
async def test_viewer_hot_reloads_raster_layers_and_same_path_tiles(tmp_path: Path):
    import asyncio

    from anyio import fail_after

    slide = tmp_path / "case-001.tif"
    _write_slide(slide)
    root = tmp_path / "overlays"
    root.mkdir()
    app = create_app(
        {"case-001.tif": slide},
        overlay_roots=[root],
        overlay_scan_interval=0.02,
        reader_pool_size=1,
        reader=TiffReader(),
        upload_dir=tmp_path / "uploads",
        crop_output_dir=tmp_path / "crops",
    )
    listing = "/api/slides/case-001.tif/overlays"

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        async def wait_for_layers(matches):
            with fail_after(5):
                while True:
                    response = await client.get(listing)
                    assert response.status_code == 200
                    layers = response.json()
                    if matches(layers):
                        return layers
                    await asyncio.sleep(0.02)

        def tile_url(revision):
            return (
                f"/iiif/3/case-001.tif/overlays/mask/revision/{revision}"
                "/style/ff0000ff00ff00ff/full/max/0/default.png"
            )

        assert (await client.get(listing)).json() == []
        prediction = root / "mask.tif"
        _write_gray(prediction, np.zeros((8, 8), dtype=np.uint8))
        payload = {
            "schema": "wsi-patchkit-overlay/v1",
            "slide_id": "case-001",
            "overlay_id": "mask",
            "encoding": "indexed",
            "classes": [
                {"id": 0, "name": "Red", "rgba": [255, 0, 0, 255]},
                {"id": 1, "name": "Green", "rgba": [0, 255, 0, 255]},
            ],
            "fragments": [{
                "prediction": prediction.name,
                "full_coverage": True,
                "origin_um": [0, 0],
                "mpp": [0.25, 0.25],
                "dimensions": [8, 8],
                "revision": "run-1",
            }],
        }
        manifest = root / "prediction.json"
        manifest.write_text(json.dumps(payload), encoding="utf-8")
        [layer] = await wait_for_layers(bool)
        first_url = tile_url(layer["revision"])
        first = await client.get(first_url)
        assert first.status_code == 200
        assert Image.open(BytesIO(first.content)).getpixel((0, 0)) == (255, 0, 0, 255)

        replacement = root / "replacement.tif"
        _write_gray(replacement, np.ones((8, 8), dtype=np.uint8))
        replacement.replace(prediction)
        [updated] = await wait_for_layers(
            lambda layers: layers and layers[0]["revision"] != layer["revision"]
        )
        second = await client.get(tile_url(updated["revision"]))
        assert second.status_code == 200
        assert Image.open(BytesIO(second.content)).getpixel((0, 0)) == (0, 255, 0, 255)
        assert (await client.get(first_url)).status_code == 404

        manifest.unlink()
        await wait_for_layers(lambda layers: not layers)
        assert (await client.get(tile_url(updated["revision"]))).status_code == 404
