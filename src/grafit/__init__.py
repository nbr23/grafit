from functools import cache
from importlib.metadata import PackageNotFoundError, version


@cache
def package_version(dist):
    try:
        return version(dist)
    except PackageNotFoundError:
        return "unknown"
