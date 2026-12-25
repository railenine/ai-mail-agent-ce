"""A delta is safe to apply only to its complete, selected folder snapshot."""

from itertools import permutations

import pytest

from src.mail.archive_delta import apply_delta
from src.mail.archive_headers import _Known

_KNOWN = {uid: _Known(None, None, uid != 8, i) for i, uid in enumerate((2, 7, 8, 15), 1)}
_POINT = (16, 51)
_OLD = {2: True, 7: True, 8: False, 15: True}
_CHANGE = rb"2 FETCH (UID 7 FLAGS (\Seen) MODSEQ (52))"
_NEW = rb"5 FETCH (UID 19 MODSEQ (52) FLAGS ())"
_GONE = b"VANISHED (EARLIER) 7:8"


def delta(*lines, current=(16, 52), total=4, qresync=True):
    return apply_delta(_KNOWN, _POINT, current, total, list(lines), qresync=qresync)


@pytest.mark.parametrize("fields", list(permutations([b"uid 7", b"modseq (52)", rb"FLAGS (\sEEN $label \Answered)"])))
def test_fetch_order_and_case(fields):
    line = b"2 fetch (" + b" ".join(fields) + b")"
    assert delta(line, qresync=False) == {**_OLD, 7: False}
    assert delta(current=_POINT) == _OLD


def test_vanished_and_new_with_same_total_and_unordered_fetches():
    result = delta(_GONE, rb"4 FETCH (UID 24 MODSEQ (58) FLAGS (\SeenOther))",
                   rb"3 FETCH (UID 22 MODSEQ (57) FLAGS (\SEEN))",
                   b"1 FETCH (MODSEQ (55) FLAGS () UID 2)", current=(25, 58))
    assert result == {2: True, 15: True, 22: False, 24: True}
    assert delta(b"VANISHED (EARLIER) 2,7:8,15", total=0) == {}
    assert delta(current=_POINT) == _OLD


def test_condstore_new_uid_and_highest_modseq():
    assert delta(_NEW, current=(20, 52), total=5, qresync=False) == {**_OLD, 19: True}
    ceiling = 2**63 - 1
    assert delta(_CHANGE.replace(b"(52)", f"({ceiling})".encode()), current=(16, ceiling))[7] is False


@pytest.mark.parametrize("bad", [
    b"FLAGS ()", b"UID 7 FLAGS ()", b"UID 7 MODSEQ (52)", b"MODSEQ (52) FLAGS ()",
    b"UID 7 UID 7 MODSEQ (52) FLAGS ()", b"UID 7 MODSEQ (52) FLAGS () FLAGS ()",
    b"UID 7 MODSEQ (52) MODSEQ (52) FLAGS ()", b"UID 7 MODSEQ (52) FLAGS () JUNK",
    b'UID 7 MODSEQ (52) FLAGS ("x")', b"UID 7 MODSEQ (52) FLAGS ( X)", rb"UID 7 MODSEQ (52) FLAGS (\Seen \seen)",
    b"UID 7 MODSEQ (52) FLAGS () ", b"UID 07 MODSEQ (52) FLAGS ()", b"UID 0 MODSEQ (52) FLAGS ()",
    b"UID 7 MODSEQ (51) FLAGS ()", b"UID 7 MODSEQ (53) FLAGS ()", b"UID 7 MODSEQ (0) FLAGS ()",
    b"UID 7 MODSEQ (99999999999999999999) FLAGS ()", b"UID 7 MODSEQ (52) FLAGS (" + b"x" * 65536 + b")",
])
def test_reject_ambiguous_fields(bad):
    with pytest.raises(ConnectionError):
        delta(b"2 FETCH (" + bad + b")")


@pytest.mark.parametrize("bad", [
    b"7:", b"2:4294967295", b"7:8,8", b"7:8,7", b"7,7,8", b"8:7", b"7,8,", b"7,8,10", b"7:8,*", b"0,7:8",
])
def test_reject_invalid_or_unverified_ranges(bad):
    with pytest.raises(ConnectionError):
        delta(b"VANISHED (EARLIER) " + bad, total=2)
    assert delta(current=_POINT) == _OLD


@pytest.mark.parametrize("lines,current,total", [
    ([], (16, 52), 4), ([], (16, 51), 3), ([], (16, 50), 4), ([], (15, 51), 4), ([], (17, 51), 4),
    ([_CHANGE], (16, 53), 4), ([_CHANGE], (16, 51), 4), ([_CHANGE], (16, 52), 5), ([_CHANGE], (18, 52), 4),
    ([_CHANGE, _CHANGE], (16, 52), 4), ([_CHANGE, _GONE], (16, 52), 2),
    ([_GONE, _CHANGE], (16, 52), 3), ([_GONE, _GONE], (16, 52), 2),
    ([b"VANISHED 7:8"], (16, 52), 2), ([b"1 EXPUNGE"], (16, 52), 3),
    ([_NEW], (19, 52), 5), ([_NEW], (20, 52), 4),
    ([_CHANGE.replace(b"2 FETCH", b"1 FETCH")], (16, 52), 4),
    ([_CHANGE.replace(b"UID 7", b"UID 5")], (16, 52), 5),
    ([_CHANGE, _NEW.replace(b"5 FETCH", b"2 FETCH")], (20, 52), 5),
])
def test_reject_incomplete_or_contradictory_evidence(lines, current, total):
    with pytest.raises(ConnectionError):
        delta(*lines, current=current, total=total)


def test_no_expunge_evidence_for_condstore():
    with pytest.raises(ConnectionError):
        delta(_GONE, total=2, qresync=False)


@pytest.mark.parametrize("marker", [None, (), (16, 0), (16, True), (2**32, 54), (16, 2**63)])
def test_bad_checkpoint(marker):
    with pytest.raises(ConnectionError):
        apply_delta(_KNOWN, marker, (16, 52), 4, [_CHANGE], qresync=True)
