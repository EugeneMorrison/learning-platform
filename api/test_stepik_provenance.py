import os
import subprocess
import sys
import tempfile
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.core.cache import cache, caches
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APITestCase

from .models import Block, CourseEdit, Lesson, StepikImportSource
from .stepik_import_views import create_imported_block
from .stepik_link import CALLBACK
from .stepik_provenance import source_identity
from .test_stepik_import import StepikUploadSetup, theory_fixture, choice_fixture


@override_settings(STEPIK_CLIENT_ID='synthetic', STEPIK_CLIENT_SECRET='synthetic-secret',
                   STEPIK_REDIRECT_URI='http://testserver' + CALLBACK)
class ProvenanceTests(StepikUploadSetup, APITestCase):
    def setUp(self):
        super().setUp()
        caches['stepik_lessons'].clear()

    def test_oauth_flow_preserves_resolved_identity_without_extra_requests(self):
        endpoint = self.url + 'link/'
        start = self.client.post(endpoint, {'mode': 'preview', 'url': 'https://stepik.org/lesson/812/step/2'}, format='json')
        state = parse_qs(urlsplit(start.data['authorize_url']).query)['state'][0]
        callback = self.client.get(CALLBACK, {'state': state, 'code': 'private-code'})
        receipt = callback.url.split('=')[-1]
        replies = [{'token_type': 'Bearer', 'access_token': 'private-token', 'expires_in': 300},
                   {'lessons': [{'id': 812, 'steps': [1, 24], 'course': 77}]},
                   {'step-sources': [{**theory_fixture(), 'id': 24}]}]
        with patch('api.stepik_client.request_json', side_effect=replies) as network:
            preview = self.client.post(endpoint, {'mode': 'resume', 'receipt': receipt}, format='json')
            self.assertEqual(preview.status_code, 200, preview.data)
            self.assertFalse(StepikImportSource.objects.exists())
            imported = self.client.post(endpoint, {'mode': 'import', 'preview_id': preview.data['preview_id']}, format='json')
            self.assertEqual(network.call_count, 3)
        self.assertEqual(imported.status_code, 201, imported.data)
        source = StepikImportSource.objects.get(block_id=imported.data['block']['id'])
        self.assertEqual((source.source_step_id, source.source_lesson_id, source.source_position, source.source_course_id),
                         (24, 812, 2, 77))
        self.assertEqual((source.method, source.identity_status, source.converter_version), ('link', 'api_verified', '1'))
        self.assertIsNotNone(source.imported_at)
        self.assertNotIn('private-token', str(source.__dict__))
        self.assertEqual(CourseEdit.objects.filter(target_id=source.pk, action='created').count(), 1)

    def test_direct_links_retain_api_metadata_and_allow_repeat_imports(self):
        cache.set(f'stepik:access:{self.author.pk}', 'synthetic-token')
        endpoint = self.url + 'link/'
        for metadata in ({'id': 24, 'lesson': 812, 'position': 7}, {'id': 24}):
            with patch('api.stepik_client.request_json', return_value={'step-sources': [{**theory_fixture(), **metadata}]}) as network:
                preview = self.client.post(endpoint, {'mode': 'preview', 'url': 'https://stepik.org/step/24'}, format='json')
                imported = self.client.post(endpoint, {'mode': 'import', 'preview_id': preview.data['preview_id']}, format='json')
                network.assert_called_once()
            source = StepikImportSource.objects.get(block_id=imported.data['block']['id'])
            self.assertEqual(source.source_lesson_id, metadata.get('lesson'))
            self.assertEqual(source.source_position, metadata.get('position'))
            self.assertIsNone(source.source_course_id)
        self.assertEqual(StepikImportSource.objects.filter(source_step_id=24).count(), 2)

    def test_file_identity_asserted_missing_and_invalid(self):
        for metadata, status in [({'id': 5, 'lesson': 7, 'position': 3, 'course': 9}, 'file_asserted'),
                                 ({}, 'unknown'), ({'id': True, 'lesson': '7', 'position': -1, 'course': 2**70}, 'unknown')]:
            data = {**theory_fixture(), **metadata, 'oauth_token': 'never-store', 'raw_source': 'never-store'}
            preview = self.upload(data, 'preview')
            self.assertEqual(preview.status_code, 200)
            result = self.upload(data)
            self.assertEqual(result.status_code, 201, result.data)
            source = StepikImportSource.objects.get(block_id=result.data['block']['id'])
            self.assertEqual((source.method, source.identity_status), ('file', status))
            self.assertEqual(source.source_step_id, 5 if status == 'file_asserted' else None)
            self.assertNotIn('never-store', str(source.__dict__))
            self.assertNotIn('source_step_id', result.data['block']['content'])
        self.assertEqual(StepikImportSource.objects.count(), 3)

    def lesson_preview(self, sources):
        cache.set(f'stepik:access:{self.author.pk}', 'synthetic-token')
        endpoint = f'/api/courses/{self.course.pk}/import-stepik/lesson/'
        ids = [31, 32, 33]
        replies = [{'lessons': [{'id': 812, 'title': 'Imported', 'steps': ids, 'course': 77}]}]
        replies += [{'step-sources': [{**source, 'id': pk}]} for source, pk in zip(sources, ids)]
        with patch('api.stepik_client.request_json', side_effect=replies) as network:
            preview = self.client.post(endpoint, {'mode': 'preview', 'url': 'https://stepik.org/lesson/812'}, format='json')
            self.assertEqual(network.call_count, 4)
        self.assertEqual(preview.status_code, 200, preview.data)
        return endpoint, preview.data['preview_id']

    def test_whole_and_partial_lesson_preserve_original_positions(self):
        for middle, skip, expected in [(choice_fixture(), [], [(1, 31, 1), (2, 32, 2), (3, 33, 3)]),
                                       ({'block': {'name': 'unsupported'}}, [2], [(1, 31, 1), (2, 33, 3)])]:
            endpoint, receipt = self.lesson_preview([theory_fixture(), middle, theory_fixture()])
            response = self.client.post(endpoint, {'mode': 'import', 'preview_id': receipt, 'skip_positions': skip}, format='json')
            self.assertEqual(response.status_code, 201, response.data)
            rows = StepikImportSource.objects.filter(block__lesson_id=response.data['lesson']['id']).order_by('block__order_index')
            self.assertEqual(list(rows.values_list('block__order_index', 'source_step_id', 'source_position')), expected)
            self.assertEqual(set(rows.values_list('source_lesson_id', 'source_course_id')), {(812, 77)})
            retry = self.client.post(endpoint, {'mode': 'import', 'preview_id': receipt, 'skip_positions': skip}, format='json')
            self.assertEqual(retry.status_code, 200)
            self.assertEqual(rows.count(), len(expected))

    def test_failure_after_provenance_rolls_back_block_source_and_history(self):
        with patch('api.stepik_import_views.record_edit', side_effect=RuntimeError('history failed')):
            with self.assertRaises(RuntimeError):
                self.upload(theory_fixture())
        self.assert_untouched()
        self.assertFalse(StepikImportSource.objects.exists())
        with patch('api.stepik_import_views.StepikImportSource.objects.create', side_effect=RuntimeError('source failed')):
            with self.assertRaises(RuntimeError):
                self.upload(theory_fixture())
        self.assert_untouched()

    def test_lesson_rollback_and_retry_preserve_provenance(self):
        endpoint, receipt = self.lesson_preview([theory_fixture()] * 3)
        def fail_second(request, lesson, order, content, kind, identity):
            if order == 2:
                raise RuntimeError('second block')
            return create_imported_block(request, lesson, order, content, kind, identity)
        with patch('api.stepik_lesson.create_imported_block', side_effect=fail_second), self.assertRaises(RuntimeError):
            self.client.post(endpoint, {'mode': 'import', 'preview_id': receipt}, format='json')
        self.assert_untouched()
        self.assertFalse(StepikImportSource.objects.exists())
        self.assertEqual(Lesson.objects.count(), 1)
        response = self.client.post(endpoint, {'mode': 'import', 'preview_id': receipt}, format='json')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(StepikImportSource.objects.count(), 3)

    def test_legacy_duplication_edit_and_deletion_semantics(self):
        self.assertFalse(StepikImportSource.objects.filter(block=self.existing).exists())
        response = self.upload({**theory_fixture(), 'id': 7})
        pk = response.data['block']['id']
        url = f'/api/blocks/{pk}/'
        source = StepikImportSource.objects.get(block_id=pk)
        copy_response = self.client.post(url + 'duplicate/')
        self.assertEqual(copy_response.status_code, 201)
        self.assertFalse(StepikImportSource.objects.filter(block_id=copy_response.data['id']).exists())
        self.assertEqual(self.client.patch(url, {'content': {'html': '<p>Manual change</p>'}}, format='json').status_code, 200)
        source.refresh_from_db()
        self.assertEqual(source.source_step_id, 7)
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertFalse(StepikImportSource.objects.filter(block_id=pk).exists())
        self.assertTrue(CourseEdit.objects.filter(target_id=pk).exists())

    def test_student_api_contains_no_provenance(self):
        result = self.upload({**theory_fixture(), 'id': 9876543210})
        self.client.force_authenticate(self.student)
        for url in (f'/api/blocks/{result.data["block"]["id"]}/', f'/api/lessons/{self.lesson.pk}/',
                    f'/api/blocks/?lesson={self.lesson.pk}', f'/api/courses/{self.course.pk}/'):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            for private in ('9876543210', 'identity_status', 'converter_version', 'stepik_import_source'):
                self.assertNotIn(private, response.content.decode())

    def test_database_constraints(self):
        for changes in ({'source_step_id': 0}, {'method': 'invalid'}, {'identity_status': 'api_verified'},
                        {'identity_status': 'file_asserted'}, {'source_position': -1}):
            with self.subTest(changes=changes), self.assertRaises(IntegrityError), transaction.atomic():
                StepikImportSource.objects.create(block=self.existing,
                    **{**source_identity({}, 'file'), **changes})
        StepikImportSource.objects.create(block=self.existing, **source_identity({}, 'file'))
        with self.assertRaises(IntegrityError), transaction.atomic():
            StepikImportSource.objects.create(block=self.existing, **source_identity({}, 'file'))


class ProvenanceMigrationTests(SimpleTestCase):
    def test_additive_migration_preserves_existing_rows_and_can_reverse(self):
        # A separate process/database avoids mutating either a developer DB or
        # the schema of another test. No production configuration is contacted.
        script = '''
import django
django.setup()
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
executor = MigrationExecutor(connection)
old = [('api', '0030_number_block')]
executor.migrate(old)
apps = executor.loader.project_state(old).apps
User, Course, Lesson, Block, Attempt, Progress, CourseEdit = [apps.get_model('api', n) for n in
    ('User', 'Course', 'Lesson', 'Block', 'Attempt', 'Progress', 'CourseEdit')]
user = User.objects.create(username='migration', role='AUTHOR')
course = Course.objects.create(title='Existing', author=user)
lesson = Lesson.objects.create(course=course, title='Existing', order_index=1)
block = Block.objects.create(lesson=lesson, type='TEXT', order_index=1,
                             content={'html': '<img src="https://cdn.example/old?private=keep">'})
Attempt.objects.create(student=user, block=block, answer={'selected': 1})
Progress.objects.create(student=user, block=block, lesson=lesson, answer={'selected': 1})
CourseEdit.objects.create(course=course, actor=user, actor_name='migration', kind='block', action='created',
                          target_id=block.pk, lesson_id=lesson.pk, after={'content': block.content})
def rows(tables):
    with connection.cursor() as cursor:
        result = {}
        for table in tables:
            cursor.execute('SELECT * FROM ' + connection.ops.quote_name(table))
            result[table] = cursor.fetchall()
        return result
tables = [t for t in connection.introspection.table_names() if t != 'django_migrations']
before = rows(tables)
executor = MigrationExecutor(connection)
executor.migrate([('api', '0031_stepik_import_source')])
assert rows(tables) == before
with connection.cursor() as cursor:
    cursor.execute('SELECT COUNT(*) FROM api_stepikimportsource')
    assert cursor.fetchone()[0] == 0
MigrationExecutor(connection).migrate(old)
assert rows(tables) == before
assert 'api_stepikimportsource' not in connection.introspection.table_names()
print('migration safety passed')
connection.close()
'''
        with tempfile.TemporaryDirectory(prefix='stepik-migration-') as tmp:
            env = {**os.environ, 'DJANGO_SETTINGS_MODULE': 'backend.settings', 'DB_DIR': tmp,
                   'SECRET_KEY': 'isolated-test-only', 'PYTHONDONTWRITEBYTECODE': '1'}
            result = subprocess.run([sys.executable, '-B', '-c', script], cwd=settings.BASE_DIR,
                                    env=env, capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('migration safety passed', result.stdout)
