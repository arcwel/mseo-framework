"""mseo: the customer-agnostic core of the monthly search strategy service."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("mseo")  # the one version is project.version in pyproject.toml
except PackageNotFoundError:  # run from a source tree that was never installed
    __version__ = "0+unknown"
