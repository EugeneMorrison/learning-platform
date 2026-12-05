import copy
import io
import json
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings

from .models import Block, Course, Lesson, StepikImportSource, User
from .stepik_import import convert_step_source
from .stepik_media.references import classify_reference, enumerate_images, origin, public_reference
from .test_stepik_import import choice_fixture


class ReferenceTests(SimpleTestCase):
    def test_registered_fields(self):
        for kind, field in [('TEXT', 'html'), ('QUIZ', 'question'), ('CODE', 'prompt'),
                            ('SORT', 'prompt'), ('MATCH', 'prompt'), ('TABLE', 'prompt'),
                            ('NUMBER', 'prompt'), ('FILL', 'prompt')]:
            with self.subTest(kind=kind):
                result = enumerate_images(kind, {field: '<img src="https://cdn.example/a.png"><img src="/media/b.png">'})
                self.assertEqual([(r.field, r.reference) for r in result],
                                 [(field, 'https://cdn.example/a.png'), (field, '/media/b.png')])

    def test_options_follow_native_html_contract(self):
        source = choice_fixture()
        source['block']['source']['options'][0]['text'] = '<img src="https://cdn.example/option.png">'
        content, _ = convert_step_source(source)
        self.assertEqual([r.field for r in enumerate_images('QUIZ', content)], ['options[0]'])
        source['block']['source']['is_html_enabled'] = False
        content, _ = convert_step_source(source)
        self.assertEqual(enumerate_images('QUIZ', content), [])
        self.assertEqual(enumerate_images('QUIZ', {'options': ['<img src="literal">']}, quiz_options_html=False), [])

    def test_fill_masks_answers_and_preserves_input(self):
        content = {'template_format': 'html', 'template': '<p>{{<img src="secret">|answer}}</p><img src="diagram.png">',
                   'blank_options': [['<img src="literal">']], 'explanation': '<img src="explanation">'}
        original = copy.deepcopy(content)
        self.assertEqual([r.reference for r in enumerate_images('FILL', content)], ['diagram.png'])
        self.assertEqual(content, original)
        content.pop('template_format')
        self.assertEqual(enumerate_images('FILL', content), [])

    def test_ambiguous_fill_is_not_interpreted(self):
        result = enumerate_images('FILL', {'template_format': 'html', 'template': '{{<img src="secret">'})
        self.assertEqual([r.construct for r in result], ['unscanned:ambiguous-fill-template'])
        self.assertIsNone(result[0].reference)

    def test_literal_and_private_fields_are_not_html(self):
        content = {key: '<img src="private">' for key in ('starter_code', 'header', 'footer', 'explanation', 'answer')}
        content.update(tests=[{'input': '<img src="test">', 'expected': '<img src="answer">'}],
                       items=[{'text': '<img src="label">'}], pairs=[{'left': '<img src="label">'}])
        for kind in ('CODE', 'QUIZ', 'FILL', 'SORT', 'MATCH', 'NUMBER', 'TABLE'):
            self.assertEqual(enumerate_images(kind, content), [])

    def test_classification(self):
        local = {origin('https://uchebus.example')}
        cases = {'https://cdn.example/a': 'external', 'http://cdn.example/a': 'external',
                 '//cdn.example/a': 'protocol-relative', '/assets/a': 'relative', 'images/a': 'relative',
                 '../a': 'relative', '/media/a': 'local', '/static/a': 'local',
                 'https://uchebus.example/media/a': 'local', 'https://uchebus.example/other/a': 'external',
                 'https://uchebus.example:443/media/a': 'local', 'https://uchebus.example:0/media/a': 'external',
                 'https://elsewhere.example/media/a': 'external', '/media/../private': 'relative',
                 'data:image/png;base64,private': 'unsupported', 'javascript:bad': 'unsupported',
                 'file:///tmp/a': 'unsupported', 'blob:https://example/a': 'unsupported',
                 'https://[': 'unsupported', 'https://example:bad/a': 'unsupported',
                 'https://user:secret@example/a': 'unsupported', '': 'unsupported', '#x': 'unsupported'}
        for reference, expected in cases.items():
            with self.subTest(reference=reference):
                self.assertEqual(classify_reference(reference, local_origins=local)[0], expected)

    def test_redaction(self):
        for reference in ['https://user:password@cdn.example/a?token=secret&custom=hidden#private',
                          '/a?signature=secret#private', 'data:image/svg+xml,secret', 'https://[secret']:
            result = public_reference(reference)
            for value in ('secret', 'password', 'hidden', 'private'):
                self.assertNotIn(value, result)

    def test_unexpected_constructs(self):
        html = ('<picture><source srcset="secret"><img data-src="secret" src="a" src="b" '
                'srcset="secret" style="background:url(secret)"></picture><svg><image href="secret"/></svg>')
        findings = enumerate_images('TEXT', {'html': html})
        self.assertEqual([r.reference for r in findings if r.reference is not None], ['a', 'b'])
        for construct in ('unsupported:picture', 'unsupported:source[srcset]', 'unsupported:img[data-src]',
                          'unsupported:css-image', 'unsupported:svg', 'duplicate-attribute:src'):
            self.assertIn(construct, [r.construct for r in findings])

    def test_entities_comments_and_field_limits(self):
        content = {'html': '<!-- <img src="comment"> --> &lt;img src="literal"&gt;<IMG SRC="a?x=1&amp;y=2">'}
        self.assertEqual([r.reference for r in enumerate_images('TEXT', content)], ['a?x=1&y=2'])
        self.assertEqual(enumerate_images('TEXT', content, max_field_chars=1)[0].construct, 'unscanned:field-size-limit')


@override_settings(MEDIA_URL='/media/', STATIC_URL='/static/')
class InventoryCommandTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        author = User.objects.create_user(username='inventory', role='AUTHOR')
        cls.course = Course.objects.create(title='First', author=author)
        cls.lesson = Lesson.objects.create(course=cls.course, title='First', order_index=1)
        cls.block = Block.objects.create(lesson=cls.lesson, type='TEXT', order_index=1,
                                        content={'html': '<img src="https://cdn.example/a?token=secret">' * 2})
        cls.other_course = Course.objects.create(title='Second', author=author)
        cls.other_lesson = Lesson.objects.create(course=cls.other_course, title='Second', order_index=1)
        cls.other = Block.objects.create(lesson=cls.other_lesson, type='QUIZ', order_index=1,
                                        content={'question': '<img src="/media/a.png">',
                                                 'options': ['&lt;img src="literal"&gt;', '<img src="//other.example/a">']})
        StepikImportSource.objects.create(block=cls.other, method='file', identity_status='unknown', converter_version='1')

    def inventory(self, *args, **kwargs):
        out = io.StringIO()
        call_command('inventory_stepik_images', *args, format='json', stdout=out, **kwargs)
        return json.loads(out.getvalue())

    def test_counts_duplicates_and_provenance(self):
        report = self.inventory('--all-current')
        counts = report['counts']
        self.assertEqual((counts['references'], counts['distinct_references'], counts['hostnames']), (4, 3, 2))
        self.assertEqual((counts['affected_blocks'], counts['affected_lessons'], counts['affected_courses']), (2, 2, 2))
        self.assertEqual(report['provenance'], {'confirmed_import': 2, 'unverified_candidate': 2})
        self.assertNotIn('secret', json.dumps(report))
        self.assertFalse(report['remote_images_verified'])

    def test_scopes_and_host_filter(self):
        for flag, pk in [('course', self.course.pk), ('lesson', self.lesson.pk), ('block', self.block.pk)]:
            report = self.inventory('--' + flag, str(pk))
            self.assertEqual(report['counts']['references'], 2)
        report = self.inventory('--course', str(self.course.pk), '--lesson', str(self.other_lesson.pk))
        self.assertEqual(report['counts']['scanned_blocks'], 0)
        report = self.inventory('--all-current', '--hostname', 'OTHER.EXAMPLE')
        self.assertEqual(report['counts']['references'], 1)
        self.assertEqual(report['references'][0]['category'], 'protocol-relative')

    def test_explicit_scope_and_valid_limits_required(self):
        for args in [[], ['--all-current', '--max-blocks', '0'], ['--all-current', '--hostname', 'bad/path'],
                     ['--all-current', '--local-origin', 'https://example/path']]:
            with self.subTest(args=args), self.assertRaises(CommandError):
                self.inventory(*args)

    def test_processing_limits_report_incompleteness(self):
        for flag, value, reason in [('max-blocks', '1', 'max-blocks'), ('max-findings', '1', 'max-findings'),
                                    ('max-total-bytes', '1', 'max-total-bytes')]:
            report = self.inventory('--all-current', '--' + flag, value)
            self.assertFalse(report['complete'])
            self.assertEqual(report['stop_reason'], reason)
        for flag in ('max-content-bytes', 'max-field-chars'):
            report = self.inventory('--all-current', '--' + flag, '1')
            self.assertFalse(report['complete'])
            self.assertEqual(report['counts']['references'], 0)
        with patch('api.management.commands.inventory_stepik_images.monotonic', side_effect=[0, 100]):
            self.assertEqual(self.inventory('--all-current')['stop_reason'], 'max-seconds')

    def test_no_database_media_or_network_writes(self):
        before = list(Block.objects.values())
        def read_only(execute, sql, params, many, context):
            self.assertIn(sql.lstrip().split()[0].upper(), ('SELECT', 'PRAGMA', 'WITH'))
            return execute(sql, params, many, context)
        with connection.execute_wrapper(read_only), patch('socket.create_connection', side_effect=AssertionError('network')), \
                patch('socket.getaddrinfo', side_effect=AssertionError('DNS')), \
                patch('django.core.files.storage.default_storage.save', side_effect=AssertionError('media write')), \
                patch('django.core.files.storage.default_storage.open', side_effect=AssertionError('media read')):
            report = self.inventory('--all-current')
        self.assertEqual(list(Block.objects.values()), before)
        self.assertEqual(report['counts']['scanned_blocks'], 2)

    def test_table_absent_and_text_report(self):
        real_tables = connection.introspection.table_names()
        with patch.object(connection.introspection, 'table_names', return_value=[
                table for table in real_tables if table != StepikImportSource._meta.db_table]):
            report = self.inventory('--all-current')
        self.assertFalse(report['provenance_schema_available'])
        self.assertEqual(report['provenance'], {'unverified_candidate': 4})
        out = io.StringIO()
        call_command('inventory_stepik_images', '--all-current', stdout=out)
        self.assertIn('Unverified candidates require author review', out.getvalue())
        self.assertNotIn('secret', out.getvalue())

    def test_missing_database_is_not_created(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / 'not-created.sqlite3'
            with patch.dict(connection.settings_dict, {'NAME': str(missing)}), self.assertRaises(CommandError):
                self.inventory('--all-current')
            self.assertFalse(missing.exists())
