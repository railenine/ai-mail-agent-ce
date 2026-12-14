from html.parser import HTMLParser

import pytest

from src.mail.html_preview import format_mail_html


MARKER = "<div>---------- 原始邮件 ----------</div>"
HEADER = ("<div>主　题：Delivery<br>发件人：sender@example.test<br>"
          "收 件 人：receiver@example.test<br>抄送人：assistant@example.test<br>"
          "日　期：2026-12-01</div>")
TABLE = "<table><tr><td>Order table</td></tr></table>"


class ReadingView(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.depth = 0
        self.visible = []
        self.hidden = []
        self.feed(source)
        assert self.depth == 0

    def handle_starttag(self, tag, attrs):
        if tag == "details":
            self.depth += 1
        if tag == "img":
            self.handle_data(dict(attrs)["src"])

    def handle_endtag(self, tag):
        if tag == "details":
            self.depth -= 1
            assert self.depth >= 0

    def handle_data(self, data):
        (self.hidden if self.depth else self.visible).append(data)


def test_bounded_original_folds_old_message_and_stops_before_outer_reply():
    raw = "<p>Current</p><div><div><br></div>" + MARKER + HEADER
    raw += "<p>Old line</p><p>Old signature</p></div><p>Inline answer</p>" + TABLE
    result = ReadingView(format_mail_html(raw).html)
    assert {"Current", "Inline answer", "Order table"} <= set(result.visible)
    assert {"Old line", "Old signature", "---------- 原始邮件 ----------"} <= set(result.hidden)


def test_nested_protected_blocks_leave_following_inline_text_and_tables_visible():
    raw = ("<p>New</p><div>" + MARKER + HEADER + "<div><div><p>Old line</p>"
           "<blockquote>Earlier question</blockquote><p>My inline answer</p>" + TABLE +
           "<blockquote>Second question</blockquote><p>Another answer</p></div></div></div>")
    result = ReadingView(format_mail_html(raw).html)
    assert {"New", "My inline answer", "Another answer", "Order table"} <= set(result.visible)
    assert {"Earlier question", "Second question"} <= set(result.hidden)
    assert "Old line" in result.hidden


def test_historical_table_and_comment_belong_to_the_original():
    raw = ("<div>" + MARKER + HEADER + "<div><p>Old line</p>" + TABLE +
           "<p>Updated quantities</p><blockquote>Old prices</blockquote></div></div>")
    result = ReadingView(format_mail_html(raw).html)
    assert {"Order table", "Updated quantities", "Old line"} <= set(result.hidden)
    assert "Old prices" in result.hidden


def test_historical_image_and_caption_belong_to_original_in_both_media_modes():
    url = "https://assets.example.test/picture"
    raw = '<div>' + MARKER + HEADER + '<div><img src="' + url + '"><p>Image caption</p></div></div>'
    result = format_mail_html(raw)
    for version in (result.html, result.html_with_media):
        view = ReadingView(version)
        assert "Image caption" in view.hidden
        assert "---------- 原始邮件 ----------" in view.hidden
    assert url in ReadingView(result.html_with_media).hidden
    assert "<img" not in result.html and url not in result.html


@pytest.mark.parametrize("tag", ["audio", "video"])
def test_blocked_media_keeps_quote_boundary_and_drops_fallback_content(tag):
    url = "https://assets.example.test/media"
    media = f'<{tag} src="{url}"><p>Fallback &amp; text</p></{tag}>'
    mail = format_mail_html("<div>" + MARKER + HEADER + media + "<p>Original note</p></div><p>Current note</p>")
    assert "Fallback" not in mail.html and url not in mail.html and f"<{tag}" not in mail.html
    for version in (mail.html, mail.html_with_media):
        assert "Current note" in ReadingView(version).visible and "Original note" in ReadingView(version).hidden


def test_repeated_headers_in_a_flat_container_include_each_original_body():
    raw = "<div>" + MARKER + HEADER + "<p>First old paragraph</p><p>First old ending</p>"
    raw += MARKER + HEADER + "<p>Second old ending</p><blockquote>Another original</blockquote></div><p>Fresh answer</p>"
    result = ReadingView(format_mail_html(raw).html)
    assert {"First old ending", "Second old ending"} <= set(result.hidden)
    assert "Fresh answer" in result.visible
    assert result.hidden.count("---------- 原始邮件 ----------") == 2
    assert "Another original" in result.hidden


@pytest.mark.parametrize("attribution", ["01.12.2026 12:34, Author пишет:", "On 2026-12-01, Author wrote:"])
def test_imported_thunderbird_message_folds_old_prose_before_verified_nested_quote(attribution):
    raw = "<div>" + MARKER + HEADER + "<p>Old message</p><p>Second paragraph</p>" + TABLE
    raw += "<p>Inline about the quantities</p>" + f'<div class="moz-cite-prefix">{attribution}</div>'
    raw += "<blockquote>Earlier question</blockquote><p>Inline after the question</p></div>"
    result = ReadingView(format_mail_html(raw).html)
    assert {"Old message", "Second paragraph", "Earlier question"} <= set(result.hidden)
    assert {"Inline about the quantities", "Order table", "Inline after the question"} <= set(result.visible)


def test_undated_nested_attribution_keeps_the_whole_marked_original_hidden():
    raw = "<div>" + MARKER + HEADER + '<p>First old sentence</p><div class="moz-cite-prefix">On Monday, A wrote:</div>'
    raw += "<blockquote>Question</blockquote></div>"
    result = ReadingView(format_mail_html(raw).html)
    assert {"First old sentence", "Question"} <= set(result.hidden)


def test_empty_terminal_blockquotes_do_not_break_a_bounded_original():
    raw = "<div>" + MARKER + HEADER + "<p>Old body</p><div><blockquote><br></blockquote></div></div>"
    result = ReadingView(format_mail_html(raw + "<p>New answer</p>").html)
    assert "Old body" in result.hidden and "New answer" in result.visible


@pytest.mark.parametrize("tail", ["<p>New answer</p>", TABLE, '<img src="https://assets.example.test/picture">'])
def test_empty_quote_inside_original_does_not_end_the_historical_body(tail):
    raw = "<div>" + MARKER + HEADER + "<p>Unclassified</p><blockquote><br></blockquote>" + tail + "</div>"
    mail = format_mail_html(raw)
    for version in (mail.html, mail.html_with_media):
        if version:
            assert "Unclassified" in ReadingView(version).hidden


def test_validated_divider_folds_body_when_current_words_share_its_parent():
    raw = "<div>Current" + MARKER + HEADER + "<p>Possible answer</p></div>"
    result = ReadingView(format_mail_html(raw).html)
    assert "Current" in result.visible and "Possible answer" in result.hidden
    assert "---------- 原始邮件 ----------" in result.hidden


@pytest.mark.parametrize("header", [
    HEADER.replace("sender@example.test", "Someone"),
    HEADER.replace("日　期", "Other"),
    "<p>Unrelated prose</p>" + HEADER,
    "<div>Updated delivery information: " + HEADER + "</div>",
])
def test_ambiguous_headers_dont_fold_even_with_divider(header):
    assert "<details" not in format_mail_html("<div>" + MARKER + header + "<p>Body</p></div>").html


def test_divider_in_table_and_prose_mention_are_not_history_boundaries():
    assert "<details" not in format_mail_html("<table><tr><td>" + MARKER + HEADER + "</td></tr></table>").html
    assert "<details" not in format_mail_html("<div>Please read 原始邮件</div>" + HEADER).html


def test_adjacent_traditional_header_paragraphs_and_repeated_message_sections():
    original = ("<div><p>—— 原始郵件 ——</p><p>寄件人：sender@example.test</p>"
                "<p>發送時間：2026-12-01</p><p>收件人：recipient</p><p>主旨：Question</p>"
                "<p>Old message</p></div>")
    view = ReadingView(format_mail_html(original + "<p>Fresh answer</p>" + original).html)
    assert "Fresh answer" in view.visible and view.hidden.count("Old message") == 2

@pytest.mark.parametrize("divider", [MARKER, "<p>----- Original Message -----</p>", "<p>----- Исходное сообщение -----</p>", ""])
def test_mixed_language_header_in_separate_paragraphs_folds_all_old_content(divider):
    raw = ("<p>New proposal</p><div>" + divider + "<p>From: mail@example.test</p>"
           "<p>日期：2026-03-19</p><p>Кому: peer@example.test</p><p>主旨：Re: Proposal</p></div>"
           "<p>Доставка согласована</p><div>运输条款。</div>" + TABLE +
           "<p>Old signature</p><blockquote>Nested price</blockquote>")
    view = ReadingView(format_mail_html(raw).html)
    assert view.visible == ["New proposal"]
    assert {"Доставка согласована", "运输条款。", "Order table", "Old signature", "Nested price"} <= set(view.hidden)


def test_current_inline_table_between_separately_bounded_originals_stays_visible():
    raw = ("<p>Current</p><div>" + MARKER + HEADER + "<p>Old quotation</p></div>" +
           "<p>I confirm the following order</p>" + TABLE + "<div>" + MARKER + HEADER +
           "<p>Second old quotation</p><table><tr><td>Superseded quantity</td></tr></table></div>")
    view = ReadingView(format_mail_html(raw).html)
    assert {"Current", "I confirm the following order", "Order table"} <= set(view.visible)
    assert {"Old quotation", "Second old quotation", "Superseded quantity"} <= set(view.hidden)


def test_media_only_body_in_bounded_original_does_not_consume_current_follow_up():
    raw = "<div>" + MARKER + HEADER + '<img src="https://assets.example.test/item"></div><p>Current follow-up</p>'
    result = format_mail_html(raw)
    for version in (result.html, result.html_with_media):
        assert "Current follow-up" in ReadingView(version).visible


def test_unlabeled_legacy_divider_and_single_original_paragraph_still_fold():
    view = ReadingView(format_mail_html("<p>Now</p><div>---Original Message---</div><p>Earlier text</p>").html)
    assert "Now" in view.visible and "Earlier text" in view.hidden

@pytest.mark.parametrize("attribution", ["On 2026-03-19, Sender wrote:", "09.12.2026 10:12, Автор пишет:"])
@pytest.mark.parametrize("signoff", ["Best regards,", "此致敬禮。", "此致<br>敬礼"])
def test_split_original_continues_across_outer_div_after_dated_attribution(attribution, signoff):
    raw = (f"<p>What we need today</p><div>{signoff}<br>Coordinator<br>current@example.test</div>"
           "<div><div>" + MARKER + HEADER + "<p>First old paragraph</p><div>" + attribution + "</div></div></div>"
           "<p>Second old paragraph</p><div><p>Old schedule</p>" + TABLE + "</div>"
           "<blockquote>Earlier question</blockquote><p>Earlier reply after question</p>")
    view = ReadingView(format_mail_html(raw).html)
    assert {"What we need today", "Coordinator", "current@example.test"} <= set(view.visible)
    assert {"First old paragraph", attribution, "Second old paragraph", "Old schedule", "Order table",
            "Earlier question", "Earlier reply after question"} <= set(view.hidden)


def test_current_signature_following_explicit_blockquote_stays_visible():
    raw = ("<p>Current answer</p><blockquote>" + MARKER + HEADER +
           "<p>Old answer</p><div>On 2026-03-19, Sender wrote:</div></blockquote>"
           "<pre>Best regards, Coordinator</pre>")
    view = ReadingView(format_mail_html(raw).html)
    assert {"Current answer", "Best regards, Coordinator"} <= set(view.visible)
    assert "Old answer" in view.hidden

def test_continuation_does_not_hide_authored_prefix_inside_shared_layout_div():
    raw = ("<div><p>Current paragraph</p><div>Kind regards,<br>Current author<br>current@example.test</div>"
           "<div>" + MARKER + HEADER + "<p>First old paragraph</p><div>On 2026-03-19, Sender wrote:</div>"
           "</div></div><p>Historical continuation outside the layout</p>")
    html = format_mail_html(raw).html
    assert "current@example.test</div></div><details" in html
    assert html.endswith("<p>Historical continuation outside the layout</p></details>")
    view = ReadingView(html)
    assert {"Current paragraph", "Current author", "current@example.test"} <= set(view.visible)
    assert {"First old paragraph", "Historical continuation outside the layout"} <= set(view.hidden)

def test_imported_authors_signature_after_nested_quote_stays_inside_original():
    raw = ("<p>New author</p><div><div>From: original@example.test<br>Date: 2026-03-19<br>"
           "To: peer@example.test<br>Subject: Offer</div><p>Old reply</p>"
           "<div class='moz-cite-prefix'>On 2026-03-18, B wrote:</div>"
           "<blockquote>Earlier question</blockquote><pre>-- <div class='moz-signature'>"
           "Original author contact</div></pre></div><p>New follow-up</p>")
    view = ReadingView(format_mail_html(raw).html)
    assert {"New author", "New follow-up"} <= set(view.visible)
    assert {"Old reply", "Earlier question", "Original author contact"} <= set(view.hidden)
