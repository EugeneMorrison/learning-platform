"""Enumerate native block HTML, without interpreting arbitrary JSON strings.

Native QUIZ options are HTML: convert_choice escapes non-HTML Stepik options.
Callers examining other representations can explicitly disable option parsing.
Returned references are private raw values; use public_reference for reports.
"""
from dataclasses import dataclass
from collections import Counter
import hashlib
from html.parser import HTMLParser
import re
from urllib.parse import unquote, urlsplit, urlunsplit

from api.block_content import FILL_GAP_RE


HTML_FIELDS = {
    'TEXT': ('html',), 'QUIZ': ('question',), 'CODE': ('prompt',),
    'SORT': ('prompt',), 'MATCH': ('prompt',), 'TABLE': ('prompt',),
    'NUMBER': ('prompt',), 'FILL': ('prompt',),
}


@dataclass(frozen=True)
class Finding:
    field: str
    element: int
    construct: str
    reference: str | None = None


class EnumerationLimit(ValueError):
    pass


def html_fields(kind, content, *, quiz_options_html=True):
    if not isinstance(content, dict):
        return
    for field in HTML_FIELDS.get(kind, ()):
        if isinstance(content.get(field), str):
            yield field, content[field]
    if kind == 'QUIZ' and quiz_options_html and isinstance(content.get('options'), list):
        for index, value in enumerate(content['options']):
            if isinstance(value, str):
                yield f'options[{index}]', value
    if kind == 'FILL' and content.get('template_format') == 'html' and isinstance(content.get('template'), str):
        yield 'template', content['template']


class ImageParser(HTMLParser):
    def __init__(self, field, emit):
        super().__init__(convert_charrefs=True)
        self.field, self.emit, self.element = field, emit, 0

    def handle_starttag(self, tag, attrs):
        self.element += 1
        def add(construct, reference=None):
            self.emit(Finding(self.field, self.element, construct, reference))
        if tag in ('picture', 'source', 'svg', 'image', 'style', 'object', 'embed'):
            add(f'unsupported:{tag}')
        names = Counter(name for name, _ in attrs)
        if tag == 'img' and 'src' not in names:
            add('img:missing-src')
        for name, value in attrs:
            if names[name] > 1:
                add(f'duplicate-attribute:{name}')
            if tag == 'img' and name == 'src':
                add('img[src]', value or '')
            elif name == 'srcset' and tag in ('img', 'source'):
                add(f'unsupported:{tag}[srcset]')
            elif tag == 'img' and name in ('data-src', 'data-srcset', 'data-original'):
                add(f'unsupported:img[{name}]')
            elif name == 'style' and re.search(r'url\s*\(|image-set\s*\(|@import|\\', value or '', re.I):
                add('unsupported:css-image')
            elif name == 'background' or (tag == 'video' and name == 'poster'):
                add(f'unsupported:{tag}[{name}]')
            elif tag == 'link' and name == 'rel' and 'stylesheet' in (value or '').lower():
                add('unsupported:stylesheet')


def enumerate_images(kind, content, *, quiz_options_html=True, max_field_chars=65536, max_findings=1000):
    """Return bounded findings. Never normalize or mutate the supplied content."""
    findings = []
    def emit(finding):
        if len(findings) >= max_findings:
            raise EnumerationLimit('findings limit')
        findings.append(finding)
    for field, value in html_fields(kind, content, quiz_options_html=quiz_options_html):
        if len(value) > max_field_chars:
            emit(Finding(field, 0, 'unscanned:field-size-limit'))
            continue
        if kind == 'FILL' and field == 'template':
            value = FILL_GAP_RE.sub('uchebusgap', value)
            # Do not expose or parse answers in a malformed legacy template.
            if '{{' in value or '}}' in value:
                emit(Finding(field, 0, 'unscanned:ambiguous-fill-template'))
                continue
        parser = ImageParser(field, emit)
        parser.feed(value)
        parser.close()
    return findings


def origin(value):
    url = urlsplit(value)
    if url.scheme not in ('http', 'https') or not url.hostname or url.username is not None or url.password is not None:
        raise ValueError('Expected an HTTP(S) origin')
    port = url.port if url.port is not None else (443 if url.scheme == 'https' else 80)
    return url.scheme.lower(), url.hostname.lower(), port


def classify_reference(reference, *, local_origins=(), local_prefixes=('/media/', '/static/')):
    """Syntactic category, NOT a fetch-safety or file-existence decision."""
    try:
        if not reference or re.search(r'[\x00-\x20\x7f\\]', reference):
            return 'unsupported', None
        url = urlsplit(reference)
        host = url.hostname.lower() if url.hostname else None
        if url.scheme not in ('', 'http', 'https') or url.username is not None or url.password is not None:
            return 'unsupported', None
        _ = url.port  # malformed ports are unsupported too
        if (url.scheme or reference.startswith('//')) and not host:
            return 'unsupported', None
        path = unquote(url.path)
        safe_path = '\\' not in path and not any(p in ('.', '..') for p in path.split('/'))
        local_path = safe_path and any(path.startswith(prefix) for prefix in local_prefixes)
        if host:
            if url.scheme and local_path and origin(reference) in local_origins:
                return 'local', host
            return ('external' if url.scheme else 'protocol-relative'), host
        if local_path and not url.fragment:
            return 'local', None
        if not url.path:
            return 'unsupported', None
        return 'relative', None
    except ValueError:
        return 'unsupported', None


def public_reference(reference):
    """Remove all query/fragment/userinfo, including nonstandard signed parameters.

    Unsupported schemes and malformed URLs are entirely withheld. Path-based
    secrets can still exist in normal URLs: inventory output is operator-only.
    """
    try:
        url = urlsplit(reference)
        if url.scheme not in ('', 'http', 'https') or re.search(r'[\x00-\x1f\x7f\\]', reference):
            return '[unsupported reference]'
        host = url.hostname or ''
        if ':' in host:
            host = f'[{host}]'
        netloc = host + (f':{url.port}' if url.port is not None else '')
        clean = urlunsplit((url.scheme, netloc, url.path, '', ''))
        return clean + (' [redacted]' if url.query or url.fragment or url.username is not None or url.password is not None else '')
    except ValueError:
        return '[invalid reference]'


def reference_key(reference):
    # Distinguish references whose redacted displays coincide. Not a source ID.
    return hashlib.sha256(reference.encode('utf-8', errors='surrogatepass')).hexdigest()
