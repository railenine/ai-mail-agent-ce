import asyncio
import imaplib
import os
import secrets
import ssl
import subprocess
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.mail import thread_move
from src.mail.folder_browse import FolderHeader
from src.mail.imap_client import IMAPClient, MOVE_SEARCH_MATCH_LIMIT, _parse_move_headers
from src.mail.imap_move import IMAPMoveError, IMAPMoveResult


WHEN = datetime(2026, 11, 27, 10, 30, tzinfo=UTC)
SENDER = "synthetic@example.test"
ROOT = "<root@example.test>"
MID = "<middle@example.test>"
LEAF = "<leaf@example.test>"


def row_name(path, flags=""):
    return f'LIST ({flags}) "/" "{path}"'.encode()


def header(uid, identifier, *refs, subject="Origin", sender=SENDER):
    return FolderHeader(uid, subject, sender, WHEN, True, identifier, (*refs, identifier))


class SyntheticClient:
    """Read-only session fake with deliberately separate UID and header views."""

    def __init__(self):
        self.rows = [
            row_name("INBOX"), row_name("Filed"), row_name("Projects"),
            row_name("Replies", r"\Sent"), row_name("Holding", r"\Trash"),
            row_name("Everything", r"\All"),
        ]
        self.content = {
            "INBOX": (11, [header(1, ROOT)]),
            "Filed": (22, [header(6, LEAF, MID, subject="Re: update")]),
            "Projects": (33, [header(14, MID, ROOT)]),
            "Replies": (44, [header(15, "<sent@example.test>", LEAF)]),
            "Holding": (55, [header(19, "<trash@example.test>", LEAF)]),
            "Everything": (66, [header(22, "<all@example.test>", LEAF)]),
        }
        self.fetches = []
        self.examines = []
        self.searches = []
        self.targeted_searches = []
        self.folder_sizes = {}

    async def move_folder_listing(self):
        return self.rows[:]

    @asynccontextmanager
    async def move_probe_session(self):
        yield self

    async def examine_move_folder(self, folder, **kwargs):
        self.examines.append(folder.path)
        self.selected = folder.path
        epoch, headers = self.content[self.selected]
        return epoch, self.folder_sizes.get(self.selected, len(headers))

    async def search_move_uids(self, uids=None, **kwargs):
        self.searches.append((self.selected, uids))
        found = {item.uid for item in self.content[self.selected][1]}
        return found if uids is None else found & uids

    async def search_move_thread_candidates(self, terms):
        self.targeted_searches.append((self.selected, terms))
        matches = {
            item.uid for item in self.content[self.selected][1]
            if any(term.casefold() in ref.casefold() for term in terms for ref in item.identifiers)
        }
        if len(matches) > MOVE_SEARCH_MATCH_LIMIT:
            raise IMAPMoveError("stale_source")
        return matches

    async def fetch_move_headers(self, uids):
        self.fetches.append((self.selected, uids))
        return [item for item in self.content[self.selected][1] if item.uid in uids]


async def preview(client, **overrides):
    return await thread_move.preview_thread_move(client, **{
        "anchor_folder": "INBOX", "anchor_uidvalidity": 11, "anchor_uid": 1,
        "destination_folder": "Projects", **overrides,
    })


@pytest.mark.asyncio
async def test_exact_transitive_closure_across_folders_and_roles():
    data = await preview(SyntheticClient())
    assert data["complete"] is True
    assert data["destination_uidvalidity"] == 33
    assert {row["folder"]: (row["state"], row["uid_validity"], row["uid"]) for row in data["rows"]} == {
        "INBOX": ("eligible", 11, 1), "Filed": ("eligible", 22, 6),
        "Projects": ("already_at_destination", 33, 14), "Replies": ("sent_opt_in", 44, 15),
        "Holding": ("protected", 55, 19), "Everything": ("protected", 66, 22),
    }
    assert {row["date"] for row in data["rows"]} == {WHEN.isoformat()}


@pytest.mark.asyncio
async def test_ui_topic_relative_without_exact_link_makes_preview_incomplete():
    client = SyntheticClient()
    client.content["INBOX"][1].append(header(2, "<different@example.test>", subject="RE: Origin"))
    data = await preview(client)
    assert data["complete"] is False
    assert {row["uid"] for row in data["rows"] if row["folder"] == "INBOX"} == {1}


@pytest.mark.asyncio
async def test_business_heuristic_never_claims_exact_completeness():
    client = SyntheticClient()
    client.rows.append(row_name("Перемещения"))
    client.content["Перемещения"] = (77, [
        header(1, ROOT, subject="NOV 5"),
        header(2, "<different@example.test>", subject="NOV 5 груз №99"),
    ])
    data = await preview(client, anchor_folder="Перемещения", anchor_uidvalidity=77)
    assert data["complete"] is False
    assert {row["uid"] for row in data["rows"] if row["folder"] == "Перемещения"} == {1}


@pytest.mark.asyncio
async def test_sparse_folders_find_transitive_exact_members_without_a_census():
    client = SyntheticClient()
    client.folder_sizes.update(INBOX=2000, Filed=900, Projects=800, Replies=700)
    # IMAP HEADER SEARCH is case-insensitive; neither this different identifier
    # nor its child may be authorized by the case-insensitive search result.
    decoy = "<DECOY@example.test>"
    client.content["Filed"][1].append(header(7, decoy, MID.upper()))
    client.content["Replies"][1].append(header(16, "<unrelated@example.test>", decoy))
    data = await preview(client)
    assert data["complete"] is False
    assert {row["folder"]: (row["uid_validity"], row["uid"], row["state"]) for row in data["rows"]} == {
        "INBOX": (11, 1, "eligible"), "Projects": (33, 14, "already_at_destination"),
        "Filed": (22, 6, "eligible"), "Replies": (44, 15, "sent_opt_in"),
        "Holding": (55, 19, "protected"), "Everything": (66, 22, "protected"),
    }
    assert not any(uids is None for path, uids in client.searches if path in client.folder_sizes)
    assert ("Filed", {6, 7}) in client.fetches
    assert ("Filed", {6, 7}) in client.searches
    assert not any(decoy in terms for _, terms in client.targeted_searches)


@pytest.mark.asyncio
async def test_sparse_header_reserve_does_not_displace_full_source_census():
    client = SyntheticClient()
    client.folder_sizes["Filed"] = 5000
    client.content["INBOX"][1].extend(
        header(uid, f"<message-{uid}@example.test>", *((ROOT,) if uid <= 32 else ()))
        for uid in range(2, 451)
    )

    data = await preview(client)

    assert data["complete"] is False
    assert {row["uid"] for row in data["rows"] if row["folder"] == "INBOX"} == set(range(1, 33))
    assert client.searches.count(("INBOX", None)) == 2  # full census and drift recheck
    assert not any(folder == "INBOX" for folder, _ in client.targeted_searches)
    assert any(folder == "Filed" for folder, _ in client.targeted_searches)
    assert sum(len(uids) for _, uids in client.fetches) <= thread_move.MAX_HEADERS


@pytest.mark.asyncio
async def test_oversized_folder_does_not_displace_full_non_source_census():
    client = SyntheticClient()
    client.rows = [row_name(path) for path in ("INBOX", "Projects", "Filed", "Oversized")]
    client.content["Filed"] = (22, [
        header(uid, f"<filed-{uid}@example.test>", ROOT) if uid <= 31 else
        header(uid, f"<filed-{uid}@example.test>", subject="Other topic")
        for uid in range(1, 450)
    ])
    client.content["Oversized"] = (77, [
        header(uid, f"<oversized-{uid}@example.test>", subject="Other topic")
        for uid in range(1, 502)
    ])

    data = await preview(client)

    assert data["complete"] is False
    assert {
        (row["uid_validity"], row["uid"], row["state"])
        for row in data["rows"] if row["folder"] == "Filed"
    } == {(22, uid, "eligible") for uid in range(1, 32)}
    assert client.searches.count(("Filed", None)) == 2
    assert ("Oversized", None) not in client.searches
    assert sum(len(uids) for _, uids in client.fetches) <= thread_move.MAX_HEADERS


@pytest.mark.asyncio
async def test_full_census_of_24_folders_keeps_baseline_examine_budget():
    client = SyntheticClient()
    folders = ["INBOX", "Projects", *(f"Folder-{index:02}" for index in range(22))]
    client.rows = [row_name(path) for path in folders]
    for index, path in enumerate(folders[2:], start=50):
        client.content[path] = (index, [header(1, f"<folder-{index}@example.test>", ROOT)])

    data = await preview(client)

    assert data["complete"] is True
    assert {row["folder"] for row in data["rows"]} == set(folders)
    # Baseline 47cde9a: census + drift check per folder, plus two anchor
    # identity checks and two destination identity checks (52 EXAMINEs total).
    assert Counter(client.examines) == {
        path: 4 if path in {"INBOX", "Projects"} else 2 for path in folders
    }
    assert not client.targeted_searches


@pytest.mark.asyncio
async def test_sparse_rows_do_not_displace_full_census_rows_at_row_limit():
    client = SyntheticClient()
    client.rows = [row_name(path) for path in ("INBOX", "Projects", "AAA", "ZZZ")]
    client.content["Projects"] = (33, [])
    client.content["AAA"] = (71, [
        header(uid, f"<aaa-{uid}@example.test>", ROOT) if uid <= 30 else
        header(uid, f"<aaa-{uid}@example.test>", subject="Other topic")
        for uid in range(1, 502)
    ])
    client.content["ZZZ"] = (72, [
        header(uid, f"<zzz-{uid}@example.test>", ROOT) for uid in range(1, 50)
    ])

    data = await preview(client)

    assert data["complete"] is False
    assert [(row["folder"], row["uid_validity"], row["uid"]) for row in data["rows"]] == [
        ("INBOX", 11, 1), *(("ZZZ", 72, uid) for uid in range(49, 0, -1)),
    ]
    assert client.searches.count(("ZZZ", None)) == 2
    assert ("AAA", None) not in client.searches


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["before_search", "after_fetch"])
@pytest.mark.parametrize("anchor_state", ["present", "missing", "epoch_changed", "search_failed"])
async def test_sparse_source_count_drift_keeps_only_a_reconfirmed_anchor(stage, anchor_state):
    client = SyntheticClient()
    client.folder_sizes["INBOX"] = 900
    client.content["INBOX"][1].append(header(2, "<inbox-reply@example.test>", ROOT))
    examine, fetch, search = client.examine_move_folder, client.fetch_move_headers, client.search_move_uids
    source_examines = 0
    drifted = False

    def drift():
        nonlocal drifted
        drifted = True
        client.folder_sizes["INBOX"] += 1
        if anchor_state == "missing":
            client.content["INBOX"][1].pop(0)
        elif anchor_state == "epoch_changed":
            client.content["INBOX"] = (12, client.content["INBOX"][1])

    async def examine_folder(folder, **kwargs):
        nonlocal source_examines
        if folder.path == "INBOX":
            source_examines += 1
            # The initial anchor needs two EXAMINEs; planning needs one more.
            if stage == "before_search" and source_examines == 4:
                drift()
        return await examine(folder, **kwargs)

    async def fetch_headers(uids):
        result = await fetch(uids)
        if stage == "after_fetch" and client.selected == "INBOX" and uids == {2}:
            drift()
        return result

    async def search_uids(uids=None, **kwargs):
        result = await search(uids, **kwargs)
        if drifted and anchor_state == "search_failed" and client.selected == "INBOX" and uids == {1}:
            raise IMAPMoveError("stale_source")
        return result

    client.examine_move_folder = examine_folder
    client.fetch_move_headers = fetch_headers
    client.search_move_uids = search_uids

    data = await preview(client)

    assert drifted and data["complete"] is False
    assert [row["uid"] for row in data["rows"] if row["folder"] == "INBOX"] == (
        [1] if anchor_state == "present" else []
    )
    assert client.searches.count(("INBOX", {1})) == (2 if anchor_state == "epoch_changed" else 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["epoch", "uid_set", "count", "bad_fetch", "list"])
async def test_sparse_folders_never_publish_rows_after_drift(change):
    client = SyntheticClient()
    client.folder_sizes["Filed"] = 900
    real_fetch = client.fetch_move_headers

    async def fetch(uids):
        found = await real_fetch(uids)
        if client.selected == "Filed":
            if change == "epoch":
                client.content["Filed"] = (23, client.content["Filed"][1])
            elif change == "uid_set":
                client.content["Filed"] = (22, [header(7, LEAF, MID)])
            elif change == "count":
                client.folder_sizes["Filed"] -= 1
            elif change == "bad_fetch":
                return [header(7, LEAF, MID)]
            else:
                client.rows[1] = row_name("Filed", r"\Sent")
        return found

    client.fetch_move_headers = fetch
    data = await preview(client)
    assert data["complete"] is False
    assert {row["folder"] for row in data["rows"]} == {"INBOX", "Projects"}


@pytest.mark.asyncio
async def test_sparse_destination_epoch_drift_invalidates_entire_preview():
    client = SyntheticClient()
    client.folder_sizes["Projects"] = 900
    real_fetch = client.fetch_move_headers

    async def fetch(uids):
        found = await real_fetch(uids)
        if client.selected == "Projects":
            client.content["Projects"] = (34, client.content["Projects"][1])
        return found

    client.fetch_move_headers = fetch
    with pytest.raises(IMAPMoveError, match="stale_destination"):
        await preview(client)
    assert ("Projects", {14}) in client.fetches


@pytest.mark.asyncio
async def test_sparse_cargo_anchor_does_not_expand_by_header_only():
    client = SyntheticClient()
    client.rows.append(row_name("Перемещения"))
    client.content["Перемещения"] = (77, [
        header(1, ROOT, subject="NOV 5"),
        header(2, "<outside-group@example.test>", ROOT, subject="NOV 8"),
    ])
    client.folder_sizes["Перемещения"] = 900
    data = await preview(client, anchor_folder="Перемещения", anchor_uidvalidity=77)
    assert data["complete"] is False
    assert [row["uid"] for row in data["rows"] if row["folder"] == "Перемещения"] == [1]
    assert client.targeted_searches == []


@pytest.mark.asyncio
async def test_sparse_search_budget_is_global(monkeypatch):
    client = SyntheticClient()
    client.folder_sizes.update(INBOX=1000, Filed=1000, Projects=1000, Replies=1000)
    monkeypatch.setattr(thread_move, "MAX_TARGET_SEARCHES", 2)
    data = await preview(client)
    assert data["complete"] is False
    assert len(client.targeted_searches) == 2
    assert [row["folder"] for row in data["rows"]] == ["INBOX", "Projects"]


@pytest.mark.asyncio
@pytest.mark.parametrize("destination_changed", [False, True], ids=["same-epoch", "new-epoch"])
async def test_sparse_timeout_still_revalidates_destination(destination_changed, monkeypatch):
    client = SyntheticClient()
    client.folder_sizes["Filed"] = 900
    listing, examine = client.move_folder_listing, client.examine_move_folder
    events = []

    class TimingOutProbe(SyntheticClient):
        unusable = False

        async def move_folder_listing(self):
            if self.unusable:
                raise OSError("probe session unusable")
            return await super().move_folder_listing()

        async def examine_move_folder(self, folder, **kwargs):
            if self.unusable:
                raise OSError("probe session unusable")
            return await super().examine_move_folder(folder, **kwargs)

        async def search_move_uids(self, uids=None, **kwargs):
            if self.unusable:
                raise OSError("probe session unusable")
            if self.selected == "Filed" and uids == {6}:
                # The metadata was fetched, but the UID was not reconfirmed.
                assert client.selected == primary_selection
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    self.unusable = True
                    events.append("sparse timeout")
                    if destination_changed:
                        client.content["Projects"] = (34, client.content["Projects"][1])
                    raise
            return await super().search_move_uids(uids, **kwargs)

    probe = TimingOutProbe()
    probe.content = client.content
    probe.folder_sizes = client.folder_sizes
    primary_selection = None

    @asynccontextmanager
    async def open_probe():
        nonlocal primary_selection
        primary_selection = client.selected
        yield probe

    async def list_folders():
        if "sparse timeout" in events:
            # This would fit in the primary budget without the optional probe.
            # The probe must not turn a slow, valid final LIST into a 503.
            await asyncio.sleep(0.4)
        events.append("LIST")
        return await listing()

    async def examine_folder(folder, **kwargs):
        result = await examine(folder, **kwargs)
        if folder.path == "Projects":
            events.append(("destination epoch", result[0]))
        return result

    client.move_folder_listing = list_folders
    client.examine_move_folder = examine_folder
    client.move_probe_session = open_probe
    monkeypatch.setattr(thread_move, "TIME_LIMIT", 0.6)
    monkeypatch.setattr(thread_move, "SPARSE_TIME_LIMIT", 0.4)

    if destination_changed:
        with pytest.raises(IMAPMoveError, match="stale_destination"):
            await preview(client)
    else:
        data = await preview(client)
        assert data["complete"] is False
        assert data["destination_uidvalidity"] == 33
        assert {(row["folder"], row["uid_validity"], row["uid"]) for row in data["rows"]} == {
            ("INBOX", 11, 1), ("Projects", 33, 14),
        }

    assert probe.unusable
    assert ("Filed", {6}) in probe.fetches
    assert ("Filed", {6}) not in client.fetches
    assert events[-3:] == ["sparse timeout", "LIST", ("destination epoch", 34 if destination_changed else 33)]


@pytest.mark.asyncio
async def test_targeted_header_search_escapes_terms_and_bounds_results():
    client = IMAPClient("unused", 143, "unused", "unused", use_ssl=False)
    wire = client.client = SimpleNamespace(
        protocol=SimpleNamespace(),
        uid_search=AsyncMock(return_value=SimpleNamespace(result="OK", lines=[b"7 42", b"searched"])),
    )
    assert await client.search_move_thread_candidates((r'<a\"b@example.test>',)) == {7, 42}
    wire.uid_search.assert_awaited_once_with(
        "OR", "OR", r'HEADER Message-ID "<a\\\"b@example.test>"',
        r'HEADER In-Reply-To "<a\\\"b@example.test>"', r'HEADER References "<a\\\"b@example.test>"',
        charset=None,
    )
    with pytest.raises(IMAPMoveError, match="invalid_source_identity"):
        await client.search_move_thread_candidates(("<a\r\nb>",))
    wire.uid_search.assert_awaited_once()
    wire.uid_search.return_value.lines[0] = b" ".join(str(uid).encode() for uid in range(1, 32))
    with pytest.raises(IMAPMoveError, match="stale_source"):
        await client.search_move_thread_candidates((ROOT,))


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["epoch", "uid_set", "list", "bad_fetch"])
async def test_census_drift_drops_unverified_rows(change):
    client = SyntheticClient()
    real_fetch = client.fetch_move_headers

    async def fetch(uids):
        found = await real_fetch(uids)
        if client.selected == "Filed":
            if change == "epoch":
                client.content["Filed"] = (999, client.content["Filed"][1])
            elif change == "uid_set":
                client.content["Filed"] = (22, [header(7, LEAF, MID)])
            elif change == "list":
                client.rows[1] = row_name("Filed", r"\Sent")
            else:
                raise IMAPMoveError("stale_source")
        return found

    client.fetch_move_headers = fetch
    data = await preview(client)
    assert data["complete"] is False
    assert {row["folder"] for row in data["rows"]} == {"INBOX", "Projects"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit", "threshold"), [("MAX_FOLDERS", 1), ("MAX_HEADERS", 1), ("MAX_ROWS", 1)])
async def test_preview_limits_keep_verified_anchor(monkeypatch, limit, threshold):
    client = SyntheticClient()
    monkeypatch.setattr(thread_move, limit, threshold)
    data = await preview(client)
    assert data["complete"] is False
    assert [row["folder"] for row in data["rows"]] == ["INBOX"]
    if limit != "MAX_ROWS":
        assert client.fetches == [("INBOX", {1})]


@pytest.mark.asyncio
async def test_mandatory_census_timeout_rejects_preview(monkeypatch):
    client = SyntheticClient()
    real_fetch = client.fetch_move_headers

    async def fetch(uids):
        if client.selected != "INBOX":
            await asyncio.Future()
        return await real_fetch(uids)

    client.fetch_move_headers = fetch
    monkeypatch.setattr(thread_move, "TIME_LIMIT", 0.05)
    with pytest.raises(IMAPMoveError, match="imap_unavailable"):
        await preview(client)


@pytest.mark.asyncio
async def test_preflight_checks_every_selected_identity_including_sent():
    client = SyntheticClient()
    plan = await preview(client)
    selected = [row for row in plan["rows"] if row["state"] in ("eligible", "sent_opt_in")]
    client.searches.clear()
    await thread_move.preflight_thread_move(client, rows=selected, destination_folder="Projects", destination_uidvalidity=33)
    assert client.searches == [("INBOX", {1}), ("Filed", {6}), ("Replies", {15})]
    client.content["Replies"][1].clear()
    with pytest.raises(IMAPMoveError, match="stale_source"):
        await thread_move.preflight_thread_move(client, rows=selected, destination_folder="Projects", destination_uidvalidity=33)


@pytest.mark.asyncio
@pytest.mark.parametrize(("change", "error"), [
    ("source_role", "protected_source"), ("destination_epoch", "stale_destination"),
    ("destination_role", "protected_destination"), ("source_collision", "folder_unavailable"),
])
async def test_preflight_rejects_changed_roles_epoch_and_collisions(change, error):
    client = SyntheticClient()
    row = (await preview(client))["rows"][0]
    if change == "source_role":
        client.rows[0] = row_name("INBOX", r"\Sent")
    elif change == "destination_epoch":
        client.content["Projects"] = (34, client.content["Projects"][1])
    elif change == "destination_role":
        client.rows[2] = row_name("Projects", r"\All")
    else:
        client.rows.append(row_name("Inbox"))
    with pytest.raises(IMAPMoveError, match=error):
        await thread_move.preflight_thread_move(
            client, rows=[row], destination_folder="Projects", destination_uidvalidity=33,
        )


def _wire_header(uid=41, *, raw=b"Message-ID: <root@example.test>\r\nSubject: Synthetic\r\n\r\n", after=False):
    attrs = f'UID {uid} INTERNALDATE "27-Nov-2026 10:30:00 +0000"'.encode()
    body = (
        b"BODY[HEADER.FIELDS (MESSAGE-ID REFERENCES IN-REPLY-TO SUBJECT FROM DATE)]<0> {"
        + str(len(raw)).encode() + b"}"
    )
    if after:
        return [b"1 FETCH (" + body, raw, b" " + attrs + b")"]
    return [b"1 FETCH (" + attrs + b" " + body, raw, b")"]


def test_metadata_validation_rejects_wrong_duplicate_and_truncated_uid_rows():
    for bad_rows, requested in [
        (_wire_header(42), {41}),
        (_wire_header() + _wire_header(), {41, 42}),
        (_wire_header(raw=b"References: <root@example.test>"), {41}),
        (_wire_header()[:2], {41}),
    ]:
        with pytest.raises(IMAPMoveError, match="stale_source"):
            _parse_move_headers(bad_rows, requested)
    assert _parse_move_headers(_wire_header(after=True), {41})[0].message_id == ROOT


@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "flags", "opt_in", "destination_epoch", "receipt_epoch", "error"), [
    ("Replies", r"\Sent", False, 33, 33, "protected_source"),
    ("Отправленные", "", False, 33, 33, "protected_source"),
    ("Everything", r"\All", True, 33, 33, "protected_source"),
    ("Replies", r"\Sent", True, 34, 33, "stale_destination"),
    ("Replies", r"\Sent", True, 33, 34, "move_uncertain"),
    ("Replies", r"\Sent", True, 33, 33, None),
])
async def test_each_native_move_rechecks_source_role_and_destination_epoch(
    source, flags, opt_in, destination_epoch, receipt_epoch, error, monkeypatch,
):
    def response(*lines):
        return SimpleNamespace(result="OK", lines=list(lines))

    client = IMAPClient("unused", 143, "unused", "unused", use_ssl=False)
    wire = client.client = SimpleNamespace(
        protocol=SimpleNamespace(), timeout=1,
        examine=AsyncMock(return_value=response(
            b"0 EXISTS", f"OK [UIDVALIDITY {destination_epoch}]".encode(), b"[READ-ONLY] done",
        )),
        select=AsyncMock(return_value=response(b"OK [UIDVALIDITY 41]", b"[READ-WRITE] done")),
        uid_search=AsyncMock(return_value=response(b"1", b"searched")),
        uid=AsyncMock(return_value=response(f"[COPYUID {receipt_epoch} 1 2] moved".encode())),
    )
    monkeypatch.setattr(client, "_discover_move_folder_rows", AsyncMock(return_value=(
        True, [row_name(source, flags), row_name("Projects")],
    )))
    move = client._move_message(
        source, 41, 1, "Projects", include_sent=opt_in, expected_destination_uidvalidity=33,
    )
    if error:
        with pytest.raises(IMAPMoveError, match=error):
            await move
    else:
        assert await move == IMAPMoveResult(33, 2)
    if error in ("protected_source", "stale_destination"):
        wire.select.assert_not_called()
        wire.uid.assert_not_called()
    else:
        wire.uid.assert_awaited_once_with("MOVE", "1", '"Projects"')


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("TEST_THREAD_MOVE_DOVECOT") != "1", reason="requires the local Dovecot Docker image")
async def test_dovecot_special_use_with_application(tmp_path, monkeypatch):
    """Opt-in: a disposable TLS mailbox, no Compose config, volumes or external services."""
    import httpx
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from src.api.workspace import _move_account_key
    from src.config import settings
    from src.db import get_db, get_engine, init_db
    from src.main import app

    name = "test-thread-move-" + secrets.token_hex(8)
    password = secrets.token_hex(20)
    config = tmp_path / "dovecot.conf"
    config.write_text(f"""
protocols = imap
listen = *
ssl = required
ssl_cert = </tmp/test-cert.pem
ssl_key = </tmp/test-key.pem
mail_home = /srv/mail/%u
mail_location = maildir:~/Mail
first_valid_uid = 1000
last_valid_uid = 1000
passdb {{
  driver = static
  args = password={password}
}}
userdb {{
  driver = static
  args = uid=1000 gid=1000 home=/srv/mail/%u
}}
namespace inbox {{
  inbox = yes
  separator = /
  mailbox Replies {{
    special_use = \\Sent
  }}
  mailbox Holding {{
    special_use = \\Trash
  }}
  mailbox Everything {{
    special_use = \\All
  }}
}}
log_path = /dev/stderr
""", encoding="ascii")

    def docker(*args, check=True):
        return subprocess.run(
            ["docker", *args], capture_output=True, text=True, check=check, timeout=20,
        )

    # Preview checks reserved archive folders even for a server-only move.
    # ASGITransport skips startup. Never consult a developer's local database.
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def database():
        async with sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, database)
    monkeypatch.setattr(settings, "mail_storage_path", str(tmp_path))
    try:
        await init_db(engine)
        docker(
            "run", "-d", "--pull=never", "--name", name, "-p", "127.0.0.1::993",
            "--tmpfs", "/srv/mail:rw,uid=1000,gid=1000,mode=0700",
            "--mount", f"type=bind,source={config},target=/test.conf,readonly",
            "--entrypoint", "sh", "dovecot/dovecot:2.3.21.1", "-ec",
            "openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost "
            "-addext subjectAltName=DNS:localhost,IP:127.0.0.1 -keyout /tmp/test-key.pem "
            "-out /tmp/test-cert.pem 2>/dev/null; exec dovecot -F -c /test.conf",
        )
        address = docker("port", name, "993/tcp").stdout.strip()
        assert address.startswith("127.0.0.1:")
        port = int(address.rsplit(":", 1)[1])
        cert = tmp_path / "test-cert.pem"
        async with asyncio.timeout(15):
            while True:
                if docker("cp", f"{name}:/tmp/test-cert.pem", str(cert), check=False).returncode == 0:
                    context = ssl.create_default_context(cafile=str(cert))
                    try:
                        seed = imaplib.IMAP4_SSL("127.0.0.1", port, timeout=1, ssl_context=context)
                    except (ConnectionError, TimeoutError):
                        pass
                    else:
                        break
                await asyncio.sleep(0.2)

        def seed_message(connection, folder, subject, own_id, ref=""):
            wire = (
                f"From: {SENDER}\r\nSubject: {subject}\r\nMessage-ID: {own_id}\r\n"
                f"Date: Fri, 27 Nov 2026 10:30:00 +0000\r\n"
                + (f"References: {ref}\r\n" if ref else "")
                + "\r\nSynthetic fixture body.\r\n"
            ).encode()
            assert connection.append(folder, None, WHEN, wire)[0] == "OK"

        with seed as connection:
            assert connection.login("synthetic", password)[0] == "OK"
            for folder in ("Filed", "Projects", "Replies", "Holding", "Everything"):
                assert connection.create(folder)[0] == "OK"
            seed_message(connection, "INBOX", "Origin", ROOT)
            seed_message(connection, "Filed", "Filed follow-up", MID, ROOT)
            seed_message(connection, "Replies", "Sent follow-up", LEAF, MID)
            # With MAX_HEADERS=5 the verified anchor leaves only four headers:
            # neither folder fits even without a discovery reserve.
            for folder in ("Filed", "Replies"):
                for index in range(4):
                    seed_message(connection, folder, "Unrelated", f"<{folder}-other-{index}@example.test>")
            seed_message(connection, "Holding", "Deleted", "<deleted@example.test>", MID)
            seed_message(connection, "Everything", "Catch-all", "<catchall@example.test>", LEAF)
            assert connection.select("INBOX", readonly=True)[0] == "OK"
            anchor_epoch = int(connection.response("UIDVALIDITY")[1][0])
            anchor_uid = int(connection.uid("SEARCH", None, "ALL")[1][0])

        monkeypatch.setenv("SSL_CERT_FILE", str(cert))
        for key, value in {
            "imap_enabled": True, "imap_move_enabled": True, "imap_host": "127.0.0.1",
            "imap_port": port, "imap_user": "synthetic", "imap_password": password,
        }.items():
            monkeypatch.setattr(settings, key, value)
        anchor = {
            "folder": "INBOX", "uid_validity": anchor_epoch, "uid": anchor_uid,
            "account_key": _move_account_key(),
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
            headers={"Sec-Fetch-Site": "same-origin"},
        ) as http:
            url = "/api/workspace/folders/move"
            with monkeypatch.context() as limited:
                limited.setattr(thread_move, "MAX_HEADERS", 5)
                targeted_results = []
                search_candidates = IMAPClient.search_move_thread_candidates

                async def record_candidates(client, identifiers):
                    matched = await search_candidates(client, identifiers)
                    if matched:
                        targeted_results.append((identifiers, matched))
                    return matched

                limited.setattr(IMAPClient, "search_move_thread_candidates", record_candidates)
                response = await http.post(f"{url}/preview", json={
                    "anchor": anchor, "destination_folder": "Projects",
                })
                assert response.status_code == 200, response.text
                partial = response.json()
                assert partial["complete"] is False
                assert {row["folder"]: row["state"] for row in partial["rows"]} == {
                    "INBOX": "eligible", "Filed": "eligible", "Replies": "sent_opt_in",
                    "Holding": "protected", "Everything": "protected",
                }
                assert any(ROOT in terms for terms, _ in targeted_results)
                assert any(MID in terms for terms, _ in targeted_results)

            response = await http.post(f"{url}/preview", json={"anchor": anchor, "destination_folder": "Projects"})
            assert response.status_code == 200, response.text
            plan = response.json()
            assert plan["complete"] is True, plan
            rows = {row["folder"]: row for row in plan["rows"]}
            assert {folder: row["state"] for folder, row in rows.items()} == {
                "INBOX": "eligible", "Filed": "eligible", "Replies": "sent_opt_in",
                "Holding": "protected", "Everything": "protected",
            }
            selected = [rows[folder]["row_id"] for folder in ("Filed", "Replies")]
            response = await http.post(f"{url}/confirm", json={
                "preview_id": plan["preview_id"], "selected_row_ids": selected, "include_sent": True,
            })
            assert response.status_code == 200, response.text
            assert response.json()["results"] == [{"row_id": key, "status": "moved"} for key in selected]

            # The same anchor still has related messages in other folders, but
            # dragging the reader card permits only this one physical message.
            response = await http.post(f"{url}/preview", json={
                "scope": "message", "anchor": anchor, "destination_folder": "Filed",
            })
            assert response.status_code == 200, response.text
            card_plan = response.json()
            assert [row["folder"] for row in card_plan["rows"]] == ["INBOX"]
            row_id = card_plan["rows"][0]["row_id"]
            response = await http.post(f"{url}/confirm", json={
                "preview_id": card_plan["preview_id"], "selected_row_ids": [row_id],
            })
            assert response.status_code == 200, response.text
            assert response.json()["results"] == [{"row_id": row_id, "status": "moved"}]

        with imaplib.IMAP4_SSL("127.0.0.1", port, timeout=3, ssl_context=context) as independent:
            assert independent.login("synthetic", password)[0] == "OK"
            for folder, count in {"INBOX": 0, "Filed": 5, "Replies": 4, "Projects": 2, "Holding": 1, "Everything": 1}.items():
                assert independent.select(folder, readonly=True) == ("OK", [str(count).encode()])
            assert independent.select("Filed", readonly=True)[0] == "OK"
            status, found = independent.uid("SEARCH", None, "HEADER", "Message-ID", ROOT)
            assert status == "OK" and len(found[0].split()) == 1
            assert independent.select("Projects", readonly=True)[0] == "OK"
            status, headers = independent.fetch("1:2", "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
            assert status == "OK"
            ids = {item[1].split(b":", 1)[1].strip().decode() for item in headers if isinstance(item, tuple)}
            assert ids == {MID, LEAF}
    finally:
        docker("rm", "-f", name, check=False)
        await engine.dispose()
