"""B's private adapter for the unchanged A #11 read-only port."""
from .service import ExplorationError, RepositoryExploration

__all__ = ["RepositoryExploration", "ExplorationError"]
