"""Kestrel: standalone macOS iPhone control engine."""

from .config import BUILD, PROTOCOL_VERSION, VERSION, build_id
from .geometry import DEFAULT_GEOMETRY, SUPPORTED_PORTRAIT_GEOMETRIES, ScreenGeometry

__version__ = VERSION
__all__ = [
    "BUILD",
    "DEFAULT_GEOMETRY",
    "PROTOCOL_VERSION",
    "SUPPORTED_PORTRAIT_GEOMETRIES",
    "ScreenGeometry",
    "VERSION",
    "__version__",
    "build_id",
]
