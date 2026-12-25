"""Fence network observations against concurrent panel writes in the single archive worker."""

import asyncio
from contextlib import asynccontextmanager


class ScanConflict(Exception):
    """The observation predates a potential mailbox mutation."""


class ArchiveLock(asyncio.Lock):
    """Writers invalidate the catalog by default, even on a lost IMAP reply.

    A writer that knows its exact scope can narrow it while holding the lock.
    Only paths already observed by this pass need another EXAMINE.
    """

    def __init__(self):
        super().__init__()
        self._scope = None
        self._scan = None
        self._worker = asyncio.Lock()
        self.filing_ready = True

    def affect(self, *paths):
        if self._scope is None:
            self._scope = set()
        self._scope.update(paths)

    def release(self):
        if self._scan is not None:
            if self._scope is None:
                self._scan.catalog_changed = True
            else:
                self._scan.dirty.update(self._scan.observed.intersection(self._scope))
        self._scope = None
        super().release()

    @asynccontextmanager
    async def scanning(self):
        # Serialize workers separately. Never let a queued scan delay a writer.
        async with self._worker:
            async with self.commit():
                self.filing_ready = False
                self._scan = Observation(self)
            try:
                yield self._scan
            finally:
                self._scan = None

    @asynccontextmanager
    async def commit(self):
        # The scanner shares the FIFO but doesn't invalidate its own work.
        await self.acquire()
        try:
            yield
        finally:
            super().release()


class Observation:
    def __init__(self, lock):
        self.lock = lock
        self.catalog_changed = False
        self.observed = set()
        self.dirty = set()

    def check(self, path=None):
        if self.catalog_changed or (self.dirty if path is None else path in self.dirty):
            raise ScanConflict

    async def begin(self, path):
        async with self.lock.commit():
            self.dirty.discard(path)
            self.check(path)
            self.observed.add(path)

    @asynccontextmanager
    async def writing(self, path=None):
        async with self.lock.commit():
            self.check(path)
            yield


archive_folder_lock = ArchiveLock()
