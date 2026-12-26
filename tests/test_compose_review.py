"""Envelope review must match what will actually be visible to recipients."""
import pytest

from test_compose_api import panel  # noqa: F401
from test_wait_reply import save


@pytest.mark.asyncio
async def test_address_warnings_do_not_prevent_editing(panel):
    row = await save(panel, to=["other@example.test", "mistyped"], cc=["Other@example.test"])
    assert row["recipient_issues"] == [
        {"field": "to", "index": 1, "problem": "invalid"},
        {"field": "cc", "index": 0, "problem": "duplicate"},
    ]
    assert row["status"] == "draft"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["queue", "send", "send?background=true"])
async def test_bcc_address_must_not_appear_in_visible_copies(panel, route):
    row = await save(panel, bcc=["CC@example.test"])
    assert row["recipient_issues"] == [{"field": "bcc", "index": 0, "problem": "visible"}]
    result = await panel.http.post(row["id"] + "/" + route, json={"version": row["version"]})
    assert result.status_code == 422
    assert (await panel.http.get(row["id"])).json() == row
    panel.deliver.assert_not_awaited()
