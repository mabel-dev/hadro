"""hadro - a small, read-only, S3- and GCS-compatible server for local files and GCS."""

__version__ = "0.8.3"

from .config import Config, Key
from .server import Server


def create_app(*args, **kwargs):
    from .app import create_app as _create_app

    return _create_app(*args, **kwargs)


__all__ = ["Config", "Key", "Server", "__version__", "create_app"]
