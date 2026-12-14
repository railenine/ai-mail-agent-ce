from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.api import compose
from src.mail.compose_service import load_source, prepare_outgoing
from test_compose_api import panel  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,quote,plain", [
    ("reply", True, False), ("reply", False, False),
    ("reply_all", False, True), ("reply_all", True, True),
    ("forward", False, True), ("new", False, True),
])
async def test_draft_persists_format_and_quotes_through_delivery(panel, monkeypatch, mode, quote, plain):
    original = EmailMessage()
    original["Message-ID"] = "<parent@example.test>"
    original["References"] = "<first@example.test>"
    original["From"] = "source@example.test"
    original["Subject"] = "Test"
    original.set_content("Earlier words")
    original.add_alternative("<b>Earlier words</b>", subtype="html")
    monkeypatch.setattr(compose.service, "_original", AsyncMock(return_value=(original, "0" * 64)))
    monkeypatch.setattr(compose.service, "load_source", load_source)
    monkeypatch.setattr(compose.service, "prepare_outgoing", prepare_outgoing)
    if mode == "new":
        path, params = "new", {"request_id": str(uuid4())}
    else:
        path, params = "open", {"source": {"archive_id": 1}, "mode": mode}
    options = {"plain_text": plain}
    if mode != "new":
        options["include_quote"] = quote
    result = await panel.http.post(path, json={**params, **options})
    assert result.status_code == 200, result.text
    draft = result.json()
    assert draft["plain_text"] is plain
    assert draft["include_quote"] is (quote or mode in {"new", "forward"})
    assert (await panel.http.post(path, json=params)).json() == draft
    text = "Answer" + draft["body"]
    fields = dict(to=["source@example.test"], cc=[], subject="Test", version=1, body=text,
                  body_html="<b>Answer</b>", attachment_ids=[])
    saved = (await panel.http.put(draft["id"], json=fields)).json()
    assert (saved["body_html"] is None) is plain
    sent = await panel.http.post(draft["id"] + "/send", json={"version": saved["version"]})
    assert sent.status_code == 200, sent.text
    raw, _ = panel.deliver.await_args.args
    mime = BytesParser(policy=policy.default).parsebytes(raw)
    if mode in {"reply", "reply_all"}:
        assert mime["In-Reply-To"] == original["Message-ID"]
        assert mime["References"] == "<first@example.test> <parent@example.test>"
    rich = mime.get_body(preferencelist=("html",))
    assert (rich is None) is plain
    if rich:
        assert ("Earlier words" in rich.get_content()) is quote
    body = mime.get_body(preferencelist=("plain",)).get_content()
    assert "Answer" in body
    assert ("Earlier words" in body) is (quote or mode == "forward")
