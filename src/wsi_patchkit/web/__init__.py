"""Optional browser-based whole-slide image viewer."""

from .analyses import AnalysisRegistry, SlideAnalysis, load_analysis_manifest
from .app import create_app
from .crops import CropJobQueue
from .detections import DetectionOverlay, load_detection_overlay_manifest
from .exporters import CropBundle, ExporterRegistry
from .heatmaps import (
    HeatmapOverlay,
    HeatmapRasterSource,
    HeatmapStyle,
    load_heatmap_overlay_manifest,
)
from .overlays import (
    BinaryRasterSource,
    IndexedOverlay,
    OverlayClass,
    OverlayFragment,
    OverlayGeometry,
    OverlayRegistry,
    OverlayRenderer,
    TiffRasterSource,
    load_indexed_overlay_manifest,
    load_overlay_manifest,
)
from .registry import SlideRegistry, SlideSource
from .workers import TileWorkerPool

__all__ = [
    "AnalysisRegistry",
    "SlideAnalysis",
    "load_analysis_manifest",
    "HeatmapOverlay",
    "HeatmapRasterSource",
    "HeatmapStyle",
    "load_heatmap_overlay_manifest",
    "DetectionOverlay",
    "load_detection_overlay_manifest",
    "load_overlay_manifest",
    "CropJobQueue",
    "CropBundle",
    "ExporterRegistry",
    "BinaryRasterSource",
    "IndexedOverlay",
    "OverlayClass",
    "OverlayFragment",
    "OverlayGeometry",
    "OverlayRegistry",
    "OverlayRenderer",
    "SlideRegistry",
    "SlideSource",
    "TiffRasterSource",
    "TileWorkerPool",
    "create_app",
    "load_indexed_overlay_manifest",
]
