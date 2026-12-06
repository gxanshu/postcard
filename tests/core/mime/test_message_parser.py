from postcard.core.mime.message_parser import (
    Unsubscribe,
    _format_date,
    parse_message,
    parse_unsubscribe,
    sandbox_html,
)

PLAIN = b"""\
From: Ada <ada@example.com>
To: bob@example.com, C Person <c@example.com>
Cc: d@example.com
Subject: Lunch
Date: Wed, 16 Jul 2026 10:00:00 +0000
Content-Type: text/plain; charset="utf-8"

hello body
"""

ALTERNATIVE = b"""\
From: ada@example.com
Subject: Both
MIME-Version: 1.0
Content-Type: multipart/alternative; boundary="B"

--B
Content-Type: text/plain

text version
--B
Content-Type: text/html

<p>html version</p>
--B--
"""


def mixed(disposition: bytes) -> bytes:
    return (
        b"From: ada@example.com\nSubject: With file\nMIME-Version: 1.0\n"
        b'Content-Type: multipart/mixed; boundary="B"\n\n'
        b"--B\nContent-Type: text/plain\n\nbody\n"
        b"--B\nContent-Type: image/png\n"
        b"Content-Transfer-Encoding: base64\n" + disposition + b"\n"
        b"iVBORw==\n"
        b"--B--\n"
    )


def test_parses_headers_and_a_plain_body():
    parsed = parse_message(PLAIN)
    assert parsed.subject == "Lunch"
    assert parsed.from_display == "Ada <ada@example.com>"
    assert parsed.to == ["bob@example.com", "C Person <c@example.com>"]
    assert parsed.cc == ["d@example.com"]
    assert parsed.text_body == "hello body\n"
    assert parsed.html_body is None


def test_multipart_alternative_fills_both_bodies():
    parsed = parse_message(ALTERNATIVE)
    assert parsed.text_body == "text version"
    assert parsed.html_body == "<p>html version</p>"
    assert parsed.attachments == []


def test_multipart_mixed_collects_the_attachment():
    parsed = parse_message(mixed(b'Content-Disposition: attachment; filename="a.png"'))
    assert parsed.text_body == "body"
    (attachment,) = parsed.attachments
    assert attachment.filename == "a.png"
    assert attachment.mime_type == "image/png"
    assert attachment.size == len(attachment.content)


def test_an_inline_part_with_no_disposition_still_becomes_an_attachment():
    parsed = parse_message(mixed(b"Content-ID: <img1>"))
    (attachment,) = parsed.attachments
    assert attachment.mime_type == "image/png"
    # No filename to take from the headers, so it gets the placeholder.
    assert attachment.filename == "attachment"


RELATED = b"""\
From: ada@example.com
Subject: Photos
MIME-Version: 1.0
Content-Type: multipart/related; boundary="B"

--B
Content-Type: text/html

<p><img src="cid:img1" alt="one"></p>
--B
Content-Type: image/png
Content-Transfer-Encoding: base64
Content-ID: <img1>

iVBORw0KGgo=
--B--
"""


def test_a_cid_image_is_served_from_the_app_scheme():
    # No URI scheme resolves cid:, and the body cannot reach the network, so
    # the reference points at an image the reader serves from memory.
    parsed = parse_message(RELATED)
    (url,) = parsed.inline_images
    assert url.startswith("postcard-inline://")
    assert parsed.html_body is not None
    assert f'src="{url}"' in parsed.html_body
    image = parsed.inline_images[url]
    assert image.mime_type == "image/png"
    assert image.content == b"\x89PNG\r\n\x1a\n"
    # It is in the body now, so it is not also a chip at the bottom.
    assert parsed.attachments == []


def test_two_parsed_messages_never_share_an_inline_url():
    first = parse_message(RELATED)
    second = parse_message(RELATED)
    assert set(first.inline_images).isdisjoint(second.inline_images)


def test_an_inline_image_the_body_never_references_stays_an_attachment():
    parsed = parse_message(RELATED.replace(b"cid:img1", b"cid:missing"))
    assert [a.mime_type for a in parsed.attachments] == ["image/png"]


def test_a_cid_reference_with_no_matching_part_is_left_alone():
    renamed = RELATED.replace(b"Content-ID: <img1>", b"Content-ID: <other>")
    parsed = parse_message(renamed)
    assert parsed.html_body is not None
    assert 'src="cid:img1"' in parsed.html_body
    assert [a.mime_type for a in parsed.attachments] == ["image/png"]


def test_a_cid_reference_outside_an_image_is_left_alone():
    # Prose that mentions the scheme, and a link to it, are not image loads:
    # rewriting them would mangle the text and hide the attachment chip.
    body = '<p>the cid:img1 scheme</p><a href="cid:img1">open</a>'
    raw = RELATED.replace(b'<img src="cid:img1" alt="one">', body.encode())
    parsed = parse_message(raw)
    assert parsed.html_body is not None
    assert "cid:img1" in parsed.html_body
    assert "postcard-inline" not in parsed.html_body
    assert [a.mime_type for a in parsed.attachments] == ["image/png"]


def test_a_background_or_css_url_reference_is_inlined_too():
    body = (
        '<table background="cid:img1">'
        '<td style="background-image:url(cid:img1)">x</td></table>'
    )
    raw = RELATED.replace(b'<img src="cid:img1" alt="one">', body.encode())
    parsed = parse_message(raw)
    assert parsed.html_body is not None
    assert parsed.html_body.count("postcard-inline://") == 2
    # Both references point at the one image, so it is served once.
    assert len(parsed.inline_images) == 1
    assert parsed.attachments == []


def test_an_image_marked_as_an_attachment_is_inlined_when_it_is_referenced():
    # Outlook and some mailers send the inline image with a disposition; the
    # reference is what decides whether it is shown in place.
    raw = RELATED.replace(
        b"Content-Transfer-Encoding: base64\n",
        b'Content-Disposition: attachment; filename="a.png"\n'
        b"Content-Transfer-Encoding: base64\n",
    )
    parsed = parse_message(raw)
    assert parsed.html_body is not None
    assert 'src="postcard-inline://' in parsed.html_body
    assert parsed.attachments == []


def test_a_hostile_content_type_is_never_spliced_into_the_body():
    # get_content_type() keeps the subtype verbatim, so a quote would end the
    # attribute the URL sits in.
    hostile = RELATED.replace(
        b"Content-Type: image/png\n", b'Content-Type: image/png" onerror="x\n'
    )
    parsed = parse_message(hostile)
    assert parsed.html_body is not None
    assert "onerror" not in parsed.html_body
    assert "postcard-inline" not in parsed.html_body
    assert len(parsed.attachments) == 1


def test_a_body_that_would_reach_the_network_is_flagged():
    remote = RELATED.replace(
        b'<img src="cid:img1" alt="one">', b'<img src="https://cdn.test/a.png">'
    )
    parsed = parse_message(remote)
    assert parsed.has_remote_images is True
    assert "postcard-inline" not in (parsed.html_body or "")

    for body in (
        b'<img src="//cdn.test/a.png">',
        b'<td style="background:url(https://cdn.test/a.png)">x</td>',
        b'<img srcset="https://cdn.test/a.png 2x">',
    ):
        raw = RELATED.replace(b'<img src="cid:img1" alt="one">', body)
        assert parse_message(raw).has_remote_images is True


def test_a_body_of_inline_images_or_plain_text_is_not_flagged():
    assert parse_message(RELATED).has_remote_images is False
    assert parse_message(PLAIN).has_remote_images is False


def test_disposition_attachment_beats_the_content_type():
    raw = (
        b"From: a@x\nMIME-Version: 1.0\n"
        b'Content-Type: multipart/mixed; boundary="B"\n\n'
        b"--B\nContent-Type: text/plain\n\nbody\n"
        b"--B\nContent-Type: text/plain\n"
        b'Content-Disposition: attachment; filename="notes.txt"\n\nattached\n'
        b"--B--\n"
    )
    parsed = parse_message(raw)
    assert parsed.text_body == "body"
    assert [a.filename for a in parsed.attachments] == ["notes.txt"]


def test_a_second_text_part_falls_through_to_attachments():
    raw = (
        b"From: a@x\nMIME-Version: 1.0\n"
        b'Content-Type: multipart/mixed; boundary="B"\n\n'
        b"--B\nContent-Type: text/plain\n\nfirst\n"
        b"--B\nContent-Type: text/plain\n\nsecond\n"
        b"--B--\n"
    )
    parsed = parse_message(raw)
    assert parsed.text_body == "first"
    assert [a.content.strip() for a in parsed.attachments] == [b"second"]


def test_encoded_word_headers_are_decoded():
    raw = (
        b"From: =?utf-8?q?Ren=C3=A9?= <r@x.com>\n"
        b"Subject: =?utf-8?q?Caf=C3=A9?=\n\nbody\n"
    )
    parsed = parse_message(raw)
    assert parsed.subject == "Café"
    assert parsed.from_display == "René <r@x.com>"


def test_a_non_utf8_charset_is_decoded():
    raw = b'Content-Type: text/plain; charset="iso-8859-1"\n\ncaf\xe9\n'
    assert parse_message(raw).text_body == "café\n"


def test_format_date():
    assert _format_date("Wed, 16 Jul 2026 10:00:00 +0000") == "Jul 16, 2026 10:00"


def test_format_date_on_a_12_hour_clock():
    raw = "Wed, 16 Jul 2026 22:05:00 +0000"
    assert _format_date(raw, is_12_hour_clock=True) == "Jul 16, 2026 10:05 PM"


def test_format_date_passes_an_unparseable_value_through():
    assert _format_date("sometime last week") == "sometime last week"


def test_format_date_of_a_missing_header():
    assert _format_date(None) == ""
    assert parse_message(b"Subject: no date\n\nbody\n").date == ""


def test_empty_and_garbage_input_do_not_raise():
    assert parse_message(b"").attachments == []
    assert parse_message(b"\x00\xff not a message at all").attachments == []


def test_sandbox_html_blocks_remote_subresources() -> None:
    blocked = sandbox_html("<p>hi</p>", are_remote_images_allowed=False, is_dark=False)
    assert "default-src 'none'" in blocked
    assert 'img-src data: postcard-inline:"' in blocked
    assert "<p>hi</p>" in blocked

    allowed = sandbox_html("<p>hi</p>", are_remote_images_allowed=True, is_dark=True)
    assert "img-src data: postcard-inline: https: http:" in allowed
    # Remote CSS stays blocked either way -- it leaks the read like a pixel does.
    assert "style-src 'unsafe-inline';" in allowed


ONE_CLICK = b"""\
From: news@acme.com
Subject: Weekly
List-Unsubscribe: <mailto:leave@acme.com>, <https://acme.com/u/abc>
List-Unsubscribe-Post: List-Unsubscribe=One-Click

body
"""


def unsubscribe(raw: bytes) -> Unsubscribe:
    target = parse_unsubscribe(raw)
    assert target is not None
    return target


def test_one_click_unsubscribe_keeps_both_targets():
    target = unsubscribe(ONE_CLICK)
    assert target.url == "https://acme.com/u/abc"
    assert target.mailto == "mailto:leave@acme.com"
    assert target.is_one_click


def test_one_click_needs_https_and_the_post_header():
    plaintext = ONE_CLICK.replace(b"https://", b"http://")
    assert unsubscribe(plaintext).is_one_click is False

    no_post = ONE_CLICK.replace(
        b"List-Unsubscribe-Post: List-Unsubscribe=One-Click\n", b""
    )
    assert unsubscribe(no_post).is_one_click is False


def test_a_folded_unsubscribe_header_yields_a_sendable_url():
    folded = (
        b"Subject: Weekly\n"
        b"List-Unsubscribe: <https://acme.com/u/aaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
        b" bbbbbbbbbbbbbbbbbbbb>\n"
        b"List-Unsubscribe-Post: List-Unsubscribe=One-Click\n\nbody\n"
    )
    # Unfolding leaves the continuation whitespace inside the URL, and urllib
    # refuses to send a URL containing a space.
    assert " " not in unsubscribe(folded).url


def test_an_https_target_beats_an_http_one_published_first():
    both = (
        b"List-Unsubscribe: <http://l/u/tok>, <https://l/u/tok>\n"
        b"List-Unsubscribe-Post: List-Unsubscribe=One-Click\n\nbody\n"
    )
    target = unsubscribe(both)
    assert target.url == "https://l/u/tok"
    assert target.is_one_click


def test_unsubscribe_ignores_a_scheme_we_would_never_open():
    hostile = (
        b"List-Unsubscribe: <file:///etc/passwd>, <mailto:leave@acme.com>\n\nbody\n"
    )
    target = unsubscribe(hostile)
    assert target.url == ""
    assert target.mailto == "mailto:leave@acme.com"


def test_a_message_from_no_mailing_list_has_no_unsubscribe():
    assert parse_unsubscribe(PLAIN) is None
