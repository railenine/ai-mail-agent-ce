import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import aioimaplib
import pytest

from src.mail.folders import MailboxFolder, is_move_target, parse_folders
from src.mail.imap_client import IMAPClient
from src.mail.imap_move import IMAPMoveError, IMAPMoveResult


_PLAIN_LIST = b'LIST "" "*"'
_SPECIAL_USE_LIST = _PLAIN_LIST + b" RETURN (SPECIAL-USE)"
_SELECT = b'SELECT "INBOX"'
_SEARCH = b"UID SEARCH UID 41"
_MOVE = b'UID MOVE 41 "A* B"'
_AUTH = [b"CAPABILITY", b"LOGIN test-user \"test-password\"", b"CAPABILITY"]


@asynccontextmanager
async def loopback_imap(scenario):
    transcript = []
    disconnected = asyncio.Event()
    connections = []
    uidvalidity = b"34" if scenario == "stale_uidvalidity" else b"33"
    search = b"" if scenario == "missing_uid" else b" 41"
    ordinary_rows = (
        b'* LIST () "/" "INBOX"\r\n* LIST () "/" "A* B"\r\n* LIST () "/" "Quarantine"\r\n'
    )
    special_rows = ordinary_rows.replace(b'() "/" "Quarantine"', b'(\\Junk) "/" "Quarantine"')
    if scenario == "duplicate_target":
        special_rows += b'* LIST () "/" "A* B"\r\n'
    select_code = {
        "implicit_read_write": b"@ OK selected",
        "tagged_read_only": b"@ OK [READ-ONLY] selected",
        "untagged_read_only": b"* NO [READ-ONLY] read only\r\n@ OK selected",
        "uidnotsticky": b"* NO [UIDNOTSTICKY] unstable UIDs\r\n@ OK selected",
    }.get(scenario, b"@ OK [READ-WRITE] selected")
    responses = {
        _PLAIN_LIST: ordinary_rows + b"@ OK listed\r\n",
        _SPECIAL_USE_LIST: b"@ BAD rejected\r\n" if scenario == "special_use_failed" else special_rows + b"@ OK listed\r\n",
        _SELECT: b"* 1 EXISTS\r\n* OK [UIDVALIDITY " + uidvalidity + b"] identity\r\n" + select_code + b"\r\n",
        _SEARCH: b"* SEARCH" + search + b"\r\n@ OK searched\r\n",
        _MOVE: {
            "singletons": b"@ OK [COPYUID 88 41:41 92:92] moved\r\n",
            "missing_copyuid": b"@ OK moved\r\n",
            "wrong_copyuid": b"@ OK [COPYUID 88 42 92] moved\r\n",
            "multi_uid_range": b"@ OK [COPYUID 88 41 92:93] moved\r\n",
            "multi_uid_set": b"@ OK [COPYUID 88 41,42 92,93] moved\r\n",
            "tagged_no": b"@ NO move failed\r\n",
            "disconnect_after_move": None,
        }.get(scenario, b"* OK [COPYUID 88 41 92] moved\r\n* 1 EXPUNGE\r\n@ OK moved\r\n"),
        b"LOGOUT": b"* BYE logging out\r\n@ OK logged out\r\n",
    }
    initial_capability = b"IMAP4rev1 UIDPLUS SPECIAL-USE MOVE"
    authenticated_capability = {
        "unsupported_after_login": b"IMAP4rev1 UIDPLUS SPECIAL-USE",
        "missing_uidplus": b"IMAP4rev1 SPECIAL-USE MOVE",
        "without_special_use": b"IMAP4rev1 UIDPLUS MOVE",
        "malformed_capabilities": b"IMAP4rev1 UIDPLUS SPECIAL-USE * MOVE",
        "missing_protocol_version": b"UIDPLUS SPECIAL-USE MOVE",
    }.get(scenario, initial_capability)

    async def serve(reader, writer):
        connections.append(writer)
        authenticated = False
        try:
            writer.write(b"* OK synthetic IMAP\r\n")
            await writer.drain()
            while line := await reader.readline():
                tag, command = line.rstrip(b"\r\n").split(b" ", 1)
                transcript.append(command)
                if command == b"CAPABILITY":
                    caps = authenticated_capability if authenticated else initial_capability
                    answer = b"* CAPABILITY " + caps + b"\r\n@ OK capabilities\r\n"
                elif command.startswith(b"LOGIN "):
                    authenticated = True
                    answer = b"@ OK authenticated\r\n"
                else:
                    answer = responses.get(command, b"@ BAD unexpected command\r\n")
                if answer is None:
                    break
                writer.write(answer.replace(b"@", tag))
                await writer.drain()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            finally:
                disconnected.set()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        client = IMAPClient("127.0.0.1", port, "test-user", "test-password", use_ssl=False)
        yield client, transcript
        await asyncio.wait_for(disconnected.wait(), 5)
        assert len(connections) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "error", "commands"),
    [
        ("confirmed", None, [_SPECIAL_USE_LIST, _SELECT, _SEARCH, _MOVE]),
        ("singletons", None, [_SPECIAL_USE_LIST, _SELECT, _SEARCH, _MOVE]),
        ("implicit_read_write", None, [_SPECIAL_USE_LIST, _SELECT, _SEARCH, _MOVE]),
        ("stale_uidvalidity", "stale_source", [_SPECIAL_USE_LIST, _SELECT]),
        ("uidnotsticky", "stale_source", [_SPECIAL_USE_LIST, _SELECT]),
        ("tagged_read_only", "source_not_read_write", [_SPECIAL_USE_LIST, _SELECT]),
        ("untagged_read_only", "source_not_read_write", [_SPECIAL_USE_LIST, _SELECT]),
        ("missing_uid", "stale_source", [_SPECIAL_USE_LIST, _SELECT, _SEARCH]),
        ("unsupported_after_login", "move_unsupported", []),
        ("missing_uidplus", "move_unsupported", []),
        ("malformed_capabilities", "imap_unavailable", []),
        ("special_use_failed", "imap_unavailable", [_SPECIAL_USE_LIST]),
        ("duplicate_target", "folder_unavailable", [_SPECIAL_USE_LIST]),
        ("protected", "protected_destination", [_SPECIAL_USE_LIST]),
        ("reject_before_send", "imap_unavailable", [_SPECIAL_USE_LIST, _SELECT, _SEARCH]),
        ("missing_copyuid", "move_uncertain", [_SPECIAL_USE_LIST, _SELECT, _SEARCH, _MOVE]),
        ("wrong_copyuid", "move_uncertain", [_SPECIAL_USE_LIST, _SELECT, _SEARCH, _MOVE]),
        ("multi_uid_range", "move_uncertain", [_SPECIAL_USE_LIST, _SELECT, _SEARCH, _MOVE]),
        ("multi_uid_set", "move_uncertain", [_SPECIAL_USE_LIST, _SELECT, _SEARCH, _MOVE]),
        ("tagged_no", "move_uncertain", [_SPECIAL_USE_LIST, _SELECT, _SEARCH, _MOVE]),
        ("disconnect_after_move", "move_uncertain", [_SPECIAL_USE_LIST, _SELECT, _SEARCH, _MOVE]),
    ],
)
async def test_native_single_uid_move_over_loopback(scenario, error, commands, monkeypatch):
    if scenario == "reject_before_send":
        monkeypatch.setattr(aioimaplib.IMAP4, "uid", AsyncMock(side_effect=ConnectionError))
    async with loopback_imap(scenario) as (client, transcript):
        target = "Quarantine" if scenario == "protected" else "A* B"
        move = client.move_message(source_folder="INBOX", source_uidvalidity=33, uid=41, destination_folder=target)
        if error is None:
            assert await asyncio.wait_for(move, 5) == IMAPMoveResult(88, 92)
        else:
            with pytest.raises(IMAPMoveError) as caught:
                await asyncio.wait_for(move, 5)
            assert caught.value.code == error
    # An exact transcript detects any retry, non-UID MOVE, fallback mutation,
    # or expunging CLOSE. The selected connection is closed out of band.
    assert transcript == _AUTH + commands
    assert client.client is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "enabled", "commands"),
    [
        ("confirmed", True, [_SPECIAL_USE_LIST]),
        ("without_special_use", True, [_PLAIN_LIST]),
        ("unsupported_after_login", False, [_PLAIN_LIST]),
        ("missing_uidplus", False, [_PLAIN_LIST]),
        ("malformed_capabilities", False, [_PLAIN_LIST]),
        ("missing_protocol_version", False, [_PLAIN_LIST]),
        ("special_use_failed", False, [_SPECIAL_USE_LIST, _PLAIN_LIST]),
    ],
)
async def test_move_discovery_reads_folders_without_select_or_mutation(scenario, enabled, commands):
    async with loopback_imap(scenario) as (client, transcript):
        try:
            await asyncio.wait_for(client.connect(select_mailbox=False), 5)
            available, folders = await asyncio.wait_for(client.discover_move_folders(), 5)
        finally:
            await client.disconnect()
    assert available is enabled
    assert [folder.path for folder in folders] == ["INBOX", "A* B", "Quarantine"]
    assert is_move_target(folders[-1]) is (scenario != "confirmed")
    assert transcript == _AUTH + commands + [b"LOGOUT"]


def test_list_flags_keep_wire_spelling_and_exclude_junk_quarantine():
    quarantine, team = parse_folders([
        rb'LIST (\HasNoChildren \Junk) "/" "Quarantine"',
        rb'LIST (\HasNoChildren) "/" "Team"',
    ])

    assert quarantine == MailboxFolder("Quarantine", "/", True)
    assert quarantine.flags == {rb"\HasNoChildren", rb"\Junk"}
    assert not is_move_target(quarantine)
    assert is_move_target(team)


@pytest.mark.asyncio
@pytest.mark.parametrize("offset", [3, 4])
async def test_browse_at_or_beyond_end_does_not_fetch(offset):
    client = IMAPClient("unused", 143, "test-user", "test-password", use_ssl=False)
    client.client = AsyncMock()

    assert await client.browse_folder_headers(total=3, offset=offset) == []
    client.client.fetch.assert_not_called()
