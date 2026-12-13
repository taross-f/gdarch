from importlib.metadata import PackageNotFoundError, version

try:
    # Release builds set the distribution version from the Git tag.
    __version__ = version("gdarch")
except PackageNotFoundError:
    # Running directly from an uninstalled source checkout.
    __version__ = "0.4.0"
