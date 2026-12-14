from base64 import b64encode
from email.message import EmailMessage

import pytest

from src.mail import html_preview
from src.mail.html_preview import ImageBudget, format_mail_html, inline_images


def test_formatting_keeps_structure_without_loading_media():
    mail = format_mail_html("""
        <p style="text-align:right;background-image:url(https://assets.example.net/bg)">
            <strong>Order status</strong>
        </p>
        <table><tr><td colspan="2">123</td></tr></table>
        <ol start="3"><li>Delivered</li></ol>
        <blockquote>Previous message</blockquote>
        <pre>item\t123</pre>
        <img src="https://assets.example.net/image.png"
             srcset="https://assets.example.net/tracker.png 1x" onerror="alert(1)">
        <script>alert(1)</script><iframe src="https://assets.example.net/frame"></iframe>
        <video src="https://assets.example.net/demo.mp4" poster="https://assets.example.net/poster.png"
               autoplay></video>
        <a href="https://assets.example.net/link">Link</a>
    """)
    assert mail is not None and mail.html_with_media
    assert "<table>" in mail.html and 'colspan="2"' in mail.html
    assert '<ol start="3">' in mail.html and "item\t123" in mail.html
    assert 'style="text-align:right"' in mail.html
    assert '<details class="mail-quote"><summary>' in mail.html
    assert "src=" not in mail.html and "assets.example.net/bg" not in mail.html
    for version in (mail.html, mail.html_with_media):
        assert 'href="https://assets.example.net/link"' in version
        assert 'rel="noopener noreferrer"' in version and 'target="_blank"' in version
    assert 'src="https://assets.example.net/image.png"' in mail.html_with_media
    assert 'referrerpolicy="no-referrer"' in mail.html_with_media
    assert 'controls=""' in mail.html_with_media and 'preload="none"' in mail.html_with_media
    for token in ("srcset=", "onerror=", "autoplay", "poster=", "<script", "<iframe", "background-image"):
        assert token not in mail.html_with_media


def test_unsafe_and_relative_links_remain_inert_in_both_versions():
    raw = ''.join(f'<a href="{url}"><b>Label</b></a>' for url in (
        'javascript:void(0)', 'data:text/plain,hello', '//example.net', '/workspace', 'https://user@example.net',
    ))
    mail = format_mail_html(raw + '<img src="https://example.net/image.png">')
    for version in (mail.html, mail.html_with_media):
        assert 'href=' not in version and version.count('<b>Label</b>') == 5


def test_formatting_does_not_truncate_long_html():
    tail = "Last line after the previous size limit."
    mail = format_mail_html("<p>" + ("Long text. " * 7000) + tail + "</p>")
    assert mail is not None
    assert tail in mail.html


def test_dark_inline_text_is_lightened_for_dark_theme():
    mail = format_mail_html('<p style="color:#000;background-color:#111">Black text</p><p style="color:#d00">Cancel</p>')
    assert mail is not None
    assert "color:#f1f1f1" in mail.html
    assert "color:#d00" in mail.html


def test_unsafe_and_non_https_sources_are_not_offered_for_loading():
    raw = """<p>Message</p>
        <img src="//example.net/pixel">
        <img src="http://example.net/pixel">
        <img src="https://127.0.0.1/pixel">
        <img src="https://host.local/pixel">
        <img src="https://user@example.net/pixel">
        <img src="https://example.net:8443/pixel">
        <img src="data:image/svg+xml;base64,AAAA">
        <img src="cid:missing">
        <img src="javascript:alert(1)">
    """
    mail = format_mail_html(raw)
    assert mail is not None
    assert mail.html.strip() == "<p>Message</p>"
    # Keep unavailable image positions and labels, never an unsafe URL.
    assert mail.html_with_media and "src=" not in mail.html_with_media
    assert all(value not in mail.html_with_media for value in ("example.net", "data:", "javascript:", "cid:"))


def test_inline_images_are_resolved_but_only_present_in_opt_in_markup():
    message = EmailMessage()
    message.set_content('<p>Logo</p><img src="cid:logo@example.net">', subtype="html")
    message.add_related(b"\x89PNG\r\n\x1a\n", maintype="image", subtype="png", cid="<logo@example.net>")
    mail = format_mail_html(message.get_body(("html",)).get_content(), inline_images(message))
    assert mail is not None and mail.html_with_media
    assert mail.html.strip() == "<p>Logo</p>"
    assert 'src="data:image/png;base64,' in mail.html_with_media
    assert "cid:" not in mail.html_with_media


def test_large_cid_images_and_remote_placeholders_keep_their_positions():
    raw = ('<p>New text</p><img src="CID:%3Cshot%40EXAMPLE.test%3E">'
           '<blockquote>Older text<img alt="Missing" src="cid:not-here">'
           '<img src="cid:second"></blockquote><img src="https://images.example.test/photo">')
    message = EmailMessage()
    message.set_content(raw, subtype="html")
    png = b"\x89PNG\r\n\x1a\n" + bytes(40000)
    jpg = b"\xff\xd8\xff" + bytes(95000)
    message.add_related(png, maintype="image", subtype="png", cid="<shot@example.test>")
    message.add_related(jpg, maintype="application", subtype="octet-stream", cid="<second>")
    mail = format_mail_html(raw, inline_images(message))
    html = mail.html_with_media
    assert not any(token in mail.html for token in ("data:", "<img", "https:", "cid:"))
    assert mail.html.count('class="mail-quote"') == html.count('class="mail-quote"') == 1
    assert html.index("New text") < html.index("data:image/png") < html.index("<details")
    assert html.index("Older text") < html.index('alt="Missing"') < html.index("data:image/jpeg")
    assert html.index("data:image/jpeg") < html.index("</details>") < html.index("https:")
    assert "cid:" not in html and html.count("src=") == 3


def test_image_limits_count_repeated_sources_but_keep_small_images(monkeypatch):
    png = b"\x89PNG\r\n\x1a\n"
    monkeypatch.setattr(html_preview, "_IMAGE_LIMIT", 24)
    monkeypatch.setattr(html_preview, "_MESSAGE_LIMIT", 40)
    budget = ImageBudget(48)
    message = EmailMessage()
    message.set_content("<p>Test</p>", subtype="html")
    for key, size in (("unused", 24), ("large", 25), ("ok", 16), ("small", 8)):
        message.add_related(png.ljust(size, b"0"), maintype="image", subtype="png", cid=f"<{key}>")
    raw = '<img src="cid:large">' + '<img src="cid:ok">' * 8 + '<img src="cid:small">'
    result = format_mail_html(raw, inline_images(message), budget=budget)
    assert result.html_with_media.count("src=") == 3 and budget.remaining == 8
    result = format_mail_html(raw, inline_images(message), budget=budget)
    assert result.html_with_media.count("src=") == 1 and budget.remaining == 0
    result = format_mail_html(raw, inline_images(message), budget=budget)
    assert "src=" not in result.html_with_media


def test_ambiguous_and_forwarded_images_do_not_replace_the_original():
    png = b"\x89PNG\r\n\x1a\n"
    raw = ('<img src="cid:shared"><img src="cid:forwarded"><img src="cid:wrong">'
           '<img src="data:image/png;base64,' + b64encode(png).decode() + '">')
    message = EmailMessage()
    message.set_content(raw, subtype="html")
    for payload in (png, png + b"different"):
        message.add_related(payload, maintype="image", subtype="png", cid="<shared>")
    message.add_related(b"<svg></svg>", maintype="image", subtype="png", cid="<wrong>")
    forwarded = EmailMessage()
    forwarded.set_content("Earlier")
    forwarded.add_attachment(png, maintype="image", subtype="png", cid="<forwarded>")
    message.add_attachment(forwarded)
    html = format_mail_html(raw, inline_images(message)).html_with_media
    assert html.count('src="data:image/png') == 1 and "cid:" not in html


CONTACT_TABLE = (
    '<table><tr><td>Customer services</td><td>Example Company</td></tr>'
    '<tr><td><a href="tel:+10000000000">Office</a></td><td><a href="tel:+10000000001">Mobile</a></td></tr>'
    '<tr><td><a href="mailto:owner@example.test">Mail</a></td><td>owner@example.test</td></tr></table>'
)


@pytest.mark.parametrize("history", [
    "", "<div>From: Old Sender<br>Sent: Yesterday<br>To: Recipient<br>Subject: Order</div><p>Old text</p>",
    '<div class="gmail_quote"><p>On Friday, Sender wrote:</p><blockquote>History</blockquote></div>',
])
def test_contact_layout_after_divider_collapses_but_order_table_stays_visible(history):
    raw = '<p>New reply</p><table><tr><td>Order 17</td></tr></table><p>__________</p>' + CONTACT_TABLE
    result = format_mail_html(raw + history + '<img src="https://assets.example.test/picture">')
    for version in (result.html, result.html_with_media):
        prefix, rest = version.split('<details class="mail-signature">')
        assert 'Order 17' in prefix
        signature, after = rest.split('</details>', 1)
        assert '<summary>Подпись и контакты</summary><table>' in signature
        assert 'owner@example.test' in signature and 'Office' in signature
        assert history == "" or 'mail-quote' in after
        assert '#fold-' not in version and 'tel:' not in version and 'mailto:' not in version


@pytest.mark.parametrize("mail", [
    '<p>Directory for the delivery:</p>' + CONTACT_TABLE,
    '<p>Best regards,</p>' + CONTACT_TABLE + '<p>Please call about the order.</p>',
    '<p>Best regards,</p>' + CONTACT_TABLE.replace("Customer services", "Unit price"),
    '<p>New text.</p><div class="gmail_quote">Author text with no previous-message boundary.</div>',
])
def test_ambiguous_contact_tables_and_reply_wrappers_remain_visible(mail):
    assert '<details' not in format_mail_html(mail).html


def test_named_signature_handles_nested_table_and_preserves_sanitization():
    raw = '<div id="reader" class="gmail_signature app-control"><table><tr><td>' + CONTACT_TABLE
    version = format_mail_html(raw + '</td></tr></table></div>').html
    assert version.count('class="mail-signature"') == 1
    assert version.count('<table>') == 2 and 'owner@example.test' in version
    assert 'gmail_signature' not in version and 'app-control' not in version and 'id=' not in version


def test_structured_inline_responses_are_outside_history_in_both_media_modes():
    raw = ('<p>New reply</p><div class="gmail_quote"><blockquote>Q1<blockquote>Original question</blockquote>'
           '</blockquote><p>First inline answer.</p><blockquote>Q2</blockquote><p>Second inline answer.</p>'
           '</div><img src="https://assets.example.test/picture">')
    mail = format_mail_html(raw)
    for version in (mail.html, mail.html_with_media):
        assert version.count('class="mail-quote"') == 3
        assert '</details><p>First inline answer.</p><details' in version
        assert '</details><p>Second inline answer.</p></div>' in version


@pytest.mark.parametrize("header", [
    "От: Пример<br>Отправлено: вчера<br>Кому: Сотрудник<br>Тема: Заказ",
    "From: Sender<br>Sent: Yesterday<br>To: Recipient<br>Subject: Order",
])
def test_outlook_header_and_bounded_body_fold_with_contents_intact(header):
    mail = format_mail_html('<p>Current</p><div id="divRplyFwdMsg">' + header +
                            '</div><div><p>Old text</p><p>Second line</p></div>')
    assert mail.html.startswith('<p>Current</p><details class="mail-quote">')
    assert mail.html.endswith('<p>Second line</p></div></details>')
    assert 'divrplyfwdmsg' not in mail.html.lower()


def test_unbounded_outlook_header_keeps_possible_new_replies_visible():
    mail = format_mail_html('<div><p>From: A<br>Sent: Yesterday<br>Subject: Q</p><p>Old reply</p>'
                            '<p>My new words</p></div>')
    assert '</details><p>Old reply</p><p>My new words</p>' in mail.html


def test_repeated_outlook_headers_after_signature_fold_complete_previous_messages():
    header = '<div><p>From: A<br>Sent: Yesterday<br>To: B<br>Subject: Q</p></div>'
    message = '<p>First line</p><p>Second line</p><p>-----</p>' + CONTACT_TABLE
    result = format_mail_html('<div>' + message + header + message + header + message + '</div>').html
    sections = result.split('<details class="mail-quote">')
    assert len(sections) == 3  # Separate history sections. Header wrappers are not extra quotations.
    for section in sections[1:]:
        assert '<summary>Цитата предыдущих писем</summary>' in section
        assert section.index('Subject: Q') < section.index('First line') < section.index('Second line') < section.index('</details>')
        assert 'mail-signature' in section


def test_outlook_named_header_identifies_multiple_original_paragraphs():
    result = format_mail_html('<div id="divRplyFwdMsg">From: A<br>Sent: Friday<br>Subject: Q</div>'
                              '<p>First old paragraph.</p><p>Second old paragraph.</p>').html
    assert result.endswith('<p>First old paragraph.</p><p>Second old paragraph.</p></details>')


def test_layout_around_new_words_and_shipping_contact_table_stay_visible():
    raw = ('<table><tr><td>Reply in layout table</td></tr><tr><td>Best regards</td></tr>'
           '<tr><td>Me<br>+1 202 555 0111, example@example.test</td></tr></table><p>---</p>'
           '<table><tr><th>Departure</th><th>Arrival</th><th>Contact</th></tr>'
           '<tr><td>Berlin</td><td>Riga</td><td>+1 202 555 0111, example@example.test</td></tr></table>')
    assert '<details' not in format_mail_html(raw).html


def test_spacer_paragraphs_and_breaks_are_compact_in_the_reader():
    spacer = '<p style="height:100px"><span><b>&nbsp;</b></span><br></p>'
    raw = spacer * 4 + '<p>New text<br>second line</p>' + spacer * 3
    raw += '<div>Wrote:</div><blockquote><br><br><p>A<br><br><br><br>B</p><p><br></p></blockquote>'
    raw += '<img src="https://assets.example.test/source">' + spacer * 3
    result = format_mail_html(raw)
    for version in (result.html, result.html_with_media):
        assert version.startswith('<p>New text<br>second line</p><div>Wrote:</div>')
        assert '<summary>Цитата предыдущих писем</summary><blockquote><p>A<br><br>B</p></blockquote>' in version
        assert "height:100" not in version
    assert 'src="https://assets.example.test/source"' in result.html_with_media


def test_spacing_in_tables_lists_code_and_preformatted_regions_is_preserved():
    paragraphs = '<p>A</p><p><br></p><p><br></p><p>B</p>'
    lines = 'line 1<br><br><br>line 4\n\n\nend'
    raw = (f'<table><tr><td>{paragraphs}</td></tr></table><ul><li>{paragraphs}</li></ul>'
           f'<code>{lines}</code><pre>{lines}</pre><div style="white-space:pre-wrap">{lines}</div>')
    html = format_mail_html(raw).html
    assert html.count(paragraphs) == 2 and html.count(lines) == 3


def test_meaningful_inline_spacing_and_media_survive_empty_wrapper_cleanup():
    raw = '<p>Cost&nbsp;<b>per</b> item<br>EUR</p><div><span>&nbsp;</span></div>'
    raw += '<p><span><img src="https://assets.example.test/photo"></span></p>'
    result = format_mail_html(raw)
    for version in (result.html, result.html_with_media):
        assert '<b>per</b> item<br>EUR</p>' in version
        assert 'Cost&nbsp;' in version or 'Cost\xa0' in version
    assert '<p><span><img ' in result.html_with_media
    assert 'src=' not in result.html


@pytest.mark.parametrize("paragraph", ['div', 'p style="margin:0"', 'p style="margin:0pt 0 0 0"'])
def test_explicit_blank_line_between_marginless_paragraphs_survives(paragraph):
    tag = paragraph.split()[0]
    first = f'<{paragraph}>First</{tag}>'
    second = f'<{paragraph}>Second</{tag}>'
    for spacers in ('<br>', '<div><br></div>', '<p><span>&nbsp;</span></p>' * 4):
        body = format_mail_html(first + spacers + second).html
        assert f'First</{tag}><br><{tag}' in body
        assert body.count('<br>') == 1
    assert '<br>' not in format_mail_html(first + '<div></div>' + second).html


def test_blank_block_separates_inline_text_into_paragraphs():
    assert format_mail_html('First<div><br></div>Second').html == 'First<br><br>Second'
    assert format_mail_html('First<br>Second').html == 'First<br>Second'
