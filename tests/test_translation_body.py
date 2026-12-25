"""Translation must target only the new text of the selected message."""
import json

import pytest
from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.api import archive_assist, chat_translation
from src.db import get_engine, init_db
from src.db.models import Email
from src.mail.translation_body import translation_body


@pytest.mark.parametrize("old", [
    "-----Original Message-----\nContents",
    "----- Пересылаемое сообщение -----\nContents",
    "On Fri, 9 Dec 2026, Tom <tom@example.test> wrote:\nContents",
    "On Fri, 9 Dec 2026,\nTom <tom@example.test> wrote:\nContents",
    "Автор <author@example.test> писал(а) 03.02.2025 09:30:\nContents",
    "发件人: Tom\n日期: 2026-12-01\n收件人: Bob\nSubject: Stocks\nContents",
    "От: Tom\nОтправлено: вчера\nКому: Bob\nТема: Stocks\nContents",
    "From: Tom\nSent: yesterday\nSubject: Stocks\nContents",
    "---------- 原始邮件 ----------\nContents",
    "Best regards,\nJohn Smith\nTel: 12345",
    "-- \nYour team",
])
def test_plain_history_and_signatures(old):
    assert translation_body("Confirmed.\r\n\r\n" + old, None) == "Confirmed."


def test_plain_replies_preserve_numbers_and_author_paragraphs():
    body = "On Monday Alice wrote:\n> First question\nFirst reply\n>> Older\n> Second\nSecond reply\n\n> 10 units"
    assert translation_body(body, None) == "First reply\nSecond reply\n\n> 10 units"
    for text in ["From: Paris\nTo: Rome\n10 units", "Approved\nRegards,\nTom\nPS: ship today."]:
        assert translation_body(text, None) == text


def test_html_preferred_and_quote_ownership_preserved():
    raw = ('<p>First &amp; second</p><div class="gmail_quote"><p>On Friday, Alice wrote:</p>'
           '<blockquote>OLD<blockquote>OLDER</blockquote></blockquote>'
           '<p>Inline answer</p><blockquote>OLD</blockquote><p>Second answer</p></div>'
           '<table><tr><td>Model</td><td>240</td></tr></table>'
           '<div class="gmail_signature">CONTACT</div><script>NEVER</script>')
    result = translation_body("flattened OLD", raw)
    assert result.split() == ["First", "&", "second", "Inline", "answer", "Second", "answer", "Model", "240"]
    assert "Model\t240" in result


def test_multilingual_embedded_header_skips_body_but_keeps_following_reply():
    raw = ('<p>Current</p><div><div>-------- 原始邮件 --------</div>'
           '<div>主　题：Delivery<br>发件人：sender@example.test<br>收 件 人：receiver@example.test<br>'
           'Date：2026-12-01</div><p>OLD</p></div><p>Inline reply</p>')
    assert translation_body(None, raw).split() == ["Current", "Inline", "reply"]


def test_explicit_and_unmarked_signatures_and_attributions():
    raw = ('<div>Thanks</div><div class="moz-cite-prefix">On 2026-11-12, User wrote:</div>'
           '<blockquote type="cite">OLD</blockquote><div class="moz-signature">CONTACT</div>')
    assert translation_body("", raw) == "Thanks"
    assert translation_body("", "<p>Today</p><p>С уважением,</p><p>Иван</p>") == "Today"
    assert translation_body("OLD", "<blockquote>OLD</blockquote>") == ""
    assert translation_body("Fallback", "<br>") == "Fallback"


@pytest.mark.asyncio
async def test_selected_html_only_reaches_segments_and_other_actions_unchanged(monkeypatch):
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    try:
        await init_db(engine)
        async with async_sessionmaker(engine)() as db:
            db.add(Email(id=8, message_id="<8@example.test>", subject="subject", sender="a@example.test",
                         raw_archive_path="synthetic/8", body_text="NEW\nOLD", body_html=(
                             "<p>NEW</p><blockquote>" + "OLD" * 45000 + "</blockquote>")))
            await db.commit()

            async def members(db, selected, action):
                return [8], False

            calls = []
            async def complete(messages, **kwargs):
                payload = json.loads(messages[-1]["content"].split("Данные архива:\n",1)[1])
                calls.append(payload["segments"])
                return json.dumps({"segments":payload["segments"]}), False

            async def progress(_):
                pass

            monkeypatch.setattr(archive_assist, "member_ids", members)
            monkeypatch.setattr(archive_assist, "complete", complete)
            action = archive_assist.Assistance(action="translate")
            result = await chat_translation.translate_selected(db, 8, action, progress)
            assert result["text"] == "NEW" and not result["partial"]
            assert calls == [[{"id": 1, "text": "NEW"}]]
            direct, _ = await archive_assist.archive_context(db, 8, action)
            assert direct[0]["text"] == "NEW"
            for other in ["summary","draft"]:
                docs, _ = await archive_assist.archive_context(db, 8, archive_assist.Assistance(action=other))
                assert docs[0]["text"] == "NEW\nOLD"
            await db.execute(update(Email).where(Email.id == 8).values(body_html="<blockquote>OLD</blockquote>"))
            await db.commit()
            with pytest.raises(HTTPException) as error:
                await chat_translation.translate_selected(db, 8, action, progress)
            assert error.value.status_code == 422 and len(calls) == 1
    finally:
        await engine.dispose()


@pytest.mark.parametrize(("body", "expected"), [
    ("On Friday we can ship.\nOn Monday Alice wrote:\n> Old", "On Friday we can ship."),
    ("On Monday Alice wrote:\n> 10 units\nYes.", "Yes."),
    ("Answer\n> Cost\n> 10 units\n> OK?", "Answer"),
    ("Answer\n-----Original message-----\n> Old\nMore", "Answer\nMore"),
    ("Answer\n-- \nJohn\n> Old\nMore", "Answer\nMore"),
])
def test_plain_quote_boundaries(body, expected):
    assert translation_body(body, None) == expected


def test_shipping_labels_are_not_a_mail_header():
    route = "From: Paris\nTo: Berlin\nDate: April"
    assert translation_body(route + "\n12 units", None) == route + "\n12 units"
    body = "<div>" + route.replace("\n", "<br>") + "</div><p>12 units</p>"
    assert translation_body(None, body).split() == (route + " 12 units").split()


def test_html_header_without_email_still_removes_history():
    html = "<p>Today</p><div>From: Bob<br>Sent: Monday<br>To: Sue<br>Subject: RE</div><p>Old</p><p>Older</p>"
    assert translation_body(None, html) == "Today"
