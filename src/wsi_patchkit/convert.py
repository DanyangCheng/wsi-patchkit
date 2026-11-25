"""Convert whole-slide image formats while retaining native pyramid levels."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import threading
import time
import zlib
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Executor, ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, TypeVar

import numpy as np
import tifffile
from PIL import Image, JpegImagePlugin
from tqdm import tqdm

from .io._color import image_to_rgb
from .io.base import SlideReader
from .io.kfbslide import KfbSlideReader
from .io.sdpc import SdpcReader
from .types import LevelInfo

_T = TypeVar("_T")
_R = TypeVar("_R")
_SAMPLING = {0: (1, 1), 1: (2, 1), 2: (2, 2)}
_INPUT_READERS = {".kfb": KfbSlideReader, ".sdpc": SdpcReader}
_TIFF_SUFFIXES = (".tif", ".tiff")


def _bounded_map(
    executor: Executor, function: Callable[[_T], _R], items: Iterable[_T], limit: int
) -> Iterator[_R]:
    """Ordered map with backpressure (also on Python versions before 3.14)."""
    iterator = iter(items)
    pending = deque()
    try:
        for _ in range(limit):
            try:
                item = next(iterator)
            except StopIteration:
                break
            pending.append(executor.submit(function, item))
        while pending:
            yield pending.popleft().result()
            try:
                item = next(iterator)
            except StopIteration:
                continue
            pending.append(executor.submit(function, item))
    finally:
        for future in pending:
            future.cancel()


def _jpeg_sampling(data: bytes, tile: int, *, verify: bool = False) -> int | None:
    """Check JPEG headers without decoding; optionally validate all pixels."""
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        return None
    try:
        with Image.open(BytesIO(data)) as image:
            if (
                image.format != "JPEG"
                or image.mode != "RGB"
                or image.size != (tile, tile)
                or image.info.get("progressive")
                or image.info.get("adobe_transform") == 0
                or len(getattr(image, "layer", ())) != 3
                or image.layer[1][1:3] != (1, 1)
                or image.layer[2][1:3] != (1, 1)
            ):
                return None
            sampling = JpegImagePlugin.get_sampling(image)
            if verify:
                image.load()
            return sampling if sampling in _SAMPLING else None
    except (OSError, ValueError, SyntaxError):
        return None


def _native_jpeg(slide: Any, level: int, x: int, y: int, tile: int) -> bytes | None:
    # Private backend access is confined here. The project's pinned adapter
    # supplies a bounded SQLite index and independent worker file handles.
    index = slide._index
    if index.tile_size != tile:
        return None
    scale = index.level_scales[level]
    index.prefetch(scale, (x, y, x + tile, y + tile))
    entry_id = index.lookup.get((scale, x, y))
    if entry_id is None:
        return None
    entry = index.entries[entry_id]
    if (entry["width"], entry["height"]) != (tile, tile):
        return None
    size = entry["size"]
    offset = index.offsets[entry_id]
    if not 0 < size <= max(1024 * 1024, tile * tile * 6) or offset < 0:
        return None
    handle = slide._ensure_open_handle()
    handle.seek(offset)
    return handle.read(size)


@dataclass(frozen=True)
class ConversionResult:
    output: Path
    tiles: int
    copied_tiles: int
    seconds: float
    output_bytes: int


def convert_to_tiff(
    source: str | Path,
    output: str | Path,
    *,
    workers: int = 4,
    buffer_tiles: int | None = None,
    tile_size: int | None = None,
    compression: str = "jpeg",
    quality: int = 90,
    reencode: bool = False,
    verify_jpeg: bool = False,
    level0_only: bool = False,
    overwrite: bool = False,
    index_cache_dir: str | Path | None = None,
    progress: Callable[[str], None] | None = None,
    tile_progress: Callable[[int, int], None] | None = None,
) -> ConversionResult:
    """Convert without materializing a full slide or sharing reader handles.

    JPEG mode copies compatible native KFB JPEGs byte-for-byte; other tiles
    are encoded with Pillow. ``reencode`` applies ``quality`` to every tile.
    Deflate and none preserve pixels returned by the source reader. Associated
    label/macro images are not exported. Output is always tiled BigTIFF.
    ``tile_progress(completed, total)`` reports tiles across all exported levels.
    """
    if workers < 1 or (buffer_tiles is not None and buffer_tiles < 1):
        raise ValueError("workers and buffer_tiles must be positive")
    if tile_size is not None and (tile_size < 16 or tile_size % 16):
        raise ValueError("tile_size must be a positive multiple of 16")
    if compression not in ("jpeg", "deflate", "none"):
        raise ValueError("compression must be jpeg, deflate, or none")
    if not 1 <= quality <= 100:
        raise ValueError("quality must be between 1 and 100")
    if compression == "jpeg":
        try:
            tifffile.TIFF.COMPRESSORS[7]
        except KeyError as error:
            raise ImportError(
                "JPEG TIFF requires imagecodecs; run uv sync "
                "or use --compression deflate"
            ) from error
    source, output = Path(source).resolve(), Path(output).resolve()
    if source == output:
        raise ValueError("source and output must be different files")
    if not source.is_file():
        raise FileNotFoundError(source)
    suffix = source.suffix.lower()
    reader_type = _INPUT_READERS.get(suffix)
    if reader_type is None:
        raise ValueError(f"unsupported source format: {source.suffix or '(no suffix)'}")
    if output.exists() and not overwrite:
        raise FileExistsError(output)
    signature = source.stat().st_size, source.stat().st_mtime_ns
    output.parent.mkdir(parents=True, exist_ok=True)
    cache_dir = (
        Path(index_cache_dir).resolve()
        if index_cache_dir is not None
        else output.parent / ".kfb-index"
    )
    started = time.perf_counter()
    Image.init()  # Initialize Pillow plugins before entering worker threads.
    completed = copied = 0
    temporary: Path | None = None
    worker_readers: list[SlideReader] = []
    local = threading.local()
    readers_lock = threading.Lock()

    def make_reader() -> SlideReader:
        if reader_type is KfbSlideReader:
            return KfbSlideReader(
                cache_size=1, index_cache_dir=cache_dir, tile_cache_size=0
            )
        return reader_type(cache_size=1)

    def open_worker_reader() -> None:
        worker_reader = make_reader()
        try:
            local.slide = (
                worker_reader._slide(str(source))
                if isinstance(worker_reader, KfbSlideReader)
                else None
            )
        except BaseException:
            worker_reader.close()
            raise
        local.reader = worker_reader
        with readers_lock:
            worker_readers.append(worker_reader)

    try:
        with ExitStack() as stack:
            reader = stack.enter_context(closing(make_reader()))
            metadata = reader.metadata(source)  # Also primes the KFB index.
            levels = metadata.levels[:1] if level0_only else metadata.levels
            slide = (
                reader._slide(str(source))
                if isinstance(reader, KfbSlideReader)
                else None
            )
            copy_jpeg = slide is not None and compression == "jpeg" and not reencode
            native_tile = int(slide._index.tile_size) if slide is not None else 512
            tile = tile_size or (
                native_tile if native_tile >= 16 and native_tile % 16 == 0 else 512
            )
            total_tiles = sum(
                math.ceil(level.dimensions[0] / tile)
                * math.ceil(level.dimensions[1] / tile)
                for level in levels
            )
            if tile_progress:
                tile_progress(0, total_tiles)
            limit = buffer_tiles if buffer_tiles is not None else workers * 2
            executor = None
            if workers > 1:
                executor = stack.enter_context(ThreadPoolExecutor(max_workers=workers))
            else:
                local.slide = slide
                local.reader = reader
            descriptor, filename = tempfile.mkstemp(
                prefix=f".{output.name}.", suffix=".partial", dir=output.parent
            )
            os.close(descriptor)
            temporary = Path(filename)
            writer = stack.enter_context(tifffile.TiffWriter(temporary, bigtiff=True))
            for position, level in enumerate(levels):
                width, height = level.dimensions
                columns, rows = math.ceil(width / tile), math.ceil(height / tile)
                total = columns * rows
                sampling = 2
                if copy_jpeg:
                    sample = _native_jpeg(slide, level.level, 0, 0, tile)
                    if sample is not None:
                        native_sampling = _jpeg_sampling(sample, tile)
                        if native_sampling is not None:
                            sampling = native_sampling

                def encode_tile(
                    index: int,
                    *,
                    columns: int = columns,
                    level: LevelInfo = level,
                    width: int = width,
                    height: int = height,
                    sampling: int = sampling,
                ) -> tuple[bytes, bool]:
                    if not hasattr(local, "reader"):
                        open_worker_reader()
                    worker_slide = local.slide
                    x, y = index % columns * tile, index // columns * tile
                    if copy_jpeg:
                        jpeg = _native_jpeg(worker_slide, level.level, x, y, tile)
                        if (
                            jpeg is not None
                            and _jpeg_sampling(jpeg, tile, verify=verify_jpeg)
                            == sampling
                        ):
                            return jpeg, True
                    # read_region uses level-0 coordinates; ceil avoids shifting
                    # a tile left/up at non-integral downsample factors.
                    ds_x, ds_y = level.downsample
                    location = math.ceil(x * ds_x), math.ceil(y * ds_y)
                    size = min(tile, width - x), min(tile, height - y)
                    pixels = (
                        local.reader.read_region(source, location, level.level, size)
                        if worker_slide is None
                        else image_to_rgb(
                            worker_slide.read_region(location, level.level, size)
                        )
                    )
                    padded = np.full((tile, tile, 3), 255, dtype=np.uint8)
                    padded[: pixels.shape[0], : pixels.shape[1]] = pixels
                    if compression == "jpeg":
                        encoded = BytesIO()
                        Image.fromarray(padded).save(
                            encoded, "JPEG", quality=quality, subsampling=sampling
                        )
                        return encoded.getvalue(), False
                    raw = padded.tobytes()
                    return (
                        zlib.compress(raw, 1) if compression == "deflate" else raw,
                        False,
                    )

                def tile_stream(
                    *,
                    encode_tile: Callable[[int], tuple[bytes, bool]] = encode_tile,
                    total: int = total,
                    level: LevelInfo = level,
                    width: int = width,
                    height: int = height,
                ) -> Iterator[bytes]:
                    nonlocal completed, copied
                    results = (
                        map(encode_tile, range(total))
                        if executor is None
                        else _bounded_map(executor, encode_tile, range(total), limit)
                    )
                    last_report = 0.0
                    for count, (data, was_copied) in enumerate(results, 1):
                        completed += 1
                        copied += was_copied
                        now = time.perf_counter()
                        if progress and (now - last_report >= 2 or count == total):
                            progress(
                                f"{source.name}: level {level.level} "
                                f"{width}x{height}, {count}/{total} tiles"
                            )
                            last_report = now
                        if tile_progress:
                            tile_progress(completed, total_tiles)
                        yield data

                resolution = (
                    None
                    if level.mpp is None
                    else (10_000 / level.mpp[0], 10_000 / level.mpp[1])
                )
                description = (
                    json.dumps(
                        {
                            "source_format": suffix[1:],
                            "source_name": source.name,
                            "properties": dict(metadata.properties),
                        },
                        ensure_ascii=True,
                    )
                    if position == 0
                    else None
                )
                # Precompressed byte iterators let our workers parallelize both
                # decoding and encoding; tifffile performs only ordered writes.
                writer.write(
                    tile_stream(),
                    shape=(height, width, 3),
                    dtype=np.uint8,
                    tile=(tile, tile),
                    photometric="ycbcr" if compression == "jpeg" else "rgb",
                    compression=None if compression == "none" else compression,
                    subsampling=_SAMPLING[sampling] if compression == "jpeg" else None,
                    subifds=len(levels) - 1 if position == 0 else None,
                    subfiletype=0 if position == 0 else 1,
                    resolution=resolution,
                    resolutionunit="CENTIMETER" if resolution else None,
                    description=description,
                    metadata=None,
                    software="wsi-patchkit convert",
                )
        stat = source.stat()
        if (stat.st_size, stat.st_mtime_ns) != signature:
            raise OSError("source slide changed during conversion")
        if overwrite:
            os.replace(temporary, output)
        else:
            # Atomic no-clobber publication on NTFS and POSIX filesystems. A
            # competing converter cannot replace an already completed output.
            os.link(temporary, output)
        return ConversionResult(
            output,
            completed,
            copied,
            time.perf_counter() - started,
            output.stat().st_size,
        )
    finally:
        for worker_reader in worker_readers:
            worker_reader.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    input_suffixes = tuple(_INPUT_READERS)
    parser.add_argument(
        "source",
        type=Path,
        help=f"input file ({', '.join(input_suffixes)}) or directory",
    )
    parser.add_argument("output", type=Path, help="TIFF file or output directory")
    parser.add_argument("--workers", type=int, default=min(4, os.cpu_count() or 1))
    parser.add_argument("--jobs", type=int, default=1, help="concurrent files")
    parser.add_argument("--buffer-tiles", type=int, help="in-flight tiles per file")
    parser.add_argument(
        "--tile-size",
        type=int,
        help="default: native KFB tile size when usable, else 512",
    )
    parser.add_argument(
        "--compression", choices=("jpeg", "deflate", "none"), default="jpeg"
    )
    parser.add_argument(
        "--quality",
        type=int,
        default=90,
        help="JPEG quality for re-encoded tiles (1-100)",
    )
    parser.add_argument(
        "--reencode", action="store_true", help="disable native KFB JPEG tile copying"
    )
    parser.add_argument(
        "--verify-jpeg",
        action="store_true",
        help="fully decode copied KFB JPEGs to check for damage",
    )
    parser.add_argument("--level0-only", action="store_true")
    parser.add_argument("--recursive", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument(
        "--index-cache-dir", type=Path, help="KFB index cache directory"
    )
    args = parser.parse_args(argv)
    if args.jobs < 1 or args.workers < 1:
        parser.error("--jobs and --workers must be positive")
    if args.buffer_tiles is not None and args.buffer_tiles < 1:
        parser.error("--buffer-tiles must be positive")
    if args.tile_size is not None and (args.tile_size < 16 or args.tile_size % 16):
        parser.error("--tile-size must be a positive multiple of 16")
    if not 1 <= args.quality <= 100:
        parser.error("--quality must be between 1 and 100")
    if args.source.is_dir():
        entries = args.source.rglob("*") if args.recursive else args.source.iterdir()
        sources = sorted(
            path
            for path in entries
            if path.is_file() and path.suffix.lower() in input_suffixes
        )
        tasks = [
            (path, args.output / path.relative_to(args.source).with_suffix(".tiff"))
            for path in sources
        ]
    elif args.source.is_file():
        if args.source.suffix.lower() not in input_suffixes:
            parser.error(f"unsupported source format: {args.source.name}")
        if args.output.suffix.lower() not in _TIFF_SUFFIXES:
            parser.error("unsupported output format: use .tif or .tiff")
        tasks = [(args.source, args.output)]
    else:
        parser.error(f"source does not exist: {args.source}")
    if not tasks:
        parser.error(f"no supported input files found ({', '.join(input_suffixes)})")
    destinations = [str(output.resolve()).casefold() for _, output in tasks]
    if len(set(destinations)) != len(destinations):
        parser.error("multiple inputs map to the same TIFF output")
    failures = 0
    progress_lock = threading.RLock()
    slots = deque(range(min(args.jobs, len(tasks))))
    finished = failed = 0
    bars = [
        tqdm(
            total=0,
            desc="Waiting",
            unit="tile",
            position=slot if sys.stderr.isatty() else 0,
            dynamic_ncols=True,
            postfix=f"slides 0/{len(tasks)}",
        )
        for slot in slots
    ]

    def convert_task(task: tuple[Path, Path]) -> bool:
        nonlocal finished, failed
        source, output = task
        with progress_lock:
            slot = slots.popleft()
            bar = bars[slot]
            bar.set_description_str(source.name, refresh=False)
            bar.reset(total=0)
        success = False

        def report_tiles(completed: int, total: int) -> None:
            if bar.total != total:
                bar.reset(total=total)
            bar.update(completed - bar.n)

        try:
            result = convert_to_tiff(
                source,
                output,
                workers=args.workers,
                buffer_tiles=args.buffer_tiles,
                tile_size=args.tile_size,
                compression=args.compression,
                quality=args.quality,
                reencode=args.reencode,
                verify_jpeg=args.verify_jpeg,
                level0_only=args.level0_only,
                overwrite=args.overwrite,
                index_cache_dir=args.index_cache_dir,
                tile_progress=report_tiles,
            )
            tqdm.write(
                f"OK {result.output}: {result.seconds:.2f}s, "
                f"{result.output_bytes / 1024**2:.1f} MiB, "
                f"{result.copied_tiles}/{result.tiles} tiles copied "
                "without re-encoding",
                file=sys.stdout,
            )
            success = True
            return True
        except Exception as error:
            tqdm.write(f"FAILED {source}: {error}", file=sys.stderr)
            return False
        finally:
            with progress_lock:
                finished += 1
                failed += not success
                for current in bars:
                    current.set_postfix_str(
                        f"slides {finished}/{len(tasks)}, failed {failed}"
                    )
                slots.append(slot)

    try:
        if args.jobs == 1:
            failures = sum(not convert_task(task) for task in tasks)
        else:
            with ThreadPoolExecutor(max_workers=args.jobs) as executor:
                failures = sum(
                    not success
                    for success in _bounded_map(
                        executor, convert_task, tasks, args.jobs
                    )
                )
    finally:
        for bar in reversed(bars):
            bar.close()
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
