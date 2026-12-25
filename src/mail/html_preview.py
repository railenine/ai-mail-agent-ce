"""Isolate and sanitize formatted email before it reaches a browser."""

import base64
import re
import secrets
from dataclasses import dataclass
from email.errors import MessageError
from email.message import EmailMessage
from urllib.parse import unquote, urlsplit

import nh3
from pydantic import BaseModel
from src.mail.archive_attachments import ArchiveLimitExceeded, _parts, payload_is_downloadable
from src.mail.html_folds import authored_html_text, fold_hint, fold_mail_html

_IMAGE_LIMIT = 3 * 1024 * 1024
_MESSAGE_LIMIT = 6 * 1024 * 1024
_IMAGE_TYPES = {"image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp", "application/octet-stream"}
_MIME_ERRORS = (ArchiveLimitExceeded, MessageError, ValueError, TypeError, LookupError, AttributeError, RecursionError)
_TAGS = {
    "a", "abbr", "b", "blockquote", "br", "caption", "code", "col", "colgroup",
    "dd", "div", "dl", "dt", "em", "h1", "h2", "h3", "h4", "h5", "h6", "hr",
    "i", "li", "ol", "p", "pre", "s", "small", "span", "strong", "sub", "sup",
    "table", "tbody", "td", "tfoot", "th", "thead", "tr", "u", "ul",
}
_MEDIA_TAGS = {"img", "audio", "video", "source"}
_REMOVE_WITH_CONTENT = {"script", "style", "head", "title", "iframe", "object", "embed", "svg", "math", "template", "form"}
_STYLE = {
    "color", "background-color", "border", "border-top", "border-right", "border-bottom", "border-left",
    "border-color", "border-width", "border-style", "border-collapse", "border-spacing",
    "width", "max-width", "height", "margin", "margin-left", "margin-right", "margin-top", "margin-bottom",
    "padding", "padding-left", "padding-right", "padding-top", "padding-bottom",
    "text-align", "text-decoration", "text-indent", "vertical-align", "white-space", "line-height",
    "font-family", "font-size", "font-weight", "font-style",
}
_ATTRS = {
    "a": {"href"},
    "*": {"style", "title", "lang", "dir", "align", "class", "id"},
    "table": {"width", "cellpadding", "cellspacing", "border"},
    "td": {"colspan", "rowspan", "width", "height", "valign"},
    "th": {"colspan", "rowspan", "width", "height", "scope", "valign"},
    "col": {"span", "width"}, "colgroup": {"span", "width"},
    "ol": {"start", "type", "reversed"}, "li": {"value"},
}
_MEDIA_ATTRS = {
    "img": {"src", "alt", "width", "height"},
    "audio": {"src"}, "video": {"src", "width", "height"}, "source": {"src", "type"},
}
_MEDIA_SOURCE = re.compile(r"<(?:img|audio|video|source)\b[^>]*\ssrc=", re.I)
_DATA_IMAGE = re.compile(r"data:image/(?:png|jpe?g|gif|webp);base64,([A-Za-z0-9+/= \t\r\n]+)", re.I)
_PUBLIC_STYLE_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})")
_COLOR_PROPERTY = re.compile(r"(\bcolor\s*:\s*)(#[0-9a-f]{3,8}|rgba?\([^)]*\)|[a-z]+)", re.I)


def _dark_text_to_light(style: str) -> str:
    """Keep dark-theme mail readable without changing intentional accent colors."""
    def replace(match):
        value = match.group(2).strip().lower()
        if value in {"black", "#000", "#000000", "#000000ff"}:
            return f"{match.group(1)}#f1f1f1"
        if value.startswith("rgb"):
            channels = re.findall(r"\d+(?:\.\d+)?", value)
            if len(channels) >= 3 and max(float(channel) for channel in channels[:3]) < 90:
                return f"{match.group(1)}#f1f1f1"
        if value.startswith("#"):
            raw = value[1:]
            if len(raw) in {3, 4}:
                raw = "".join(char * 2 for char in raw[:3])
            if len(raw) >= 6 and max(int(raw[index:index + 2], 16) for index in (0, 2, 4)) < 90:
                return f"{match.group(1)}#f1f1f1"
        return match.group(0)
    return _COLOR_PROPERTY.sub(replace, style)


class FormattedMail(BaseModel):
    html: str
    html_with_media: str | None = None


@dataclass
class ImageBudget:
    """Decoded image bytes across the response, including repeated elements."""
    remaining: int = 18 * 1024 * 1024


def _raster_url(payload):
    if not payload or len(payload) > _IMAGE_LIMIT:
        return None
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        subtype = "png"
    elif payload.startswith(b"\xff\xd8\xff"):
        subtype = "jpeg"
    elif payload.startswith((b"GIF87a", b"GIF89a")):
        subtype = "gif"
    elif payload.startswith(b"RIFF") and payload[8:12] == b"WEBP":
        subtype = "webp"
    else:
        return None
    return f"data:image/{subtype};base64,{base64.b64encode(payload).decode('ascii')}"


def _cid(value):
    return unquote(value).strip().strip("<>").strip()


class InlineImages:
    """Index MIME slots without decoding unreferenced images or attached emails."""

    def __init__(self, message, truncated):
        self.parts = {}
        self.aliases = {}
        self.cache = {}
        self.remaining = _MESSAGE_LIMIT
        self.missing = False
        last = None
        try:
            for _, part, nested in _parts(message, bounded=True):
                last = part
                if nested or part.is_multipart() or part.get_content_type() not in _IMAGE_TYPES:
                    continue
                key = _cid(str(part.get("Content-ID", "")))
                if not key:
                    continue
                folded = key.casefold()
                if self.aliases.setdefault(folded, key) != key:
                    self.aliases[folded] = None
                self.parts[key] = part if key not in self.parts else None
        except _MIME_ERRORS:
            pass
        # A partial base64 part can still have a valid header and padding.
        if truncated:
            self.parts = {key: part for key, part in self.parts.items() if part is not last}

    def get(self, key):
        if key not in self.parts:
            key = self.aliases.get(key.casefold())
        part = self.parts.get(key)
        if part is None:
            self.missing = True
            return None
        if key not in self.cache:
            self.cache[key] = None
            try:
                # Bound base64 decoding even when an oversized original is verified.
                if len(part.get_payload()) > 2 * _IMAGE_LIMIT:
                    return None
                payload = part.get_payload(decode=True)
                if payload_is_downloadable(part, payload) and len(payload) <= self.remaining:
                    url = _raster_url(payload)
                    if url:
                        self.cache[key] = url
                        self.remaining -= len(payload)
            except _MIME_ERRORS:
                pass
        return self.cache[key]


def inline_images(message: EmailMessage, *, truncated=False) -> InlineImages:
    return InlineImages(message, truncated)


def _media_url(tag, value, images):
    if tag == "img" and value[:5].lower() == "data:":
        if len(value) <= 2 * _IMAGE_LIMIT and (match := _DATA_IMAGE.fullmatch(value)):
            try:
                return _raster_url(base64.b64decode("".join(match[1].split()), validate=True))
            except ValueError:
                pass
        return None
    if not value or "\\" in value or any(ord(char) < 32 for char in value):
        return None
    if tag == "img" and value[:4].lower() == "cid:":
        return images.get(_cid(value[4:])) if isinstance(images, InlineImages) else None
    try:
        url = urlsplit(value)
        host = (url.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
        if (
            url.scheme == "https"
            and _PUBLIC_STYLE_HOST.fullmatch(host)
            and not host.endswith((".localhost", ".local", ".lan", ".internal"))
            and url.port in (None, 443)
            and url.username is None
            and url.password is None
        ):
            return value
    except (ValueError, UnicodeError):
        pass
    return None


def format_mail_html(raw: str | None, images: InlineImages | None = None,
                     *, budget: ImageBudget | None = None) -> FormattedMail | None:
    return _prepare_mail(raw, images, budget)


def translation_html_text(raw: str) -> str:
    """Sanitize as for reading, without building any media or embedding URLs."""
    return _prepare_mail(raw, None, None, translation=True) or ""


def _prepare_mail(raw, images, budget, *, translation=False):
    if not raw or not raw.strip():
        return None
    remaining = min(_MESSAGE_LIMIT, budget.remaining) if budget else _MESSAGE_LIMIT
    local_image = False
    sources = []
    prefix = f"cid:local-{secrets.token_hex(16)}-"

    def attribute(tag, name, value):
        nonlocal remaining, local_image
        if name in {"class", "id"}:
            return fold_hint(value)
        if name == "href":
            value = value.strip()
            if value.lower().startswith("tel:"):
                return "#fold-phone"
            if value.lower().startswith("mailto:"):
                return "#fold-mail"
            if not re.match(r"^https?://[^/?#\s]+", value, re.I) or re.search(r"[\s\\\x00-\x1f\x7f]", value):
                return None
            try:
                url = urlsplit(value)
                if url.hostname and url.username is None and url.port != 0:
                    return value
            except ValueError:
                pass
            return None
        if name == "src":
            value = value.strip()
            if tag == "img" and value[:5].lower().startswith(("cid:", "data:")):
                local_image = True
                if not remaining:
                    return None
            url = _media_url(tag, value, images)
            if url and url.startswith("data:"):
                encoded = len(url) - url.index(",") - 1
                size = encoded // 4 * 3 - int(url.endswith("=")) - int(url.endswith("=="))
                if size > remaining:
                    return None
                remaining -= size
                if budget:
                    budget.remaining -= size
                # Keep long attributes out of nh3 serialization and HTMLParser's
                # quote/spacing passes. Only generated raster URLs are substituted.
                sources.append(url)
                return prefix + str(len(sources) - 1)
            return url
        if name == "style":
            return _dark_text_to_light(re.sub(r"!\s*important\b", "", value, flags=re.I))
        return value

    def clean(media: bool) -> str:
        sanitized = nh3.clean(
            raw,
            # Retain media positions for quote detection in both views. The
            # default reader drops media and fallback text before rendering.
            tags=_TAGS | _MEDIA_TAGS,
            clean_content_tags=_REMOVE_WITH_CONTENT,
            attributes={**_ATTRS, **_MEDIA_ATTRS} if media else _ATTRS,
            filter_style_properties=_STYLE,
            attribute_filter=attribute,
            url_schemes={"http", "https", "tel", "mailto"} | ({"cid", "data"} if media else set()),
            link_rel="noopener noreferrer",
            set_tag_attribute_values={
                "a": {"target": "_blank"},
                "img": {"referrerpolicy": "no-referrer"},
                "audio": {"controls": "", "preload": "none"},
                "video": {"controls": "", "preload": "none"},
            },
        )
        if translation:
            return authored_html_text(sanitized)
        return fold_mail_html(sanitized, hide_media=not media)

    html = clean(False)
    if translation:
        return html
    with_media = clean(True) if re.search(r"<(?:img|audio|video|source)\b", raw, re.I) else None
    if with_media and not local_image and not _MEDIA_SOURCE.search(with_media):
        with_media = None
    if with_media and sources:
        with_media = re.sub(prefix + r'([0-9]+)', lambda match: sources[int(match[1])], with_media)
    return FormattedMail(html=html, html_with_media=with_media) if html or with_media else None
