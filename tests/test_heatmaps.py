from __future__ import annotations

import json
from dataclasses import replace
from io import BytesIO

import numpy as np
import pytest
import tifffile
from PIL import Image

pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx2")

from wsi_patchkit import TiffReader  # noqa: E402
from wsi_patchkit.web import (  # noqa: E402
    HeatmapOverlay,
    HeatmapRasterSource,
    HeatmapStyle,
    OverlayFragment,
    OverlayGeometry,
    OverlayRenderer,
    create_app,
    load_heatmap_overlay_manifest,
    load_overlay_manifest,
)
from wsi_patchkit.web.__main__ import discover_overlays  # noqa: E402


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def case(tmp_path):
    values = np.array([[-1, 0, 0.5, 1, 2], [np.nan, np.inf, -np.inf, 0, 1]], np.float32)
    tifffile.imwrite(tmp_path / "values.tif", values, photometric="minisblack")
    tifffile.imwrite(
        tmp_path / "coverage.tif", np.array([[1] * 5, [1, 1, 1, 1, 0]], np.uint8)
    )
    tifffile.imwrite(
        tmp_path / "slide.tif",
        np.zeros((8, 12, 3), np.uint8),
        photometric="rgb",
        resolution=(10000, 10000),
        resolutionunit="CENTIMETER",
    )
    payload = {
        "schema": "wsi-patchkit-heatmap/v1",
        "encoding": "heatmap",
        "slide_id": "case",
        "overlay_id": "probability",
        "quantity": "tumor probability",
        "unit": "1",
        "initially_visible": True,
        "display": {
            "vmin": 0,
            "vmax": 1,
            "normalization": "linear",
            "colormap": [[0, 0, 255, 255], [255, 0, 0, 255]],
        },
        "fragments": [
            {
                "prediction": "values.tif",
                "coverage": "coverage.tif",
                "full_coverage": False,
                "origin_um": [2, 1],
                "mpp": [2, 2],
                "dimensions": [5, 2],
                "revision": "run-1",
            }
        ],
    }
    manifest = tmp_path / "prediction.json"
    manifest.write_text(json.dumps(payload))
    return tmp_path / "slide.tif", manifest, payload


def pixels(encoded):
    return np.asarray(Image.open(BytesIO(encoded.content)))


def test_load_discover_and_align_continuous_heatmap(case):
    slide, manifest, _ = case
    overlay = load_overlay_manifest(manifest)
    assert isinstance(overlay, HeatmapOverlay)
    assert discover_overlays([manifest.parent], slide_ids=["case"]) == {
        "case": {"probability": manifest}
    }
    with TiffReader() as reader:
        metadata = reader.metadata(slide)
    renderer = OverlayRenderer()
    try:
        image = pixels(
            renderer.render_region(overlay, metadata, (0, 0, 12, 8), (12, 8))
        )
        # Nonzero origin; each heatmap value occupies a 2x2 slide block.
        np.testing.assert_array_equal(
            image[1, 2:12:2],
            [
                [0, 0, 255, 255],
                [0, 0, 255, 255],
                [128, 0, 128, 255],
                [255, 0, 0, 255],
                [255, 0, 0, 255],
            ],
        )
        assert not image[0, :, 3].any()
        assert not image[:, :2, 3].any()
        assert not image[3, 2:8, 3].any()  # nonfinite values
        assert image[3, 8, 3] == 255  # zero is valid
        assert image[3, 10, 3] == 0  # coverage excludes a finite value
        alternate = HeatmapStyle(0, 2, [[0, 0, 0, 255], [255, 255, 255, 255]])
        changed = pixels(
            renderer.render_region(overlay, metadata, (0, 0, 12, 8), (12, 8), alternate)
        )
        assert changed[1, 8, 0] == 128
        assert image[1, 8, 0] == 255
        assert replace(overlay, style=alternate).cache_token != overlay.cache_token
    finally:
        renderer.close()


def test_log_and_signed_color_mapping():
    style = HeatmapStyle(1, 100, [[0, 0, 0, 255], [255, 255, 255, 255]], "log")
    assert style.colorize(np.array([0, 1, 10, 100, 1000]))[:, 0].tolist() == [
        0,
        0,
        128,
        255,
        255,
    ]
    style = HeatmapStyle(
        -1, 1, [[0, 0, 255, 255], [255, 255, 255, 0], [255, 0, 0, 255]]
    )
    assert style.colorize(np.array([-1, 0, 1])).tolist() == [
        [0, 0, 255, 255],
        [255, 255, 255, 0],
        [255, 0, 0, 255],
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"vmin": True},
        {"vmin": float("nan")},
        {"vmax": float("inf")},
        {"vmin": 2},
        {"normalization": "auto"},
        {"normalization": "log"},
        {"colormap": [[0, 0, 0, 255]]},
        {"colormap": [[0, 0, 0, 256], [1, 2, 3, 4]]},
    ],
)
def test_invalid_display_rejected(case, change):
    _, manifest, payload = case
    payload["display"].update(change)
    manifest.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        load_heatmap_overlay_manifest(manifest)


@pytest.mark.parametrize(
    "change",
    [
        {"prediction": "../outside.tif"},
        {"full_coverage": True},
        {"mpp": [0, 1]},
        {"dimensions": [4, 2]},
        {"revision": ""},
        {"coverage": "values.tif"},
    ],
)
def test_invalid_fragment_rejected(case, change):
    _, manifest, payload = case
    payload["fragments"][0].update(change)
    manifest.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        load_overlay_manifest(manifest)


def test_overlapping_fragments_and_integer_raster_rejected(case):
    _, manifest, payload = case
    payload["fragments"] *= 2
    manifest.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="overlap"):
        load_overlay_manifest(manifest)
    payload["fragments"] = payload["fragments"][:1]
    payload["fragments"][0]["prediction"] = "coverage.tif"
    manifest.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="float32 or float64"):
        load_overlay_manifest(manifest)


@pytest.mark.anyio
async def test_heatmap_api_style_cache_and_mask_export(case, tmp_path):
    slide, manifest, _ = case
    app = create_app(
        {"case": slide},
        overlays={"case": {"probability": manifest}},
        reader=TiffReader(),
        upload_dir=tmp_path / "uploads",
        crop_output_dir=tmp_path / "crops",
        tile_size=4,
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        metadata = await client.get("/api/slides/case")
        record = metadata.json()["overlays"][0]
        assert record["encoding"] == "heatmap"
        assert record["display"]["vmax"] == 1
        base = "/iiif/3/case/overlays/probability"
        default_token = "h" + json.dumps(record["display"]).encode().hex()
        root = f"{base}/revision/{record['revision']}/style/{default_token}"
        assert (await client.get(root + "/info.json")).status_code == 200
        tile = await client.get(root + "/full/max/0/default.png")
        assert tile.status_code == 200
        assert (
            await client.get(
                root + "/full/max/0/default.png",
                headers={"If-None-Match": tile.headers["etag"]},
            )
        ).status_code == 304
        style = {"vmin": 0, "vmax": 2}
        token = "h" + json.dumps(style).encode().hex()
        styled = await client.get(
            base
            + f"/revision/{record['revision']}/style/{token}/full/max/0/default.png"
        )
        assert styled.status_code == 200
        assert styled.headers["etag"] != tile.headers["etag"]
        assert (
            await client.get(
                base + f"/revision/{record['revision']}/style/{token}/info.json"
            )
        ).status_code == 200
        for token in (
            "hzz",
            "h5b5d",
            "h" + json.dumps({**style, "vmin": 3}).encode().hex(),
        ):
            assert (
                await client.get(
                    base + f"/revision/{record['revision']}/style/{token}/info.json"
                )
            ).status_code == 400
        assert (
            await client.get(root.replace(record["revision"], "old") + "/info.json")
        ).status_code == 404
        crop = await client.post(
            "/api/slides/case/crops",
            json={
                "x": 0,
                "y": 0,
                "width": 4,
                "height": 4,
                "overlay_ids": ["probability"],
            },
        )
        assert crop.status_code == 400


def test_heatmap_pyramid_and_full_coverage(case):
    slide, manifest, _ = case
    path = manifest.parent / "pyramid.tif"
    with tifffile.TiffWriter(path) as writer:
        writer.write(
            np.zeros((4, 4), np.float64),
            subifds=1,
            photometric="minisblack",
            metadata=None,
        )
        writer.write(
            np.ones((2, 2), np.float64),
            subfiletype=1,
            photometric="minisblack",
            metadata=None,
        )
    overlay = replace(
        load_overlay_manifest(manifest),
        fragments=[
            OverlayFragment(
                HeatmapRasterSource(path),
                OverlayGeometry((0, 0), (2, 1), (4, 4)),
                "pyramid-1",
            )
        ],
    )
    with TiffReader() as reader:
        metadata = reader.metadata(slide)
    renderer = OverlayRenderer()
    try:
        # Anisotropic heatmap MPP: the 4x4 raster covers an 8x4 slide region.
        high = pixels(renderer.render_region(overlay, metadata, (0, 0, 8, 4), (8, 4)))
        low = pixels(renderer.render_region(overlay, metadata, (0, 0, 8, 4), (2, 2)))
        assert np.all(high == [0, 0, 255, 255])
        assert np.all(low == [255, 0, 0, 255])  # supplied reduced level, not a mean
        with pytest.raises(ValueError, match="MPP"):
            renderer.render_region(
                overlay, replace(metadata, mpp=None), (0, 0, 8, 4), (2, 2)
            )
    finally:
        renderer.close()


def test_log_narrow_range_and_nonfinite_style():
    low = 1e100
    high = np.nextafter(low, np.inf).item()
    style = HeatmapStyle(low, high, [[0, 0, 0, 255], [255, 255, 255, 255]], "log")
    assert style.colorize(np.array([low, high]))[:, 0].tolist() == [0, 255]
    with pytest.raises(ValueError):
        HeatmapStyle(0, 10**1000, [[0, 0, 0, 255], [255, 255, 255, 255]])
