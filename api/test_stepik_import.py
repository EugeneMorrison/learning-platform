import asyncio
import io
import json
import os
from contextlib import contextmanager
from pathlib import Path
from unittest import mock, skipUnless

from bs4 import BeautifulSoup
from django.conf import settings
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from rest_framework.test import APITestCase

from .models import Block, Course, CourseEdit, Enrollment, Lesson, User
from .output_comparison import outputs_match
from .stepik_import import MAX_UPLOAD_BYTES, StepikImportError, convert_step_source
from .test_runner import LiveRunnerMixin


FIXTURE = Path(__file__).parent / 'fixtures' / 'stepik_synthetic.step'
SECRETS = ('917263', 'result:1834526', 'SYNTHETIC-HIDDEN-HEADER-71', 'SYNTHETIC-HIDDEN-FOOTER-82')


def fixture():
    return json.loads(FIXTURE.read_text(encoding='utf-8'))


def headings_only_fixture(starter=''):
    data = fixture()
    data['block']['source']['templates_data'] = '::python3\n\n::python3.10\n::python3.12\n'
    data['block']['options'].update({
        'code_templates': {'python3.12': starter},
        'code_templates_header_lines_count': {'python3.12': 0},
        'code_templates_footer_lines_count': {'python3.12': 0},
    })
    return data


TABLE = ('<table border="1" cellpadding="1" cellspacing="1"><thead><tr><th>Key</th></tr></thead>'
         '<tbody><tr><td><strong>Value</strong></td></tr></tbody></table>')


def theory_fixture():
    html = ('<h2>Example</h2><pre><code>print(3)</code></pre>'
            '<p><a href="https://example.org/guide">Guide</a></p>'
            '<img src="/static/public/img/icon-192.png" alt="Example">' + TABLE)
    return {'block': {'name': 'text', 'text': html, 'options': {}, 'source': {}}}


def choice_fixture(multiple=False):
    rows = [{'text': text, 'is_correct': correct, 'feedback': ''} for text, correct in
            [('<code>alpha</code>', multiple), ('beta', True), ('gamma', False)]]
    return {'block': {'name': 'choice', 'text': '<p>Choose letters</p>',
                      'options': {'is_multiple_choice': multiple},
                      'source': {'options': rows, 'is_multiple_choice': multiple,
                                 'sample_size': 3, 'preserve_order': not multiple,
                                 'is_html_enabled': True, 'is_always_correct': False,
                                 'is_options_feedback': False}}}


def structured_fixture(kind):
    sources = {
        'matching': {'preserve_firsts_order': True, 'is_html_enabled': True, 'pairs': [
            {'first': '<code>A</code>', 'second': 'North'}, {'first': 'B', 'second': 'South'}]},
        'sorting': {'is_html_enabled': True, 'options': [{'text': '<code>A</code>'}, {'text': 'B'}]},
        'fill-blanks': {'is_case_sensitive': False, 'is_partially_correct': False, 'is_detailed_feedback': True,
                        'components': [{'type': 'text', 'text': 'Enter &lt;x&gt;<br>', 'options': []},
                                       {'type': 'input', 'text': '', 'options': [
                                           {'text': 'SecretOne', 'is_correct': True},
                                           {'text': 'PrivateAlt', 'is_correct': True}]}]},
        'table': {'description': '', 'columns': [{'name': 'North'}, {'name': 'South'}],
                  'rows': [{'name': 'A', 'columns': [{'choice': True}, {'choice': False}]},
                           {'name': 'B', 'columns': [{'choice': False}, {'choice': True}]}],
                  'options': {'sample_size': -1, 'is_checkbox': False, 'is_randomize_rows': True,
                              'is_randomize_columns': False}, 'is_always_correct': False},
    }
    return {'block': {'name': kind, 'text': '<p>Synthetic question</p>', 'source': sources[kind], 'options': {}}}


def formatted_fill_fixture():
    data = structured_fixture('fill-blanks')
    source = data['block']['source']
    source['is_case_sensitive'] = True
    source['components'][0]['text'] = '<p>Set <code>value = '
    source['components'] += [
        {'type': 'text', 'text': '</code><br><img src="/static/public/img/icon-192.png" alt="Diagram" '
                                 'width="80" height="80"> then <strong>', 'options': []},
        {'type': 'input', 'text': '', 'options': [{'text': '<PrivateTwo>', 'is_correct': True}]},
        {'type': 'text', 'text': '</strong>.</p>', 'options': []},
    ]
    return data


class StepikConversionTests(SimpleTestCase):
    def test_formatted_fill_preformatted_code_and_edge_spaces(self):
        data = formatted_fill_fixture()
        lead, gap, *_ = data['block']['source']['components']
        lead['text'] = '<pre><code class="language-python">if x:\n    result = </code></pre>' + lead['text']
        gap['options'] = [{'text': ' left right', 'is_correct': True}]
        with self.assertRaisesRegex(StepikImportError, 'крайние пробелы'):
            convert_step_source(data)
        gap['options'].append({'text': 'left right', 'is_correct': True})
        content, _ = convert_step_source(data)
        self.assertTrue(content['template'].startswith(lead['text']))
        self.assertIn('{{ left right|left right}}', content['template'])

    def test_structured_settings(self):
        match = structured_fixture('matching')
        match['block']['source']['preserve_firsts_order'] = False
        self.assertIs(convert_step_source(match)[0]['keep_left_order'], False)
        fill = structured_fixture('fill-blanks')
        fill['block']['source']['is_case_sensitive'] = True
        self.assertIs(convert_step_source(fill)[0]['case_sensitive'], True)
        table = structured_fixture('table')
        source = table['block']['source']
        source['options'].update(is_checkbox=True, is_randomize_columns=True, sample_size=2)
        source['rows'][0]['columns'][1]['choice'] = True
        content, _ = convert_step_source(table)
        self.assertTrue(content['multiple_answers'] and content['shuffle_columns'] and content['shuffle_rows'])
        self.assertEqual(content['correct_cells'][content['rows'][0]['id']], [col['id'] for col in content['columns']])
        self.assertFalse(content['any_answer_correct'])
        source['is_always_correct'] = True
        self.assertTrue(convert_step_source(table)[0]['any_answer_correct'])

    def test_table_attributes_are_removed_only_on_tables_and_only_for_one(self):
        for data, field in [(theory_fixture(), 'html'), (choice_fixture(), 'question'), (fixture(), 'prompt')]:
            with self.subTest(field=field):
                data['block']['text'] = TABLE
                content, report = convert_step_source(data)
                self.assertEqual(content[field], TABLE.replace(' border="1" cellpadding="1" cellspacing="1"', ''))
                self.assertTrue(any('таблиц' in msg for msg in report['warnings']))
                for attr in ('border', 'cellpadding', 'cellspacing'):
                    for tag, value in [('td', '1'), ('table', '0'), ('table', '2')]:
                        data['block']['text'] = f'<{tag} {attr}="{value}">X</{tag}>'
                        with self.assertRaises(StepikImportError):
                            convert_step_source(data)

    def test_rich_theory_and_quiz_options(self):
        data = theory_fixture()
        data['block']['text'] = data['block']['text'].replace('/static/public', 'https://example.org')
        content, report = convert_step_source(data)
        soup = BeautifulSoup(content['html'], 'html.parser')
        self.assertEqual(soup.select_one('pre code').string, 'print(3)')
        self.assertEqual(soup.a['href'], 'https://example.org/guide')
        self.assertEqual(soup.img['src'], 'https://example.org/img/icon-192.png')
        self.assertTrue(any('Внешние изображения' in msg for msg in report['warnings']))
        data = choice_fixture()
        data['block']['source']['options'][0]['text'] = TABLE
        content, report = convert_step_source(data)
        self.assertNotIn('cellpadding', content['options'][0])
        self.assertIn('<th>Key</th>', content['options'][0])
        self.assertTrue(any('таблиц' in msg for msg in report['warnings']))
        data['block']['source']['options'][0]['text'] = '<span data-extra="1">A</span>'
        with self.assertRaises(StepikImportError):
            convert_step_source(data)
        data['block']['source']['is_html_enabled'] = False
        content, _ = convert_step_source(data)
        self.assertIn('&lt;span', content['options'][0])

    def test_headings_only_copies_starter_verbatim_with_empty_wrappers(self):
        for starter in ('', '# put your python code here', '\n  # keep whitespace  \r\n'):
            with self.subTest(starter=starter):
                content, _ = convert_step_source(headings_only_fixture(starter))
                self.assertEqual(content['starter_code'], starter)
                self.assertEqual(content['header'], '')
                self.assertEqual(content['footer'], '')

    def test_headings_only_requires_python312_starter_string(self):
        for templates in ({'python3.10': ''}, {'python3.12': None}):
            with self.subTest(templates=templates):
                data = headings_only_fixture()
                data['block']['options']['code_templates'] = templates
                with self.assertRaisesRegex(StepikImportError, 'options.code_templates'):
                    convert_step_source(data)

    def test_headings_only_requires_explicit_integer_zero_for_both_wrappers(self):
        for field in ('code_templates_header_lines_count', 'code_templates_footer_lines_count'):
            for counts in (None, {'python3.10': 0}, {'python3.12': 1}, {'python3.12': False}, {'python3.12': 0.0}):
                with self.subTest(field=field, counts=counts):
                    data = headings_only_fixture()
                    options = data['block']['options']
                    if counts is None:
                        del options[field]
                    else:
                        options[field] = counts
                    with self.assertRaisesRegex(StepikImportError, field):
                        convert_step_source(data)

    def test_headings_only_requires_recognized_headings_including_python312(self):
        for template in ('::python3.10', '::unknown\n::python3.12', '::python3.12\npass',
                         '::python3.10\n::code\npass\n::python3.12', '::python3.12\n::header'):
            with self.subTest(template=template):
                data = headings_only_fixture()
                data['block']['source']['templates_data'] = template
                with self.assertRaises(StepikImportError):
                    convert_step_source(data)

    def test_whitespace_matches_native_exact(self):
        content, _ = convert_step_source(fixture())
        self.assertEqual(content['output_comparison'], 'exact')
        for expected, actual, correct in [('a b\nc', ' \t\na b\nc\r\n', True),
                                          ('a b', 'a  b', False), ('a\nb', 'a b', False),
                                          ('a\nb', 'a\n b', False), ('a\nb', 'a\r\nb', False)]:
            with self.subTest(expected=expected, actual=actual):
                self.assertEqual(outputs_match(expected, actual, 'exact'), correct)
                self.assertEqual(actual.strip() == expected.strip(), correct)

        data = fixture()
        data['block']['source']['test_cases'][1][1] = 'a\r\nb'
        with self.assertRaisesRegex(StepikImportError, 'CR'):
            convert_step_source(data)

    def test_runner_crlf_normalization(self):
        try:
            from runner.sandbox import _read
        except ImportError:
            self.skipTest('Runner source is not present in the web-only image')
        self.assertEqual(_read(io.BytesIO(b'a\r\nb')), 'a\nb')

    def test_template_and_visibility(self):
        content, report = convert_step_source(fixture())
        self.assertEqual(content['prompt'], fixture()['block']['text'])
        self.assertEqual(content['starter_code'], 'def double(n):\n    return n')
        self.assertIn(SECRETS[2], content['header'])
        self.assertIn(SECRETS[3], content['footer'])
        self.assertEqual([t['visible'] for t in content['tests']], [True, False])
        self.assertEqual(report['original_limits'], {'time': 15, 'memory': 256})
        self.assertEqual(set(content), {'prompt', 'starter_code', 'header', 'footer', 'output_comparison', 'tests'})

    def test_no_samples_means_all_hidden(self):
        data = fixture()
        data['block']['source']['samples_count'] = 0
        data['block']['options']['samples'] = []
        content, _ = convert_step_source(data)
        self.assertEqual([t['visible'] for t in content['tests']], [False, False])

    def test_checker_comments_are_accepted_but_code_is_not_executed(self):
        data = fixture()
        data['block']['source']['code'] = '# harmless comment\n' + data['block']['source']['code']
        convert_step_source(data)
        data['block']['source']['code'] += '\nraise RuntimeError("must never run")'
        with self.assertRaises(StepikImportError):
            convert_step_source(data)

    def test_real_local_reference_without_copying_it_into_git(self):
        reference = (settings.BASE_DIR / 'Uchebus_Stepik_Приложение' / 'Результаты' / 'Stepik — STEP'
                     / '227004 Python для геймеров_ БАЗОВЫЙ КУРС' / 'and, or, not' / '11_code.step')
        if not reference.exists():
            self.skipTest('Private local reference is not distributed with the repository')
        data = json.loads(reference.read_text(encoding='utf-8'))
        content, report = convert_step_source(data)
        self.assertEqual(content['prompt'], data['block']['text'])
        self.assertEqual(content['starter_code'], data['block']['options']['code_templates']['python3.12'])
        self.assertEqual(len(content['tests']), 5)
        self.assertTrue(all(t['visible'] for t in content['tests']))
        self.assertEqual(report['original_limits'], {'time': 15, 'memory': 256})


@skipUnless(os.environ.get('UCHEBUS_TEST_STEPIK_BROWSER'), 'opt-in lesson editor browser test')
class StepikEditorBrowserTests(StaticLiveServerTestCase):
    @classmethod
    def _make_connections_override(cls):
        # Django's named shared-memory SQLite database is visible to separate
        # connections. Concurrent browser requests need their own cursors.
        return {alias: conn for alias, conn in super()._make_connections_override().items()
                if 'cache=shared' not in str(conn.settings_dict['NAME'])}

    @contextmanager
    def author_editor(self, *, course_page=False, stepik_connected=False):
        from playwright.sync_api import sync_playwright
        from rest_framework_simplejwt.tokens import RefreshToken

        author = User.objects.create_user(username='browser-import-author', role='AUTHOR')
        if stepik_connected:
            cache.set(f'stepik:access:{author.pk}', 'synthetic-browser-token')
        else:
            cache.delete(f'stepik:access:{author.pk}')
        course = Course.objects.create(title='Synthetic course', author=author)
        lesson = Lesson.objects.create(title='Synthetic lesson', course=course, order_index=1)
        refresh = RefreshToken.for_user(author)
        if os.name == 'nt':
            self.addCleanup(asyncio.set_event_loop_policy, asyncio.get_event_loop_policy())
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=os.environ['UCHEBUS_TEST_STEPIK_BROWSER'])
            try:
                page = browser.new_page(storage_state={'cookies': [], 'origins': [{
                    'origin': self.live_server_url, 'localStorage': [
                        {'name': 'access_token', 'value': str(refresh.access_token)},
                        {'name': 'refresh_token', 'value': str(refresh)},
                    ],
                }]})
                path = f'/courses/{course.pk}/' if course_page else f'/lesson/{lesson.pk}/edit/'
                page.goto(self.live_server_url + path)
                yield page
            finally:
                browser.close()

    def import_in_editor(self, page, data, kind):
        page.get_by_text('Импорт шага из Stepik', exact=True).click()
        page.get_by_label('Файл Stepik').set_input_files({
            'name': 'synthetic.step', 'mimeType': 'application/json', 'buffer': json.dumps(data).encode(),
        })
        with page.expect_response(lambda r: r.url.endswith('/import-stepik/')) as preview:
            page.get_by_role('button', name='Проверить файл').click()
        self.assertEqual(preview.value.status, 200)
        self.assertEqual(preview.value.json()['report']['type'], kind)
        if kind == 'TEXT':
            page.get_by_text('Блок «Теория»', exact=True).wait_for()
            page.get_by_text('Для таблиц применяется оформление', exact=False).wait_for()
        elif kind == 'QUIZ':
            page.get_by_text('Блок «Тест». Вариантов: 3.', exact=False).wait_for()
        with page.expect_response(lambda r: r.url.endswith('/import-stepik/')) as imported:
            page.get_by_role('button', name='Импортировать шаг').click()
        self.assertEqual(imported.value.status, 201)
        block = imported.value.json()['block']
        self.assertEqual(block['type'], kind)
        return block['id'], page.locator(f"#edit-block-{block['id']}")

    def test_link_oauth_returns_to_same_editor_for_explicit_confirmation(self):
        from urllib.parse import parse_qs, urlencode, urlsplit
        callback = self.live_server_url + '/api/stepik/oauth/callback/'
        with self.settings(STEPIK_CLIENT_ID='synthetic', STEPIK_CLIENT_SECRET='synthetic-secret',
                           STEPIK_REDIRECT_URI=callback), mock.patch('api.stepik_client.request_json', side_effect=[
            {'token_type': 'Bearer', 'access_token': 'synthetic-token', 'expires_in': 120},
            {'lessons': [{'id': 71, 'steps': [15, 811]}]},
            {'step-sources': [{'id': 811, **theory_fixture()}]},
        ]), self.author_editor() as page:
            def simulate_consent(route):
                params = parse_qs(urlsplit(route.request.url).query)
                query = urlencode({'state': params['state'][0], 'code': 'synthetic-code'})
                route.fulfill(status=302, headers={'location': callback + '?' + query})

            page.route('https://stepik.org/oauth2/authorize/**', simulate_consent)
            editor = page.url
            page.get_by_text('Импорт шага из Stepik', exact=True).click()
            page.get_by_role('button', name='По ссылке Stepik').click()
            page.get_by_label('Ссылка на шаг Stepik').fill('https://stepik.org/lesson/71/step/2')
            page.get_by_role('button', name='Проверить ссылку').click()
            page.get_by_role('link', name='Авторизоваться на Stepik').click()
            confirm = page.get_by_role('button', name='Импортировать шаг')
            confirm.wait_for()
            self.assertEqual(page.url, editor)
            self.assertEqual(page.locator('[id^="edit-block-"]').count(), 0)
            with page.expect_response(lambda r: r.url.endswith('/import-stepik/link/')) as result:
                confirm.click()
            self.assertEqual(result.value.status, 201)
            block_id = result.value.json()['block']['id']
            card = page.locator(f'#edit-block-{block_id}')
            heading = card.locator('.tiptap h2')
            heading.click()
            page.keyboard.press('End')
            page.keyboard.insert_text(' edited')
            self.save_and_reload(page, card, block_id)
            self.assertEqual(heading.inner_text(), 'Example edited')
            self.assertEqual(page.locator('[id^="edit-block-"]').count(), 1)

    def test_course_page_incomplete_and_mixed_lesson_import(self):
        from urllib.parse import parse_qs, urlencode, urlsplit
        self.enterContext(mock.patch('api.stepik_client.GET_RETRY_DELAYS', ()))
        from .stepik_client import StepikAPIError
        callback = self.live_server_url + '/api/stepik/oauth/callback/'
        unsupported = choice_fixture()
        unsupported['block']['source']['sample_size'] = 1
        replies = [
            {'token_type': 'Bearer', 'access_token': 'synthetic-token', 'expires_in': 120},
            {'lessons': [{'id': 90, 'title': 'Incomplete lesson', 'steps': [17, 12, 33]}]},
            {'step-sources': [{'id': 17, **theory_fixture()}]},
            {'step-sources': [{'id': 12, **unsupported}]},
            StepikAPIError('Stepik вернул HTTP 503.', stage='http', retryable=True),
            {'lessons': [{'id': 91, 'title': 'Mixed lesson', 'steps': [17, 12, 38]}]},
            {'step-sources': [{'id': 17, **theory_fixture()}]},
            {'step-sources': [{'id': 12, **choice_fixture(True)}]},
            {'step-sources': [{**fixture(), 'id': 38, 'lesson': 91, 'position': 3}]},
        ]
        with self.settings(STEPIK_CLIENT_ID='synthetic', STEPIK_CLIENT_SECRET='synthetic-secret',
                           STEPIK_REDIRECT_URI=callback), mock.patch('api.stepik_client.request_json', side_effect=replies), self.author_editor(course_page=True) as page:
            course_page = page.url
            def consent(route):
                state = parse_qs(urlsplit(route.request.url).query)['state'][0]
                query = urlencode({'code': 'synthetic-code', 'state': state})
                route.fulfill(status=302, headers={'location': callback + '?' + query})
            page.route('https://stepik.org/oauth2/authorize/**', consent)
            page.get_by_text('Импорт урока из Stepik', exact=True).click()
            field = page.get_by_label('Ссылка на урок Stepik')
            check = page.get_by_role('button', name='Проверить урок')
            confirm = page.get_by_role('button', name='Импортировать весь урок')
            field.fill('https://stepik.org/lesson/90')
            check.click()
            page.get_by_role('link', name='Авторизоваться на Stepik').click()
            preview = page.get_by_role('region', name='Предпросмотр урока Stepik')
            preview.get_by_text('Incomplete lesson', exact=True).wait_for()
            self.assertEqual(page.url, course_page)
            rows = preview.locator('tbody tr')
            self.assertEqual(rows.count(), 3)
            self.assertIn('выборки', rows.nth(1).inner_text())
            self.assertIn('HTTP 503', rows.nth(2).inner_text())
            summary = preview.inner_text()
            self.assertIn('Заблокированные шаги: 2, 3.', summary)
            self.assertIn('Сбой получения данных (шаги: 3)', summary)
            self.assertIn('Несовместимость (шаги: 2)', summary)
            self.assertEqual(confirm.count(), 0)
            self.assertEqual(page.locator('.lesson-row').count(), 1)

            field.fill('https://stepik.org/lesson/91/step/2')
            with page.expect_response(lambda r: r.url.endswith('/import-stepik/lesson/')) as complete:
                check.click()
            self.assertEqual(complete.value.status, 200)
            self.assertIn('preview_id', complete.value.json())
            confirm.wait_for()
            self.assertEqual(rows.locator('td:nth-child(2)').all_text_contents(), ['text', 'choice', 'code'])
            self.assertEqual(page.locator('.lesson-row').count(), 1)
            confirm.click()
            cards = page.locator('[id^="edit-block-"]')
            cards.first.wait_for()
            self.assertEqual(cards.count(), 3)
            editor = page.url
            heading = cards.first.locator('.tiptap h2')
            heading.click()
            page.keyboard.press('End')
            page.keyboard.insert_text(' edited')
            block_id = cards.first.get_attribute('id').removeprefix('edit-block-')
            self.save_and_reload(page, cards.first, block_id)
            self.assertEqual(heading.inner_text(), 'Example edited')
            self.assertEqual(page.url, editor)
            page.goto(course_page)
            page.get_by_role('link', name='Урок 2: Mixed lesson').wait_for()
            self.assertEqual(page.locator('.lesson-row').count(), 2)

    def test_partial_lesson_confirmation_cancel_retry_and_edit(self):
        from . import stepik_client
        from .stepik_import_views import create_imported_block

        replies = [{'lessons': [{'id': 42, 'title': 'Пробный урок', 'steps': [40, 13, 14, 12]}]},
                   {'step-sources': [{'id': 40, **theory_fixture()}]},
                   {'step-sources': [{'id': 13, 'block': {'name': 'string'}}]},
                   stepik_client.StepikAPIError('HTTP 503', stage='http', retryable=True),
                   {'step-sources': [{'id': 12, **choice_fixture()}]}]
        with mock.patch.object(stepik_client, 'request_json', side_effect=replies), \
                mock.patch.object(stepik_client, 'GET_RETRY_DELAYS', ()), \
                self.author_editor(course_page=True, stepik_connected=True) as page:
            course_url = page.url
            page.get_by_text('Импорт урока из Stepik', exact=True).click()
            page.get_by_label('Ссылка на урок Stepik').fill('https://stepik.org/lesson/42')
            page.get_by_role('button', name='Проверить урок').click()
            open_dialog = page.get_by_role('button', name='Импортировать совместимые шаги…')
            open_dialog.click()
            dialog = page.get_by_role('dialog', name='Частичный импорт урока «Пробный урок»')
            self.assertIn('Всего шагов: 4. К импорту: 2.', dialog.inner_text())
            self.assertIn('string', dialog.locator('li').nth(0).inner_text())
            self.assertIn('пока не поддерживается', dialog.locator('li').nth(0).inner_text())
            self.assertIn('Временный сбой', dialog.locator('li').nth(1).inner_text())
            self.assertIn('HTTP 503', dialog.locator('li').nth(1).inner_text())
            self.assertIn('«Проверить урок» позже', dialog.inner_text())
            imports = []
            def track(request):
                if request.url.endswith('/import-stepik/lesson/') and request.method == 'POST':
                    imports.append(request.post_data_json)
            page.on('request', track)
            dialog.get_by_role('button', name='Отмена').click()
            self.assertEqual(imports, [])
            self.assertEqual(page.locator('.lesson-row').count(), 1)

            confirm = dialog.get_by_role('button', name='Импортировать 2 шага')
            def fail_second(request, lesson, order, content, kind, identity):
                if order == 2:
                    raise RuntimeError('Synthetic rollback')
                return create_imported_block(request, lesson, order, content, kind, identity)
            with mock.patch('api.stepik_lesson.create_imported_block', side_effect=fail_second):
                open_dialog.click()
                with page.expect_response(lambda r: r.url.endswith('/import-stepik/lesson/')) as failed:
                    confirm.click()
                self.assertEqual(failed.value.status, 500)
            page.get_by_role('alert').wait_for()

            # The commit succeeds but its response never reaches the browser.
            def lose_confirmation(route):
                response = route.fetch()
                self.assertEqual(response.status, 201)
                route.abort()
            page.route('**/import-stepik/lesson/', lose_confirmation, times=1)
            open_dialog.click()
            confirm.click()
            page.get_by_role('alert').wait_for()
            open_dialog.click()
            with page.expect_response(lambda r: r.url.endswith('/import-stepik/lesson/')) as replay:
                confirm.click()
            self.assertEqual(replay.value.status, 200)
            self.assertEqual(len(imports), 3)
            self.assertEqual(imports, [imports[0]] * 3)
            self.assertEqual(imports[0]['skip_positions'], [2, 3])
            cards = page.locator('[id^="edit-block-"]')
            cards.first.wait_for()
            self.assertEqual(cards.count(), 2)
            heading = cards.first.locator('.tiptap h2')
            heading.click()
            page.keyboard.press('End')
            page.keyboard.insert_text(' edited')
            block_id = cards.first.get_attribute('id').removeprefix('edit-block-')
            self.save_and_reload(page, cards.first, block_id)
            self.assertEqual(heading.inner_text(), 'Example edited')
            self.assertEqual(cards.last.locator('input[placeholder="Вариант 2"]').input_value(), 'beta')
            page.get_by_text('Пропущенные шаги Stepik (2)', exact=True).click()
            for position in (2, 3):
                link = page.get_by_role('link', name=f'Шаг {position}', exact=True)
                self.assertEqual(link.get_attribute('href'), f'https://stepik.org/lesson/42/step/{position}')
            page.goto(course_url)
            page.get_by_role('link', name='Урок 2: Пробный урок').wait_for()
            self.assertEqual(page.locator('.lesson-row').count(), 2)

    def test_create_native_number(self):
        with self.author_editor() as page:
            page.get_by_role('button', name='Численная задача', exact=True).click()
            card = page.locator('[id^="edit-new-"]')
            card.locator('.tiptap').fill('Введите температуру.')
            card.get_by_label('Правильный ответ').fill('−2,5')
            card.get_by_label('Допустимая погрешность').fill('0.01')
            with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/blocks/')) as created:
                card.get_by_role('button', name='Сохранить', exact=True).click()
            self.assertEqual(created.value.status, 201)
            page.reload()
            self.assertEqual(page.get_by_label('Правильный ответ').input_value(), '−2,5')
            self.assertEqual(page.get_by_label('Допустимая погрешность').input_value(), '0.01')

    def test_local_while_lesson_number_author_and_student(self):
        from concurrent.futures import ThreadPoolExecutor
        from rest_framework_simplejwt.tokens import RefreshToken

        root = settings.BASE_DIR / 'Uchebus_Stepik_Приложение' / 'Результаты' / 'Stepik — STEP'
        files = sorted(root.glob('*/Цикл while/*.step'))
        if not files:
            self.skipTest('Private local lesson is not distributed with the repository')
        self.assertEqual(len(files), 17)
        sources = [json.loads(p.read_text(encoding='utf-8')) for p in files]
        self.assertEqual([int(p.name.split('_')[0]) for p in files], list(range(1, 18)))
        # Replay the archived author sources through the actual lesson HTTP flow.
        ids = list(range(101, 118))
        replies = [{'lessons': [{'id': 1607549, 'title': 'Цикл while', 'steps': ids}]}]
        replies.extend({'step-sources': [{**data, 'id': pk}]} for pk, data in zip(ids, sources))
        student = User.objects.create_user(username='browser-number-student', role='STUDENT')
        token = RefreshToken.for_user(student)
        with mock.patch('api.stepik_client.request_json', side_effect=replies), self.author_editor(course_page=True, stepik_connected=True) as page:
            page.route('https://**/*', lambda route: route.abort())
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(lambda: Enrollment.objects.create(student=student, course=Course.objects.get())).result()
            page.get_by_text('Импорт урока из Stepik', exact=True).click()
            page.get_by_label('Ссылка на урок Stepik').fill('https://stepik.org/lesson/1607549')
            page.get_by_role('button', name='Проверить урок').click()
            page.get_by_text('Готово шагов: 17 из 17.', exact=True).wait_for()
            with page.expect_response(lambda r: '/api/blocks/?lesson=' in r.url) as block_read, \
                    page.expect_response(lambda r: '/api/lessons/' in r.url and r.request.method == 'GET' and
                                         r.url.endswith('/')) as lesson_read, \
                    page.expect_response(lambda r: r.url.endswith('/import-stepik/lesson/')) as confirmation:
                page.get_by_role('button', name='Импортировать весь урок').click()
            self.assertEqual(confirmation.value.status, 201)
            self.assertEqual(block_read.value.status, 200)
            self.assertEqual(lesson_read.value.status, 200)
            types = [item['type'] for item in block_read.value.json()]
            self.assertEqual(len(types), 17)
            self.assertEqual(types[3], 'NUMBER', types)
            lesson_id = confirmation.value.json()['lesson']['id']
            page.wait_for_url(f'**/lesson/{lesson_id}/edit/')
            cards = page.locator('[id^="edit-block-"]')
            card = cards.nth(3)
            key = sources[3]['block']['source']['options'][0]
            self.assertEqual(card.get_by_label('Правильный ответ').input_value(), key['answer'])
            self.assertEqual(card.get_by_label('Допустимая погрешность').input_value(), '0')
            self.assertEqual(cards.count(), 17)
            card.get_by_label('Допустимая погрешность').fill('0,25')
            block_id = card.get_attribute('id').removeprefix('edit-block-')
            self.save_and_reload(page, card, block_id)
            self.assertEqual(card.get_by_label('Допустимая погрешность').input_value(), '0,25')

            pupil = page.context.browser.new_page(storage_state={'cookies': [], 'origins': [{
                'origin': self.live_server_url, 'localStorage': [
                    {'name': 'access_token', 'value': str(token.access_token)},
                    {'name': 'refresh_token', 'value': str(token)}]}]})
            pupil.route('https://**/*', lambda route: route.abort())
            pupil.goto(page.url.split('/edit/')[0] + '/')
            task = pupil.locator(f'#block-{block_id}')
            for value, verdict in [('не число', False), (key['answer'] + '.251', False), (key['answer'] + ',250', True)]:
                task.get_by_label('Численный ответ').fill(value)
                with pupil.expect_response(lambda r: r.url.endswith('/progress/submit/')) as submitted:
                    task.get_by_role('button', name='Проверить', exact=True).click()
                self.assertIs(submitted.value.json()['is_correct'], verdict)
                task.locator('.verdict--success' if verdict else '.verdict--danger').wait_for()
            pupil.reload()
            task.locator('.verdict--success').wait_for()
            pupil.close()

    def save_and_reload(self, page, card, block_id):
        with page.expect_response(lambda r: r.url.endswith(f'/blocks/{block_id}/') and
                                  r.request.method == 'PATCH') as saved:
            card.get_by_role('button', name='Сохранить', exact=True).click()
        self.assertEqual(saved.value.status, 200)
        content = saved.value.json()['content']
        page.reload()
        card.wait_for()
        return content

    def test_saved_rich_text_round_trip_and_math_rendering(self):
        from concurrent.futures import ThreadPoolExecutor

        from playwright.sync_api import expect

        inline_math = 'x^2'
        block_math = r'\frac{1}{2}'
        invalid_math = r'\frac{1}{'
        table = (
            '<table><tbody><tr><th colspan="2"><p>Key</p></th>'
            '<td rowspan="2"><p>Value</p></td></tr>'
            '<tr><td><p>First</p></td><td><p>Second</p></td></tr></tbody></table>'
        )
        html = theory_fixture()['block']['text'].replace('<h2>', '<h2 style="text-align: center">')
        html = html.replace(TABLE, table) + (
            '<h5>Details</h5><p style="text-align: right"><strong>Bold</strong> <em>Italic</em> '
            '<u>Underlined</u> <s>Struck</s> <code>value</code> '
            f'<span data-type="inline-math" data-latex="{inline_math}"></span></p>'
            '<ul><li><p>Bullet</p></li></ul><ol start="3"><li><p>Numbered</p></li></ol>'
            f'<div data-type="block-math" data-latex="{block_math}" data-align="right"></div>'
            f'<p><span data-type="inline-math" data-latex="{invalid_math}"></span></p>'
        )

        def create_text_block():
            return Block.objects.create(lesson=Lesson.objects.get(), type='TEXT', order_index=1,
                                        content={'html': html})

        with self.author_editor() as page, ThreadPoolExecutor(max_workers=1) as pool:
            block = pool.submit(create_text_block).result()
            page.reload()
            card = page.locator(f'#edit-block-{block.pk}')
            editor = card.locator('.tiptap')
            expect(editor.locator('[data-type="inline-math"] .katex')).to_be_visible()
            expect(editor.locator('[data-type="block-math"][data-align="right"] .katex-display')).to_be_visible()
            expect(editor.locator('.katex-error')).to_have_text(invalid_math)
            editor.locator('h2').click()
            page.keyboard.press('End')
            page.keyboard.insert_text(' edited')
            saved = self.save_and_reload(page, card, block.pk)

            document = BeautifulSoup(saved['html'], 'html.parser')
            expected_text = {
                'h2[style*="text-align: center"]': 'Example edited',
                'h5': 'Details',
                'pre > code': 'print(3)',
                'a[href="https://example.org/guide"]': 'Guide',
                'p[style*="text-align: right"] strong': 'Bold',
                'p > em': 'Italic',
                'p > u': 'Underlined',
                'p > s': 'Struck',
                'p > code': 'value',
                'ul > li': 'Bullet',
                'ol[start="3"] > li': 'Numbered',
                'th[colspan="2"]': 'Key',
                'td[rowspan="2"]': 'Value',
            }
            for selector, text in expected_text.items():
                with self.subTest(selector=selector):
                    element = document.select_one(selector)
                    self.assertIsNotNone(element)
                    self.assertEqual(element.get_text(), text)
                    expect(editor.locator(selector)).to_have_text(text)

            for selector, latex in [
                ('p > span[data-type="inline-math"]', inline_math),
                ('div[data-type="block-math"][data-align="right"]', block_math),
            ]:
                element = document.select_one(selector)
                self.assertIsNotNone(element)
                self.assertEqual(element['data-latex'], latex)
                self.assertFalse(element.contents)
            expect(editor.locator('.katex-error')).to_have_text(invalid_math)

            page.goto(page.url.removesuffix('edit/'))
            viewer = page.locator(f'#block-{block.pk}')
            expect(viewer.locator('[data-type="inline-math"] .katex')).to_be_visible()
            expect(viewer.locator('[data-type="block-math"][data-align="right"] .katex-display')).to_be_visible()
            expect(viewer.locator('.katex-error')).to_have_text(invalid_math)

    def test_formula_dialog_layout_accessibility_and_local_assets(self):
        from playwright.sync_api import expect

        gated_math = r'\href{https://example.org/math-link}{x} + \htmlClass{math-trust-marker}{y}'
        wide_math = r'\frac{1}{2}' + '\n  + ' + ' + '.join([r'x^{2}'] * 40)

        def assert_untrusted(output):
            expect(output.locator('.katex')).to_be_visible()
            expect(output.locator('a, .math-trust-marker')).to_have_count(0)

        def assert_wide_formula(output):
            expect(output.locator('.katex-display > .katex')).to_have_css('text-align', 'right')
            math = output.locator('math')
            expect(math).to_have_attribute('display', 'block')
            self.assertTrue(math.evaluate('element => !element.closest("[aria-hidden=true]")'))
            self.assertEqual(math.locator('annotation[encoding="application/x-tex"]').text_content(), wide_math)
            expect(output.locator('.katex-html')).to_have_attribute('aria-hidden', 'true')
            expect(output.locator('.katex-mathml')).to_have_css('position', 'absolute')
            expect(output).to_have_css('overflow-x', 'auto')
            self.assertGreater(output.evaluate('element => { element.scrollLeft = element.scrollWidth; '
                                               'return element.scrollLeft; }'), 0)

        with self.author_editor() as page:
            page.set_viewport_size({'width': 760, 'height': 900})
            page.route('https://**/*', lambda route: route.abort())
            assets = {'stylesheet': set(), 'font': set()}

            def record_assets(response):
                kind = response.request.resource_type
                if kind in assets and response.ok:
                    assets[kind].add(response.url)

            page.on('response', record_assets)
            page.reload()
            block_id, card = self.import_in_editor(page, theory_fixture(), 'TEXT')
            editor = card.locator('.tiptap')
            formula_button = card.get_by_role('button', name='∑ Формула', exact=True)
            editor.locator('h2').click()
            page.keyboard.press('End')
            formula_button.click()
            dialog = page.get_by_role('dialog', name='Новая формула')
            field = dialog.get_by_label('Формула в LaTeX')
            preview = dialog.locator('#formula-dialog-preview')
            insert = dialog.get_by_role('button', name='Вставить', exact=True)

            field.fill(r'\frac{1}{')
            expect(field).to_have_attribute('aria-invalid', 'true')
            expect(preview).to_have_attribute('aria-live', 'polite')
            expect(dialog.get_by_role('alert')).to_be_visible()
            expect(insert).to_be_disabled()

            field.fill(gated_math)
            assert_untrusted(preview)
            insert.click()
            assert_untrusted(editor.locator('[data-type="inline-math"]'))

            formula_button.click()
            field.fill(r'\sqrt{x^2}')
            for label, align in [('слева', 'left'), ('по центру', 'center'), ('справа', 'right')]:
                dialog.get_by_role('radio', name=f'Отдельной строкой, {label}').check()
                expect(preview.locator('.katex-display > .katex')).to_have_css('text-align', align)
            page.evaluate('document.fonts.ready')
            self.assertLessEqual(preview.evaluate('element => element.scrollWidth - element.clientWidth'), 1)

            field.fill(wide_math)
            assert_wide_formula(preview)
            insert.click()
            saved = self.save_and_reload(page, card, block_id)
            document = BeautifulSoup(saved['html'], 'html.parser')
            self.assertEqual(document.select_one('[data-type="inline-math"]')['data-latex'], gated_math)
            self.assertEqual(document.select_one('[data-type="block-math"][data-align="right"]')['data-latex'],
                             wide_math)
            assert_wide_formula(editor.locator('[data-type="block-math"][data-align="right"]'))
            assert_untrusted(editor.locator('[data-type="inline-math"]'))

            page.goto(page.url.removesuffix('edit/'))
            viewer = page.locator(f'#block-{block_id}')
            assert_wide_formula(viewer.locator('[data-type="block-math"][data-align="right"]'))
            assert_untrusted(viewer.locator('[data-type="inline-math"]'))
            self.assertTrue(page.evaluate('document.fonts.ready.then(fonts => [...fonts].some('
                                          'font => font.family.startsWith("KaTeX_") && font.status === "loaded"))'))
            prefix = f'{self.live_server_url}/static/assets/'
            self.assertTrue(any(url.startswith(prefix) and url.endswith('.css') for url in assets['stylesheet']))
            self.assertTrue(any(url.startswith(prefix + 'KaTeX_') for url in assets['font']))

    def test_private_image_lifecycle_with_external_host_unavailable(self):
        from concurrent.futures import ThreadPoolExecutor
        from zipfile import ZipFile
        import tempfile

        from PIL import Image
        from rest_framework_simplejwt.tokens import RefreshToken

        from .course_export.build import build
        from .test_stepik_downloader import normalize_fixture_png

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source, png = root / 'source.jpg', root / 'image.png'
            Image.new('RGB', (8, 8), 'blue').save(source)
            result = {**normalize_fixture_png(source, png), 'path': str(png), 'downloaded_bytes': source.stat().st_size}

            @contextmanager
            def download(url, **kwargs):
                self.assertEqual(url, 'https://ucarecdn.stepik.net/synthetic')
                yield result

            with self.settings(STEPIK_IMAGE_ROOT=root / 'private'), self.author_editor() as page, \
                    mock.patch('api.stepik_media.localization.download_image', side_effect=download) as downloads, \
                    mock.patch('api.quiz_sampling.ticket_indices', return_value=[0, 1]):
                page.route('https://**/*', lambda route: route.abort())
                data = theory_fixture()
                image = '<img src="https://ucarecdn.stepik.net/synthetic" alt="Private fixture">'
                data['block']['text'] += image
                block_id, card = self.import_in_editor(page, data, 'TEXT')
                private_src = f'/api/blocks/{block_id}/stepik-images/{result["sha256"]}.png'
                selector = f'#edit-block-{block_id} .tiptap img[alt="Private fixture"]'
                rendered = '(selector) => { const image = document.querySelector(selector); return image?.src.startsWith("blob:") && image.naturalWidth === 8; }'
                page.wait_for_function(rendered, arg=selector)
                card.locator('.tiptap h2').click()
                page.keyboard.press('End')
                page.keyboard.insert_text(' edited')
                saved = self.save_and_reload(page, card, block_id)
                self.assertIn(private_src, saved['html'])
                self.assertNotIn('blob:', saved['html'])
                page.wait_for_function(rendered, arg=selector)

                quiz = choice_fixture(multiple=True)
                quiz['block']['source']['sample_size'] = 2
                quiz['block']['source']['options'][0]['text'] = image
                quiz_id, _ = self.import_in_editor(page, quiz, 'QUIZ')
                page.wait_for_function(rendered, arg=f'#edit-block-{quiz_id} img[alt="Private fixture"]')
                origin_down = AssertionError('The localized asset must not need another download')
                downloads.side_effect = origin_down
                headers = {'Authorization': 'Bearer ' + page.evaluate("localStorage.getItem('access_token')")}
                block_api = f'{self.live_server_url}/api/blocks/{block_id}/'
                duplicate = page.request.post(block_api + 'duplicate/', headers=headers)
                self.assertEqual(duplicate.status, 201, duplicate.text())
                duplicate_id = duplicate.json()['id']
                duplicate_src = private_src.replace(block_id, duplicate_id)
                self.assertIn(duplicate_src, duplicate.json()['content']['html'])
                self.assertEqual(page.request.delete(block_api, headers=headers).status, 204)
                self.assertEqual(page.request.get(self.live_server_url + private_src, headers=headers).status, 404)
                self.assertEqual(len(list((root / 'private').rglob('*.png'))), 1)

                def enroll_student():
                    student = User.objects.create_user(username='private-image-learner')
                    Enrollment.objects.create(student=student, course=Course.objects.get())
                    return RefreshToken.for_user(student)

                with ThreadPoolExecutor(max_workers=1) as pool:
                    token = pool.submit(enroll_student).result()
                pupil = page.context.browser.new_page(storage_state={'cookies': [], 'origins': [{
                    'origin': self.live_server_url, 'localStorage': [
                        {'name': 'access_token', 'value': str(token.access_token)},
                        {'name': 'refresh_token', 'value': str(token)}]}]})
                pupil.route('https://**/*', lambda route: route.abort())
                with pupil.expect_response(lambda r: f'/blocks/{quiz_id}/stepik-images/' in r.url
                                           and r.status == 200) as loaded:
                    pupil.goto(page.url.removesuffix('edit/'))
                    pupil.wait_for_function(rendered, arg=f'#block-{quiz_id} .quiz-options img')
                self.assertTrue(loaded.value.request.header_value('x-quiz-sample'))
                task = pupil.locator(f'#block-{quiz_id}')
                for option in task.locator('.quiz-option').all():
                    option.click()
                with pupil.expect_response(lambda r: r.url.endswith('/progress/submit/')) as graded:
                    task.get_by_role('button', name='Проверить ответ', exact=True).click()
                self.assertTrue(graded.value.json()['is_correct'])
                pupil.reload()
                task.locator('.verdict--success').wait_for()
                pupil.wait_for_function(rendered, arg=f'#block-{quiz_id} .quiz-options img')
                pupil.wait_for_function(rendered, arg=f'#block-{duplicate_id} img[alt="Private fixture"]')
                pupil.close()

                def export_artifacts():
                    course = Course.objects.get()
                    for fmt in ('mhtml', 'zip'):
                        with (root / f'course.{fmt}').open('wb') as stream:
                            build(course.pk, course.author_id, fmt, False, stream)

                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(export_artifacts).result()
                with ZipFile(root / 'course.zip') as archive:
                    assets = json.loads(archive.read('course.json'))['assets']
                    self.assertEqual(archive.read(assets[duplicate_src]), png.read_bytes())
                    self.assertNotIn(private_src, assets)
                offline = page.context.browser.new_page(offline=True)
                offline.goto((root / 'course.mhtml').as_uri())
                archived_image = offline.frame_locator('iframe').get_by_alt_text('Private fixture').first
                self.assertEqual(archived_image.evaluate('img => img.naturalWidth'), 8)
                offline.close()
                self.assertEqual(downloads.call_count, 2)

    def test_formatted_fill_author_and_learner(self):
        from concurrent.futures import ThreadPoolExecutor
        from rest_framework_simplejwt.tokens import RefreshToken

        data = formatted_fill_fixture()
        components = data['block']['source']['components']
        expected_html = ''.join(c['text'] if c['type'] == 'text' else '<samp></samp>' for c in components)
        answers = [c['options'][0]['text'] for c in components if c['type'] == 'input']
        # Compare text, element nesting, image attributes and gap positions with
        # the source in the same HTML parser used by the browser.
        check_tree = """(root, html) => {
            const expected = document.createElement('template');
            expected.innerHTML = html;
            function tree(node) {
                if (node.nodeType === 3) return node.textContent;
                if (node.matches('samp, input, [title="Принимаемые ответы"]')) return ['gap'];
                return [node.localName, Object.fromEntries(Array.from(node.attributes,
                    a => [a.name, a.value]).sort()), Array.from(node.childNodes, tree)];
            }
            return JSON.stringify(Array.from(root.childNodes, tree)) ===
                   JSON.stringify(Array.from(expected.content.childNodes, tree));
        }"""
        student = User.objects.create_user(username='browser-fill-student', role='STUDENT')
        refresh = RefreshToken.for_user(student)
        tokens = [{'name': 'access_token', 'value': str(refresh.access_token)},
                  {'name': 'refresh_token', 'value': str(refresh)}]
        with self.author_editor() as page:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(lambda: Enrollment.objects.create(course=Course.objects.get(), student=student)).result()
            block_id, card = self.import_in_editor(page, data, 'FILL')
            preview = card.locator('.fill-template--rich')
            self.assertTrue(preview.evaluate(check_tree, expected_html))
            field = card.get_by_label('Шаблон с пропусками', exact=True)
            edit = '<em>Edited</em> '
            template = edit + field.input_value()
            field.fill(template)
            saved = self.save_and_reload(page, card, block_id)
            self.assertEqual(saved['template'], template)
            self.assertEqual(field.input_value(), template)
            self.assertTrue(preview.evaluate(check_tree, edit + expected_html))
            pupil = page.context.browser.new_page(storage_state={'cookies': [], 'origins': [
                {'origin': self.live_server_url, 'localStorage': tokens}]})
            pupil.goto(page.url.split('/edit/')[0] + '/')
            block = pupil.locator(f'#block-{block_id}')
            layout = block.locator('.fill-template--rich')
            self.assertTrue(layout.evaluate(check_tree, edit + expected_html))
            inputs = layout.locator('input')
            self.assertEqual(inputs.count(), len(answers))
            self.assertTrue(inputs.evaluate_all('(xs) => xs.every(x => x.getBoundingClientRect().width > 0)'))
            self.assertTrue(layout.locator('img').evaluate_all(
                'async xs => { await Promise.all(xs.map(x => x.decode())); '
                'return xs.every(x => x.naturalWidth > 0 && x.getBoundingClientRect().height > 0) }'))
            for i, answer in enumerate(answers):
                inputs.nth(i).fill(answer if i else 'synthetic-wrong')
            for correct in (False, True):
                if correct:
                    inputs.first.fill(answers[0])
                with pupil.expect_response(lambda r: r.url.endswith('/progress/submit/')) as result:
                    block.get_by_role('button', name='Проверить', exact=True).click()
                verdict = result.value.json()
                self.assertIs(verdict['is_correct'], correct)
                self.assertEqual(verdict['feedback']['blanks_correct'], [correct] + [True] * (len(answers) - 1))
                block.locator('.verdict--success' if correct else '.verdict--danger').wait_for()
                self.assertEqual(block.locator('.fill-blank--wrong').count(), 0 if correct else 1)
            pupil.close()

    def test_dropdown_and_sampled_quiz_author_and_student(self):
        from concurrent.futures import ThreadPoolExecutor
        from rest_framework_simplejwt.tokens import RefreshToken

        data = formatted_fill_fixture()
        menus = [c for c in data['block']['source']['components'] if c['type'] == 'input']
        for component in menus:
            component['type'] = 'select'
            component['options'].append({'text': 'incorrect', 'is_correct': False})
        quiz_data = choice_fixture(True)
        quiz_data['block']['source'].update(sample_size=2, preserve_order=True)
        student = User.objects.create_user(username='browser-sampling-student', role='STUDENT')
        token = RefreshToken.for_user(student)
        with self.author_editor() as page:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(lambda: Enrollment.objects.create(course=Course.objects.get(), student=student)).result()
            fill_id, card = self.import_in_editor(page, data, 'FILL')
            first_menu = card.get_by_label('Список для пропуска 1', exact=True)
            first_menu.fill(first_menu.input_value().replace('incorrect', 'other'))
            saved = self.save_and_reload(page, card, fill_id)
            self.assertEqual(saved['blank_options'][0][-1], 'other')
            self.assertIn('other', first_menu.input_value())
            quiz_id, card = self.import_in_editor(page, quiz_data, 'QUIZ')
            self.assertEqual(card.get_by_role('spinbutton').input_value(), '2')
            card.locator('input[placeholder="Вариант 2"]').fill('beta edited')
            saved = self.save_and_reload(page, card, quiz_id)
            self.assertEqual(saved['options'][1], 'beta edited')
            self.assertEqual(saved['sample_size'], 2)
            pupil = page.context.browser.new_page(storage_state={'cookies': [], 'origins': [{
                'origin': self.live_server_url, 'localStorage': [
                    {'name': 'access_token', 'value': str(token.access_token)},
                    {'name': 'refresh_token', 'value': str(token)}]}]})
            pupil.goto(page.url.split('/edit/')[0] + '/')
            fill = pupil.locator(f'#block-{fill_id}')
            boxes = fill.locator('select')
            boxes.first.select_option('other')
            boxes.last.select_option(menus[1]['options'][0]['text'])
            fill.get_by_role('button', name='Проверить', exact=True).click()
            fill.locator('.fill-blank--wrong').wait_for()
            boxes.first.select_option(menus[0]['options'][0]['text'])
            fill.get_by_role('button', name='Проверить', exact=True).click()
            fill.locator('.verdict--success').wait_for()
            quiz = pupil.locator(f'#block-{quiz_id}')
            options = quiz.locator('button.quiz-option')
            options.first.wait_for()
            labels = options.all_text_contents()
            self.assertEqual(len(labels), 2)
            pupil.reload()
            options.first.wait_for()
            self.assertEqual(labels, options.all_text_contents())
            options.nth(labels.index('gamma') if 'gamma' in labels else 0).click()
            quiz.get_by_role('button', name='Проверить ответ').click()
            quiz.locator('.verdict--danger').wait_for()
            pupil.reload()
            quiz.locator('.verdict--danger').wait_for()
            self.assertEqual(labels, options.all_text_contents())
            quiz.get_by_role('button', name='Попробовать снова').click()
            quiz.get_by_role('button', name='Проверить ответ').wait_for()
            labels = options.all_text_contents()
            for i, label in enumerate(labels):
                if label != 'gamma':
                    options.nth(i).click()
            quiz.get_by_role('button', name='Проверить ответ').click()
            quiz.locator('.verdict--success').wait_for()
            pupil.reload()
            quiz.locator('.verdict--success').wait_for()
            self.assertEqual(labels, options.all_text_contents())
            pupil.close()

    def test_legacy_fill_still_edits_and_displays_literal_text(self):
        data = structured_fixture('fill-blanks')
        data['block']['source']['components'][0]['text'] = '&lt;em&gt;literal&lt;/em&gt;<br>'
        with self.author_editor() as page:
            block_id, card = self.import_in_editor(page, data, 'FILL')
            field = card.get_by_label('Шаблон с пропусками', exact=True)
            template = '<em>edited</em>\n{{SecretOne|PrivateAlt}}'
            field.fill(template)
            saved = self.save_and_reload(page, card, block_id)
            self.assertNotIn('template_format', saved)
            self.assertEqual(field.input_value(), template)
            page.goto(page.url.split('/edit/')[0] + '/')
            layout = page.locator(f'#block-{block_id} .fill-template')
            self.assertEqual(layout.inner_text().strip(), '<em>edited</em>')
            self.assertEqual(layout.locator('em').count(), 0)
            self.assertEqual(layout.locator('input').count(), 1)

    def test_headings_only_starters_round_trip_in_editor(self):
        with self.author_editor() as page:
            for starter in ('', '# put your python code here'):
                block_id, card = self.import_in_editor(page, headings_only_fixture(starter), 'CODE')
                editor = card.get_by_text('Стартовый код', exact=True).locator('..').locator('.cm-content')
                self.assertEqual(editor.locator('.cm-line').first.text_content(), starter)
                card.get_by_role('checkbox').first.click()
                content = self.save_and_reload(page, card, block_id)
                self.assertEqual(content['starter_code'], starter)
                self.assertEqual(editor.locator('.cm-line').all_text_contents(), [starter])
                if starter == '':
                    editor.click()
                    page.keyboard.insert_text('print(42)')
                    content = self.save_and_reload(page, card, block_id)
                    self.assertEqual(content['starter_code'], 'print(42)')
                    self.assertEqual(editor.locator('.cm-line').all_text_contents(), ['print(42)'])

    def test_mixed_lesson_upload_edit_save_reload(self):
        with self.author_editor() as page:
            tid, theory = self.import_in_editor(page, theory_fixture(), 'TEXT')
            heading = theory.locator('.tiptap h2')
            heading.click()
            page.keyboard.press('End')
            page.keyboard.insert_text(' edited')
            self.save_and_reload(page, theory, tid)

            qid, quiz = self.import_in_editor(page, choice_fixture(multiple=True), 'QUIZ')
            quiz.get_by_placeholder('Вариант 3', exact=True).fill('delta')
            content = self.save_and_reload(page, quiz, qid)
            self.assertEqual(content['correct_answers'], [0, 1])
            self.assertTrue(content['shuffle_options'])

            cid, code = self.import_in_editor(page, headings_only_fixture(), 'CODE')
            starter = code.get_by_text('Стартовый код', exact=True).locator('..').locator('.cm-content')
            starter.click()
            page.keyboard.insert_text('print(42)')
            content = self.save_and_reload(page, code, cid)
            self.assertEqual(content['tests'], convert_step_source(headings_only_fixture())[0]['tests'])

            self.assertEqual(page.locator('[id^="edit-block-"]').evaluate_all('(cards) => cards.map(c => c.id)'),
                             [f'edit-block-{i}' for i in (tid, qid, cid)])
            self.assertEqual(heading.inner_text(), 'Example edited')
            self.assertEqual(theory.locator('.tiptap pre code').inner_text(), 'print(3)')
            self.assertEqual(theory.locator('.tiptap a').get_attribute('href'), 'https://example.org/guide')
            self.assertEqual(theory.locator('.tiptap img').get_attribute('src'), '/static/public/img/icon-192.png')
            self.assertEqual(theory.locator('.tiptap th').inner_text(), 'Key')
            self.assertEqual(theory.locator('.tiptap td strong').inner_text(), 'Value')
            self.assertEqual(quiz.locator('.tiptap').first.inner_text(), 'Choose letters')
            self.assertEqual(quiz.get_by_placeholder('Вариант 1', exact=True).input_value(), '<code>alpha</code>')
            self.assertEqual(quiz.get_by_placeholder('Вариант 2', exact=True).input_value(), 'beta')
            self.assertEqual(quiz.get_by_placeholder('Вариант 3', exact=True).input_value(), 'delta')
            self.assertEqual(starter.locator('.cm-line').all_text_contents(), ['print(42)'])


class StepikUploadSetup:
    @classmethod
    def setUpTestData(cls):
        cls.author = User.objects.create_user(username='import-author', role='AUTHOR')
        cls.other = User.objects.create_user(username='other-author', role='AUTHOR')
        cls.student = User.objects.create_user(username='import-student', role='STUDENT')
        cls.course = Course.objects.create(title='Synthetic import', author=cls.author)
        cls.lesson = Lesson.objects.create(title='Synthetic lesson', course=cls.course, order_index=1)
        cls.existing = Block.objects.create(lesson=cls.lesson, type='TEXT', order_index=7, content={'html': '<p>Keep me</p>'})
        Enrollment.objects.create(course=cls.course, student=cls.student)

    def setUp(self):
        cache.clear()
        self.client.force_authenticate(self.author)
        self.url = f'/api/lessons/{self.lesson.pk}/import-stepik/'

    def upload(self, data=None, mode='import', raw=None, name='exercise.step'):
        if raw is None:
            raw = json.dumps(data if data is not None else fixture()).encode()
        return self.client.post(self.url, {'file': SimpleUploadedFile(name, raw), 'mode': mode}, format='multipart')

    def assert_untouched(self):
        self.assertEqual(list(Block.objects.filter(lesson=self.lesson).values_list('id', 'order_index', 'content')),
                         [(self.existing.pk, 7, {'html': '<p>Keep me</p>'})])
        self.assertFalse(CourseEdit.objects.exists())


class StepikUploadTests(StepikUploadSetup, APITestCase):
    def test_structured_rejections_are_atomic(self):
        cases = [
            ('matching', ('text',), '<p><br></p>', 'условие'),
            ('matching', ('source', 'preserve_firsts_order'), 1, 'preserve_firsts_order'),
            ('sorting', ('source', 'options', 0, 'text'), '<em style="color:red">A</em>', 'Оформление'),
            ('fill-blanks', ('source', 'components', 1, 'type'), 'unsupported', 'Неизвестный'),
            ('fill-blanks', ('source', 'components', 0, 'text'), '<code title="x">A</code>', 'атрибуты <code>'),
            ('fill-blanks', ('source', 'is_detailed_feedback'), False, 'детализация'),
            ('fill-blanks', ('source', 'is_partially_correct'), True, 'Частичное'),
            ('fill-blanks', ('source', 'components', 1, 'options', 0, 'text'), 'x|y', 'шаблоне'),
            ('fill-blanks', ('source', 'components', 0, 'text'), 'extra {{gap}}', 'разделить'),
            ('table', ('source', 'description'), 'caption', 'описание'),
            ('table', ('source', 'options', 'sample_size'), 1, 'Выборка'),
            ('table', ('source', 'columns', 0, 'name'), '<code>N</code>', 'без HTML'),
            ('table', ('source', 'rows', 0, 'columns'), [{'choice': True}], 'Длина'),
            ('table', ('source', 'rows', 0, 'columns', 1, 'choice'), True, 'Ключ строки'),
        ]
        for kind, path, value, reason in cases:
            data = structured_fixture(kind)
            node = data['block']
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = value
            for mode in ('preview', 'import'):
                with self.subTest(kind=kind, path=path, mode=mode):
                    response = self.upload(data, mode)
                    self.assertEqual(response.status_code, 400)
                    self.assertIn(reason, str(response.data['detail']))
                    self.assert_untouched()

    def test_structured_imports_through_native_student_endpoints(self):
        for kind, native in [('matching', 'MATCH'), ('sorting', 'SORT'), ('fill-blanks', 'FILL'), ('table', 'TABLE')]:
            with self.subTest(kind=kind):
                self.client.force_authenticate(self.author)
                data = structured_fixture(kind)
                report = self.upload(data, 'preview').data['report']
                self.assertEqual(report['type'], native)
                response = self.upload(data)
                self.assertEqual(response.status_code, 201, response.data)
                block = response.data['block']
                content = block['content']
                self.client.force_authenticate(self.student)
                public = self.client.get(f"/api/blocks/{block['id']}/").data['content']
                if native == 'MATCH':
                    left = [row['left']['id'] for row in content['pairs']]
                    right = [row['right']['id'] for row in content['pairs']]
                    self.assertFalse(set(left) & set(right))
                    self.assertNotIn('pairs', public)
                    self.assertEqual([i['id'] for i in public['left']], left)
                    self.assertEqual([i['id'] for i in public['right']], sorted(right))
                    good = {'left_order': left, 'right_order': right}
                    bad = {**good, 'right_order': right[::-1]}
                elif native == 'SORT':
                    order = [i['id'] for i in content['items']]
                    self.assertEqual([i['text'] for i in content['items']], ['<code>A</code>', 'B'])
                    self.assertEqual([i['id'] for i in public['items']], sorted(order))
                    fresh = convert_step_source(data)[0]['items']
                    self.assertFalse(set(order) & {i['id'] for i in fresh})
                    good, bad = {'order': order}, {'order': order[::-1]}
                elif native == 'FILL':
                    self.assertEqual(content['template'], 'Enter <x>\n{{SecretOne|PrivateAlt}}')
                    self.assertEqual(public['template'], 'Enter <x>\n{{}}')
                    good, bad = {'blanks': ['privatealt']}, {'blanks': ['wrong']}
                else:
                    self.assertNotIn('correct_cells', public)
                    self.assertFalse(public['shuffle_columns'])
                    self.assertTrue(public['shuffle_rows'])
                    good = {'selected': content['correct_cells']}
                    bad = {'selected': {r['id']: [content['columns'][0]['id']] for r in content['rows']}}
                for answer, verdict in [(bad, False), (good, True)]:
                    res = self.client.post('/api/progress/submit/', {'block': block['id'], 'answer': answer}, format='json')
                    self.assertEqual(res.status_code, 200, res.data)
                    self.assertIs(res.data['is_correct'], verdict)

    def test_formatted_fill_edit_redaction_and_grading(self):
        data = formatted_fill_fixture()
        preview = self.upload(data, 'preview')
        self.assertEqual(preview.status_code, 200)
        self.assertTrue(preview.data['report']['warnings'])
        self.assert_untouched()
        block = self.upload(data).data['block']
        url = f"/api/blocks/{block['id']}/"
        content = block['content']
        self.assertEqual(content['template_format'], 'html')
        self.assertIn('<code>value = {{SecretOne|PrivateAlt}}</code>', content['template'])
        self.assertIn('<strong>{{<PrivateTwo>}}</strong>', content['template'])
        content['template'] = content['template'].replace('Set ', 'Updated ')
        response = self.client.patch(url, {'content': content}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.client.get(url).data['content'], content)

        for invalid in ('<img alt="{{leak}}" src="/media/test.png">', '<!--{{leak}}-->',
                        '<p onclick="bad()">{{leak}}</p>', '<img src="https://[">{{key}}', '<p>{{first{{second}}</p>'):
            with self.subTest(invalid=invalid):
                res = self.client.patch(url, {'content': {**content, 'template': invalid}}, format='json')
                self.assertEqual(res.status_code, 400)
                self.assertEqual(self.client.get(url).data['content'], content)

        self.client.force_authenticate(self.student)
        public = self.client.get(url).data['content']
        for secret in ('SecretOne', 'PrivateAlt', 'PrivateTwo'):
            self.assertNotIn(secret, str(public))
        self.assertIn('<code>value = {{}}</code>', public['template'])
        self.assertIn('<strong>{{}}</strong>', public['template'])
        self.assertEqual(public['template_format'], 'html')
        for first, verdict in [('privatealt', False), ('PrivateAlt', True)]:
            response = self.client.post('/api/progress/submit/', {
                'block': block['id'], 'answer': {'blanks': [first, '<PrivateTwo>']}}, format='json')
            self.assertEqual(response.status_code, 200)
            self.assertIs(response.data['is_correct'], verdict)
            self.assertEqual(response.data['feedback']['blanks_correct'], [verdict, True])
            self.assertNotIn('SecretOne', str(response.data))

    def test_choice_rejections_explain_reason_and_are_atomic(self):
        cases = [
            ({'options': [{'text': 'A'}, {'text': 'B'}], 'sample_size': 2}, 'is_correct'),
            ({'options': [], 'sample_size': 0}, 'ключом'),
            ({'is_always_correct': True}, 'любой ответ'),
            ({'sample_size': 2}, 'выборки'),
            ({'is_options_feedback': True}, 'обратная связь'),
            ({'partial_credit': True}, 'оценивания'),
            ({'is_multiple_choice': True}, 'режим выбора'),
        ]
        for changes, reason in cases:
            data = choice_fixture()
            data['block']['source'].update(changes)
            for mode in ('preview', 'import'):
                with self.subTest(changes=changes, mode=mode):
                    response = self.upload(data, mode)
                    self.assertEqual(response.status_code, 400)
                    self.assertIn(reason, str(response.data['detail']))
                    self.assert_untouched()

    def test_student_grades_imported_quizzes_without_receiving_key(self):
        for multiple in (False, True):
            with self.subTest(multiple=multiple):
                self.client.force_authenticate(self.author)
                data = choice_fixture(multiple)
                preview = self.upload(data, 'preview')
                self.assertEqual(preview.status_code, 200)
                self.assertNotIn('local_limits', preview.data['report'])
                response = self.upload(data)
                self.assertEqual(response.status_code, 201, response.data)
                block = response.data['block']
                content = block['content']
                self.assertEqual(content['question'], data['block']['text'])
                self.assertEqual(content['options'], ['<code>alpha</code>', 'beta', 'gamma'])
                self.assertIs(content['multiple_answers'], multiple)
                self.assertIs(content['shuffle_options'], multiple)
                if multiple:
                    self.assertEqual(content['correct_answers'], [0, 1])
                else:
                    self.assertEqual(content['correct_answer'], 1)
                self.client.force_authenticate(self.student)
                block_id = block['id']
                for url in (f'/api/blocks/{block_id}/', f'/api/blocks/?lesson={self.lesson.pk}',
                            f'/api/lessons/{self.lesson.pk}/'):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn(b'"correct_answer', response.content)
                attempts = [([2], False), ([0], False), ([0, 1, 2], False), ([1, 0], True)] if multiple else [
                    (0, False), (1, True)]
                for selected, verdict in attempts:
                    response = self.client.post('/api/progress/submit/', {
                        'block': block_id, 'answer': {'selected': selected},
                    }, format='json')
                    self.assertEqual(response.status_code, 200, response.data)
                    self.assertIs(response.data['is_correct'], verdict)
                    self.assertNotIn(b'"correct_answer', response.content)
                progress = self.client.get(f'/api/progress/course/{self.course.pk}/')
                self.assertEqual(progress.status_code, 200)
                self.assertNotIn(b'"correct_answer', progress.content)

    def test_preview_create_edit_and_limits(self):
        response = self.upload(mode='preview')
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_untouched()
        self.assertEqual(response.data['report']['local_limits'], {'time': 5, 'memory': 256})
        for secret in SECRETS:
            self.assertNotIn(secret, response.content.decode())
        response = self.upload()
        self.assertEqual(response.status_code, 201, response.data)
        block = response.data['block']
        self.assertEqual(block['order_index'], 8)
        self.assertEqual(block['lesson'], self.lesson.pk)
        self.assertEqual(CourseEdit.objects.count(), 1)
        new_content = {**block['content'], 'starter_code': 'def double(n):\n    return 2 * n'}
        edited = self.client.patch(f"/api/blocks/{block['id']}/", {'content': new_content}, format='json')
        self.assertEqual(edited.status_code, 200, edited.data)
        self.assertEqual(self.client.get(f"/api/blocks/{block['id']}/").data['content'], new_content)
        self.course.refresh_from_db()
        self.assertFalse(self.course.is_published)

    def test_access_and_published_course(self):
        for user, status in [(None, 401), (self.student, 403), (self.other, 404)]:
            self.client.force_authenticate(user)
            for mode in ('preview', 'import'):
                self.assertEqual(self.upload(mode=mode).status_code, status)
                self.assert_untouched()
        self.client.force_authenticate(self.author)
        self.assertTrue(self.client.get(f'/api/lessons/{self.lesson.pk}/').data['can_import_stepik'])
        self.course.is_published = True
        self.course.save()
        self.assertFalse(self.client.get(f'/api/lessons/{self.lesson.pk}/').data['can_import_stepik'])
        for mode in ('preview', 'import'):
            self.assertEqual(self.upload(mode=mode).status_code, 400)
        self.assert_untouched()

    def test_publish_between_preview_and_import_is_rejected(self):
        self.assertEqual(self.upload(mode='preview').status_code, 200)
        Course.objects.filter(pk=self.course.pk).update(is_published=True)
        self.assertEqual(self.upload().status_code, 400)
        self.assert_untouched()

    def test_invalid_inputs_leave_lesson_untouched(self):
        changes = [
            ('source', 'code', 'def check(reply, clue):\n    return True'),
            ('source', 'samples_count', 3), ('source', 'samples_count', True),
            ('options', 'samples', [['different', 'value']]), ('options', 'samples', None),
            ('source', 'test_cases', []), ('source', 'test_cases', [['one']]),
            ('source', 'test_archive', ['archive']), ('source', 'are_all_tests_scored', True),
            ('source', 'templates_data', '::python3.12\n::header\nif True:\n::code\npass'),
            ('source', 'templates_data', '::python3.10\n::code\npass'),
            ('options', 'code_templates', {'python3.12': 'different'}),
            ('options', 'limits', {}),
            ('options', 'limits', {'python3.12': {'time': 10 ** 400, 'memory': 256}}),
        ]
        for section, key, value in changes:
            with self.subTest(section=section, key=key, value=value):
                data = fixture()
                data['block'][section][key] = value
                response = self.upload(data)
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn('detail', response.data)
                self.assert_untouched()
        for raw in (b'not json', b'\xff', b'{"block":{},"block":{}}', b'[' * 2000, b'x' * (MAX_UPLOAD_BYTES + 1)):
            self.assertEqual(self.upload(raw=raw).status_code, 400)
            self.assert_untouched()
        for text in ('<script>alert(1)</script>', '<img src="x" onerror="alert(1)">', '<a href="javascript:alert(1)">x</a>'):
            data = fixture()
            data['block']['text'] = text
            self.assertEqual(self.upload(data).status_code, 400)
            self.assert_untouched()
        self.assertEqual(self.upload(name='course.zip').status_code, 400)
        self.assertEqual(self.client.post(self.url, {}, format='multipart').status_code, 400)
        self.assert_untouched()

    def test_failure_in_history_rolls_back_creation(self):
        with mock.patch('api.stepik_import_views.record_edit', side_effect=RuntimeError('test failure')):
            with self.assertRaises(RuntimeError):
                self.upload()
        self.assert_untouched()

    def test_student_cannot_read_import_secrets_or_history(self):
        data = fixture()
        data['raw_secret'] = 'DO-NOT-COPY-RAW-SOURCE'
        response = self.upload(data)
        block_id = response.data['block']['id']
        self.client.force_authenticate(self.student)
        for url in (f'/api/blocks/{block_id}/', f'/api/blocks/?lesson={self.lesson.pk}',
                    f'/api/lessons/{self.lesson.pk}/', f'/api/courses/{self.course.pk}/'):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            for secret in (*SECRETS, 'DO-NOT-COPY-RAW-SOURCE', 'templates_data', 'def generate'):
                self.assertNotIn(secret, response.content.decode())
        content = self.client.get(f'/api/blocks/{block_id}/').data['content']
        self.assertEqual(content['hidden_test_count'], 1)
        self.assertEqual(len(content['tests']), 1)
        self.assertNotIn('header', content)
        self.assertNotIn('footer', content)
        self.assertIn(self.client.get(f'/api/courses/{self.course.pk}/history/').status_code, (403, 404))
        self.assertEqual(self.client.post(f'/api/courses/{self.course.pk}/exports/',
                                         {'format': 'zip', 'author_materials': True}, format='json').status_code, 404)


class StepikGradingTests(LiveRunnerMixin, StepikUploadSetup, APITestCase):
    def test_link_and_file_python_grading_parity(self):
        data = fixture()
        endpoint = self.url + 'link/'
        cache.set(f'stepik:access:{self.author.pk}', 'synthetic-token')
        with mock.patch('api.stepik_client.request_json', return_value={'step-sources': [{**data, 'id': 91}]}):
            preview = self.client.post(endpoint, {'mode': 'preview', 'url': 'https://stepik.org/step/91'}, format='json')
        self.assert_untouched()
        linked = self.client.post(endpoint, {'mode': 'import', 'preview_id': preview.data['preview_id']}, format='json')
        uploaded = self.upload(data)
        self.assertEqual(linked.status_code, 201)
        self.assertEqual(linked.data['block']['content'], uploaded.data['block']['content'])
        self.client.force_authenticate(self.student)
        for block in (linked.data['block'], uploaded.data['block']):
            for result, expected in [('6', 'wrong_answer'), ('n * 2', 'success')]:
                response = self.client.post('/api/run-tests/', {'block_id': block['id'], 'version': 'Python 3.12',
                    'code': f'def double(n):\n    return {result}'}, format='json')
                self.assertEqual(response.data['status'], expected)
                for secret in SECRETS:
                    self.assertNotIn(secret, response.content.decode())

    def test_imported_exercise_against_real_python312(self):
        response = self.upload()
        self.assertEqual(response.status_code, 201, response.data)
        block_id = response.data['block']['id']
        self.client.force_authenticate(self.student)
        for code, expected_status, passed in [
            ('def double(n):\n    return 6', 'wrong_answer', 1),
            ('def double(n):\n    return n * 2', 'success', 2),
            ('def double(n):\n    if n != 3: raise ValueError(str(n))\n    return 6', 'error', 1),
        ]:
            response = self.client.post('/api/run-tests/', {'block_id': block_id, 'code': code,
                'version': 'Python 3.12', 'tests': [], 'header': '', 'footer': ''}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['status'], expected_status, response.data)
            self.assertEqual(response.data['passed'], passed)
            self.assertEqual(response.data['is_correct'], expected_status == 'success')
            for secret in SECRETS:
                self.assertNotIn(secret, response.content.decode())
            if expected_status != 'success':
                self.assertTrue(response.data['hidden'])
                for key in ('input', 'expected', 'actual', 'stderr'):
                    self.assertNotIn(key, response.data)
