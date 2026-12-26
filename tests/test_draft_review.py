"""C2 review uses an exact saved draft and verified archive snippets. No provider or SMTP."""
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from src.api import archive_assist, draft_review, panel_login
from src.config import settings
from src.db import ArchivedFolderMembership, ComposeDraft, Email
from test_compose_api import open_draft, panel  # noqa: F401
from test_wait_reply import fields, save

pytestmark = pytest.mark.asyncio
ENDPOINT = "../context/draft-review"
TEXT = "Confirmed X-14 at 12 EUR on 2 January."
ORIGINAL = "X-15 at 11 EUR on 3 January. Is the warehouse ready?"


def item(kind="price", token="12 EUR", expected="11 EUR", uid=1, quote=ORIGINAL):
    return {"kind": kind, "token": token, "expected": expected, "text": "Стоит проверить.",
            "sources": [{"id": uid, "quote": quote}]}


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(settings, "hermes_api_url", "http://hermes.example.test")
    monkeypatch.setattr(settings, "hermes_api_key", SecretStr("fixture"))
    mock = AsyncMock(return_value=(json.dumps({"items": [item()]}), False))
    monkeypatch.setattr(archive_assist, "complete", mock)
    return mock


async def draft(panel):
    async with panel.sessions.begin() as db:
        source = await db.get(Email, 1)
        source.body_text = ORIGINAL
        source.subject = "Product"
        source.received_at = datetime.now(UTC)
        source.raw_archive_path = "synthetic/1.eml"
        db.add(ArchivedFolderMembership(email_id=1, folder="INBOX"))
    opened = await open_draft(panel)
    result = await panel.http.put(opened["id"], json=fields(body=TEXT + "\n-- \nPrivate signature"))
    return result.json()


def review(panel, dto, **extra):
    return panel.http.post(ENDPOINT, json={"draft_id": dto["id"], "version": dto["version"], **extra})


async def test_review_anchored_read_only(panel, model):
    dto = await draft(panel)
    model.return_value = json.dumps({"items": [
        item(), item("sku", "X-14", "X-15"), item("date", "2 January", "3 January"), item("question", "", ""),
    ]}), False
    result = await review(panel, dto)
    assert result.status_code == 200 and "no-store" in result.headers["cache-control"], result.text
    report = result.json()
    assert report["total"] == report["analysed"] == 1
    assert [r["replaceable"] for r in report["items"]] == [True, True, True, False]
    source = report["items"][0]["sources"][0]
    assert source["sender"] == "source@example.test" and source["date"]
    messages = model.await_args.args[0]
    payload = json.loads(messages[-1]["content"])
    assert payload["draft"] == TEXT and payload["messages"][0]["text"] == ORIGINAL
    assert all(value not in repr(messages) for value in ("Private signature", "bcc@example.test", "cc@example.test"))
    assert (await panel.http.get(dto["id"])).json() == dto
    panel.deliver.assert_not_awaited()


async def test_invalid_claims_filtered_and_edits_disabled(panel, model):
    dto = await draft(panel)
    model.return_value = json.dumps({"items": [
        item(), item(uid=2), item(quote="Fake source"), item(token="25"), item(expected="144"),
        item("conflict", "", ""), item("other", "", ""), item(quote="Is the warehouse ready?"),
    ]}), False
    report = (await review(panel, dto)).json()
    assert report["partial"] and report["unverified"] == 7
    assert len(report["items"]) == 1 and not report["items"][0]["replaceable"]


async def test_unrelated_or_missing_group_blocked(panel, model):
    dto = await draft(panel)
    assert (await review(panel, dto, group={"thread_anchor": 4242})).status_code in (404, 409)
    assert (await review(panel, dto, group={"thread_anchor": 1, "folder_path": "Inbox",
                                            "agent_folder_id": 1})).status_code == 422
    assert (await review(panel, dto, email_id=2)).status_code == 422
    assert (await review(panel, await save(panel))).status_code == 422
    model.assert_not_awaited()


async def test_owner_and_version_checked_before_model(panel, model, monkeypatch):
    dto = await draft(panel)
    assert (await review(panel, dto, version=1)).status_code == 409
    with monkeypatch.context() as mp:
        mp.setattr(settings, "app_auth_username", "other-owner")
        assert (await review(panel, dto)).status_code == 404
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    assert (await review(panel, dto)).status_code in (401, 403)
    model.assert_not_awaited()


async def test_draft_changed_while_waiting(panel, model):
    dto = await draft(panel)

    async def concurrent(*args, **kwargs):
        async with panel.sessions.begin() as db:
            row = await db.get(ComposeDraft, dto["id"])
            row.body = "New version"
            row.version += 1
        return json.dumps({"items": [item()]}), False

    model.side_effect = concurrent
    assert (await review(panel, dto)).status_code == 409
    assert (await panel.http.get(dto["id"])).json()["body"] == "New version"


@pytest.mark.parametrize("answer", ["{}", "null", '{"items":[{}]}', "No issues"])
async def test_rejects_unverifiable_report(answer):
    with pytest.raises(HTTPException) as exc:
        draft_review._report(answer, {}, TEXT)
    assert exc.value.status_code == 502


async def test_ambiguous_values_and_conflicting_sources_remain_advisory():
    original = {"text": ORIGINAL, "date": "2026-01-02", "sender": "owner@example.test"}
    docs = {1: original, 2: {**original, "text": "Agreed on 4 January."}}
    for rows, draft_text in [
        ([item()], TEXT * 2),
        ([item(), item("price", "12", "11")], TEXT),
        ([item(), {**item("conflict", "", ""), "sources": [
            {"id": 1, "quote": ORIGINAL}, {"id": 2, "quote": docs[2]["text"]},
        ]}], TEXT),
    ]:
        findings, rejected = draft_review._report(json.dumps({"items": rows}), docs, draft_text)
        assert not rejected and all(not row["replaceable"] for row in findings)


@pytest.mark.parametrize("text,token,original,expected", [
    ("100 USD", "10", "1100 USD", "11"),
    ("10 USD", "10", "1100 USD", "11"),
    ("10.45 USD", "10", "11 USD", "11"),
    ("10 USD", "10", "11,45 USD", "11"),
    ("10 000 USD", "10", "11 USD", "11"),
    ("AB-10", "10", "AB-11", "AB-11"),
    ("AB/10", "AB/10", "AB/11", "11"),
    ("X.10", "X.10", "X.11-P", "X.11"),
])
async def test_partial_price_or_code_only_advisory(text, token, original, expected):
    docs = {1: {"text": original, "date": "2026-01-02", "sender": "owner@example.test"}}
    # The source fragment itself may be truncated by the model.
    raw = {"items": [item(token=token, expected=expected, quote=expected)]}
    findings, rejected = draft_review._report(json.dumps(raw), docs, text)
    assert not rejected and len(findings) == 1 and not findings[0]["replaceable"]
