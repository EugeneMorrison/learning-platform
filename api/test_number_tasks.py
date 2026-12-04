import io
import json
from email import policy
from email.parser import BytesParser
from unittest.mock import patch
from zipfile import ZipFile

from django.core.cache import cache
from django.test import SimpleTestCase
from rest_framework.test import APITestCase

from .course_export.snapshot import extract_course
from .course_export.writers import write_mhtml, write_zip
from .models import CourseEdit
from .number_tasks import grade_number, options_error
from .test_stepik_import import StepikUploadSetup


def source(answer='-1234,125', tolerance='0.005'):
    return {'block': {'name': 'number', 'text': '<p>Введите <code>x</code>.</p>', 'options': {},
                      'source': {'options': [{'answer': answer, 'max_error': tolerance}]}}}


class DecimalTests(SimpleTestCase):
    def test_equivalent_input_and_precision(self):
        config = source('-12.5', '0')['block']['source']
        for value in ['-12.5', '−12,500', '  – 1 2 , 5  ', '-125E-1', '\t-012.50\n', '-.125e2']:
            with self.subTest(value=value):
                self.assertTrue(grade_number(config, value))
        for value in ['', ' ', '-12\t.5', 'NaN', 'Infinity', '1/2', '1,2.3', '1e9999999999', None, False]:
            with self.subTest(value=value):
                self.assertFalse(grade_number(config, value))
        large = '1234567890123456789012345678901234567890.'
        config = source(large + '125', '0.005')['block']['source']
        for suffix, correct in [('120', True), ('130', True), ('129999', True), ('119999', False), ('130001', False)]:
            self.assertEqual(grade_number(config, large + suffix), correct)
        config['options'].append({'answer': '+0', 'max_error': '0'})
        self.assertTrue(grade_number(config, '-0.00'))
        self.assertFalse(grade_number(config, '1e-100'))
        # Characterize the published checker's arithmetic at its 50-digit boundary.
        config = source('0', '1')['block']['source']
        self.assertFalse(grade_number(config, '1.' + '0' * 48 + '1'))
        self.assertTrue(grade_number(config, '1.' + '0' * 49 + '1'))

    def test_malformed_configuration(self):
        for options in [[], {}, [{'answer': '1'}], [{'answer': 1, 'max_error': 0}],
                        [{'answer': 'Inf', 'max_error': '0'}], [{'answer': '2', 'max_error': '-0.01'}],
                        [{'answer': '2', 'max_error': 'sNaN'}]]:
            self.assertTrue(options_error(options))


class NumberImportTests(StepikUploadSetup, APITestCase):
    def test_file_link_editor_grading_privacy_and_exports(self):
        data = source()
        self.assertEqual(self.upload(data, 'preview').data['report']['type'], 'NUMBER')
        self.assert_untouched()
        uploaded = self.upload(data).data['block']
        cache.set(f'stepik:access:{self.author.pk}', 'synthetic')
        with patch('api.stepik_client.request_json', return_value={'step-sources': [{'id': 42, **data}]}):
            preview = self.client.post(self.url + 'link/', {'mode': 'preview', 'url': 'https://stepik.org/step/42'}, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        linked = self.client.post(self.url + 'link/', {'mode': 'import', 'preview_id': preview.data['preview_id']}, format='json')
        self.assertEqual(linked.data['block']['content'], uploaded['content'])
        url = f"/api/blocks/{uploaded['id']}/"
        edited = {**uploaded['content'], 'prompt': '<p>Изменённое условие</p>'}
        self.assertEqual(self.client.patch(url, {'content': edited}, format='json').status_code, 200)
        self.assertEqual(self.client.get(url).data['content'], edited)
        self.assertEqual(CourseEdit.objects.filter(target_id=uploaded['id'], action='updated').get().after['content'], edited)
        for author in [True, False]:
            snap = extract_course(str(self.course.pk), author, self.fail)
            stream = io.BytesIO()
            write_zip(stream, snap, self.fail, lambda _: None)
            with ZipFile(stream) as archive:
                entries = [json.loads(archive.read(k)) for k in archive.namelist() if k.endswith('_number.step')]
            self.assertEqual(len(entries), 2)
            for entry in entries:
                self.assertEqual(entry['type'], 'NUMBER')
                if author:
                    self.assertEqual(entry['content']['options'], edited['options'])
                else:
                    self.assertEqual(set(entry['content']), {'prompt'})
            if not author:
                readable = io.BytesIO()
                write_mhtml(readable, snap, self.fail, lambda _: None)
                archive = BytesParser(policy=policy.default).parsebytes(readable.getvalue())
                html = ''.join(part.get_content() for part in archive.walk() if part.get_content_type() == 'text/html')
                self.assertIn('Изменённое условие', html)
                self.assertNotIn('-1234,125', html)
                self.assertNotIn('0.005', html)
        self.client.force_authenticate(self.student)
        self.assertEqual(self.client.get(url).data['content'], {'prompt': edited['prompt']})
        for value, verdict in [('invalid', False), ('-1234.119999', False), ('−1234,1300', True)]:
            response = self.client.post('/api/progress/submit/', {'block': uploaded['id'],
                'answer': {'number': value, 'injected': 'ignore'}}, format='json')
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['is_correct'], verdict)
            self.assertEqual(response.data['answer'], {'number': value})
            self.assertNotIn('max_error', str(response.data))
        self.assertEqual(self.client.get(f'/api/courses/{self.course.pk}/history/').status_code, 404)

    def test_bad_source_cannot_write(self):
        for data in [source('1', '-1'), source('nan')]:
            for mode in ('preview', 'import'):
                self.assertEqual(self.upload(data, mode).status_code, 400)
                self.assert_untouched()
