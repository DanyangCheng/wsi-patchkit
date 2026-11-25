"""WSI reader backends."""

from .auto import AutoSlideReader
from .base import SlideReader
from .image import ImageReader
from .kfbslide import KfbSlideReader
from .openslide import OpenSlideReader
from .sdpc import SdpcReader
from .tiff import TiffReader

__all__ = [
    "AutoSlideReader",
    "ImageReader",
    "KfbSlideReader",
    "OpenSlideReader",
    "SdpcReader",
    "SlideReader",
    "TiffReader",
]
