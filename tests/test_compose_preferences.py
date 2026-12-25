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


@pytest.mark.asyncio
@pytest.mark.parametrize("include_markup", [False, True])
async def test_switch_draft_format_keeps_source_identity_and_quote_preference(panel, include_markup):
    params = {"source": {"archive_id": 1}, "mode": "reply", "include_quote": False}
    draft = (await panel.http.post("open", json=params)).json()
    fields = dict(to=["source@example.test"], subject="Test", body="**literal**\n<img>")
    path = draft["id"]
    plain_edit = dict(fields, version=1, plain_text=True, body_html="<b>Removed</b>")
    plain = (await panel.http.put(path, json=plain_edit)).json()
    assert plain["plain_text"] is True and plain["body_html"] is None
    assert plain["source"] == draft["source"] and plain["include_quote"] is False
    assert (await panel.http.get(path)).json() == plain
    rich_edit = dict(fields, version=plain["version"], plain_text=False)
    if include_markup:
        rich_edit["body_html"] = "<b>Rich</b><script>hidden</script>"
    rich = (await panel.http.put(path, json=rich_edit)).json()
    assert rich["plain_text"] is False and rich["include_quote"] is False
    assert rich["body_html"] == ("<b>Rich</b>" if include_markup else "**literal**<br>&lt;img&gt;")
    assert (await panel.http.put(path, json=plain_edit)).status_code == 409
    assert (await panel.http.post("open", json=params)).json() == rich
    async with panel.sessions() as db:
        row = await db.get(compose.ComposeDraft, path)
        assert row.source["sha256"] == "0" * 64 and row.source["archive_id"] == 1
