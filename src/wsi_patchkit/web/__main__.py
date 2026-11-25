"""Command-line entry point for the bundled WSI viewer."""

from __future__ import annotations

import argparse
import faulthandler
import json
import logging
import math
import re
import sys
import threading
import time
from collections.abc import Iterable, Mapping
from pathlib import Path

from ..io.image import IMAGE_EXTENSIONS
from ..types import MPP, as_mpp

SLIDE_EXTENSIONS = IMAGE_EXTENSIONS | frozenset(
    {
        ".bif",
        ".kfb",
        ".mrxs",
        ".ndpi",
        ".qptiff",
        ".scn",
        ".svs",
        ".tif",
        ".tiff",
        ".vms",
        ".vmu",
        ".sdpc",
    }
)


def _slide(value: str) -> tuple[str, Path]:
    slide_id, separator, path = value.partition("=")
    if not separator or not slide_id or not path:
        raise argparse.ArgumentTypeError("slides must use ID=/path/to/slide.svs")
    return slide_id, Path(path)


def _source_mpp(value: str) -> MPP:
    try:
        parts = tuple(float(item) for item in value.split(","))
        return as_mpp(parts[0] if len(parts) == 1 else parts, name="source_mpp")
    except ValueError as error:
        raise argparse.ArgumentTypeError(
            "source MPP must be a positive number or X,Y pair in micrometers/pixel"
        ) from error


def _unique_slide_id(relative_path: Path, existing: set[str]) -> str:
    """Create a stable, URL-safe ID from a path relative to its scan root."""
    candidate = re.sub(r"[^A-Za-z0-9._-]+", "_", relative_path.as_posix())
    candidate = candidate.strip("._-") or "slide"
    candidate = candidate[:128]
    if candidate not in existing:
        return candidate

    sequence = 2
    while True:
        suffix = f"-{sequence}"
        unique = f"{candidate[: 128 - len(suffix)]}{suffix}"
        if unique not in existing:
            return unique
        sequence += 1


def discover_slides(
    directories: Iterable[str | Path],
    *,
    existing: Mapping[str, Path] | None = None,
) -> dict[str, Path]:
    """Recursively discover supported WSI files below one or more directories."""
    slides = dict(existing or {})
    ids = set(slides)
    for value in directories:
        directory = Path(value).expanduser().resolve()
        if not directory.is_dir():
            raise NotADirectoryError(directory)
        paths = sorted(
            (
                path
                for path in directory.rglob("*")
                if path.is_file()
                and not path.name.startswith(".upload-")
                and path.suffix.lower() in SLIDE_EXTENSIONS
            ),
            key=lambda path: path.relative_to(directory).as_posix().casefold(),
        )
        for path in paths:
            slide_id = _unique_slide_id(path.relative_to(directory), ids)
            slides[slide_id] = path
            ids.add(slide_id)
    return slides


class SlideDirectoryScanner:
    """Refresh discovered slides while keeping public IDs stable."""

    def __init__(
        self,
        directories: Iterable[str | Path],
        explicit: Mapping[str, Path] | None = None,
        *,
        interval: float = 5.0,
    ) -> None:
        self.directories = tuple(
            Path(value).expanduser().resolve() for value in directories
        )
        self.explicit = dict(explicit or {})
        self.interval = interval
        self._lock = threading.Lock()
        self._last_scan = 0.0
        self._signatures: dict[Path, tuple[int, int]] = {}
        self._observed_at: dict[Path, float] = {}
        self.pending = False
        self._known_ids: dict[Path, str] = {}
        self._slides: dict[str, Path] = dict(self.explicit)
        self._relative_paths: dict[str, str] = {}
        self.refresh(force=True, initial=True)

    def relative_paths(self) -> dict[str, str]:
        """Return public IDs mapped to paths relative to their scan roots."""
        with self._lock:
            return dict(self._relative_paths)

    def refresh(self, *, force: bool = False, initial: bool = False) -> dict[str, Path]:
        with self._lock:
            now = time.monotonic()
            if not force and now - self._last_scan < self.interval:
                return dict(self._slides)
            self._last_scan = now
            signatures: dict[Path, tuple[int, int]] = {}
            paths: list[tuple[Path, Path]] = []
            for directory in self.directories:
                if not directory.is_dir():
                    raise NotADirectoryError(directory)
                for path in sorted(
                    directory.rglob("*"), key=lambda p: p.as_posix().casefold()
                ):
                    if path.name.startswith(".upload-"):
                        continue
                    if path.suffix.lower() not in SLIDE_EXTENSIONS:
                        continue
                    try:
                        stat = path.stat()
                        if not path.is_file():
                            continue
                    except OSError:
                        continue
                    signatures[path] = (stat.st_size, stat.st_mtime_ns)
                    paths.append((directory, path))

            slides = dict(self.explicit)
            observed_at = {}
            self.pending = False
            relative_paths: dict[str, str] = {}
            used = set(slides) | set(self._known_ids.values())
            for directory, path in paths:
                if path in self.explicit.values():
                    continue
                changed = signatures[path] != self._signatures.get(path)
                observed_at[path] = self._observed_at.get(path, now - self.interval)
                if changed and not initial:
                    observed_at[path] = now
                if not initial and (changed or now - observed_at[path] < self.interval):
                    self.pending = True
                    continue
                slide_id = self._known_ids.get(path)
                if slide_id is None:
                    slide_id = _unique_slide_id(path.relative_to(directory), used)
                    self._known_ids[path] = slide_id
                    used.add(slide_id)
                slides[slide_id] = path
                relative_paths[slide_id] = path.relative_to(directory).as_posix()
            self._signatures = signatures
            self._observed_at = observed_at
            self._slides = slides
            self._relative_paths = relative_paths
            return dict(slides)


def discover_overlays(
    directories: Iterable[str | Path],
    *,
    slide_ids: Iterable[str],
    slide_id_aliases: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Path]]:
    """Discover manifests below overlay roots for the registered slides.

    Every ``prediction.json`` is loaded before it is registered, so the
    manifest's ``slide_id`` and ``overlay_id`` -- rather than a directory name
    -- determine its destination. ``slide_id_aliases`` permits a manifest to
    use a unique source-file stem when the viewer's public ID includes the file
    extension. Manifests for slides not served by this invocation are
    deliberately ignored, allowing one shared output root to contain
    predictions for more slides than the current viewer exposes.
    """
    from .heatmaps import load_heatmap_overlay_manifest
    from .overlays import load_indexed_overlay_manifest
    from .registry import manifest_slide_id, valid_public_id

    registered = set(slide_ids)
    aliases = dict(slide_id_aliases or {})
    overlays: dict[str, dict[str, Path]] = {}
    for value in directories:
        directory = Path(value).expanduser().resolve()
        if not directory.is_dir():
            raise NotADirectoryError(directory)
        manifests = sorted(
            directory.rglob("prediction.json"),
            key=lambda path: path.relative_to(directory).as_posix().casefold(),
        )
        for manifest in manifests:
            payload = json.loads(manifest.read_text(encoding="utf-8"))
            if (
                isinstance(payload, dict)
                and payload.get("schema") == "wsi-patchkit-detection/v1"
            ):
                # Import records once, when OverlayRegistry registers this path.
                manifest_id = manifest_slide_id(payload.get("slide_id"), aliases)
                overlay_id = valid_public_id(
                    payload.get("overlay_id"), name="overlay ID"
                )
            else:
                loader = (
                    load_heatmap_overlay_manifest
                    if isinstance(payload, dict)
                    and payload.get("schema") == "wsi-patchkit-heatmap/v1"
                    else load_indexed_overlay_manifest
                )
                overlay = loader(manifest, slide_id_aliases=aliases)
                manifest_id, overlay_id = overlay.slide_id, overlay.overlay_id
            slide_id = (
                manifest_id if manifest_id in registered else aliases.get(manifest_id)
            )
            if slide_id not in registered:
                continue
            slide_overlays = overlays.setdefault(slide_id, {})
            if overlay_id in slide_overlays:
                previous = slide_overlays[overlay_id]
                raise ValueError(
                    f"duplicate overlay {overlay_id!r} for slide "
                    f"{slide_id!r}: {previous} and {manifest}"
                )
            slide_overlays[overlay_id] = manifest
    return overlays


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve the wsi-patchkit viewer")
    parser.add_argument(
        "--slide",
        action="append",
        type=_slide,
        metavar="ID=PATH",
        help="register a public slide ID; repeat to expose multiple slides",
    )
    parser.add_argument(
        "--slide-dir",
        action="append",
        default=[],
        type=Path,
        metavar="PATH",
        help="recursively register supported WSI files in a directory; repeatable",
    )
    parser.add_argument(
        "slides",
        nargs="*",
        type=Path,
        metavar="SLIDES_DIR",
        help="directories of WSI files (shorthand for --slide-dir)",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8000, type=int)
    parser.add_argument("--ssl-certfile", type=Path, help="PEM TLS certificate chain")
    parser.add_argument("--ssl-keyfile", type=Path, help="PEM TLS private key")
    parser.add_argument(
        "--no-auth",
        action="store_true",
        help="Disable authentication for local development only",
    )
    parser.add_argument(
        "--source-mpp",
        default=0.5,
        type=_source_mpp,
        metavar="MPP|X,Y",
        help="fallback resolution in micrometers/pixel for images with missing MPP",
    )
    parser.add_argument("--tile-size", default=512, type=int)
    parser.add_argument("--reader-pool-size", default=4, type=int)
    parser.add_argument(
        "--reader-cache-size",
        default=1,
        type=int,
        help="maximum cached slides per reader (default: 1)",
    )
    parser.add_argument(
        "--kfb-index-cache-dir",
        default=Path(".cache/kfb-index"),
        type=Path,
        help="persistent SQLite KFB index directory; prefer local SSD storage",
    )
    parser.add_argument(
        "--kfb-tile-cache-size",
        default=128,
        type=int,
        help="decoded KFB tiles cached per open slide (default: 128)",
    )
    parser.add_argument(
        "--scan-interval",
        default=5.0,
        type=float,
        help="file stability interval before publishing directory changes (default: 5)",
    )
    parser.add_argument(
        "--debug-render",
        action="store_true",
        help="log actual render regions, native read sizes, and elapsed times",
    )
    parser.add_argument(
        "--debug-stack-interval",
        type=float,
        default=0,
        metavar="SECONDS",
        help="dump all Python thread stacks periodically (0 disables; diagnostic use)",
    )
    parser.add_argument(
        "--overlay",
        action="append",
        default=[],
        type=Path,
        metavar="MANIFEST.json",
        help="register an indexed, heatmap or detection manifest; repeatable",
    )
    parser.add_argument(
        "--overlay-root",
        action="append",
        default=[],
        type=Path,
        metavar="PATH",
        help=(
            "recursively discover prediction.json manifests for registered slides; "
            "repeatable"
        ),
    )
    parser.add_argument(
        "--crop-output-dir",
        default=Path("crops"),
        type=Path,
        metavar="PATH",
        help="save level-0 rectangular crops in this server-side directory",
    )
    parser.add_argument(
        "--upload-dir",
        default=Path("uploads"),
        type=Path,
        metavar="PATH",
        help="store browser-uploaded slides in this server-side directory",
    )
    parser.add_argument(
        "--max-upload-gb",
        default=32,
        type=int,
        metavar="N",
        help="maximum browser upload size in GiB (default: 32)",
    )
    parser.add_argument(
        "--crop-workers",
        default=1,
        type=int,
        metavar="N",
        help="number of background crop workers (default: 1)",
    )
    parser.add_argument(
        "--crop-history-days",
        type=int,
        default=90,
        help="retain ended crop jobs for this many days (default: 90)",
    )
    parser.add_argument(
        "--crop-history-limit",
        type=int,
        default=5000,
        help="maximum retained ended jobs per account (default: 5000)",
    )
    args = parser.parse_args()
    if args.crop_history_days < 1 or args.crop_history_limit < 1:
        parser.error("crop history limits must be positive")
    if bool(args.ssl_certfile) != bool(args.ssl_keyfile):
        parser.error("--ssl-certfile and --ssl-keyfile must be provided together")
    for tls_file in (args.ssl_certfile, args.ssl_keyfile):
        if tls_file is not None and not tls_file.is_file():
            parser.error(f"TLS file does not exist: {tls_file}")
    if not math.isfinite(args.debug_stack_interval) or args.debug_stack_interval < 0:
        parser.error("--debug-stack-interval must be finite and non-negative")
    if args.max_upload_gb < 1:
        parser.error("--max-upload-gb must be positive")
    if args.reader_pool_size < 1 or args.reader_cache_size < 1:
        parser.error("reader pool and cache sizes must be positive")
    if args.kfb_tile_cache_size < 0:
        parser.error("--kfb-tile-cache-size must be non-negative")
    if not math.isfinite(args.scan_interval) or args.scan_interval < 0:
        parser.error("--scan-interval must be finite and non-negative")

    try:
        import uvicorn
    except ImportError as error:
        raise SystemExit("Install the viewer with: uv sync --extra web") from error

    from .app import create_app
    from .auth import AdminAuth
    from .overlays import load_overlay_manifest

    try:
        auth = None if args.no_auth else AdminAuth.from_env()
    except (ValueError, OSError) as error:
        parser.error(str(error))

    if args.debug_render:
        render_logger = logging.getLogger("wsi_patchkit")
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(threadName)s %(message)s")
        )
        render_logger.addHandler(handler)
        render_logger.setLevel(logging.DEBUG)

    explicit_slides = dict(args.slide or [])
    directories = [*args.slide_dir, *args.slides]
    try:
        scanner = SlideDirectoryScanner(
            directories,
            explicit_slides,
            interval=args.scan_interval,
        )
        slides = scanner.refresh()
    except NotADirectoryError as error:
        parser.error(f"slide directory does not exist: {error}")
    overlays: dict[str, dict[str, object]] = {}
    try:
        for manifest in args.overlay:
            overlay = load_overlay_manifest(manifest)
            slide_overlays = overlays.setdefault(overlay.slide_id, {})
            if overlay.overlay_id in slide_overlays:
                parser.error(
                    f"duplicate overlay {overlay.overlay_id!r} "
                    f"for slide {overlay.slide_id!r}"
                )
            slide_overlays[overlay.overlay_id] = overlay
        slide_id: dict[str, str | None] = {}
        for id, path in slides.items():
            stem = path.stem
            if stem not in slide_id:
                slide_id[stem] = id
            elif slide_id[stem] != id:
                # An ambiguous source stem must not silently select a slide.
                slide_id[stem] = None
        manifest_slide_id_aliases = {
            stem: id for stem, id in slide_id.items() if id is not None
        }
        discovered_overlays = discover_overlays(
            args.overlay_root,
            slide_ids=slides,
            slide_id_aliases=manifest_slide_id_aliases,
        )
        for slide_id, slide_overlays in discovered_overlays.items():
            registered_overlays = overlays.setdefault(slide_id, {})
            for overlay_id, manifest in slide_overlays.items():
                if overlay_id in registered_overlays:
                    parser.error(
                        f"duplicate overlay {overlay_id!r} for slide {slide_id!r}"
                    )
                registered_overlays[overlay_id] = manifest
    except (FileNotFoundError, NotADirectoryError, ValueError) as error:
        parser.error(str(error))

    app = create_app(
        slides,
        auth=auth,
        source_mpp=args.source_mpp,
        overlays=overlays,
        manifest_slide_id_aliases=manifest_slide_id_aliases,
        tile_size=args.tile_size,
        reader_pool_size=args.reader_pool_size,
        reader_cache_size=args.reader_cache_size,
        kfb_index_cache_dir=args.kfb_index_cache_dir,
        kfb_tile_cache_size=args.kfb_tile_cache_size,
        crop_output_dir=args.crop_output_dir,
        upload_dir=args.upload_dir,
        max_upload_bytes=args.max_upload_gb * 1024**3,
        crop_workers=args.crop_workers,
        crop_history_days=args.crop_history_days,
        crop_history_limit=args.crop_history_limit,
        slide_scanner=scanner if directories else None,
    )
    if args.debug_stack_interval:
        faulthandler.enable(file=sys.stderr)
        faulthandler.dump_traceback_later(
            args.debug_stack_interval, repeat=True, file=sys.stderr
        )
    try:
        # Uvicorn trusts loopback by default. HTTPS Compose explicitly supplies
        # only the dedicated proxy address via FORWARDED_ALLOW_IPS.
        uvicorn.run(
            app,
            host=args.host,
            port=args.port,
            proxy_headers=True,
            ssl_certfile=str(args.ssl_certfile) if args.ssl_certfile else None,
            ssl_keyfile=str(args.ssl_keyfile) if args.ssl_keyfile else None,
        )
    finally:
        if args.debug_stack_interval:
            faulthandler.cancel_dump_traceback_later()


if __name__ == "__main__":
    main()
