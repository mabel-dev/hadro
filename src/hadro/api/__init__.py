from .buckets import router as buckets_router
from .gcs import router as gcs_router
from .objects import router as objects_router

__all__ = ["buckets_router", "gcs_router", "objects_router"]
