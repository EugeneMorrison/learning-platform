"""Validation shared by uploaded exercise HTML and the native formatted FILL editor."""
import re
from uuid import uuid4
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from .block_content import FILL_GAP_RE

EXTERNAL_IMAGE_NOTICE = 'Внешние изображения Stepik копируются в УЧЁБУС, если поддерживается источник. Остальные ссылки сохраняются.'


class ExerciseFormatError(ValueError):
    pass


def reject(message):
    raise ExerciseFormatError(message)


def string_value(value, label):
    if not isinstance(value, str) or len(value) > 65536 or '\x00' in value:
        reject(f'{label}: нужен текст без нулевых символов, не длиннее 65 536 символов.')
    return value


def import_html(value, warnings):
    prompt = string_value(value, 'HTML')

    def duplicate(attrs, key, value):
        reject('HTML содержит повторяющийся атрибут.')

    soup = BeautifulSoup(prompt, 'html.parser', on_duplicate_attribute=duplicate)
    restyle = False
    for table in soup.find_all('table'):
        for key in ('border', 'cellpadding', 'cellspacing'):
            if table.get(key) == '1':
                del table[key]
                restyle = True
    allowed = set('p br hr div span strong b em i u s sub sup pre code blockquote ul ol li '
                  'h1 h2 h3 h4 h5 h6 table thead tbody tfoot tr th td caption colgroup col '
                  'img a figure figcaption details summary'.split())
    attributes = set('class style title alt src href width height name target rel colspan rowspan '
                     'align start reversed type open'.split())
    for tag in soup.find_all(True):
        if tag.name not in allowed:
            reject('Условие содержит неподдерживаемый HTML. Удалите встроенный активный материал.')
        for key, value in tag.attrs.items():
            if key not in attributes:
                reject('Условие содержит неподдерживаемые HTML-атрибуты.')
            if key in ('src', 'href'):
                try:
                    scheme = urlsplit(value).scheme if isinstance(value, str) else None
                except ValueError:
                    scheme = None
                if scheme not in ('', 'http', 'https') or re.search(r'[\x00-\x20]', value):
                    reject('Условие содержит неподдерживаемую ссылку или изображение.')
            if key == 'style' and re.search(r'url|expression|@|\\|/\*', str(value), re.I):
                reject('Условие содержит неподдерживаемый стиль.')
    if restyle:
        warnings.add('Для таблиц применяется оформление УЧЁБУСа вместо атрибутов Stepik.')
    for image in soup.find_all('img', src=True):
        url = urlsplit(image['src'])
        if url.netloc or url.scheme:
            warnings.add(EXTERNAL_IMAGE_NOTICE)
        else:
            warnings.add('Ссылки на локальные изображения откроются относительно УЧЁБУСа. Проверьте их после импорта.')
    return soup.decode() if restyle else prompt


def validate_rich_fill(template, warnings):
    """Validate the surrounding markup independently of the private literal answers."""
    string_value(template, 'Шаблон')
    # A marker must survive parsing as visible text, never as an attribute,
    # tag name or comment. Avoid matching any literal marker in the source.
    marker = 'uchebusgap' + uuid4().hex
    masked, count = FILL_GAP_RE.subn(marker, template)
    if not count or '{{' in masked or '}}' in masked:
        reject('Проверьте парные скобки всех пропусков.')
    for raw in FILL_GAP_RE.findall(template):
        if '{{' in raw or any(not answer.strip() for answer in raw.split('|')) or re.search(r'[\r\u2028\u2029]', raw):
            reject('Для каждого пропуска нужны непустые однострочные ответы.')
    import_html(masked, warnings)
    soup = BeautifulSoup(masked, 'html.parser')
    for tag in soup.find_all(True):
        if tag.name not in ('code', 'pre', 'p', 'strong', 'b', 'em', 'i', 'u', 's', 'sub', 'sup', 'img', 'br'):
            reject(f'Тег <{tag.name}> не поддерживается в шаблоне пропусков.')
        attrs = {'src', 'alt', 'title', 'name', 'width', 'height'} if tag.name == 'img' else (
            {'class'} if tag.name in ('pre', 'code') else set())
        if tag.attrs.keys() - attrs:
            reject(f'Неподдерживаемые атрибуты <{tag.name}> в шаблоне пропусков.')
    if sum(text.count(marker) for text in soup.strings) != count:
        reject('Пропуски можно ставить только в тексте, вне тегов и атрибутов.')
