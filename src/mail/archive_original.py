"""Verify an archived original before serving the verified bytes."""

import errno
import hashlib
import os
import stat
from contextlib import ExitStack, contextmanager
from email.utils import formatdate
from pathlib import Path
from tempfile import TemporaryFile
from typing import BinaryIO

from anyio import CapacityLimiter, to_thread
from starlette.responses import JSONResponse, Response, StreamingResponse

from src.mail.archive_attachments import ArchiveUnavailable, stored_original


_CHUNK_SIZE = 128 * 1024


def _windows_handle_path(fd: int) -> Path:
    """Get the actual path of the open file, including resolved junctions."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    get_path = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    get_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    get_path.restype = wintypes.DWORD
    handle = msvcrt.get_osfhandle(fd)
    size = get_path(handle, None, 0, 0)
    if not size:
        raise ArchiveUnavailable
    buffer = ctypes.create_unicode_buffer(size)
    if not 0 < get_path(handle, buffer, size, 0) < size:
        raise ArchiveUnavailable
    name = buffer.value
    if name.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + name[8:])
    return Path(name.removeprefix("\\\\?\\"))


@contextmanager
def _open_original(path: Path):
    with ExitStack() as stack:
        if os.name == "nt":
            source = stack.enter_context(path.open("rb"))
            if _windows_handle_path(source.fileno()) != path:
                raise ArchiveUnavailable
        else:
            # Walk with pinned directory descriptors. Replacing a shard or parent
            # with a symlink after the initial canonical-path check cannot redirect the open.
            dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            parent = os.open(path.anchor, dir_flags)
            stack.callback(os.close, parent)
            for name in path.parts[1:-1]:
                parent = os.open(name, dir_flags, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            source = stack.enter_context(os.fdopen(fd, "rb"))
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise ArchiveUnavailable
        yield source, metadata


def _copy_verified(root: str, stored_path: str, snapshot: BinaryIO):
    path = stored_original(root, stored_path)
    if path is None:
        raise ArchiveUnavailable
    with _open_original(path) as (source, metadata):
        digest = hashlib.sha256()
        remaining = metadata.st_size
        while remaining:
            chunk = source.read(min(_CHUNK_SIZE, remaining))
            if not chunk:
                raise ArchiveUnavailable
            digest.update(chunk)
            snapshot.write(chunk)
            remaining -= len(chunk)
        if source.read(1) or digest.hexdigest() != path.stem:
            raise ArchiveUnavailable
    snapshot.seek(0)
    return {
        "Content-Length": str(metadata.st_size),
        "Last-Modified": formatdate(metadata.st_mtime, usegmt=True),
        "ETag": f'"{path.stem}"',
    }


class ArchiveOriginalResponse(Response):
    def __init__(self, root: str, path: str, email_id: int, limiter: CapacityLimiter):
        super().__init__()
        self.root = root
        self.path = path
        self.email_id = email_id
        self.limiter = limiter

    async def __call__(self, scope, receive, send) -> None:
        async with self.limiter:
            with ExitStack() as stack:
                try:
                    snapshot = stack.enter_context(await to_thread.run_sync(TemporaryFile))
                    headers = await to_thread.run_sync(_copy_verified, self.root, self.path, snapshot)
                except (ArchiveUnavailable, OSError) as exc:
                    if isinstance(exc, OSError) and exc.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", None)}:
                        response = JSONResponse({"detail": "Temporary storage unavailable"}, status_code=503)
                    else:
                        response = JSONResponse({"detail": "Archived original not found"}, status_code=404)
                    await response(scope, receive, send)
                    return

                headers.update({
                    "Content-Disposition": f'attachment; filename="message-{self.email_id}.eml"',
                    "Content-Type": "application/octet-stream",
                    "X-Content-Type-Options": "nosniff",
                    "Cache-Control": "private, no-store",
                })

                async def chunks():
                    while chunk := await to_thread.run_sync(snapshot.read, _CHUNK_SIZE):
                        yield chunk

                response = (Response(headers=headers) if scope["method"] == "HEAD"
                            else StreamingResponse(chunks(), headers=headers))
                await response(scope, receive, send)
