from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.api import panel_login
from tests.test_compose_api import open_draft, panel

URL = "http://localhost/api/workspace/signature"


@pytest.mark.asyncio
async def test_signature_is_owner_scoped_and_versioned(panel, monkeypatch):
    http = panel.http
    empty = {"enabled": False, "text": "", "version": 0}
    assert (await http.get(URL)).json() == empty
    first = {**empty, "enabled": True, "text": "Regards,\r\nTeam"}
    assert (await http.put(URL, json=first)).json() == {**first, "text":"Regards,\nTeam", "version":1}
    assert (await http.put(URL, json=first)).status_code == 409
    assert (await http.put(URL, json={**first, "version":1, "text":" "})).status_code == 422
    monkeypatch.setattr(panel_login, "signed_in", AsyncMock(return_value=False))
    monkeypatch.setattr(panel_login, "valid_credentials", lambda user, password: True)
    for method in ("GET", "PUT"):
        assert (await http.request(method, URL, json=first if method == "PUT" else None,
                                   auth=("other","session"))).status_code == 403


@pytest.mark.asyncio
async def test_signature_applies_once_to_new_drafts_in_all_modes(panel):
    setting = {"text": "Fixture contact **SKU** <dept>", "enabled": True, "version": 0}
    http = panel.http
    await http.put(URL, json=setting)
    async def create():
        return (await http.post("new", json={"request_id":str(uuid4())})).json()
    initial = await create()
    for draft in (initial, *[await open_draft(panel, mode) for mode in ("reply", "reply_all", "forward")]):
        assert draft["body"].count("Fixture contact") == 1
        assert "**SKU** &lt;dept&gt;" in draft["body_html"]
        assert (await http.get(draft["id"])).json()["body"] == draft["body"]
    await http.put(URL, json={**setting, "enabled": False, "version": 1})
    assert (await create())["body"] == ""
    assert (await http.get(initial["id"])).json()["body"] == initial["body"]
