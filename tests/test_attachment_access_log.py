import logging

import pytest

from src.main import _RedactAttachmentURL


@pytest.mark.parametrize("suffix", [
    "attachments/sample", "attachments/manifest/sample", "pdf/sample",
    "attachments/refresh?path=sample&uid_validity=1&uid=1",
])
def test_bindings_not_in_uvicorn_access_log(suffix):
    args = ("local", "GET", f"/api/workspace/folders/{suffix}", "1.1", 200)
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s "%s %s HTTP/%s" %d', args, None)
    assert _RedactAttachmentURL().filter(record)
    assert "sample" not in record.getMessage()
    assert "GET /api/workspace/folders/" in record.getMessage()
