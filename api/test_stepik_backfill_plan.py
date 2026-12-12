import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID

from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase

from .models import Attempt, Block, Course, Lesson, Progress, StepikImportSource, User
from .stepik_media.references import reference_key


URL = 'https://ucarecdn.stepik.net/sensitive-path/image.png?signature=secret-value'
IMAGE = f'<img src="{URL}">'


class BackfillPlanTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        author = User.objects.create_user(username='planner-author', role='AUTHOR')
        cls.student = User.objects.create_user(username='private-student')
        cls.course = Course.objects.create(title='Planner draft', author=author)
        cls.published = Course.objects.create(title='Planner published', author=author, is_published=True)
        cls.lesson = Lesson.objects.create(course=cls.course, title='Draft lesson', order_index=1)
        cls.other_lesson = Lesson.objects.create(course=cls.published, title='Other lesson', order_index=1)
        cls.legacy = cls.make_block(10, lesson=cls.lesson)
        cls.recorded = cls.make_block(20, lesson=cls.lesson)
        cls.other = cls.make_block(30, lesson=cls.other_lesson)
        StepikImportSource.objects.create(block=cls.recorded, method='file', identity_status='unknown',
                                          converter_version='1')

    @staticmethod
    def make_block(number, *, lesson, kind='TEXT', content=None):
        return Block.objects.create(id=UUID(int=number), lesson=lesson, order_index=number, type=kind,
                                    content={'html': IMAGE} if content is None else content)

    def plan(self, *args, course=None):
        out = io.StringIO()
        call_command('plan_stepik_image_backfill', '--course', str((course or self.course).pk), *args, stdout=out)
        return json.loads(out.getvalue())

    def test_scope_provenance_and_explicit_legacy_approval(self):
        findings = self.plan()['findings']
        self.assertEqual([(item['block'], item['provenance'], item['review']) for item in findings], [
            (str(self.legacy.pk), 'unverified_origin', 'legacy_approval_required'),
            (str(self.recorded.pk), 'recorded_import', 'candidate_review_required'),
        ])
        self.assertEqual((findings[1]['import_method'], findings[1]['identity_status']), ('file', 'unknown'))
        approved = self.plan('--approve-legacy-block', str(self.legacy.pk),
                             '--approve-legacy-block', str(self.other.pk))
        self.assertEqual(approved['findings'][0]['provenance'], 'approved_legacy')
        self.assertEqual(approved['findings'][0]['review'], 'candidate_review_required')
        self.assertEqual(approved['counts']['scanned_blocks'], 2)
        self.assertTrue(approved['provenance_is_block_origin_only'])
        self.assertFalse(approved['published_course_excluded_from_initial_apply'])
        published = self.plan(course=self.published)
        self.assertTrue(published['published_course_excluded_from_initial_apply'])
        self.assertEqual([item['block'] for item in published['findings']], [str(self.other.pk)])

    def test_requires_existing_course_and_has_no_apply_option(self):
        for args in ([], ['--course', 'invalid'], ['--course', str(UUID(int=1))],
                     ['--course', str(self.course.pk), '--apply']):
            with self.subTest(args=args), self.assertRaises(CommandError):
                call_command('plan_stepik_image_backfill', *args, stdout=io.StringIO())

    def test_field_boundaries_and_reference_classifications(self):
        private = f'/api/blocks/{UUID(int=40)}/stepik-images/{"a" * 64}.png'
        other_private = private.replace(str(UUID(int=40)), str(self.other.pk))
        quiz = self.make_block(40, lesson=self.lesson, kind='QUIZ', content={
            'question': f'<img src="{private}"><img src="{other_private}"><img src="/media/native.png">',
            'options': [IMAGE, f'<img src="{URL}" srcset="{URL} 2x">', '<img src="https://other.example/x">',
                        '&lt;img src="escaped"&gt;'],
            'explanation': IMAGE,
        })
        fill = self.make_block(50, lesson=self.lesson, kind='FILL', content={
            'prompt': IMAGE, 'template_format': 'html', 'template': f'<p>{{{{{IMAGE}}}}}</p>{IMAGE}',
            'blank_options': [[IMAGE]], 'explanation': IMAGE,
        })
        self.make_block(60, lesson=self.lesson, kind='CODE', content={'tests': [{'expected': IMAGE}]})
        self.make_block(70, lesson=self.lesson, kind='SORT', content={'items': [{'text': IMAGE}], 'html': True})
        self.make_block(80, lesson=self.lesson, kind='FILL', content={'template': IMAGE})
        report = self.plan('--after', str(self.recorded.pk))
        self.assertEqual([(item['block'], item['field'], item['classification']) for item in report['findings']], [
            (str(quiz.pk), 'question', 'already_localized'),
            (str(quiz.pk), 'question', 'unsupported_reference'),
            (str(quiz.pk), 'question', 'local_reference'),
            (str(quiz.pk), 'options[0]', 'eligible_external'),
            (str(quiz.pk), 'options[1]', 'ambiguous_reference'),
            (str(quiz.pk), 'options[1]', 'unsupported_reference'),
            (str(quiz.pk), 'options[2]', 'unsupported_reference'),
            (str(fill.pk), 'prompt', 'eligible_external'),
            (str(fill.pk), 'template', 'eligible_external'),
        ])
        self.assertEqual(report['quizzes'], [{'block': str(quiz.pk), 'snapshot_risk': 'no_snapshot_found'}])

    def test_cursor_revisits_deferred_block_and_advances_past_unscanned_block(self):
        heavy = self.make_block(25, lesson=self.lesson, content={'html': IMAGE * 2})
        tail = self.make_block(40, lesson=self.lesson)
        first = self.plan('--max-blocks', '1')
        self.assertEqual(first['continuation']['next_after'], str(self.legacy.pk))
        self.assertEqual(first['continuation']['stop_reason'], 'max-blocks')
        second = self.plan('--after', first['continuation']['next_after'], '--max-findings', '2')
        self.assertEqual(second['continuation']['next_after'], str(self.recorded.pk))
        self.assertEqual(second['continuation']['stop_reason'], 'max-findings')
        self.assertEqual(second['continuation']['first_deferred_block'], str(heavy.pk))
        third = self.plan('--after', second['continuation']['next_after'], '--max-findings', '1')
        self.assertEqual(third['continuation']['next_after'], str(heavy.pk))
        self.assertEqual(third['findings'][0]['reason'], 'unscanned:block-findings-limit')
        final = self.plan('--after', third['continuation']['next_after'], '--max-findings', '1')
        self.assertFalse(final['continuation']['has_more'])
        self.assertEqual([item['block'] for item in final['findings']], [str(tail.pk)])

    def test_byte_field_and_time_limits_report_incomplete_coverage(self):
        size = self.plan('--max-blocks', '1')['counts']['content_bytes']
        page = self.plan('--max-total-bytes', str(size))
        self.assertEqual(page['continuation']['stop_reason'], 'max-total-bytes')
        self.assertEqual(page['continuation']['next_after'], str(self.legacy.pk))
        for option, reason in (('--max-content-bytes', 'unscanned:content-size-limit'),
                               ('--max-field-chars', 'unscanned:field-size-limit')):
            with self.subTest(option=option):
                self.assertEqual({item['reason'] for item in self.plan(option, '1')['findings']}, {reason})
        with patch('api.stepik_media.backfill_plan.monotonic', side_effect=[0, 31]):
            timed_out = self.plan()
        self.assertTrue(timed_out['continuation']['has_more'])
        self.assertIsNone(timed_out['continuation']['next_after'])
        self.assertEqual(timed_out['continuation']['stop_reason'], 'max-seconds')

    def test_snapshot_budget_and_redacted_report(self):
        quiz = self.make_block(40, lesson=self.lesson, kind='QUIZ', content={
            'question': IMAGE + '<x-custom-secret background="secret-value"></x-custom-secret>',
            'options': [IMAGE + '<img attribute-secret attribute-secret>'],
        })
        Progress.objects.create(block=quiz, lesson=quiz.lesson, student=self.student, answer={'selected': 0})
        Attempt.objects.create(block=quiz, student=self.student, answer={
            'quiz_snapshot': {'options': ['private-answer']}, 'sample_image_proof': 'private-proof',
        })
        report = self.plan()
        self.assertEqual(report['quizzes'], [{'block': str(quiz.pk), 'snapshot_risk': 'may_be_affected'}])
        self.assertEqual(self.plan('--max-snapshot-rows', '1')['quizzes'][0]['snapshot_risk'], 'unknown_budget')
        self.assertIn(reference_key(URL), [item.get('reference_hash') for item in report['findings']])
        serialized = json.dumps(report)
        for value in ('ucarecdn', 'sensitive-path', 'signature', 'secret-value', 'attribute-secret',
                      'x-custom-secret', 'private-student', 'private-answer', 'private-proof'):
            self.assertNotIn(value, serialized)

    def test_no_network_database_or_storage_side_effects(self):
        self.make_block(40, lesson=self.lesson, kind='QUIZ', content={'question': IMAGE})

        def select_only(execute, sql, params, many, context):
            self.assertEqual(sql.lstrip().split()[0].upper(), 'SELECT')
            return execute(sql, params, many, context)

        with TemporaryDirectory() as tmp:
            private_root = Path(tmp) / 'private-images'
            with self.settings(STEPIK_IMAGE_ROOT=private_root), connection.execute_wrapper(select_only), \
                    patch('socket.getaddrinfo', side_effect=AssertionError('DNS')), \
                    patch('socket.socket.connect', side_effect=AssertionError('network')), \
                    patch('api.stepik_media.downloader.download_image', side_effect=AssertionError('download')), \
                    patch('api.stepik_media.storage._private_root', side_effect=AssertionError('private storage')), \
                    patch('django.core.files.storage.default_storage.save', side_effect=AssertionError('media write')):
                report = self.plan()
            self.assertFalse(private_root.exists())
        self.assertEqual(report['counts']['scanned_blocks'], 3)

    def test_missing_sqlite_file_is_not_created(self):
        with TemporaryDirectory() as tmp:
            missing = Path(tmp) / 'missing.sqlite3'
            with patch.dict(connection.settings_dict, {'NAME': str(missing)}), self.assertRaises(CommandError):
                self.plan()
            self.assertFalse(missing.exists())
