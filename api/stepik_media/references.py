"""Enumerate native block HTML, without interpreting arbitrary JSON strings.

Native QUIZ options are HTML: convert_choice escapes non-HTML Stepik options.
Callers examining other representations can explicitly disable option parsing.
Returned references are private raw values; use public_reference for reports.
"""
from dataclasses import dataclass
from collections import Counter
import hashlib
from html import unescape
from html.parser import HTMLParser
import re
from urllib.parse import unquote, urlsplit, urlunsplit

from api.block_content import FILL_GAP_RE


HTML_FIELDS = {
    'TEXT': ('html',), 'QUIZ': ('question',), 'CODE': ('prompt',),
    'SORT': ('prompt',), 'MATCH': ('prompt',), 'TABLE': ('prompt',),
    'NUMBER': ('prompt',), 'FILL': ('prompt',),
}
MAX_HTML_FIELD_CHARS = 65536
MAX_FINDINGS_PER_BLOCK = 1000
ATTRIBUTE = re.compile(r'''\s+([^\s=<>/]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?''')
PRIVATE_IMAGE_URL = re.compile(
    r'/api/blocks/(?P<block_id>[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/'
    r'stepik-images/(?P<digest>[0-9a-f]{64})\.png'
)


@dataclass(frozen=True)
class Finding:
    field: str
    element: int
    construct: str
    reference: str | None = None
    span: tuple[int, int] | None = None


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
    def __init__(self, field, emit, line_offsets=None):
        super().__init__(convert_charrefs=True)
        self.field, self.emit, self.element = field, emit, 0
        self.line_offsets = line_offsets

    def source_span(self, reference):
        raw = self.get_starttag_text()
        cursor = 4  # '<img', case insensitive as recognized by HTMLParser
        while attribute := ATTRIBUTE.match(raw, cursor):
            cursor = attribute.end()
            if attribute[1].lower() != 'src':
                continue
            for group in (2, 3, 4):
                if attribute[group] is not None and unescape(attribute[group]) == reference:
                    line, column = self.getpos()
                    offset = self.line_offsets[line - 1] + column
                    start, end = attribute.span(group)
                    return offset + start, offset + end
            break

    def handle_starttag(self, tag, attrs):
        self.element += 1
        def add(construct, reference=None, span=None):
            self.emit(Finding(self.field, self.element, construct, reference, span))
        if tag in ('picture', 'source', 'svg', 'image', 'style', 'object', 'embed'):
            add(f'unsupported:{tag}')
        names = Counter(name for name, _ in attrs)
        if tag == 'img' and 'src' not in names:
            add('img:missing-src')
        for name, value in attrs:
            if names[name] > 1:
                add(f'duplicate-attribute:{name}')
            if tag == 'img' and name == 'src':
                span = None
                if self.line_offsets is not None and names['src'] == 1 and 'srcset' not in names and value:
                    span = self.source_span(value)
                add('img[src]', value or '', span)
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


def enumerate_images(kind, content, *, quiz_options_html=True, max_field_chars=MAX_HTML_FIELD_CHARS,
                     max_findings=MAX_FINDINGS_PER_BLOCK, source_spans=False):
    """Return bounded findings and optionally the original src value offsets."""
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
            # Keep original offsets and line numbers while hiding answer text.
            value = FILL_GAP_RE.sub(lambda match: re.sub(r'[^\n]', 'x', match[0]), value)
            # Do not expose or parse answers in a malformed legacy template.
            if '{{' in value or '}}' in value:
                emit(Finding(field, 0, 'unscanned:ambiguous-fill-template'))
                continue
        offsets = [0, *(match.end() for match in re.finditer('\n', value))] if source_spans else None
        parser = ImageParser(field, emit, offsets)
        parser.feed(value)
        parser.close()
    return findings


def replace_image_sources(kind, content, replacements):
    """Change only located src values. Return content and whether a field exceeded its limit."""
    by_field = {}
    for finding, src in replacements:
        by_field.setdefault(finding.field, []).append((*finding.span, src))
    updated = {}
    skipped = False
    for field, value in html_fields(kind, content):
        if field not in by_field:
            continue
        parts, offset = [], 0
        for start, end, src in by_field[field]:
            parts.extend((value[offset:start], src))
            offset = end
        value = ''.join([*parts, value[offset:]])
        if len(value) <= MAX_HTML_FIELD_CHARS:
            updated[field] = value
        else:
            skipped = True
    if not updated:
        return content, skipped
    result = content.copy()
    for field, value in updated.items():
        if field.startswith('options['):
            if result['options'] is content['options']:
                result['options'] = content['options'].copy()
            result['options'][int(field[8:-1])] = value
        else:
            result[field] = value
    return result, skipped


def rebind_private_images(kind, content, original_id, duplicate_id):
    """Rebind only images owned by the source block of a same-course copy."""
    if not any('/stepik-images/' in html for _, html in html_fields(kind, content)):
        return content
    try:
        findings = enumerate_images(kind, content, source_spans=True)
    except EnumerationLimit:
        return content  # The original is also outside the delivery scan limit.
    replacements = []
    for finding in findings:
        if finding.construct == 'img[src]' and finding.span is not None:
            match = PRIVATE_IMAGE_URL.fullmatch(finding.reference)
            if match and match['block_id'] == str(original_id):
                src = finding.reference.replace(f'/blocks/{original_id}/', f'/blocks/{duplicate_id}/', 1)
                replacements.append((finding, src))
    return replace_image_sources(kind, content, replacements)[0]


def has_private_images(kind, content):
    if not any(PRIVATE_IMAGE_URL.search(html) for _, html in html_fields(kind, content)):
        return False
    try:
        findings = enumerate_images(kind, content)
    except EnumerationLimit:
        return True
    return any(finding.construct.startswith('unscanned:') or (
        finding.construct == 'img[src]' and PRIVATE_IMAGE_URL.fullmatch(finding.reference)
    ) for finding in findings)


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
