"""Repository preparation and cleanup for the investigation runtime."""

from .config import WorkspaceConfig

__all__ = ["WorkspaceConfig", "WorkspaceManager", "CatalogManager"]


def __getattr__(name):
    # Sandbox policy and image checks can run before Runtime is installed.
    if name == "WorkspaceManager":
        from .workspace import WorkspaceManager
        return WorkspaceManager
    if name == "CatalogManager":
        from .catalog import CatalogManager
        return CatalogManager
    raise AttributeError(name)
