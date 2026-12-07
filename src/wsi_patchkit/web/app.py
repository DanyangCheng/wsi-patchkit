"""Optional FastAPI application serving IIIF tiles and the WSI viewer."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from functools import lru_cache
from io import BytesIO
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar
from urllib.parse import parse_qs, quote
from zipfile import ZIP_STORED, ZipFile

from PIL import Image
from tifffile import TiffFileError

if TYPE_CHECKING:
    from .__main__ import SlideDirectoryScanner

try:
    from fastapi import FastAPI, HTTPException, Query, Request
    from fastapi.responses import (
        FileResponse,
        HTMLResponse,
        JSONResponse,
        Response,
        StreamingResponse,
    )
    from starlette.background import BackgroundTask
except ImportError as error:  # pragma: no cover - exercised without the web extra
    raise ImportError(
        "The WSI viewer requires the 'web' extra: uv sync --extra web"
    ) from error

from ..io import AutoSlideReader, SlideReader
from ..io.image import IMAGE_EXTENSIONS
from ..tiles import TileRenderer, iiif_scale_factors
from ..types import SlideMetadata, as_mpp
from .access import FileAccess, namespace, private_directory
from .analyses import AnalysisDirectoryScanner, AnalysisRegistry, SlideAnalysis
from .auth import AdminAuth, install_auth
from .crops import CropJobQueue, crop_output
from .detections import DetectionOverlay, bounds
from .exporters import CropBundle, ExporterRegistry
from .heatmaps import HeatmapOverlay, HeatmapStyle
from .mask_edits import mask_edit_key, read_mask_edit, validate_mask_edit
from .overlay_reload import OverlayDirectoryScanner
from .overlays import RGBA, IndexedOverlay, OverlayRegistry, OverlayRenderer
from .personal_store import PersonalStore
from .registry import SlideRegistry, SlideSource, valid_public_id
from .slide_events import (
    SlideEvents,
    SlideMutationNotifications,
    watch_slide_directories,
)
from .workers import TileWorkerPool

_STATIC_DIR = Path(__file__).with_name("static")
_LOGGER = logging.getLogger(__name__)
_STATIC_ASSETS = {
    "analyses.js": (_STATIC_DIR / "analyses.js").read_bytes(),
    "annotations.js": (_STATIC_DIR / "annotations.js").read_bytes(),
    "annotations.css": (_STATIC_DIR / "annotations.css").read_bytes(),
    "viewer-crops.js": (_STATIC_DIR / "viewer-crops.js").read_bytes(),
    "personal.js": (_STATIC_DIR / "personal.js").read_bytes(),
    "personal.css": (_STATIC_DIR / "personal.css").read_bytes(),
    "register.js": (_STATIC_DIR / "register.js").read_bytes(),
    "users.js": (_STATIC_DIR / "users.js").read_bytes(),
    "users.css": (_STATIC_DIR / "users.css").read_bytes(),
    "auth.js": (_STATIC_DIR / "auth.js").read_bytes(),
    "login.js": (_STATIC_DIR / "login.js").read_bytes(),
    "login.css": (_STATIC_DIR / "login.css").read_bytes(),
    "app.js": (_STATIC_DIR / "app.js").read_bytes(),
    "styles.css": (_STATIC_DIR / "styles.css").read_bytes(),
    "crops.js": (_STATIC_DIR / "crops.js").read_bytes(),
    "crop-exports.js": (_STATIC_DIR / "crop-exports.js").read_bytes(),
    "crops.css": (_STATIC_DIR / "crops.css").read_bytes(),
}
_INDEX_HTML = (_STATIC_DIR / "index.html").read_text(encoding="utf-8")
_CROPS_HTML = (_STATIC_DIR / "crops.html").read_text(encoding="utf-8")
_CROP_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
_CROP_IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png"})
_UPLOAD_EXTENSIONS = IMAGE_EXTENSIONS | frozenset(
    {
        ".bif",
        ".btf",
        ".btiff",
        ".kfb",
        ".ndpi",
        ".qptiff",
        ".scn",
        ".svs",
        ".tif",
        ".tiff",
    }
)


def _upload_name(filename: str) -> str:
    if not filename or filename != Path(filename).name or "\\" in filename:
        raise ValueError("filename must be a file name without directories")
    suffix = Path(filename).suffix.lower()
    if suffix not in _UPLOAD_EXTENSIONS:
        raise ValueError("unsupported slide file extension")
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename).stem)
    stem = stem.strip("._-")[: 128 - len(suffix) - len("upload_")]
    return f"{stem or 'slide'}{suffix}"


def _overlay_palette(
    overlay: IndexedOverlay | HeatmapOverlay, style: str | None
) -> dict[int, RGBA] | HeatmapStyle | None:
    if style is None:
        return None
    if isinstance(overlay, HeatmapOverlay):
        try:
            if len(style) > 16384 or not style.startswith("h"):
                raise ValueError("invalid heatmap style")
            overrides = json.loads(bytes.fromhex(style[1:]))
            if not isinstance(overrides, dict):
                raise ValueError("invalid heatmap style")
            return HeatmapStyle.from_payload(
                {**overlay.style.public_metadata(), **overrides}
            )
        except (ValueError, TypeError, UnicodeError) as error:
            raise HTTPException(
                status_code=400, detail="invalid heatmap style"
            ) from error
    if (
        len(style) != 8 * len(overlay.classes)
        or re.fullmatch(r"[0-9a-fA-F]+", style) is None
    ):
        raise HTTPException(status_code=400, detail="invalid overlay palette")
    palette: dict[int, RGBA] = {}
    for index, item in enumerate(overlay.classes):
        rgba = bytes.fromhex(style[index * 8 : index * 8 + 8])
        palette[item.id] = (rgba[0], rgba[1], rgba[2], rgba[3])
    return palette


T = TypeVar("T")


async def _run_while_connected(
    workers: TileWorkerPool,
    request: Request,
    function: Callable[..., T],
    /,
    *args: object,
    **kwargs: object,
) -> T:
    """Cancel queued blocking work after the HTTP client disconnects."""
    work = asyncio.create_task(workers.run(function, *args, **kwargs))
    try:
        while not work.done():
            if await request.is_disconnected():
                work.cancel()
                with suppress(asyncio.CancelledError):
                    await work
                raise asyncio.CancelledError
            await asyncio.sleep(0.01)
        return work.result()
    finally:
        if not work.done():
            work.cancel()


def _public_metadata(
    slide_id: str,
    metadata: SlideMetadata,
    *,
    overlays: list[dict[str, object]] | None = None,
    analyses: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "id": slide_id,
        "width": metadata.dimensions[0],
        "height": metadata.dimensions[1],
        "mpp": metadata.mpp,
        "vendor": metadata.vendor,
        "levels": [
            {
                "level": level.level,
                "width": level.dimensions[0],
                "height": level.dimensions[1],
                "downsample": level.downsample,
                "mpp": level.mpp,
            }
            for level in metadata.levels
        ],
        "overlays": overlays or [],
        "analyses": analyses or [],
    }


def _parse_region(value: str, dimensions: tuple[int, int]) -> tuple[int, int, int, int]:
    if value == "full":
        return 0, 0, dimensions[0], dimensions[1]
    try:
        parts = tuple(int(part) for part in value.split(","))
    except ValueError as error:
        raise ValueError("region must be 'full' or x,y,width,height") from error
    if len(parts) != 4:
        raise ValueError("region must be 'full' or x,y,width,height")
    x, y, width, height = parts
    if x < 0 or y < 0 or width < 1 or height < 1:
        raise ValueError("region coordinates must be non-negative and sized")
    return x, y, width, height


def _parse_size(value: str, region: tuple[int, int, int, int]) -> tuple[int, int]:
    region_width, region_height = region[2:]
    if value == "max":
        return region_width, region_height
    parts = value.split(",")
    if len(parts) != 2 or (not parts[0] and not parts[1]):
        raise ValueError("size must be 'max', width, ,height, or width,height")
    try:
        width = int(parts[0]) if parts[0] else None
        height = int(parts[1]) if parts[1] else None
    except ValueError as error:
        raise ValueError("size values must be integers") from error
    if width is not None and width < 1 or height is not None and height < 1:
        raise ValueError("size values must be positive")
    if width is None:
        assert height is not None
        width = max(1, round(height * region_width / region_height))
    if height is None:
        height = max(1, round(width * region_height / region_width))
    return width, height


def _crop_integer(payload: Mapping[str, object], name: str) -> int:
    value = payload.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return value


def _crop_level(payload: Mapping[str, object], metadata: SlideMetadata) -> int:
    level = payload.get("level", 0)
    if isinstance(level, bool) or not isinstance(level, int):
        raise ValueError("level must be an integer")
    if level < 0 or level >= len(metadata.levels):
        raise ValueError("level does not exist for this slide")
    return level


def _crop_filename(
    payload: Mapping[str, object],
    *,
    slide_id: str,
    region: tuple[int, int, int, int],
    image_format: str,
) -> str:
    extension = "jpg" if image_format == "jpg" else "png"
    requested = payload.get("filename")
    if requested is None or requested == "":
        x, y, width, height = region
        token = uuid.uuid4().hex[:10]
        return f"{slide_id}_x{x}_y{y}_w{width}_h{height}_{token}.{extension}"
    if not isinstance(requested, str) or not _CROP_FILENAME.fullmatch(requested):
        raise ValueError(
            "filename must use 1-200 letters, numbers, dots, dashes, or underscores"
        )
    path = Path(requested)
    if path.suffix.lower() not in (".jpg", ".jpeg", ".png"):
        requested = f"{requested}.{extension}"
    elif path.suffix.lower() not in (
        {".jpg", ".jpeg"} if extension == "jpg" else {".png"}
    ):
        raise ValueError("filename extension must match format")
    return requested


def create_app(
    slides: Mapping[str, SlideSource | str | Path],
    *,
    overlays: Mapping[
        str,
        Mapping[str, IndexedOverlay | HeatmapOverlay | DetectionOverlay | str | Path],
    ]
    | None = None,
    analyses: Mapping[str, Mapping[str, SlideAnalysis | str | Path]] | None = None,
    overlay_paths: Sequence[str | Path] = (),
    overlay_roots: Sequence[str | Path] = (),
    overlay_scan_interval: float = 5.0,
    source_mpp: float | None = None,
    manifest_slide_id_aliases: Mapping[str, str] | None = None,
    reader: SlideReader | None = None,
    reader_factory: Callable[[], SlideReader] | None = None,
    reader_pool_size: int = 4,
    reader_cache_size: int = 1,
    kfb_index_cache_dir: str | Path | None = ".cache/kfb-index",
    kfb_tile_cache_size: int = 128,
    tile_workers: int | None = None,
    tile_size: int = 256,
    cache_size: int = 512,
    jpeg_quality: int = 85,
    max_output_pixels: int = 16_777_216,
    cache_control: str = "private, max-age=3600",
    crop_output_dir: str | Path = "crops",
    crop_workers: int = 1,
    crop_exporters: ExporterRegistry | None = None,
    crop_history_days: int = 90,
    crop_history_limit: int = 5000,
    slide_scanner: SlideDirectoryScanner | None = None,
    upload_dir: str | Path = "uploads",
    max_upload_bytes: int = 32 * 1024**3,
    auth: AdminAuth | None = None,
) -> FastAPI:
    """Create a self-contained WSI viewer for an explicit slide registry."""
    if not math.isfinite(overlay_scan_interval) or overlay_scan_interval < 0:
        raise ValueError("overlay_scan_interval must be finite and non-negative")
    if tile_size < 1:
        raise ValueError("tile_size must be positive")
    if reader_cache_size < 1 or kfb_tile_cache_size < 0:
        raise ValueError("invalid reader cache size")
    if reader is not None and reader_factory is not None:
        raise ValueError("provide reader or reader_factory, not both")
    if crop_workers < 1:
        raise ValueError("crop_workers must be positive")
    if crop_history_days < 1 or crop_history_limit < 1:
        raise ValueError("crop history limits must be positive")
    if max_upload_bytes < 1:
        raise ValueError("max_upload_bytes must be positive")
    default_mpp = None if source_mpp is None else as_mpp(source_mpp, name="source_mpp")
    upload_directory = Path(upload_dir).expanduser().resolve()
    if upload_directory.exists() and not upload_directory.is_dir():
        raise NotADirectoryError(upload_directory)
    initial_slides = dict(slides)
    uploaded_sources: dict[str, SlideSource] = {}
    scanned_sources: dict[Path, SlideSource] = {}
    relative_paths = slide_scanner.relative_paths() if slide_scanner is not None else {}
    slide_events = SlideEvents()
    for path in sorted(upload_directory.iterdir()) if upload_directory.is_dir() else ():
        if (
            path.name.startswith(".upload-")
            or not path.is_file()
            or path.suffix.lower() not in _UPLOAD_EXTENSIONS
        ):
            continue
        slide_id = f"upload_{path.name}"
        if slide_id in initial_slides:
            continue
        try:
            valid_public_id(slide_id, name="uploaded slide ID")
            uploaded_sources[slide_id] = SlideSource(path)
        except (OSError, ValueError):
            _LOGGER.warning("Skipping invalid uploaded slide %s", path)
    registry = SlideRegistry({**initial_slides, **uploaded_sources}, allow_empty=True)
    upload_lock = asyncio.Lock()
    overlay_registry = OverlayRegistry(
        overlays,
        slide_ids=tuple(registry),
        manifest_slide_id_aliases=manifest_slide_id_aliases,
    )
    overlay_scanner = OverlayDirectoryScanner(overlay_paths, overlay_roots)
    analysis_registry = AnalysisRegistry(
        analyses,
        slide_ids=tuple(registry),
        manifest_slide_id_aliases=manifest_slide_id_aliases,
    )
    analysis_scanner = AnalysisDirectoryScanner(overlay_paths, overlay_roots)
    overlay_aliases = dict(manifest_slide_id_aliases or {})
    reserved_overlays = {
        (slide_id, layer.overlay_id) for slide_id, layer in overlay_registry
    }
    reserved_analyses = {
        (slide_id, item.analysis_id) for slide_id, item in analysis_registry
    }
    if overlay_paths or overlay_roots:
        overlay_registry.replace_discovered(
            overlay_scanner.scan(
                registry,
                aliases=overlay_aliases,
                reserved=reserved_overlays,
                initial=True,
            )
        )
        analysis_registry.replace_discovered(
            analysis_scanner.scan(
                registry,
                aliases=overlay_aliases,
                reserved=reserved_analyses,
                initial=True,
            )
        )
    crop_directory = Path(crop_output_dir).expanduser().resolve()
    if reader is not None:
        renderer = TileRenderer(
            reader,
            cache_size=cache_size,
            jpeg_quality=jpeg_quality,
            max_output_pixels=max_output_pixels,
        )
    else:
        renderer = TileRenderer(
            reader_factory=reader_factory
            or (
                lambda: AutoSlideReader(
                    cache_size=reader_cache_size,
                    kfb_index_cache_dir=kfb_index_cache_dir,
                    kfb_tile_cache_size=kfb_tile_cache_size,
                )
            ),
            reader_pool_size=reader_pool_size,
            cache_size=cache_size,
            jpeg_quality=jpeg_quality,
            max_output_pixels=max_output_pixels,
        )
    # Image.open lazily imports format plugins. Initialize them before serving
    # requests so first tile reads do not perform imports in rendering threads.
    _LOGGER.debug("Pillow plugin initialization BEGIN")
    Image.init()
    _LOGGER.debug("Pillow plugin initialization END")
    worker_count = reader_pool_size if tile_workers is None else tile_workers
    workers = TileWorkerPool(worker_count)
    discovery_workers = TileWorkerPool(1)
    metadata_workers = TileWorkerPool(min(2, worker_count))
    overlay_workers = TileWorkerPool(max(1, worker_count // 2))
    personal_database = (
        Path(auth.database_path).expanduser().resolve()
        if auth is not None and auth.database_path is not None
        else crop_directory.parent / ".workbench" / f"{crop_directory.name}.sqlite3"
    )
    personal_store = PersonalStore(personal_database)
    overlay_renderer = OverlayRenderer(
        reader_pool_size=reader_pool_size,
        cache_size=cache_size,
        max_output_pixels=max_output_pixels,
    )
    crop_jobs = CropJobQueue(
        renderer,
        crop_directory,
        worker_count=crop_workers,
        store=personal_store,
        history_days=crop_history_days,
        history_limit=crop_history_limit,
        overlay_renderer=overlay_renderer,
    )
    exporters = crop_exporters if crop_exporters is not None else ExporterRegistry()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        watchers = []
        if slide_scanner is not None and slide_scanner.directories:
            watchers.append(
                asyncio.create_task(
                    watch_slide_directories(slide_scanner, refresh_slides)
                )
            )
        if (overlay_paths or overlay_roots) and overlay_scan_interval > 0:
            watchers.append(asyncio.create_task(watch_overlays()))
        try:
            yield
        finally:
            for watcher in watchers:
                watcher.cancel()
            for watcher in watchers:
                with suppress(asyncio.CancelledError):
                    await watcher
            if auth is not None:
                app.state.auth_store.close()
            crop_jobs.close()
            personal_store.close()
            discovery_workers.close()
            metadata_workers.close()
            overlay_workers.close()
            overlay_renderer.close()
            overlay_registry.close()
            workers.close()
            renderer.close()

    app = FastAPI(title="wsi-patchkit viewer", lifespan=lifespan)
    install_auth(app, auth)
    app.add_middleware(SlideMutationNotifications, events=slide_events)
    file_access = None
    if auth is not None:
        file_access = FileAccess(
            app.state.auth_store,
            registry,
            slide_scanner.directories if slide_scanner is not None else (),
            upload_directory,
            crop_directory,
        )
        app.state.file_access = file_access
    app.state.slide_registry = registry
    app.state.overlay_registry = overlay_registry
    app.state.analysis_registry = analysis_registry
    app.state.overlay_renderer = overlay_renderer
    app.state.tile_renderer = renderer
    app.state.tile_workers = workers
    app.state.discovery_workers = discovery_workers
    app.state.metadata_workers = metadata_workers
    app.state.overlay_workers = overlay_workers
    app.state.crop_output_dir = crop_directory
    app.state.crop_jobs = crop_jobs
    app.state.crop_exporters = exporters
    app.state.upload_dir = upload_directory
    with personal_store.lock:
        app.state.trashed_slides = {
            row[0]
            for row in personal_store.db.execute(
                "SELECT key FROM personal_records WHERE kind='trash'"
            )
        }

    def load_private_uploads() -> None:
        if auth is None:
            return
        changed = False
        for record in app.state.auth_store.all_uploads():
            directory = private_directory(upload_directory, record["user_id"])
            filename = record["filename"]
            if filename != Path(filename).name:
                continue
            path = directory / filename
            if path.is_file() and not path.is_symlink():
                source = SlideSource(path)
                if uploaded_sources.get(record["id"]) != source:
                    uploaded_sources[record["id"]] = source
                    changed = True
        if changed:
            registry.replace({**dict(registry), **uploaded_sources})

    load_private_uploads()

    def publish_slides(scanned: Mapping[str, SlideSource | str | Path]) -> None:
        uploaded_paths = {source.path for source in uploaded_sources.values()}
        merged = {}
        for slide_id, source in scanned.items():
            path = (
                source.path
                if isinstance(source, SlideSource)
                else Path(source).resolve()
            )
            if path not in uploaded_paths:
                merged[slide_id] = source
        merged.update(uploaded_sources)
        registry.replace(merged)

    def source_for(slide_id: str) -> SlideSource:
        if slide_id in app.state.trashed_slides:
            raise HTTPException(status_code=404, detail="slide is in recycle bin")
        try:
            source = registry[slide_id]
        except KeyError as error:
            raise HTTPException(status_code=404, detail="unknown slide") from error
        return source

    def scan_slides():
        # Fetch both snapshots on the discovery thread: relative_paths() also
        # takes the scanner lock and must not block the ASGI event loop.
        nonlocal scanned_sources
        assert slide_scanner is not None
        snapshot = {}
        sources = {}
        for slide_id, path in slide_scanner.refresh(force=True).items():
            source = scanned_sources.get(path)
            if source is None:
                source = SlideSource(path)
            sources[path] = source
            snapshot[slide_id] = source
        scanned_sources = sources
        return snapshot, slide_scanner.relative_paths(), slide_scanner.pending

    async def refresh_slides() -> bool:
        nonlocal relative_paths
        scanned, paths, pending = await discovery_workers.run(scan_slides)
        previous = dict(registry)
        publish_slides(scanned)
        changed = dict(registry) != previous or paths != relative_paths
        relative_paths = paths
        if changed:
            slide_events.notify()
        return pending

    def read_slide_metadata(source: SlideSource) -> tuple[SlideSource, SlideMetadata]:
        metadata = renderer.metadata(source.path, source_mpp=source.source_mpp)
        if metadata.mpp is None and default_mpp is not None:
            source = SlideSource(source.path, source_mpp=default_mpp)
            metadata = renderer.metadata(source.path, source_mpp=source.source_mpp)
        return source, metadata

    def validate_reloaded_overlay(
        source: SlideSource, overlay: IndexedOverlay | HeatmapOverlay | DetectionOverlay
    ) -> None:
        _, metadata = read_slide_metadata(source)
        overlay.validate_slide(metadata)

    def scan_overlays():
        slides_snapshot = dict(registry)
        return (
            overlay_scanner.scan(
                slides_snapshot,
                aliases=overlay_aliases,
                reserved=reserved_overlays,
                validate=validate_reloaded_overlay,
            ),
            analysis_scanner.scan(
                slides_snapshot,
                aliases=overlay_aliases,
                reserved=reserved_analyses,
            ),
        )

    async def watch_overlays() -> None:
        while True:
            try:
                overlay_snapshot, analysis_snapshot = await discovery_workers.run(
                    scan_overlays
                )
                overlay_changed = overlay_registry.replace_discovered(overlay_snapshot)
                analysis_changed = analysis_registry.replace_discovered(
                    analysis_snapshot
                )
                if overlay_changed or analysis_changed:
                    slide_events.notify()
            except (OSError, ValueError):
                _LOGGER.exception("Unable to scan overlay directories")
            await asyncio.sleep(overlay_scan_interval)

    def metadata_for(slide_id: str) -> tuple[SlideSource, SlideMetadata]:
        source = source_for(slide_id)
        try:
            source, metadata = read_slide_metadata(source)
        except (ImportError, OSError, RuntimeError, ValueError, TiffFileError) as error:
            _LOGGER.exception("Unable to read registered slide %s", slide_id)
            raise HTTPException(
                status_code=422,
                detail="registered slide could not be opened",
            ) from error
        for overlay in overlay_registry.for_slide(slide_id).values():
            try:
                overlay.validate_slide(metadata)
            except ValueError as error:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"registered overlay {overlay.overlay_id!r} is incompatible "
                        f"with its slide: {error}"
                    ),
                ) from error
        return source, metadata

    def validate_uploaded_slide(path: Path) -> None:
        # Validation must release all handles before renaming a temporary
        # upload on Windows. Do not pollute serving caches with temporary IDs.
        validator = TileRenderer(
            reader_factory=reader_factory or AutoSlideReader,
            reader_pool_size=1,
            cache_size=0,
        )
        try:
            metadata = validator.metadata(path)
            width = min(16, metadata.dimensions[0])
            height = min(16, metadata.dimensions[1])
            validator.render_region(path, (0, 0, width, height), (width, height))
        finally:
            validator.close()

    def overlay_for(
        slide_id: str, overlay_id: str
    ) -> IndexedOverlay | HeatmapOverlay | DetectionOverlay:
        source_for(slide_id)
        try:
            return overlay_registry.get(slide_id, overlay_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail="unknown overlay") from error

    @app.get("/", include_in_schema=False)
    async def index() -> HTMLResponse:
        return HTMLResponse(_INDEX_HTML)

    @app.get("/personal", include_in_schema=False)
    async def personal_page() -> HTMLResponse:
        return HTMLResponse((_STATIC_DIR / "personal.html").read_text("utf-8"))

    @app.get("/crops", include_in_schema=False)
    async def crop_manager() -> HTMLResponse:
        return HTMLResponse(_CROPS_HTML)

    @app.get("/static/{asset_name}", include_in_schema=False)
    async def static_asset(asset_name: str) -> Response:
        try:
            content = _STATIC_ASSETS[asset_name]
        except KeyError as error:
            raise HTTPException(status_code=404, detail="unknown asset") from error
        media_type = "text/javascript" if asset_name.endswith(".js") else "text/css"
        return Response(
            content,
            media_type=media_type,
            headers={"Cache-Control": "no-cache"},
        )

    def saved_crop_path(filename: str, owner: str | None = None) -> Path:
        if (
            not _CROP_FILENAME.fullmatch(filename)
            or Path(filename).name != filename
            or Path(filename).suffix.lower() not in _CROP_IMAGE_EXTENSIONS
        ):
            raise HTTPException(status_code=404, detail="unknown crop")
        path = private_directory(crop_directory, owner) / filename
        if path.is_symlink() or not path.is_file():
            raise HTTPException(status_code=404, detail="unknown crop")
        return path

    def crop_filenames(
        payload: Mapping[str, object], owner: str | None = None
    ) -> list[str]:
        value = payload.get("filenames")
        if not isinstance(value, list) or not value:
            raise HTTPException(
                status_code=400,
                detail="filenames must be a non-empty list",
            )
        if any(not isinstance(filename, str) for filename in value):
            raise HTTPException(status_code=400, detail="invalid crop filename")
        filenames = list(dict.fromkeys(value))
        for filename in filenames:
            try:
                saved_crop_path(filename, owner)
            except HTTPException as error:
                if error.status_code != 404:
                    raise
                _LOGGER.warning(
                    "Requested crop unavailable: filename=%r owner=%r", filename, owner
                )
                raise HTTPException(
                    404, f"裁剪文件不可用：{filename}。请刷新列表后重新选择。"
                ) from error
        return filenames

    def create_crop_archive(
        filenames: list[str],
        owner: str | None = None,
        include_manifest: bool = False,
        label_format: str = "indexed-png",
        include_images: bool = True,
    ) -> str:
        descriptor, archive_name = tempfile.mkstemp(
            prefix=".crop-download-",
            suffix=".zip",
            dir=private_directory(crop_directory, owner),
        )
        os.close(descriptor)
        try:
            with ZipFile(archive_name, "w", compression=ZIP_STORED) as archive:
                bundles = []
                for filename in filenames:
                    image = saved_crop_path(filename, owner)
                    if include_images:
                        archive.write(image, arcname=filename)
                    bundles.append(
                        CropBundle(image, image.with_name(filename + ".labels"))
                    )
                exporters.export_many(label_format, bundles, archive)
                if include_manifest:
                    records = crop_jobs.provenance_for(filenames, owner)
                    archive.writestr(
                        "manifest.json",
                        json.dumps(
                            {
                                "version": 1,
                                "coordinate_system": "selected_native_level_pixels",
                                "crops": records,
                            },
                            ensure_ascii=False,
                            indent=2,
                        ),
                    )
        except ValueError as error:
            Path(archive_name).unlink(missing_ok=True)
            raise HTTPException(400, str(error)) from error
        except Exception:
            Path(archive_name).unlink(missing_ok=True)
            raise
        return archive_name

    @app.get("/api/crops/exporters")
    def list_crop_exporters():
        return exporters.public()

    @app.get("/api/crops", name="list_crops")
    def list_crops(request: Request) -> list[dict[str, object]]:
        directory = private_directory(crop_directory, namespace(request))
        if not directory.is_dir():
            return []
        records = []
        for path in directory.iterdir():
            if (
                path.is_symlink()
                or not path.is_file()
                or not _CROP_FILENAME.fullmatch(path.name)
                or path.suffix.lower() not in _CROP_IMAGE_EXTENSIONS
            ):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            encoded_name = quote(path.name, safe="")
            records.append(
                {
                    "filename": path.name,
                    "format": path.suffix.lstrip(".").upper(),
                    "size_bytes": stat.st_size,
                    "modified_at": datetime.fromtimestamp(
                        stat.st_mtime, tz=timezone.utc
                    ).isoformat(),
                    "image_url": f"/api/crops/{encoded_name}/image",
                    "thumbnail_url": f"/api/crops/{encoded_name}/thumbnail",
                    "download_url": f"/api/crops/{encoded_name}/download",
                    "export_url": f"/api/crops/{encoded_name}/export",
                }
            )
        records.sort(key=lambda record: str(record["modified_at"]), reverse=True)
        provenance = crop_jobs.provenance_for(
            [record["filename"] for record in records], namespace(request)
        )
        for record, source in zip(records, provenance, strict=True):
            record["source"] = source
        return records

    @app.get("/api/crops/{filename}/thumbnail", name="crop_thumbnail")
    def crop_thumbnail(filename: str, request: Request) -> Response:
        path = saved_crop_path(filename, namespace(request))
        with Image.open(path) as image:
            image.thumbnail((480, 480), Image.Resampling.LANCZOS)
            has_alpha = "A" in image.getbands() or "transparency" in image.info
            thumbnail = image.convert("RGBA" if has_alpha else "RGB")
            with BytesIO() as output:
                thumbnail.save(output, format="PNG")
                content = output.getvalue()
        return Response(
            content,
            media_type="image/png",
            headers={"Cache-Control": "private, no-store"},
        )

    @app.get("/api/crops/{filename}/image", name="crop_image")
    async def crop_image(filename: str, request: Request) -> FileResponse:
        path = saved_crop_path(filename, namespace(request))
        media_type = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        return FileResponse(
            path,
            media_type=media_type,
            headers={"Cache-Control": "private, no-store"},
        )

    @app.get("/api/crops/{filename}/download", name="download_crop")
    async def download_crop(filename: str, request: Request) -> FileResponse:
        path = saved_crop_path(filename, namespace(request))
        media_type = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        return FileResponse(
            path,
            media_type=media_type,
            filename=filename,
            headers={"Cache-Control": "private, no-store"},
        )

    @app.get("/api/crops/{filename}/export")
    async def export_crop(
        filename: str,
        request: Request,
        label_format: str = "indexed-png",
        include_images: bool = True,
    ):
        saved_crop_path(filename, namespace(request))
        try:
            exporters.get(label_format)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        archive_name = await asyncio.to_thread(
            create_crop_archive,
            [filename],
            namespace(request),
            True,
            label_format,
            include_images,
        )
        return FileResponse(
            archive_name,
            media_type="application/zip",
            filename=filename + ".zip",
            headers={"Cache-Control": "private, no-store"},
            background=BackgroundTask(os.unlink, archive_name),
        )

    @app.post("/api/crops/batch-download", name="download_crops")
    async def download_crops(request: Request) -> FileResponse:
        content_type = request.headers.get("content-type", "").split(";", 1)[0]
        try:
            if content_type == "application/x-www-form-urlencoded":
                form = parse_qs((await request.body()).decode("utf-8"))
                encoded_filenames = form.get("filenames", [])
                if len(encoded_filenames) != 1:
                    raise ValueError("filenames field is required")
                payload = {
                    "filenames": json.loads(encoded_filenames[0]),
                    "label_format": form.get("label_format", ["indexed-png"])[0],
                    "include_images": form.get("include_images", ["true"])[0] == "true",
                }
            elif content_type == "application/json":
                payload = await request.json()
            else:
                raise ValueError("unsupported request content type")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise HTTPException(
                status_code=400,
                detail="invalid crop download request",
            ) from error
        if not isinstance(payload, Mapping):
            raise HTTPException(status_code=400, detail="invalid crop download request")
        filenames = crop_filenames(payload, namespace(request))
        label_format = payload.get("label_format", "indexed-png")
        include_images = payload.get("include_images", True)
        if not isinstance(include_images, bool):
            raise HTTPException(400, "include_images must be a boolean")
        try:
            exporters.get(label_format)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        archive_name = await asyncio.to_thread(
            create_crop_archive,
            filenames,
            namespace(request),
            payload.get("include_manifest") is True,
            label_format,
            include_images,
        )
        return FileResponse(
            archive_name,
            media_type="application/zip",
            filename="wsi-patchkit-crops.zip",
            headers={"Cache-Control": "private, no-store"},
            background=BackgroundTask(os.unlink, archive_name),
        )

    @app.post("/api/crops/batch-delete", name="delete_crops")
    async def delete_crops(
        payload: dict[str, object], request: Request
    ) -> dict[str, object]:
        filenames = crop_filenames(payload, namespace(request))
        try:
            crop_jobs.delete_saved_crops(filenames, namespace=namespace(request))
        except FileNotFoundError as error:
            raise HTTPException(status_code=404, detail="unknown crop") from error
        except RuntimeError as error:
            raise HTTPException(
                status_code=409,
                detail="one or more crops are still being rendered",
            ) from error
        return {"filenames": filenames, "deleted": len(filenames)}

    @app.delete("/api/crops/{filename}", name="delete_crop")
    async def delete_crop(filename: str, request: Request) -> dict[str, object]:
        saved_crop_path(filename, namespace(request))
        try:
            crop_jobs.delete_saved_crops([filename], namespace=namespace(request))
        except FileNotFoundError as error:
            raise HTTPException(status_code=404, detail="unknown crop") from error
        except RuntimeError as error:
            raise HTTPException(
                status_code=409,
                detail="crop is still being rendered",
            ) from error
        return {"filename": filename, "deleted": True}

    @app.get("/api/slide-events", name="slide_events")
    async def slide_event_stream() -> StreamingResponse:
        return StreamingResponse(
            slide_events.stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"},
        )

    def refresh_slide_access() -> None:
        if file_access is not None:
            load_private_uploads()
            file_access.refresh_groups()

    def slide_visible(request: Request, slide_id: str) -> bool:
        return (
            slide_id in registry
            and slide_id not in app.state.trashed_slides
            and (
                file_access is None
                or file_access.allowed_slide(request.state.user, slide_id)
            )
        )

    def slide_record(request: Request, slide_id: str) -> dict[str, object]:
        record: dict[str, object] = {
            "id": slide_id,
            "has_predictions": bool(
                overlay_registry.for_slide(slide_id)
                or analysis_registry.for_slide(slide_id)
            ),
        }
        if slide_id in uploaded_sources:
            uploaded = app.state.auth_store.uploaded(slide_id) if auth else None
            display_name = (
                uploaded["display_name"]
                if uploaded
                else uploaded_sources[slide_id].path.name
            )
            upload_info = personal_store.get(
                namespace(request) or "local", "upload-info", slide_id
            )
            if upload_info:
                display_name = upload_info["display_name"]
            record["path"] = f"上传切片/{display_name}"
        elif slide_id in relative_paths:
            record["path"] = relative_paths[slide_id]
        return record

    def visible_slide_records(request: Request, query: str = ""):
        for slide_id in registry:
            # Filter discovered paths before doing per-slide permission checks.
            if query and slide_id not in uploaded_sources and (
                query not in slide_id.casefold()
                and query not in relative_paths.get(slide_id, "").casefold()
            ):
                continue
            if not slide_visible(request, slide_id):
                continue
            record = slide_record(request, slide_id)
            if not query or (
                query in slide_id.casefold()
                or query in str(record.get("path", "")).casefold()
            ):
                yield record

    @app.get("/api/slide-selection")
    async def select_slide(
        request: Request,
        slide: str = Query("", max_length=4096),
        id_only: bool = False,
    ) -> dict[str, object] | None:
        refresh_slide_access()
        if not slide and not id_only:
            return next(visible_slide_records(request), None)
        if slide_visible(request, slide):
            return slide_record(request, slide)
        if id_only:
            return None
        match = None
        for slide_id in registry:
            path = relative_paths.get(slide_id)
            if slide_id not in uploaded_sources and slide not in (
                path, path.rsplit("/", 1)[-1] if path else registry[slide_id].path.name,
            ):
                continue
            if not slide_visible(request, slide_id):
                continue
            record = slide_record(request, slide_id)
            public_path = record.get("path")
            if public_path and slide not in (
                public_path, str(public_path).rsplit("/", 1)[-1],
            ):
                continue
            if match is not None:
                return None
            match = record
        return match

    @app.get("/api/slide-catalog")
    async def slide_catalog(
        request: Request,
        q: str = Query("", max_length=4096),
        folder: str | None = Query(None, max_length=4096),
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=100),
    ) -> dict[str, object]:
        refresh_slide_access()
        offset = min(offset, len(registry))
        if folder is not None:
            folders: set[str] = set()
            prefix = f"{folder}/" if folder else ""

            def folder_records():
                count = 0
                for slide_id in registry:
                    path = (
                        "上传切片/" if slide_id in uploaded_sources
                        else relative_paths.get(slide_id, slide_id)
                    )
                    if not path.startswith(prefix):
                        continue
                    child, separator, _ = path[len(prefix):].partition("/")
                    if separator:
                        if offset == 0 and child not in folders and slide_visible(
                            request, slide_id
                        ):
                            folders.add(child)
                    elif count <= offset + limit and slide_visible(request, slide_id):
                        if count >= offset:
                            yield slide_record(request, slide_id)
                        count += 1
                    if offset and count >= offset + limit + 1:
                        break

            # Uploaded slides share a virtual folder. Its leaves have no subfolder.
            records = list(folder_records())
            return {
                "folders": sorted(folders, key=lambda name: (name.casefold(), name)),
                "records": records[:limit],
                "has_more": len(records) > limit,
            }

        matching = visible_slide_records(request, q.strip().casefold())
        records = list(islice(matching, offset, offset + limit + 1))
        return {
            "records": records[:limit],
            "has_more": len(records) > limit,
        }

    @app.get("/api/slides", name="list_slides")
    async def list_slides(request: Request) -> list[dict[str, object]]:
        refresh_slide_access()
        return list(visible_slide_records(request))

    async def finish_upload(
        request: Request,
        temporary_path: Path,
        safe_name: str,
        display_name: str | None = None,
    ):
        owner = namespace(request)
        directory = private_directory(upload_directory, owner)
        try:
            await metadata_workers.run(validate_uploaded_slide, temporary_path)
        except (
            ImportError,
            OSError,
            RuntimeError,
            ValueError,
            TiffFileError,
        ) as error:
            raise HTTPException(
                status_code=422, detail="uploaded slide could not be opened"
            ) from error

        async with upload_lock:
            if owner is not None:
                file_id = uuid.uuid4().hex
                candidate = file_id + Path(safe_name).suffix
                destination = directory / candidate
                slide_id = f"upload_{file_id}"
                os.replace(temporary_path, destination)
                try:
                    app.state.auth_store.add_upload(
                        slide_id, owner, candidate, display_name or safe_name
                    )
                except Exception:
                    destination.unlink(missing_ok=True)
                    raise
            else:
                stem, suffix = Path(safe_name).stem, Path(safe_name).suffix
                candidate = safe_name
                number = 2
                while (
                    directory / candidate
                ).exists() or f"upload_{candidate}" in registry:
                    tail = f"-{number}"
                    max_stem = 128 - len(suffix) - len("upload_") - len(tail)
                    candidate = f"{stem[:max_stem]}{tail}{suffix}"
                    number += 1
                destination = directory / candidate
                os.replace(temporary_path, destination)
                slide_id = f"upload_{candidate}"
            uploaded_sources[slide_id] = SlideSource(destination)
            registry.replace({**dict(registry), slide_id: uploaded_sources[slide_id]})
        return {
            "id": slide_id,
            "path": f"上传切片/{display_name or (safe_name if owner else candidate)}",
        }

    @app.post("/api/slides/upload", name="upload_slide", status_code=201)
    async def upload_slide(request: Request, filename: str) -> dict[str, str]:
        try:
            safe_name = _upload_name(filename)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        content_length = request.headers.get("content-length")
        if (
            content_length
            and content_length.isdecimal()
            and int(content_length) > max_upload_bytes
        ):
            raise HTTPException(status_code=413, detail="slide upload is too large")
        owner = namespace(request)
        directory = private_directory(upload_directory, owner)
        directory.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".upload-",
            suffix=Path(safe_name).suffix,
            dir=directory,
        )
        temporary_path = Path(temporary_name)
        try:
            size = 0
            with os.fdopen(descriptor, "wb") as output:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > max_upload_bytes:
                        raise HTTPException(
                            status_code=413, detail="slide upload is too large"
                        )
                    output.write(chunk)
            if not size:
                raise HTTPException(status_code=400, detail="slide upload is empty")
            return await finish_upload(request, temporary_path, safe_name)
        finally:
            temporary_path.unlink(missing_ok=True)

    @app.get("/api/slides/{slide_id}", name="slide_metadata")
    async def slide_metadata(slide_id: str, request: Request) -> dict[str, object]:
        _, metadata = await _run_while_connected(
            metadata_workers, request, metadata_for, slide_id
        )
        overlays = await metadata_workers.run(
            overlay_metadata, slide_id, mask_edit_owner(request)
        )
        return _public_metadata(
            slide_id,
            metadata,
            overlays=overlays,
            analyses=analysis_metadata(slide_id),
        )

    def analysis_metadata(slide_id: str) -> list[dict[str, object]]:
        return [
            analysis.public_metadata()
            for analysis in analysis_registry.for_slide(slide_id).values()
        ]

    def overlay_metadata(slide_id: str, owner: str) -> list[dict[str, object]]:
        records = []
        for overlay in overlay_registry.for_slide(slide_id).values():
            record = overlay.public_metadata()
            if isinstance(overlay, IndexedOverlay):
                key = mask_edit_key(slide_id, overlay.overlay_id, record["revision"])
                version = personal_store.mask_edit_version(owner, key)
                if version is not None:
                    record["mask_edit_version"] = version
            records.append(record)
        return records

    @app.get("/api/slides/{slide_id}/overlays", name="list_overlays")
    async def list_overlays(slide_id: str, request: Request) -> list[dict[str, object]]:
        source_for(slide_id)
        return await metadata_workers.run(
            overlay_metadata, slide_id, mask_edit_owner(request)
        )

    @app.get("/api/slides/{slide_id}/analyses", name="list_analyses")
    async def list_analyses(slide_id: str) -> JSONResponse:
        source_for(slide_id)
        return JSONResponse(
            analysis_metadata(slide_id),
            headers={"Cache-Control": "no-store"},
        )

    def editable_overlay(
        slide_id: str, overlay_id: str, revision: str
    ) -> IndexedOverlay:
        overlay = overlay_for(slide_id, overlay_id)
        if not isinstance(overlay, IndexedOverlay):
            raise HTTPException(400, "only indexed overlays support mask editing")
        if overlay.cache_token != revision:
            raise HTTPException(409, "prediction revision has changed")
        return overlay

    def mask_edit_owner(request: Request) -> str:
        user = getattr(request.state, "user", None)
        return user["id"] if user is not None else "local"

    @lru_cache(maxsize=4)
    def preview_mask_edit(
        owner: str, slide_id: str, overlay_id: str, revision: str, version: str
    ) -> dict:
        key = mask_edit_key(slide_id, overlay_id, revision)
        edit = personal_store.get(owner, "mask_edit", key)
        if edit is None or edit["version"] != version:
            raise HTTPException(404, "unknown mask edit version")
        return edit

    async def edited_overlay(
        request: Request, slide_id: str, overlay_id: str, revision: str, version: str
    ) -> dict:
        editable_overlay(slide_id, overlay_id, revision)
        return await metadata_workers.run(
            preview_mask_edit,
            mask_edit_owner(request),
            slide_id,
            overlay_id,
            revision,
            version,
        )

    @app.get("/api/slides/{slide_id}/overlays/{overlay_id}/mask-edits")
    async def get_mask_edit(
        slide_id: str, overlay_id: str, revision: str, request: Request
    ) -> JSONResponse:
        """Return the current account's history for the given prediction revision."""
        editable_overlay(slide_id, overlay_id, revision)
        key = mask_edit_key(slide_id, overlay_id, revision)
        owner = mask_edit_owner(request)
        edit = await asyncio.to_thread(
            personal_store.get, owner, "mask_edit", key
        )
        if edit is None:
            edit = {"version": None, "schema_version": 1, "cursor": 0, "operations": []}
        return JSONResponse(
            edit, headers={"Cache-Control": "no-store", "X-PatchKit-Mask-Owner": owner}
        )

    @app.put("/api/slides/{slide_id}/overlays/{overlay_id}/mask-edits")
    async def put_mask_edit(
        slide_id: str, overlay_id: str, revision: str, request: Request
    ) -> JSONResponse:
        """Save a versioned history with level-0 coordinates and an undo/redo cursor.

        Send the version from GET (null for the first save), schema_version=1,
        cursor, and operations. A changed prediction or edit version returns 409.
        """
        editable_overlay(slide_id, overlay_id, revision)
        payload = await read_mask_edit(request)
        _, metadata = await metadata_workers.run(metadata_for, slide_id)
        overlay = editable_overlay(slide_id, overlay_id, revision)
        try:
            version, edit = validate_mask_edit(payload, overlay, metadata.dimensions)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        key = mask_edit_key(slide_id, overlay_id, revision)
        owner = mask_edit_owner(request)
        saved = await asyncio.to_thread(
            personal_store.save_mask_edit, owner, key, version, edit
        )
        if not saved:
            raise HTTPException(409, "mask edit version has changed")
        return JSONResponse(
            edit, headers={"Cache-Control": "no-store", "X-PatchKit-Mask-Owner": owner}
        )

    @app.get("/api/slides/{slide_id}/detections/{overlay_id}/points")
    async def detection_points(
        slide_id: str,
        overlay_id: str,
        request: Request,
        bounds_um: str,
        downsample: float,
        revision: str,
        after: int = 0,
        limit: int = 10000,
    ) -> JSONResponse:
        overlay = overlay_for(slide_id, overlay_id)
        if not isinstance(overlay, DetectionOverlay):
            raise HTTPException(
                status_code=400, detail="overlay is not a detection layer"
            )
        if revision != overlay.cache_token:
            raise HTTPException(status_code=404, detail="unknown detection revision")
        try:
            box = bounds([float(v) for v in bounds_um.split(",")])
            if not math.isfinite(downsample) or downsample <= 0:
                raise ValueError("downsample must be finite and positive")
            if after < 0 or not 1 <= limit <= 20000:
                raise ValueError("invalid cursor or limit")
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        _, metadata = await _run_while_connected(
            workers, request, metadata_for, slide_id
        )
        threshold = min(metadata.levels[min(1, len(metadata.levels) - 1)].downsample)
        if downsample > threshold * (1 + 1e-6):
            return JSONResponse({"points": [], "next_cursor": None, "suppressed": True})
        result = await _run_while_connected(
            overlay_workers, request, overlay.query, box, after, limit
        )
        return JSONResponse(result, headers={"Cache-Control": cache_control})

    def crop_mask_edits(
        owner: str, slide_id: str, overlays: Sequence[IndexedOverlay]
    ) -> dict[str, tuple[str, dict]]:
        edits = {}
        for overlay in overlays:
            revision = overlay.cache_token
            key = mask_edit_key(slide_id, overlay.overlay_id, revision)
            edit = personal_store.get(owner, "mask_edit", key)
            if edit is not None:
                edits[overlay.overlay_id] = (revision, edit)
        return edits

    @app.post("/api/slides/{slide_id}/crops", name="save_crop")
    async def save_slide_crop(
        slide_id: str,
        payload: dict[str, object],
        request: Request,
    ) -> JSONResponse:
        source, metadata = await metadata_workers.run(metadata_for, slide_id)
        try:
            x = _crop_integer(payload, "x")
            y = _crop_integer(payload, "y")
            width = _crop_integer(payload, "width")
            height = _crop_integer(payload, "height")
            level = _crop_level(payload, metadata)
            region = (x, y, width, height)
            if x < 0 or y < 0 or width < 1 or height < 1:
                raise ValueError("crop coordinates must be non-negative and sized")
            level_dimensions = metadata.levels[level].dimensions
            if x + width > level_dimensions[0] or y + height > level_dimensions[1]:
                raise ValueError("crop must be fully inside the selected level")
            target_mpp, output_size, _ = crop_output(
                metadata, region, level, payload.get("target_mpp")
            )
            if output_size[0] * output_size[1] > max_output_pixels:
                raise ValueError("requested output exceeds max_output_pixels")
            image_format_value = payload.get("format", "png")
            if not isinstance(image_format_value, str):
                raise ValueError("format must be png or jpg")
            image_format = image_format_value.lower()
            if image_format == "jpeg":
                image_format = "jpg"
            if image_format not in ("png", "jpg"):
                raise ValueError("format must be png or jpg")
            available = overlay_registry.for_slide(slide_id)
            overlay_ids = payload.get("overlay_ids")
            if overlay_ids is None:
                overlay_ids = [
                    key
                    for key, overlay in available.items()
                    if isinstance(overlay, IndexedOverlay)
                ]
            if not isinstance(overlay_ids, list) or any(
                not isinstance(key, str) for key in overlay_ids
            ):
                raise ValueError("overlay_ids must be a list of indexed overlay IDs")
            selected_overlays = []
            for key in dict.fromkeys(overlay_ids):
                overlay = available.get(key)
                if not isinstance(overlay, IndexedOverlay):
                    raise ValueError("unknown indexed overlay")
                overlay.validate_slide(metadata)
                if max(item.id for item in overlay.classes) > 65535:
                    raise ValueError("PNG indexed masks require class IDs <= 65535")
                selected_overlays.append(overlay)
            overlay_class_ids = payload.get("overlay_class_ids")
            if overlay_class_ids is not None:
                if not isinstance(overlay_class_ids, dict):
                    raise ValueError(
                        "overlay_class_ids must map overlay IDs to class ID lists"
                    )
                selected_by_id = {
                    overlay.overlay_id: overlay for overlay in selected_overlays
                }
                normalized_classes = {}
                for key, ids in overlay_class_ids.items():
                    if key not in selected_by_id:
                        raise ValueError(
                            "class filter references an unselected overlay"
                        )
                    if not isinstance(ids, list) or any(
                        type(value) is not int for value in ids
                    ):
                        raise ValueError("class IDs must be integer lists")
                    known = {item.id for item in selected_by_id[key].classes}
                    if not set(ids) <= known:
                        raise ValueError("unknown overlay class ID")
                    normalized_classes[key] = list(dict.fromkeys(ids))
                overlay_class_ids = normalized_classes
            filename = _crop_filename(
                payload,
                slide_id=slide_id,
                region=region,
                image_format=image_format,
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        mask_edits = (
            await metadata_workers.run(
                crop_mask_edits, mask_edit_owner(request), slide_id, selected_overlays
            )
            if selected_overlays
            else {}
        )
        try:
            job = crop_jobs.submit(
                slide_id=slide_id,
                source=source,
                region=region,
                level=level,
                image_format=image_format,  # type: ignore[arg-type]
                filename=filename,
                namespace=namespace(request),
                target_mpp=target_mpp,
                overlays=tuple(selected_overlays),
                overlay_class_ids=overlay_class_ids,
                mask_edits=mask_edits,
                provenance={
                    "source_mpp": metadata.mpp,
                    "output_mpp": [target_mpp, target_mpp]
                    if target_mpp
                    else metadata.levels[level].mpp,
                    "output_dimensions": output_size,
                    "downsample": metadata.levels[level].downsample,
                    "source_dimensions": metadata.dimensions,
                },
            )
        except FileExistsError as error:
            raise HTTPException(
                status_code=409,
                detail="a crop with this filename already exists",
            ) from error
        except RuntimeError as error:
            raise HTTPException(
                status_code=503,
                detail="crop queue is unavailable",
            ) from error
        return JSONResponse(status_code=202, content=job)

    @app.get("/api/slides/{slide_id}/crops/{job_id}", name="crop_status")
    async def crop_status(
        slide_id: str, job_id: str, request: Request
    ) -> dict[str, object]:
        source_for(slide_id)
        try:
            return crop_jobs.get(
                job_id, slide_id=slide_id, namespace=namespace(request)
            )
        except KeyError as error:
            raise HTTPException(
                status_code=404,
                detail="unknown crop job",
            ) from error

    @app.get("/iiif/3/{slide_id}/info.json", name="iiif_info")
    async def iiif_info(slide_id: str, request: Request) -> JSONResponse:
        _, metadata = await _run_while_connected(
            metadata_workers, request, metadata_for, slide_id
        )
        width, height = metadata.dimensions
        info_url = str(request.url_for("iiif_info", slide_id=slide_id))
        service_id = info_url.removesuffix("/info.json")
        return JSONResponse(
            {
                "@context": "http://iiif.io/api/image/3/context.json",
                "id": service_id,
                "type": "ImageService3",
                "protocol": "http://iiif.io/api/image",
                "profile": "level0",
                "width": width,
                "height": height,
                "tiles": [
                    {
                        "type": "Tile",
                        "width": tile_size,
                        "height": tile_size,
                        "scaleFactors": list(
                            iiif_scale_factors(metadata.dimensions, tile_size)
                        ),
                    }
                ],
                "preferredFormats": ["jpg"],
                "extraFormats": ["jpg", "png"],
                "extraQualities": ["default"],
                "extraFeatures": ["regionByPx", "sizeByW", "sizeByWh"],
            },
            # Dimensions may change when a backend parser is corrected or a
            # registered source is replaced. Tile bytes keep their own cache.
            headers={"Cache-Control": "no-store"},
        )

    @app.get(
        "/iiif/3/{slide_id}/overlays/{overlay_id}/revision/{revision}/edit/"
        "{edit_version}/style/{style}/info.json",
        name="edited_overlay_iiif_info",
    )
    @app.get(
        "/iiif/3/{slide_id}/overlays/{overlay_id}/revision/{revision}/style/{style}/info.json",
        name="versioned_styled_overlay_iiif_info",
    )
    @app.get(
        "/iiif/3/{slide_id}/overlays/{overlay_id}/style/{style}/info.json",
        name="styled_overlay_iiif_info",
    )
    @app.get(
        "/iiif/3/{slide_id}/overlays/{overlay_id}/info.json",
        name="overlay_iiif_info",
    )
    async def overlay_iiif_info(
        slide_id: str,
        overlay_id: str,
        request: Request,
        style: str | None = None,
        revision: str | None = None,
        edit_version: str | None = None,
    ) -> JSONResponse:
        overlay = overlay_for(slide_id, overlay_id)
        if isinstance(overlay, DetectionOverlay):
            raise HTTPException(
                status_code=400, detail="detections use the local points API"
            )
        if revision is not None and revision != overlay.cache_token:
            raise HTTPException(status_code=404, detail="unknown overlay revision")
        if edit_version is not None and revision is not None:
            await edited_overlay(request, slide_id, overlay_id, revision, edit_version)
        _overlay_palette(overlay, style)
        _, metadata = await _run_while_connected(
            metadata_workers, request, metadata_for, slide_id
        )
        width, height = metadata.dimensions
        info_url = str(request.url)
        service_id = info_url.removesuffix("/info.json")
        return JSONResponse(
            {
                "@context": "http://iiif.io/api/image/3/context.json",
                "id": service_id,
                "type": "ImageService3",
                "protocol": "http://iiif.io/api/image",
                "profile": "level0",
                "width": width,
                "height": height,
                "tiles": [
                    {
                        "type": "Tile",
                        "width": tile_size,
                        "height": tile_size,
                        "scaleFactors": list(
                            iiif_scale_factors(metadata.dimensions, tile_size)
                        ),
                    }
                ],
                "preferredFormats": ["png"],
                "extraFormats": ["png"],
                "extraQualities": ["default"],
                "extraFeatures": ["regionByPx", "sizeByW", "sizeByWh"],
            },
            headers={
                "Cache-Control": "no-store"
                if edit_version is not None
                else (
                    "private, no-cache"
                    if revision is None and overlay._loaded_cache_token is not None
                    else cache_control
                )
            },
        )

    @app.get(
        "/iiif/3/{slide_id}/overlays/{overlay_id}/revision/{revision}/edit/"
        "{edit_version}/style/{style}/{region}/{size}/{rotation}/{quality}.{image_format}",
        name="edited_overlay_iiif_image",
    )
    @app.get(
        "/iiif/3/{slide_id}/overlays/{overlay_id}/revision/{revision}/style/{style}/{region}/{size}/"
        "{rotation}/{quality}.{image_format}",
        name="versioned_styled_overlay_iiif_image",
    )
    @app.get(
        "/iiif/3/{slide_id}/overlays/{overlay_id}/style/{style}/{region}/{size}/"
        "{rotation}/{quality}.{image_format}",
        name="styled_overlay_iiif_image",
    )
    @app.get(
        "/iiif/3/{slide_id}/overlays/{overlay_id}/{region}/{size}/"
        "{rotation}/{quality}.{image_format}",
        name="overlay_iiif_image",
    )
    async def overlay_iiif_image(
        slide_id: str,
        overlay_id: str,
        region: str,
        size: str,
        rotation: str,
        quality: str,
        image_format: str,
        request: Request,
        style: str | None = None,
        revision: str | None = None,
        edit_version: str | None = None,
    ) -> Response:
        if rotation != "0" or quality != "default" or image_format != "png":
            raise HTTPException(
                status_code=400,
                detail="overlays support only rotation 0, default quality, and PNG",
            )
        overlay = overlay_for(slide_id, overlay_id)
        if revision is not None and revision != overlay.cache_token:
            raise HTTPException(status_code=404, detail="unknown overlay revision")
        if isinstance(overlay, DetectionOverlay):
            raise HTTPException(
                status_code=400, detail="detections use the local points API"
            )
        palette = _overlay_palette(overlay, style)
        edit = (
            await edited_overlay(request, slide_id, overlay_id, revision, edit_version)
            if edit_version is not None and revision is not None
            else None
        )
        _, metadata = await _run_while_connected(
            metadata_workers, request, metadata_for, slide_id
        )
        try:
            parsed_region = _parse_region(region, metadata.dimensions)
            output_size = _parse_size(size, parsed_region)
            if output_size[0] * output_size[1] > max_output_pixels:
                raise ValueError("requested output exceeds max_output_pixels")
            if (
                parsed_region[0] >= metadata.dimensions[0]
                or parsed_region[1] >= metadata.dimensions[1]
            ):
                raise ValueError("region starts outside the image")
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        try:
            encoded = await _run_while_connected(
                overlay_workers,
                request,
                overlay_renderer.render_region,
                overlay,
                metadata,
                parsed_region,
                output_size,
                palette,
                mask_edit=edit,
            )
        except (OSError, RuntimeError, ValueError) as error:
            _LOGGER.exception(
                "Unable to render overlay %s for slide %s", overlay_id, slide_id
            )
            raise HTTPException(
                status_code=422,
                detail="registered overlay tile could not be rendered",
            ) from error
        headers = {
            "Cache-Control": "private, no-cache"
            if revision is None and overlay._loaded_cache_token is not None
            else cache_control,
            "ETag": encoded.etag,
        }
        if edit is not None:
            headers["Cache-Control"] = "no-store"
        if request.headers.get("if-none-match") == encoded.etag:
            return Response(status_code=304, headers=headers)
        return Response(encoded.content, media_type=encoded.media_type, headers=headers)

    @app.get(
        "/iiif/3/{slide_id}/{region}/{size}/{rotation}/{quality}.{image_format}",
        name="iiif_image",
    )
    async def iiif_image(
        slide_id: str,
        region: str,
        size: str,
        rotation: str,
        quality: str,
        image_format: str,
        request: Request,
    ) -> Response:
        if rotation != "0" or quality != "default":
            raise HTTPException(
                status_code=400,
                detail="only rotation 0 and default quality are supported",
            )
        normalized_format = "jpg" if image_format == "jpeg" else image_format
        if normalized_format not in ("jpg", "png"):
            raise HTTPException(status_code=400, detail="format must be jpg or png")
        source, metadata = await _run_while_connected(
            metadata_workers, request, metadata_for, slide_id
        )
        try:
            parsed_region = _parse_region(region, metadata.dimensions)
            output_size = _parse_size(size, parsed_region)
            if not all(math.isfinite(value) for value in output_size):
                raise ValueError("invalid output size")
            if output_size[0] * output_size[1] > max_output_pixels:
                raise ValueError("requested output exceeds max_output_pixels")
            if (
                parsed_region[0] >= metadata.dimensions[0]
                or parsed_region[1] >= metadata.dimensions[1]
            ):
                raise ValueError("region starts outside the image")
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        try:
            encoded = await _run_while_connected(
                workers,
                request,
                renderer.render_region,
                source.path,
                parsed_region,
                output_size,
                image_format=normalized_format,
                source_mpp=source.source_mpp,
            )
        except (ImportError, OSError, RuntimeError, ValueError) as error:
            _LOGGER.exception("Unable to render tile for slide %s", slide_id)
            raise HTTPException(
                status_code=422,
                detail="registered slide tile could not be rendered",
            ) from error
        headers = {"Cache-Control": cache_control, "ETag": encoded.etag}
        if request.headers.get("if-none-match") == encoded.etag:
            return Response(status_code=304, headers=headers)
        return Response(encoded.content, media_type=encoded.media_type, headers=headers)

    from .personal import install_personal

    install_personal(
        app,
        store=personal_store,
        registry=registry,
        uploaded_sources=uploaded_sources,
        upload_directory=upload_directory,
        crop_directory=crop_directory,
        max_upload_bytes=max_upload_bytes,
        list_slides=list_slides,
        list_crops=list_crops,
        metadata_for=metadata_for,
        metadata_workers=metadata_workers,
        finish_upload=finish_upload,
        crop_jobs=crop_jobs,
        save_crop=save_slide_crop,
        file_access=file_access,
        load_uploads=load_private_uploads,
    )
    return app
