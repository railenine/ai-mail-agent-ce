"""Opt-in local worker. Only the manager starts it, never a remote request."""
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backup_service as service  # noqa: E402
import community_updater as updater  # noqa: E402


def run(root, *, sleep=time.sleep):
    library = service.Library(root)
    library.control._layout()
    if not library.config.is_file() or library.settings()["frequency"] == "off":
        return
    directory = updater.private(library.folder / "schedule")
    lock = directory / "worker.lock"
    if os.path.lexists(lock):
        service.host.regular(lock)
    with updater.exclusive(directory):
        try:
            while library.settings()["frequency"] != "off":
                updater.save(library.beat, {"at": int(time.time())})
                try:
                    if library.interrupted.exists():
                        library.control._layout()
                        with updater.exclusive(library.folder):
                            library.recover()
                    library.due()
                except Exception:
                    # An upgrade or another manager can hold the project lock.
                    # Failed captures already have a durable status and backoff.
                    pass
                sleep(20)
        finally:
            library.beat.unlink(missing_ok=True)


if __name__ == "__main__":
    if not sys.flags.isolated or len(sys.argv) != 2 or not Path(sys.argv[1]).is_absolute():
        sys.exit(1)
    if os.name == "posix":
        os.umask(0o077)
    try:
        run(Path(sys.argv[1]))
    except Exception:
        sys.exit(1)
