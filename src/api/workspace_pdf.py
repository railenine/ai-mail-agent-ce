"""Click-only downloads from a verified live message."""

from contextlib import ExitStack
from tempfile import TemporaryFile

from anyio import CapacityLimiter, WouldBlock, to_thread
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse, Response, StreamingResponse

from src.api import workspace
from src.config import settings
from src.mail.archive_attachments import MAX_ORIGINAL_BYTES, attachment_disposition
from src.mail.live_attachment_sections import spool_io
from src.mail.live_attachments import (
    attachment_server_time,
    bind_live_attachments,
    build_section_manifest,
    build_manifest,
    decode_live_attachment,
    read_live_attachment,
    read_live_manifest,
    spool_live_section,
)
from src.mail.live_pdf import decode_live_pdf, read_live_pdf_binding

router = APIRouter()
_live_pdf_slots = CapacityLimiter(2)
_PDF_UNAVAILABLE = "Live PDF unavailable; reopen the message"
_ATTACHMENT_UNAVAILABLE = "Live attachment unavailable; reopen the message"
_LARGE_ATTACHMENT_TIMEOUT_SECONDS = 180
_SAFE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "private, no-store",
    "Referrer-Policy": "no-referrer",
}


async def _read_original(reference, fetch, *, timeout_seconds: float | None = None):
    # Use the server-listed wire name; never reconstruct it from aliases or
    # silently normalize the folder bound to the MIME observed in the card.
    session = workspace.imap_session() if timeout_seconds is None else workspace.imap_session(timeout_seconds=timeout_seconds)
    async with session as client:
        folders = await client.list_folders()
        matching = [folder for folder in folders if folder.path == reference.folder and folder.selectable]
        if len(matching) != 1:
            return None
        validity, count = await workspace.open_server_folder(client, matching[0])
        if not count or validity != reference.uid_validity:
            return None
        return await fetch(client)


async def _read_pdf(binding, reference):
    async def fetch(client):
        return await client.fetch_bounded_folder_message(reference.uid)

    raw = await _read_original(reference, fetch)
    if raw is None or read_live_pdf_binding(binding) != reference:
        return None
    return await to_thread.run_sync(decode_live_pdf, raw, reference)


class _LivePDFResponse(Response):
    def __init__(self, binding, reference):
        super().__init__()
        self.binding = binding
        self.reference = reference

    async def __call__(self, scope, receive, send):
        # Keep the slot through the last send so slow clients cannot multiply
        # retained bytes; reject excess requests before opening another IMAP session.
        try:
            _live_pdf_slots.acquire_nowait()
        except WouldBlock:
            return await JSONResponse({"detail": _PDF_UNAVAILABLE}, 503, headers=_SAFE_HEADERS)(scope, receive, send)
        try:
            try:
                result = await _read_pdf(self.binding, self.reference)
            except HTTPException as exc:
                response = JSONResponse({"detail": _PDF_UNAVAILABLE}, exc.status_code, headers=_SAFE_HEADERS)
            else:
                if result is None:
                    response = JSONResponse({"detail": _PDF_UNAVAILABLE}, 404, headers=_SAFE_HEADERS)
                else:
                    filename, payload = result
                    response = Response(payload, media_type="application/pdf", headers={
                        **_SAFE_HEADERS, "Content-Disposition": attachment_disposition(filename),
                    })
            await response(scope, receive, send)
        finally:
            _live_pdf_slots.release()


@router.get("/folders/pdf/{binding}", response_class=Response)
async def get_live_pdf(binding: str):
    reference = read_live_pdf_binding(binding) if settings.imap_enabled else None
    if reference is None:
        raise HTTPException(status_code=404, detail=_PDF_UNAVAILABLE, headers=_SAFE_HEADERS)
    return _LivePDFResponse(binding, reference)


async def _read_attachment_response(binding, reference, *, manifest: bool, resources: ExitStack) -> Response:
    if reference.original_size > MAX_ORIGINAL_BYTES:
        return await _read_section_response(binding, reference, manifest=manifest, resources=resources)

    async def fetch(client):
        return await client.fetch_live_attachment_original(reference.uid, reference.original_size, reference.prefix_sha256)

    raw = await _read_original(reference, fetch)
    reader = read_live_manifest if manifest else read_live_attachment
    if raw is not None and reader(binding) == reference:
        decode = build_manifest if manifest else decode_live_attachment
        result = await to_thread.run_sync(decode, raw, reference)
        if result is not None and reader(binding) == reference:
            if manifest:
                return _manifest_response(result)
            filename, payload, media_type = result
            return Response(payload, media_type=media_type, headers={
                **_SAFE_HEADERS, "Content-Disposition": attachment_disposition(filename),
            })
    return _attachment_error(404)


async def _read_section_response(binding, reference, *, manifest: bool, resources: ExitStack) -> Response:
    async def fetch(client):
        if manifest:
            return await build_section_manifest(client, reference)
        return await spool_live_section(client, reference, binding, lambda: resources.enter_context(TemporaryFile("w+b")))

    result = await _read_original(reference, fetch, timeout_seconds=_LARGE_ATTACHMENT_TIMEOUT_SECONDS)
    reader = read_live_manifest if manifest else read_live_attachment
    if result is None or reader(binding) != reference:
        return _attachment_error(404)
    if manifest:
        return _manifest_response(result)
    spool, size, media_type = result

    async def content():
        while chunk := await spool_io(spool.read, 256 * 1024):
            yield chunk

    return StreamingResponse(content(), media_type=media_type, headers={
        **_SAFE_HEADERS,
        "Content-Length": str(size),
        "Content-Disposition": attachment_disposition(reference.filename),
    })


def _manifest_response(result: dict) -> JSONResponse:
    return JSONResponse({**result, "attachment_server_time": attachment_server_time()}, headers=_SAFE_HEADERS)


def _attachment_error(status: int) -> JSONResponse:
    return JSONResponse({"detail": _ATTACHMENT_UNAVAILABLE}, status, headers=_SAFE_HEADERS)


class _LiveAttachmentResponse(Response):
    def __init__(self, binding, reference, *, manifest):
        super().__init__()
        self.binding = binding
        self.reference = reference
        self.manifest = manifest

    async def __call__(self, scope, receive, send):
        # Share the limit with the legacy PDF endpoint while it remains routed.
        try:
            _live_pdf_slots.acquire_nowait()
        except WouldBlock:
            await _attachment_error(503)(scope, receive, send)
            return
        try:
            # Keep the verified spool and admission slot until the last send;
            # cleanup also runs on a failed FETCH, cancellation or disconnect.
            with ExitStack() as resources:
                try:
                    response = await _read_attachment_response(
                        self.binding, self.reference, manifest=self.manifest, resources=resources,
                    )
                except HTTPException as exc:
                    response = _attachment_error(exc.status_code)
                except OSError:
                    response = _attachment_error(503)
                await response(scope, receive, send)
        finally:
            _live_pdf_slots.release()


@router.get("/folders/attachments/manifest/{binding}", response_class=Response)
async def get_live_attachment_manifest(binding: str):
    reference = read_live_manifest(binding) if settings.imap_enabled else None
    if reference is None:
        return _attachment_error(404)
    return _LiveAttachmentResponse(binding, reference, manifest=True)


@router.get("/folders/attachments/refresh", response_model=workspace.LiveAttachmentFields)
async def refresh_live_attachments(
    response: Response,
    path: str = Query(min_length=1, max_length=1024),
    uid_validity: int = Query(gt=0, le=4_294_967_295),
    uid: int = Query(gt=0, le=4_294_967_295),
):
    if not settings.imap_enabled:
        raise HTTPException(status_code=503, detail="IMAP is disabled", headers=_SAFE_HEADERS)
    async with workspace.imap_session() as client:
        folders = await client.list_folders()
        matching = [folder for folder in folders if folder.path == path and folder.selectable]
        if len(matching) != 1:
            return _attachment_error(404)
        folder = matching[0]
        validity, count = await workspace.open_server_folder(client, folder)
        if validity != uid_validity:
            raise HTTPException(status_code=409, detail="IMAP folder changed; reload the folder", headers=_SAFE_HEADERS)
        if not count:
            return _attachment_error(404)
        messages = await client.browse_folder_messages({uid})
    if len(messages) != 1 or messages[0].get("uid") != uid:
        return _attachment_error(404)
    message = messages[0]
    message["folder"] = folder.path
    message["observed_location"] = {"folder": folder.path, "uid_validity": validity, "uid": uid}
    bind_live_attachments([message])
    response.headers.update(_SAFE_HEADERS)
    return workspace.LiveAttachmentFields.model_validate(message)


@router.get("/folders/attachments/{binding}", response_class=Response)
async def get_live_attachment(binding: str):
    reference = read_live_attachment(binding) if settings.imap_enabled else None
    if reference is None:
        return _attachment_error(404)
    return _LiveAttachmentResponse(binding, reference, manifest=False)
