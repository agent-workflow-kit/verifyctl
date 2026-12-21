"""verifyctl: Run a repo's declared checks and report the result."""

from importlib import metadata

try:
    __version__ = metadata.version("verifyctl")
except metadata.PackageNotFoundError:  # running from a source tree that was never installed
    __version__ = "0.0.0"
