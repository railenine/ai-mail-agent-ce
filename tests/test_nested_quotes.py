from html.parser import HTMLParser

from src.mail.html_preview import format_mail_html


class Levels(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.stack = []
        self.controls = []
        self.depth = {}
        self.feed(source)
        assert not self.stack

    def handle_starttag(self, tag, attrs):
        if tag == "details":
            attrs = dict(attrs)
            self.controls.append(attrs)
            self.stack.append(attrs)

    def handle_endtag(self, tag):
        if tag == "details":
            self.stack.pop()

    def handle_data(self, text):
        self.depth[text] = len(self.stack)


def original(day, label, title="Proposal", sender="a@example.test", to="b@example.test"):
    return (f"<div><div>-------- 原始邮件 --------</div><div>发件人: {sender}<br>日 期: 2026-03-{day}<br>"
            f"收件人: {to}<br>主题: {title}</div><div>{label}</div></div>")


def _wrapped_reply(day, *, tail=""):
    return (
        "<div><div><p><b>From:</b> <span>Sender\n"
        "[mailto:<a href='mailto:a@example.test'>a@example.test</a>]<br>\n"
        f"<b>Sent:</b> Monday, March {day}, 2026 2:30 PM<br>\n"
        "<b>To:</b> Reader\n&lt;b@example.test&gt;; c@example.test<br>\n"
        "<b>Cc:</b> Person One;\r\nPerson Two; d@example.test; Anoth\ner Person<br>\n"
        f"<b>Subject:</b> RE: Delivery plan{tail}</span></p></div></div>"
        f"<p>Previous reply {day}</p>"
    )


def test_source_wraps_inside_address_fields_preserve_complete_outlook_chain():
    raw = "<div><p>Current answer</p><table><tr><td>Current price</td></tr></table>"
    raw += "".join(_wrapped_reply(day) for day in (30, 23, 16))
    raw += _wrapped_reply(9, tail="<br>\n<b>Importance:</b> High") + "</div>"
    view = Levels(format_mail_html(raw).html)
    assert view.depth["Current answer"] == view.depth["Current price"] == 0
    assert len(view.controls) == 4
    assert [view.depth[f"Previous reply {day}"] for day in (30, 23, 16, 9)] == [1, 2, 3, 4]


def test_wrapped_header_requires_metadata_and_respects_visible_breaks():
    header = _wrapped_reply(30)
    for raw in (
        header.replace("Sent:", "Notes:"),
        header.replace("a@example.test", "Someone"),
        header.replace("Person Two", "<br>Current answer"),
        _wrapped_reply(30, tail="<br>Importance: Please review"),
        _wrapped_reply(30, tail="<br>New answer"),
        _wrapped_reply(30, tail="\nNew answer"),
        '<div style="white-space:pre-wrap">' + header + '</div>',
        header.replace("<span>", '<span style="white-space:pre-line">'),
        "<table><tr><td>" + header + "</td></tr></table>",
    ):
        assert not Levels(format_mail_html(raw).html).controls


def test_image_inside_wrapped_header_keeps_both_reader_modes_visible():
    raw = _wrapped_reply(30).replace("Reader", 'Reader<img src="https://images.example.test/photo.png">')
    view = format_mail_html(raw)
    assert view.html_with_media
    for markup in (view.html, view.html_with_media):
        assert not Levels(markup).controls


def test_adjacent_originals_form_a_real_tree_and_keep_their_contents():
    raw = "<p>Today</p>" + original(18, "Last reply", "Re: Proposal")
    raw += original(17, "Middle reply", "回复：Proposal") + original(16, "First reply")
    raw += "<p>Current follow-up</p>"
    view = Levels(format_mail_html(raw).html)
    assert [view.depth[text] for text in
            ["Today", "Last reply", "Middle reply", "First reply", "Current follow-up"]] == [0, 1, 2, 3, 0]
    assert len(view.controls) == 3


def test_inline_table_and_answer_stay_in_place_between_logically_nested_replies():
    raw = original(18, "Last reply") + "<table><tr><td>Edited quantity</td></tr></table>"
    raw += original(17, "Middle reply") + "<p>Current inline</p>" + original(16, "First reply")
    view = Levels(format_mail_html(raw).html)
    assert view.depth["Edited quantity"] == view.depth["Current inline"] == 0
    parent, child, grandchild = view.controls
    for level, previous, current in ((2, parent, child), (3, child, grandchild)):
        assert current["data-mail-quote-parent"] == previous["data-mail-quote-id"]
        assert current["data-mail-quote-depth"] == str(level)
        assert "hidden" in current


def test_unrelated_or_later_originals_do_not_gain_a_parent():
    first = original(18, "One")
    for other in (original(19, "Two"), original(18, "Two"), original(17, "Two", "Other subject"),
                  original(17, "Two", sender="x@example.test", to="y@example.test")):
        view = Levels(format_mail_html(first + other).html)
        assert view.depth["One"] == view.depth["Two"] == 1
        assert not any("hidden" in control for control in view.controls)


def test_explicit_zones_are_compared_as_instants_and_not_guessed_for_local_dates():
    first = original(18, "One").replace("2026-03-18", "2026-03-18T12:00:00+08:00")
    second = original(18, "Two")
    for date, depth in (("2026-03-18 07:00:00Z", 1), ("2026-03-18 07:00:00", 1),
                        ("Wed, 18 Mar 2026 03:00:00 +0000", 2)):
        view = Levels(format_mail_html(first + second.replace("2026-03-18", date)).html)
        assert view.depth["Two"] == depth


def test_dated_report_series_requires_three_matching_confirmed_originals():
    def report(day, title="Weekly update", date=None):
        return original(day, f"Report {day}", f"{title} {date or str(day)+'/03/2026'}")

    pair = report(23) + report(22)
    assert Levels(format_mail_html(pair).html).depth["Report 22"] == 1
    assert Levels(format_mail_html(pair + report(21, "Other update")).html).depth["Report 21"] == 1
    assert Levels(format_mail_html(pair + report(21, date="31/02/2026")).html).depth["Report 21"] == 1
    view = Levels(format_mail_html("".join(report(i) for i in range(23, 17, -1))).html)
    assert [view.depth[f"Report {day}"] for day in range(23, 17, -1)] == list(range(1, 7))


def test_nested_attribution_with_date_after_author_and_literal_quote_depths():
    raw = ("<p>New text</p><div>owner@example.test писал(а) 09.12.2026 10:12:</div>"
           "<blockquote><div>Last answer</div><div>&gt; Earlier reply</div>"
           "<div>&gt;&gt; Oldest reply</div><div>&gt; Continuation</div></blockquote>"
           "<p>My inline</p><pre>&gt; literal code</pre>")
    html = format_mail_html(raw).html
    view = Levels(html)
    assert view.depth["owner@example.test писал(а) 09.12.2026 10:12:"] == 0
    assert [view.depth[text] for text in ["Last answer", "> Earlier reply", ">> Oldest reply",
                                        "> Continuation", "My inline", "> literal code"]] == [1, 2, 3, 2, 0, 0]


def test_standalone_numeric_comparison_in_a_business_paragraph_is_visible():
    view = Levels(format_mail_html("<p>Order quantities</p><p>&gt; 100 units</p>").html)
    assert view.depth["> 100 units"] == 0


def test_dated_outlook_messages_form_independent_nested_levels():
    def entry(day, body):
        return (f"<div id='divRplyFwdMsg'>From: a@example.test<br>Sent: 2026-03-{day}<br>"
                f"To: b@example.test<br>Subject: Proposal</div><p>{body}</p>")
    view = Levels(format_mail_html("<p>Now</p>" + entry(20, "Later") + entry(19, "Earlier")).html)
    assert [view.depth[text] for text in ["Now", "Later", "Earlier"]] == [0, 1, 2]
