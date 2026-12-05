"""Pure conversion of one author step-source, shared by file and link imports.

Never execute the checker, fetch URLs, or retain the raw source in Block.content.
"""
import ast
from html import escape, unescape
import math
import re
import textwrap
import uuid

from bs4 import BeautifulSoup

from .number_tasks import options_error as number_options_error
from .block_content import FILL_GAP_RE, dropdown_error
from .exercise_html import ExerciseFormatError as StepikImportError, import_html, reject, string_value, validate_rich_fill


CONVERTER_VERSION = '1'
MAX_UPLOAD_BYTES = 1024 * 1024
MAX_TESTS = 100
LANGUAGE = 'python3.12'
HEADINGS_ONLY_LANGUAGES = {'python3', 'python3.10', LANGUAGE}
CHECKER = 'def generate():\n    return []\n\ndef check(reply, clue):\n    return reply.strip() == clue.strip()'


def object_value(value, label):
    if not isinstance(value, dict):
        reject(f'Не найден объект {label}. Нужен авторский файл Stepik .step.')
    return value


def syntax_tree(code):
    try:
        return ast.dump(ast.parse(code), include_attributes=False)
    except (SyntaxError, ValueError, RecursionError):
        reject('Не удалось разобрать проверяющий код Python.')


def python_template(data, options):
    text = string_value(data, 'source.templates_data').replace('\r\n', '\n').replace('\r', '\n')
    languages = {}
    language = directive = None
    for line in text.splitlines(keepends=True):
        if line.startswith('::'):
            name = line[2:].strip()
            if name in ('header', 'code', 'footer'):
                if language is None or name in languages[language]:
                    reject('Неоднозначные секции шаблона Python.')
                directive = name
                languages[language][name] = ''
            else:
                if not re.fullmatch(r'[\w.+# -]+', name) or name in languages:
                    reject('Неоднозначный язык шаблона Python.')
                language, directive = name, None
                languages[language] = {}
        elif line.strip() or directive is not None:
            if directive is None:
                reject('Нужны явные секции ::code, ::header и ::footer шаблона.')
            languages[language][directive] += line
    parts = languages.get(LANGUAGE)
    if parts is not None and languages.keys() <= HEADINGS_ONLY_LANGUAGES and not any(languages.values()):
        # With no directives, only options records the starter and wrapper sizes.
        templates = object_value(options.get('code_templates'), 'options.code_templates')
        starter = string_value(templates.get(LANGUAGE), f'options.code_templates.{LANGUAGE}')
        for section in ('header', 'footer'):
            field = f'code_templates_{section}_lines_count'
            counts = object_value(options.get(field), f'options.{field}')
            count = counts.get(LANGUAGE)
            if type(count) is not int or count != 0:
                reject(f'Для шаблона без секций options.{field}.{LANGUAGE} должен содержать целое число 0.')
        return {'header': '', 'code': starter, 'footer': ''}
    if parts is None or 'code' not in parts:
        reject('В файле нет явного стартового шаблона Python 3.12.')
    # Stepik splits directives with dedent/strip. Native runner compiles hidden
    # pieces separately, so reject headers/footers that span a student statement.
    parts = {key: textwrap.dedent(parts.get(key, '')).strip() for key in ('header', 'code', 'footer')}
    for key in ('header', 'footer'):
        try:
            tree = ast.parse(parts[key])
            compile(tree, '<hidden>', 'exec')
        except (SyntaxError, ValueError, RecursionError):
            reject(f'Секция {key} не может выполняться отдельно от решения ученика.')
        if any(isinstance(node, ast.ImportFrom) and node.module == '__future__' for node in ast.walk(tree)):
            reject('Директивы __future__ в скрытом коде требуют ручного переноса.')
    templates = object_value(options.get('code_templates'), 'options.code_templates')
    if templates.get(LANGUAGE) != parts['code']:
        reject('Стартовый код Python 3.12 в source и options различается.')
    return parts


def positive_limit(value):
    return type(value) in (int, float) and 0 < value <= 1_000_000 and math.isfinite(value)


def convert_step_source(data):
    """Return native content and an author-only report including the block type."""
    data = object_value(data, 'step-source')
    block = object_value(data.get('block'), 'block')
    kind = block.get('name')
    if kind not in ('text', 'choice', 'code', 'sorting', 'matching', 'fill-blanks', 'table', 'number'):
        reject('Этот тип шага Stepik пока не поддерживается.')
    if data.get('has_submissions_restrictions', False) is not False or data.get('variations_count', 1) != 1:
        reject('Ограничения попыток и варианты задания требуют ручного переноса.')
    warnings = set()
    if kind == 'text':
        if block.get('video') or block.get('source') or block.get('options'):
            reject('Теория содержит дополнительные материалы вне HTML. Нужен ручной перенос.')
        content = {'html': import_html(block.get('text'), warnings)}
        warnings.add('Редактор сохраняет поддерживаемое форматирование. При редактировании оформление Stepik может измениться.')
        report = {'type': 'TEXT'}
    elif kind == 'choice':
        if data.get('instruction') or data.get('instruction_type'):
            reject('Задание с дополнительной инструкцией оценивания требует ручного переноса.')
        content = convert_choice(block, warnings)
        report = {'type': 'QUIZ', 'option_count': len(content['options']),
                  'multiple_answers': content['multiple_answers'], 'shuffle_options': content['shuffle_options']}
        if 'sample_size' in content:
            report['sample_size'] = content['sample_size']
    elif kind == 'code':
        content, report = convert_code(block, warnings)
    else:
        if data.get('instruction') or data.get('instruction_type') or block.get('options'):
            reject('Дополнительные настройки или инструкции задания требуют ручной проверки.')
        if block.get('feedback_correct') or block.get('feedback_wrong'):
            reject('Пользовательские отзывы Stepik требуют ручного переноса.')
        source = object_value(block.get('source'), 'block.source')
        prompt = import_html(block.get('text'), warnings)
        if kind != 'fill-blanks' and not BeautifulSoup(prompt, 'html.parser').get_text(strip=True):
            reject('Для этого блока редактор УЧЁБУСа требует непустое текстовое условие.')
        content, report = STRUCTURED_TYPES[kind](source)
        if content.get('template_format') == 'html':
            validate_rich_fill(content['template'], warnings)
        content['prompt'] = prompt
    report['warnings'] = sorted(warnings)
    return content, report


def fields(value, label, names):
    obj = object_value(value, label)
    if unexpected := obj.keys() - set(names.split()):
        reject(f'{label}: неподдерживаемые поля {", ".join(sorted(unexpected))}.')
    return obj


def flag(obj, key):
    value = obj.get(key)
    if type(value) is not bool:
        reject(f'Для настройки {key} требуется явное значение true или false.')
    return value


def entries(obj, key, minimum=1):
    value = obj.get(key)
    if not isinstance(value, list) or len(value) < minimum:
        reject(f'{key}: требуется список (минимум элементов: {minimum}).')
    return value


# The student and author label renderers share frontend/src/lib/sortHtml.js.
LABEL_TAGS = set('br b i strong em strike h1 h2 h3 ol li ul blockquote code abbr'.split())


def native_item(text):
    return {'id': str(uuid.uuid4()), 'text': text}


def ordered_label(value, html):
    text = string_value(value, 'Текст элемента')
    visible = text
    if html:
        soup = BeautifulSoup(text, 'html.parser')
        for tag in soup.find_all(True):
            if tag.name not in LABEL_TAGS or tag.attrs.keys() - ({'title'} if tag.name == 'abbr' else set()):
                reject('Оформление элемента не поддерживается редактором сортировки и сопоставления.')
        visible = soup.get_text()
    if not visible.strip():
        reject('Для импорта нужны непустые элементы.')
    return native_item(text)


def convert_matching(source):
    fields(source, 'matching', 'is_html_enabled preserve_firsts_order pairs')
    html = flag(source, 'is_html_enabled')
    fixed = flag(source, 'preserve_firsts_order')
    pairs = []
    for row in entries(source, 'pairs', 2):
        fields(row, 'pairs[]', 'first second')
        pairs.append({'left': ordered_label(row.get('first'), html),
                      'right': ordered_label(row.get('second'), html)})
    return ({'pairs': pairs, 'html': html, 'keep_left_order': fixed},
            {'type': 'MATCH', 'count': len(pairs), 'keep_left_order': fixed})


def convert_sorting(source):
    fields(source, 'sorting', 'is_html_enabled options')
    html = flag(source, 'is_html_enabled')
    items = [ordered_label(fields(row, 'options[]', 'text').get('text'), html)
             for row in entries(source, 'options', 2)]
    return {'items': items, 'html': html}, {'type': 'SORT', 'count': len(items)}


def plain_fragment(value, breaks=False):
    text = string_value(value, 'Текст')
    if breaks:
        text = re.sub(r'<br\s*/?>', '\n', text, flags=re.I)
    if re.search(r'<[a-zA-Z/!?]', text):
        reject('В шаблоне пропусков допустимы только текст и <br>.' if breaks else
               'Названия строк и столбцов должны быть обычным текстом без HTML.')
    return unescape(text)


def convert_fill(source):
    fields(source, 'fill-blanks', 'components is_case_sensitive is_detailed_feedback is_partially_correct')
    sensitive = flag(source, 'is_case_sensitive')
    if flag(source, 'is_partially_correct'):
        reject('Частичное оценивание пропусков не поддерживается.')
    if not flag(source, 'is_detailed_feedback'):
        reject('УЧЁБУС показывает результат каждого пропуска; скрытая детализация несовместима.')
    components = entries(source, 'components')
    for component in components:
        fields(component, 'components[]', 'type text options')
        if component.get('type') not in ('text', 'input', 'select'):
            reject('Неизвестный тип поля в шаблоне пропусков.')
    menus = []
    if {c['type'] for c in components} >= {'select', 'input'}:
        reject('Сочетание ввода текста и выпадающих списков требует ручного переноса.')
    texts = [string_value(c.get('text'), 'Текст') for c in components if c['type'] == 'text']
    rich = any(re.search(r'<[a-zA-Z/!?]', re.sub(r'<br\s*/?>', '', text, flags=re.I)) for text in texts)
    parts = []
    gaps = []
    for component in components:
        if component['type'] == 'text':
            if component.get('options') != []:
                reject('У текстового фрагмента обнаружены варианты ответа.')
            text = component.get('text')
            parts.append(text if rich else plain_fragment(text, breaks=True))
            continue
        if component.get('text') != '':
            reject('Дополнительный текст внутри поля ввода не поддерживается.')
        alternatives = []
        menu = []
        for option in entries(component, 'options'):
            fields(option, 'options[]', 'text is_correct')
            answer = string_value(option.get('text'), 'Ответ')
            correct = flag(option, 'is_correct')
            if component['type'] == 'select':
                menu.append(answer)
                if not correct:
                    continue
            elif not correct:
                reject('Для поля ввода поддерживается только список верных вариантов.')
            if (not answer.strip() or re.search(r'[|\r\n\u2028\u2029]', answer)
                    or '{{' in answer or '}}' in answer):
                reject('Ответ нельзя точно представить в шаблоне пропусков УЧЁБУСа.')
            alternatives.append(answer)
        if any(a != a.strip() and (not rich or a.strip() not in alternatives) for a in alternatives):
            reject('УЧЁБУС убирает крайние пробелы ответа. Такую альтернативу нельзя проверить точно.')
        if menu:
            menus.append(menu)
        if not alternatives:
            reject('У пропуска нет правильного ответа.')
        gap = '|'.join(alternatives)
        gaps.append(gap)
        parts.append('{{' + gap + '}}')
    template = ''.join(parts)
    # Check the assembled string: delimiters can also collide across components.
    if not gaps or FILL_GAP_RE.findall(template) != gaps:
        reject('Не удалось однозначно разделить текст и ключи пропусков.')
    content = {'template': template, 'case_sensitive': sensitive}
    if menus:
        content['blank_options'] = menus
        if error := dropdown_error(content, gaps):
            reject(error)
    if rich:
        content['template_format'] = 'html'
    return (content,
            {'type': 'FILL', 'count': len(gaps), 'case_sensitive': sensitive, 'dropdowns': bool(menus)})


def table_item(obj):
    label = plain_fragment(obj.get('name'))
    if not label.strip():
        reject('Названия строк и столбцов таблицы должны быть непустыми.')
    return native_item(label)


def convert_table(source):
    fields(source, 'table', 'rows columns options description is_always_correct')
    if source.get('description') != '':
        reject('Отдельное описание таблицы требует ручного переноса.')
    options = fields(source.get('options'), 'table.options',
                     'is_checkbox is_randomize_rows is_randomize_columns sample_size')
    rows = entries(source, 'rows')
    size = options.get('sample_size')
    if type(size) is not int or size not in (-1, len(rows)):
        reject('Выборка строк не поддерживается: нужна полная матрица.')
    multiple = flag(options, 'is_checkbox')
    survey = flag(source, 'is_always_correct')
    columns = [table_item(fields(col, 'columns[]', 'name')) for col in entries(source, 'columns')]
    native_rows = []
    correct = {}
    for row in rows:
        fields(row, 'rows[]', 'name columns')
        item = table_item(row)
        cells = entries(row, 'columns')
        if len(cells) != len(columns):
            reject('Длина строки не совпадает с числом столбцов.')
        selected = [col['id'] for col, cell in zip(columns, cells)
                    if flag(fields(cell, 'ячейка', 'choice'), 'choice')]
        if not multiple and (len(selected) > 1 or (not survey and not selected)):
            reject('Ключ строки несовместим с выбором одного ответа.')
        correct[item['id']] = selected
        native_rows.append(item)
    return ({'rows': native_rows, 'columns': columns, 'correct_cells': correct,
             'multiple_answers': multiple, 'any_answer_correct': survey,
             'shuffle_rows': flag(options, 'is_randomize_rows'),
             'shuffle_columns': flag(options, 'is_randomize_columns')},
            {'type': 'TABLE', 'rows': len(rows), 'columns': len(columns), 'multiple_answers': multiple,
             'any_answer_correct': survey})


def convert_number(source):
    fields(source, 'number', 'options')
    options = source.get('options')
    if problem := number_options_error(options):
        reject(problem)
    return {'options': [dict(option) for option in options]}, {'type': 'NUMBER', 'count': len(options)}


STRUCTURED_TYPES = {'number': convert_number, 'matching': convert_matching, 'sorting': convert_sorting,
                    'fill-blanks': convert_fill, 'table': convert_table}


def convert_choice(block, warnings):
    source = object_value(block.get('source'), 'block.source (ключ ответов)')
    options = object_value(block.get('options'), 'block.options')
    rows = source.get('options')
    if not isinstance(rows, list) or not rows:
        reject('Нет авторского списка вариантов с ключом ответов source.options.')
    multiple = source.get('is_multiple_choice')
    if type(multiple) is not bool or options.get('is_multiple_choice', multiple) is not multiple:
        reject('Не удалось определить режим выбора одного или нескольких ответов.')
    if source.get('is_always_correct') is not False:
        reject('Для импорта нужен оцениваемый тест. Режим «любой ответ верный» не поддерживается.')
    size = source.get('sample_size')
    if isinstance(size, str) and size.isascii() and size.isdecimal() and len(size) <= 8:
        size = int(size)
    if type(size) is not int or not 1 <= size <= len(rows) or (size < len(rows) and not multiple):
        reject('Недопустимый размер выборки или выборка для теста с одним ответом.')
    if len(rows) < 2:
        reject('Для теста УЧЁБУСа нужны минимум два варианта ответа.')
    if type(source.get('preserve_order')) is not bool or type(source.get('is_html_enabled')) is not bool:
        reject('Не указаны настройки порядка вариантов или HTML.')
    if source.get('is_options_feedback') is not False or block.get('feedback_wrong') or block.get('feedback_correct'):
        reject('Настроенная обратная связь Stepik требует ручного переноса.')
    fields = {'options', 'is_multiple_choice', 'is_always_correct', 'sample_size', 'preserve_order',
              'is_html_enabled', 'is_options_feedback'}
    if source.keys() - fields or options.keys() - {'is_multiple_choice', 'options'}:
        reject('Неизвестные настройки задания choice требуют ручной проверки правил оценивания.')
    choices = []
    correct = []
    for i, row in enumerate(rows):
        row = object_value(row, 'source.options[]')
        if type(row.get('is_correct')) is not bool:
            reject('Нет явного ключа is_correct для каждого варианта.')
        if row.keys() - {'text', 'is_correct', 'feedback'} or row.get('feedback'):
            reject('Дополнительные правила или отзывы для вариантов требуют ручного переноса.')
        text = string_value(row.get('text'), 'Вариант ответа')
        if not text.strip():
            reject('Пустой вариант нельзя сохранить в редакторе тестов.')
        choices.append(import_html(text, warnings) if source['is_html_enabled'] else escape(text))
        if row['is_correct']:
            correct.append(i)
    if not correct or (not multiple and len(correct) != 1):
        reject('Ключ ответов не соответствует режиму выбора.')
    content = {'question': import_html(block.get('text'), warnings), 'options': choices,
               'multiple_answers': multiple, 'shuffle_options': not source['preserve_order']}
    if size < len(rows):
        content['sample_size'] = size
    if multiple:
        content['correct_answers'] = correct
    else:
        content['correct_answer'] = correct[0]
    return content


def convert_code(block, warnings):
    source = object_value(block.get('source'), 'block.source')
    options = object_value(block.get('options'), 'block.options')
    checker = string_value(source.get('code'), 'source.code')
    if syntax_tree(checker) != syntax_tree(CHECKER):
        reject('Проверяющий код не поддерживается: нужны generate() → [] и check(reply, clue) → reply.strip() == clue.strip(), без другого кода.')
    if source.get('test_archive') != []:
        reject('Архивы тестов пока не поддерживаются; нужны явные test_cases.')
    if source.get('are_all_tests_scored', False) is not False:
        reject('Частичное оценивание тестов пока не поддерживается.')
    tests = source.get('test_cases')
    if not isinstance(tests, list) or not 1 <= len(tests) <= MAX_TESTS:
        reject('Нужен список от 1 до 100 явных тестов.')
    for test in tests:
        if not isinstance(test, list) or len(test) != 2:
            reject('Каждый test_cases должен содержать пару: ввод и ожидаемый вывод.')
        for value in test:
            string_value(value, 'Тест')
        if '\r' in test[1]:
            reject('Ожидаемый вывод содержит CR-переносы строк. УЧЁБУС нормализует stdout CRLF в LF; требуется ручная проверка тестов.')
    count = source.get('samples_count')
    if type(count) is not int or not 0 <= count <= len(tests) or options.get('samples') != tests[:count]:
        reject('Видимость тестов неоднозначна: samples_count и options.samples должны точно совпадать с первыми test_cases. Урок не изменён.')
    parts = python_template(source.get('templates_data'), options)
    prompt = import_html(block.get('text'), warnings)
    limits = object_value(options.get('limits'), 'options.limits').get(LANGUAGE)
    limits = object_value(limits, 'options.limits.python3.12')
    base_time, base_memory = source.get('execution_time_limit'), source.get('execution_memory_limit')
    if not all(positive_limit(v) for v in (base_time, base_memory, limits.get('time'), limits.get('memory'))):
        reject('Не удалось определить исходные ограничения времени и памяти Python 3.12.')
    # Exact uses str.strip() on BOTH outputs, not token/line normalization.
    content = {'prompt': prompt, 'starter_code': parts['code'], 'header': parts['header'],
               'footer': parts['footer'], 'output_comparison': 'exact',
               'tests': [{'input': stdin, 'expected': expected, 'visible': i < count}
                         for i, (stdin, expected) in enumerate(tests)]}
    report = {'type': 'CODE', 'language': 'Python 3.12', 'visible_tests': count, 'hidden_tests': len(tests) - count,
              'original_limits': {'time': limits['time'], 'memory': limits['memory']},
              'original_base_limits': {'time': base_time, 'memory': base_memory}}
    warnings.add('УЧЁБУС проверяет до первого сбоя и оценивает решение как верное или неверное.')
    return content, report
