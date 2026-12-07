from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import numpy as np
import pytest
import tifffile

pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx2")
from anyio import fail_after  # noqa: E402

from wsi_patchkit import TiffReader  # noqa: E402
from wsi_patchkit.web import (  # noqa: E402
    AnalysisRegistry,
    SlideAnalysis,
    create_app,
    load_analysis_manifest,
)
from wsi_patchkit.web.__main__ import SlideDirectoryScanner  # noqa: E402
from wsi_patchkit.web.analyses import (  # noqa: E402
    ANALYSIS_SCHEMA,
    MAX_BLOCKS,
    MAX_MANIFEST_BYTES,
    MAX_TABLE_COLUMNS,
    MAX_TEXT_FILE_BYTES,
    AnalysisDirectoryScanner,
)
from wsi_patchkit.web.auth import AdminAuth, hash_password  # noqa: E402
from wsi_patchkit.web.registry import SlideSource  # noqa: E402


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _write_slide(path: Path, *, with_mpp: bool = True) -> None:
    kwargs = (
        {"resolution": (40_000, 40_000), "resolutionunit": "CENTIMETER"}
        if with_mpp
        else {}
    )
    tifffile.imwrite(
        path,
        np.full((8, 8, 3), 128, dtype=np.uint8),
        photometric="rgb",
        metadata=None,
        **kwargs,
    )


def _write_gray(path: Path, array: np.ndarray) -> None:
    tifffile.imwrite(path, array, photometric="minisblack", metadata=None)


def test_load_minimal_text_and_text_file_manifest(tmp_path: Path) -> None:
    minimal = tmp_path / "minimal.json"
    minimal.write_text(
        json.dumps(
            {
                "schema": ANALYSIS_SCHEMA,
                "slide_id": "case-001",
                "analysis_id": "qc-summary",
                "revision": "run-001",
                "text": "组织占比：62.4%\r\n肿瘤概率 < 1%",
            }
        ),
        encoding="utf-8",
    )
    loaded = load_analysis_manifest(minimal)
    assert loaded.display_name == "qc-summary"
    assert loaded.order == 0
    assert loaded.initially_expanded is True
    assert loaded.public_metadata()["blocks"] == [
        {
            "type": "text",
            "tone": "default",
            "text": "组织占比：62.4%\n肿瘤概率 < 1%",
        }
    ]

    note_file = tmp_path / "notes.txt"
    note_file.write_bytes(b"Line 1\r\nLine 2\rLine 3")
    with_file = tmp_path / "analysis.json"
    with_file.write_text(
        json.dumps(
            {
                "schema": ANALYSIS_SCHEMA,
                "slide_id": "case-001",
                "analysis_id": "combined",
                "revision": "run-002",
                "text_file": "notes.txt",
                "blocks": [{"type": "list", "title": "提示", "items": ["A", "B"]}],
            }
        ),
        encoding="utf-8",
    )
    combined = load_analysis_manifest(with_file)
    assert combined.public_metadata()["blocks"] == [
        {"type": "text", "tone": "default", "text": "Line 1\nLine 2\nLine 3"},
        {"type": "list", "title": "提示", "items": ["A", "B"]},
    ]


def test_load_structured_blocks_and_provenance(tmp_path: Path) -> None:
    manifest = tmp_path / "analysis.json"
    manifest.write_text(
        json.dumps(
            {
                "schema": ANALYSIS_SCHEMA,
                "slide_id": "case-001",
                "analysis_id": "ki67-quant",
                "display_name": "Ki-67 量化结果",
                "revision": "run-003",
                "order": -5,
                "initially_expanded": False,
                "overlay_id": "nuclei",
                "summary": "阳性率 42.8% < 50%",
                "blocks": [
                    {
                        "type": "kv",
                        "title": "核心指标",
                        "items": [
                            {"label": "阳性率", "value": "42.8%", "note": "1,284/3,000"}
                        ],
                    },
                    {
                        "type": "table",
                        "title": "分区",
                        "columns": ["区域", "细胞数"],
                        "rows": [["核心", "2,100"], ["边缘", ""]],
                    },
                    {
                        "type": "text",
                        "tone": "warning",
                        "text": "<script>alert(1)</script> >= 20%",
                    },
                    {"type": "list", "items": ["项 1", "项 2"]},
                ],
                "provenance": {
                    "pipeline": "quant",
                    "threshold": 0.3,
                    "calibrated": False,
                    "tags": ["ihc", "v1"],
                },
            }
        ),
        encoding="utf-8",
    )
    analysis = load_analysis_manifest(manifest)
    metadata = analysis.public_metadata()
    assert metadata["id"] == "ki67-quant"
    assert metadata["order"] == -5
    assert metadata["initially_expanded"] is False
    assert metadata["overlay_id"] == "nuclei"
    assert metadata["summary"] == "阳性率 42.8% < 50%"
    assert metadata["blocks"][2]["text"] == "<script>alert(1)</script> >= 20%"
    assert metadata["provenance"] == {
        "pipeline": "quant",
        "threshold": "0.3",
        "calibrated": "false",
        "tags": '["ihc", "v1"]',
    }
    metadata["blocks"][0]["items"][0]["value"] = "mutated"
    assert analysis.public_metadata()["blocks"][0]["items"][0]["value"] == "42.8%"


def test_analysis_manifest_validation_rejects_invalid_inputs(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"outside-{tmp_path.name}.txt"
    outside.write_text("secret", encoding="utf-8")
    symlink = tmp_path / "link.txt"
    try:
        os.symlink(outside, symlink)
        has_symlink = True
    except OSError:
        has_symlink = False

    base = {
        "schema": ANALYSIS_SCHEMA,
        "slide_id": "case-001",
        "analysis_id": "metric",
        "revision": "r1",
    }
    invalid_payloads: list[dict[str, object]] = [
        {**base, "schema": "wrong/v1", "text": "ok"},
        {"schema": ANALYSIS_SCHEMA, "slide_id": "case-001", "analysis_id": "m"},
        base,
        {**base, "text": "inline", "text_file": "a.txt"},
        {**base, "blocks": [{"type": "markdown", "text": "# hi"}]},
        {**base, "blocks": [{"type": "text", "tone": "danger", "text": "hi"}]},
        {
            **base,
            "blocks": [
                {
                    "type": "kv",
                    "items": [{"label": "a", "value": "1", "extra": "x"}],
                }
            ],
        },
        {
            **base,
            "blocks": [
                {
                    "type": "table",
                    "columns": ["A", "B"],
                    "rows": [["only-one"]],
                }
            ],
        },
        {**base, "text": "bad\x00char"},
        {**base, "text_file": "../outside.txt"},
        {
            **base,
            "blocks": [{"type": "text", "text": "x"}] * (MAX_BLOCKS + 1),
        },
        {
            **base,
            "blocks": [
                {
                    "type": "table",
                    "columns": [f"c{i}" for i in range(MAX_TABLE_COLUMNS + 1)],
                    "rows": [],
                }
            ],
        },
        {**base, "text": "ok", "provenance": {}},
    ]
    if has_symlink:
        invalid_payloads.append({**base, "text_file": "link.txt"})

    path = tmp_path / "analysis.json"
    for payload in invalid_payloads:
        path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(ValueError):
            load_analysis_manifest(path)

    path.write_text(
        '{"schema":"wsi-patchkit-analysis/v1","slide_id":"c","analysis_id":"a",'
        '"revision":"r","text":"ok","provenance":{"x":NaN}}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="non-finite"):
        load_analysis_manifest(path)

    oversized_text = tmp_path / "big.txt"
    oversized_text.write_bytes(b"a" * (MAX_TEXT_FILE_BYTES + 1))
    path.write_text(
        json.dumps({**base, "text_file": "big.txt"}), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="exceeds"):
        load_analysis_manifest(path)

    path.write_bytes(b" " * (MAX_MANIFEST_BYTES + 1))
    with pytest.raises(ValueError, match="exceeds"):
        load_analysis_manifest(path)


def test_analysis_ordering_aliases_and_slide_without_mpp(tmp_path: Path) -> None:
    slide = tmp_path / "sample-stem.tif"
    _write_slide(slide, with_mpp=False)
    first = SlideAnalysis(
        slide_id="case-public",
        analysis_id="beta",
        display_name="Beta",
        revision="r1",
        order=1,
        blocks=[{"type": "text", "text": "second"}],
    )
    second = SlideAnalysis(
        slide_id="case-public",
        analysis_id="alpha",
        display_name="Alpha",
        revision="r1",
        order=0,
        blocks=[{"type": "text", "text": "first"}],
    )
    registry = AnalysisRegistry(
        {"case-public": {"beta": first, "alpha": second}},
        slide_ids=["case-public"],
    )
    assert list(registry.for_slide("case-public")) == ["alpha", "beta"]

    root = tmp_path / "outputs"
    root.mkdir()
    (root / "analysis.json").write_text(
        json.dumps(
            {
                "schema": ANALYSIS_SCHEMA,
                "slide_id": "sample-stem",
                "analysis_id": "qc",
                "revision": "r1",
                "text": "no mpp required",
            }
        ),
        encoding="utf-8",
    )
    scanner = AnalysisDirectoryScanner([], [root])
    scanned = scanner.scan(
        {"case-public": SlideSource(slide)},
        aliases={},
        reserved=set(),
        initial=True,
    )
    assert scanned["case-public"]["qc"].slide_id == "case-public"


@pytest.mark.anyio
async def test_co_located_and_hot_reload_analyses_under_overlay_roots(
    tmp_path: Path,
) -> None:
    slide = tmp_path / "case-001.tif"
    _write_slide(slide)
    root = tmp_path / "overlays"
    co_dir = root / "co-located"
    co_dir.mkdir(parents=True)

    mask_path = co_dir / "mask.tif"
    _write_gray(mask_path, np.zeros((4, 4), dtype=np.uint8))
    (co_dir / "prediction.json").write_text(
        json.dumps(
            {
                "schema": "wsi-patchkit-overlay/v1",
                "slide_id": "case-001",
                "overlay_id": "tissue",
                "encoding": "indexed",
                "classes": [{"id": 0, "name": "Bg", "rgba": [0, 0, 0, 0]}],
                "fragments": [
                    {
                        "prediction": "mask.tif",
                        "full_coverage": True,
                        "origin_um": [0, 0],
                        "mpp": [0.25, 0.25],
                        "dimensions": [4, 4],
                        "revision": "r1",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (co_dir / "analysis.json").write_text(
        json.dumps(
            {
                "schema": ANALYSIS_SCHEMA,
                "slide_id": "case-001",
                "analysis_id": "tissue-stats",
                "overlay_id": "tissue",
                "revision": "r1",
                "text": "Co-located summary",
            }
        ),
        encoding="utf-8",
    )
    explicit_analysis = tmp_path / "explicit-analysis.json"
    explicit_analysis.write_text(
        json.dumps(
            {
                "schema": ANALYSIS_SCHEMA,
                "slide_id": "case-001",
                "analysis_id": "explicit-qc",
                "revision": "r1",
                "order": -1,
                "text": "Explicit summary",
            }
        ),
        encoding="utf-8",
    )

    no_overlay_slide = tmp_path / "only-analysis.tif"
    _write_slide(no_overlay_slide, with_mpp=False)

    app = create_app(
        {"case-001": slide, "only-analysis": no_overlay_slide},
        overlay_paths=[explicit_analysis],
        overlay_roots=[root],
        overlay_scan_interval=0.02,
        reader_pool_size=1,
        reader=TiffReader(),
        upload_dir=tmp_path / "uploads",
        crop_output_dir=tmp_path / "crops",
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        slides = (await client.get("/api/slides")).json()
        assert slides == [
            {"id": "case-001", "has_predictions": True},
            {"id": "only-analysis", "has_predictions": False},
        ]
        meta = (await client.get("/api/slides/case-001")).json()
        assert [item["id"] for item in meta["overlays"]] == ["tissue"]
        assert [item["id"] for item in meta["analyses"]] == [
            "explicit-qc",
            "tissue-stats",
        ]

        async def wait_analyses(slide_id: str, matches):
            with fail_after(5):
                while True:
                    response = await client.get(f"/api/slides/{slide_id}/analyses")
                    assert response.status_code == 200
                    assert response.headers["cache-control"] == "no-store"
                    data = response.json()
                    if matches(data):
                        return data
                    await asyncio.sleep(0.02)

        dynamic_dir = root / "dynamic"
        dynamic_dir.mkdir()
        text_file = dynamic_dir / "report.txt"
        text_file.write_text("Initial metric: 10%", encoding="utf-8")
        dynamic_manifest = dynamic_dir / "analysis.json"
        dynamic_manifest.write_text(
            json.dumps(
                {
                    "schema": ANALYSIS_SCHEMA,
                    "slide_id": "only-analysis",
                    "analysis_id": "slide-qc",
                    "revision": "r1",
                    "text_file": "report.txt",
                }
            ),
            encoding="utf-8",
        )
        [added] = await wait_analyses("only-analysis", bool)
        assert added["blocks"][0]["text"] == "Initial metric: 10%"
        slides_after = (await client.get("/api/slides")).json()
        assert slides_after[1] == {"id": "only-analysis", "has_predictions": True}

        text_file.write_text("Updated metric: 25%", encoding="utf-8")
        [updated] = await wait_analyses(
            "only-analysis",
            lambda rows: rows and rows[0]["cache_token"] != added["cache_token"],
        )
        assert updated["blocks"][0]["text"] == "Updated metric: 25%"

        dynamic_manifest.write_text("{broken json", encoding="utf-8")
        await asyncio.sleep(0.08)
        retained = (await client.get("/api/slides/only-analysis/analyses")).json()
        assert retained == [updated]

        dynamic_manifest.unlink()
        await wait_analyses("only-analysis", lambda rows: not rows)
        assert (await client.get("/api/slides/only-analysis")).json()["analyses"] == []


@pytest.mark.anyio
async def test_analyses_respect_session_and_file_access_isolation(
    tmp_path: Path,
) -> None:
    root = tmp_path / "slides"
    group = root / "shared"
    group.mkdir(parents=True)
    slide = group / "case-001.tif"
    _write_slide(slide)
    analysis = SlideAnalysis(
        slide_id="case-001",
        analysis_id="summary",
        revision="r1",
        blocks=[{"type": "text", "text": "restricted metric"}],
    )
    password = "analysis access password"
    digest = hash_password(password)
    auth = AdminAuth("admin", digest, database_path=tmp_path / "auth.sqlite3")
    app = create_app(
        {"case-001": slide},
        analyses={"case-001": {"summary": analysis}},
        slide_scanner=SlideDirectoryScanner([root], {"case-001": slide}),
        auth=auth,
        upload_dir=tmp_path / "uploads",
        crop_output_dir=tmp_path / "crops",
    )

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        url = "/api/slides/case-001/analyses"
        assert (await client.get(url)).status_code == 401
        reviewer = app.state.auth_store.create_user("reviewer", digest)
        login_res = await client.post(
            "/api/auth/login",
            json={"username": "reviewer", "password": password},
            headers={"Origin": "http://testserver"},
        )
        assert login_res.status_code == 200
        assert (await client.get(url)).status_code == 404

        [shared] = app.state.file_access.refresh_groups()
        app.state.auth_store.review_user(reviewer["id"], group_ids=[shared["id"]])
        allowed = await client.get(url)
        assert allowed.status_code == 200
        assert allowed.headers["cache-control"] == "no-store"
        assert allowed.json()[0]["blocks"][0]["text"] == "restricted metric"
