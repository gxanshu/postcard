import email
import email.parser
import email.utils
import re
import urllib.parse
import uuid
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.policy import default as default_policy

from ..models.attachment import Attachment
from . import html_colors

# RFC 2369 wraps each unsubscribe target in angle brackets and separates them
# with commas, which may also appear inside a target -- so match the brackets.
_TARGET = re.compile(r"<([^>]+)>")

# An inline part is addressed from the body by its Content-ID, as cid:<id>.
# Nothing resolves that scheme, so a referenced part is rewritten to point at
# the app's own scheme, which serves the bytes from memory (see message_view).
# Only the contexts that load an image are rewritten: a body that merely
# mentions the scheme in prose, or links to it, must keep its text.
_CID_REFERENCE = re.compile(
    r"""(?P<attribute>\b(?:src|background)\s*=\s*(?P<quote>["']))cid:"""
    r"""(?P<id>[^"'\s()<>]+)(?P=quote)"""
    r"""|(?P<css>url\(\s*["']?)cid:(?P<css_id>[^"'\s()<>]+)""",
    re.IGNORECASE,
)

# The scheme the reader serves inline images from. The CSP has to name it, or
# the body cannot load its own images.
INLINE_IMAGE_SCHEME = "postcard-inline"

# Raster types only: the bytes are handed to WebKit as an image, and an SVG is
# a document that can carry script anywhere it is not opened as an <img>.
_INLINE_IMAGE_TYPE = re.compile(
    r"image/(?:png|jpe?g|gif|webp|bmp|x-icon|vnd\.microsoft\.icon)", re.IGNORECASE
)

# Whether the body asks WebKit to fetch something over the network. Only used
# to decide if the reader has to ask before loading: a message whose images are
# all inline needs no permission.
_REMOTE_RESOURCE = re.compile(
    r"""(?:\b(?:src|srcset|poster|background)\s*=\s*["']?(?:https?:)?//)"""
    r"""|(?:url\(\s*["']?(?:https?:)?//)""",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Unsubscribe:
    """Where a mailing list says it will accept an unsubscribe request."""

    url: str = ""
    mailto: str = ""
    is_one_click: bool = False


@dataclass
class ParsedMessage:
    text_body: str | None = None
    html_body: str | None = None
    attachments: list[Attachment] = field(default_factory=list)
    # URL -> part, for the images the body shows in place.
    inline_images: dict[str, Attachment] = field(default_factory=dict)
    # True when reading the body would reach the network for an image.
    has_remote_images: bool = False
    subject: str = ""
    from_display: str = ""
    to: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    date: str = ""


def clock_format(is_12_hour_clock: bool) -> str:
    """The strftime pattern for a time of day: "9:05 PM" or "21:05"."""
    # %-I drops the leading zero (glibc); a locale with no AM/PM leaves a
    # trailing space for the caller to strip.
    return "%-I:%M %p" if is_12_hour_clock else "%H:%M"


def parse_message(raw: bytes, *, is_12_hour_clock: bool = False) -> ParsedMessage:
    msg = email.message_from_bytes(raw, policy=default_policy)
    assert isinstance(msg, EmailMessage)

    result = ParsedMessage()
    result.subject = str(msg.get("Subject", ""))
    result.from_display = ", ".join(_addresses(msg, "From"))
    result.to = _addresses(msg, "To")
    result.cc = _addresses(msg, "Cc")
    result.bcc = _addresses(msg, "Bcc")
    result.date = _format_date(msg.get("Date"), is_12_hour_clock)

    # Kept in document order with the Content-ID each part answers to (empty
    # for a regular attachment), so a part the body inlines can still leave
    # the chips in the order the sender meant, minus the one now shown above.
    pending: list[tuple[str, Attachment]] = []
    for part in msg.walk():
        if part.is_multipart():
            continue  # a container part -- its children are visited on their own

        content_type = part.get_content_type()
        disposition = part.get_content_disposition()

        if disposition == "attachment":
            # A sender can mark an image the body references as an attachment;
            # the reference decides whether it is shown in place, so the
            # Content-ID is recorded on this branch too.
            pending.append((_content_id(part), _as_attachment(part)))
        elif content_type == "text/plain" and result.text_body is None:
            result.text_body = part.get_content()
        elif content_type == "text/html" and result.html_body is None:
            result.html_body = part.get_content()
        else:
            # An inline image or unrecognised type is kept, not dropped.
            pending.append((_content_id(part), _as_attachment(part)))

    # Only raster images can be inlined: an <img src="cid:..."> is the one
    # reference here, and the type decides whether its bytes are safe to hand
    # to WebKit as a data: URI.
    images = {
        key: attachment
        for content_id, attachment in pending
        if content_id and _INLINE_IMAGE_TYPE.fullmatch(attachment.mime_type)
        for key in (content_id, content_id.casefold())
    }
    inlined: set[Attachment] = set()
    if result.html_body is not None and images:
        result.html_body, inlined, result.inline_images = _inline_images(
            result.html_body, images
        )
    result.has_remote_images = bool(
        result.html_body and _REMOTE_RESOURCE.search(result.html_body)
    )
    result.attachments = [
        attachment for _content_id, attachment in pending if attachment not in inlined
    ]

    return result


def parse_unsubscribe(raw: bytes) -> Unsubscribe | None:
    """Read a message's List-Unsubscribe target, parsing its headers only."""
    msg = email.parser.BytesParser(policy=default_policy).parsebytes(
        raw, headersonly=True
    )
    assert isinstance(msg, EmailMessage)
    url = ""
    mailto = ""
    for bracketed in _TARGET.findall(str(msg.get("List-Unsubscribe", ""))):
        # These URLs carry a long opaque token, so senders fold the header --
        # and unfolding keeps the continuation whitespace inside the URL, where
        # it makes the request unsendable. Strip every space, not just the ends.
        target = "".join(bracketed.split())
        scheme = target.partition(":")[0].lower()
        # A stranger's header may name any scheme, and a registered handler
        # would happily take file: or smb: from one. http is honoured only as a
        # link, never as a request this app makes itself -- so an https target
        # wins even when an http one was published first.
        if scheme in ("https", "http") and not url.lower().startswith("https:"):
            url = target
        elif scheme == "mailto" and not mailto:
            mailto = target

    if not url and not mailto:
        return None

    post = str(msg.get("List-Unsubscribe-Post", "")).lower()
    is_one_click = url.lower().startswith("https:") and "one-click" in post
    return Unsubscribe(url=url, mailto=mailto, is_one_click=is_one_click)


def _addresses(msg: EmailMessage, header: str) -> list[str]:
    raw = [str(value) for value in msg.get_all(header, [])]
    out = []
    for name, addr in email.utils.getaddresses(raw):
        if name and addr:
            out.append(f"{name} <{addr}>")
        elif addr:
            out.append(addr)
        elif name:
            out.append(name)
    return out


def _format_date(raw: object, is_12_hour_clock: bool = False) -> str:
    if not raw:
        return ""
    try:
        parsed = email.utils.parsedate_to_datetime(str(raw))
    except (TypeError, ValueError):
        return str(raw)
    return parsed.strftime(f"%b %d, %Y {clock_format(is_12_hour_clock)}").strip()


def _as_attachment(part: EmailMessage) -> Attachment:
    content = part.get_content()
    if isinstance(content, str):
        content = content.encode("utf-8")
    return Attachment(
        filename=part.get_filename() or "attachment",
        mime_type=part.get_content_type(),
        content=content,
    )


def _content_id(part: EmailMessage) -> str:
    """The part's Content-ID without its angle brackets, or "" if it has none."""
    raw = str(part.get("Content-ID", "")).strip()
    if raw.startswith("<") and raw.endswith(">"):
        return raw[1:-1].strip()
    return raw


def _inline_images(
    html: str, images: dict[str, Attachment]
) -> tuple[str, set[Attachment], dict[str, Attachment]]:
    """Point every cid: reference at an image the reader serves from memory.

    Returns the rewritten body, the parts it now shows, and the URL each of
    them answers to. A unique host keeps two open messages from colliding.
    """
    used: set[Attachment] = set()
    urls: dict[int, str] = {}
    served: dict[str, Attachment] = {}
    token = uuid.uuid4().hex[:12]

    def replace(match: re.Match[str]) -> str:
        content_id = match["id"] or match["css_id"]
        # Some senders percent-encode the @ in a Content-ID, which is what a
        # URL would do; match what the part actually declared.
        for key in (content_id, urllib.parse.unquote(content_id)):
            image = images.get(key) or images.get(key.casefold())
            if image is not None:
                break
        else:
            return match[0]
        url = urls.get(id(image))
        if url is None:
            url = f"{INLINE_IMAGE_SCHEME}://{token}/{len(served)}"
            urls[id(image)] = url
            served[url] = image
        used.add(image)
        if match["attribute"] is not None:
            return f'{match["attribute"]}{url}"'
        return f"{match['css']}{url}"

    return _CID_REFERENCE.sub(replace, html), used, served


# WebKit's auto-load-images setting only gates <img>; a remote stylesheet,
# @import, @font-face or <iframe> loads regardless and leaks the read just the
# same. Only img-src is toggled: remote CSS is never needed to read mail, so it
# stays blocked even after the user asks for images. The app's own scheme is
# always allowed: those images come from the message itself.
_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; font-src data:; "
    f"img-src data: {INLINE_IMAGE_SCHEME}:"
)
_CSP_WITH_IMAGES = _CSP + " https: http:"


def sandbox_html(html: str, *, are_remote_images_allowed: bool, is_dark: bool) -> str:
    """Wrap a message body in a document whose CSP blocks remote subresources.

    The body is recolored onto the reader's surface (see `html_colors`), and
    `color-scheme` gives unstyled text and links the matching defaults.
    """
    policy = _CSP_WITH_IMAGES if are_remote_images_allowed else _CSP
    scheme = "dark" if is_dark else "light"
    return (
        '<!DOCTYPE html><html><head><meta http-equiv="Content-Security-Policy" '
        f'content="{policy}"><style>:root{{color-scheme:{scheme}}}'
        "html,body{background:transparent}</style></head>"
        f"<body>{html_colors.recolor(html, is_dark=is_dark)}</body></html>"
    )
