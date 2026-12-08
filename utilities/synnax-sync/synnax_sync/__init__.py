"""Copy stored Synnax samples between clusters."""

from .transfer import SyncResult, sync

__all__ = ["SyncResult", "main", "sync"]


def main() -> int:
    from .cli import main as run

    return run()
