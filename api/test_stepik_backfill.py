from contextlib import contextmanager
from dataclasses import replace
from io import BytesIO, StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID, uuid4
from zipfile import ZipFile

from django.core.management import call_command
from django.db import connection, models, transaction
from django.test import TransactionTestCase
from django.urls import reverse
from PIL import Image
from rest_framework.test import APIClient

from .block_content import grade_fill
from .course_export.snapshot import extract_course
from .course_export.writers import write_zip
from .models import Attempt, Block, Course, CourseEdit, Lesson, Progress, StepikImportSource, User
from .stepik_media import localization
from .stepik_media.backfill import ReviewedBlock, ReviewedReference, backfill_reviewed_images
from .stepik_media.references import reference_key
from .table_tasks import prepare_answer as prepare_table_answer
from .test_stepik_downloader import normalize_fixture_png


GOOD = 'https://ucarecdn.stepik.net/first?signature=secret'
OTHER = 'https://ucarecdn.stepik.net/other'
BAD = 'https://ucarecdn.stepik.net/bad?signature=secret'


def img(url):
    return f'<img src="{url}">'


class StepikBackfillTests(TransactionTestCase):
    def setUp(self):
        self.author = User.objects.create_user(username='backfill-owner', role='AUTHOR')
        self.student = User.objects.create_user(username='backfill-student')
        self.course = Course.objects.create(author=self.author, title='Backfill course')
        self.lesson = Lesson.objects.create(course=self.course, title='Draft lesson', order_index=1)
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.private = self.root / 'private'
        self.enterContext(self.settings(DB_DIR=self.root, STEPIK_IMAGE_ROOT=self.private))
        original, normalized = self.root / 'fixture.jpg', self.root / 'fixture.png'
        Image.new('RGB', (8, 8), 'blue').save(original)
        self.result = {**normalize_fixture_png(original, normalized), 'path': str(normalized), 'downloaded_bytes': 8}
        self.png = normalized.read_bytes()
        self.downloads = self.enterContext(patch.object(localization, 'download_image', side_effect=self.download))

    @contextmanager
    def download(self, url, **options):
        self.assertFalse(connection.in_atomic_block)
        self.assertTrue(connection.get_autocommit())
        yield {'error': 'http_status'} if url == BAD else self.result

    def block(self, html=img(GOOD), *, number=1, imported=True, kind='TEXT', content=None):
        block = Block.objects.create(lesson=self.lesson, type=kind, order_index=number,
                                     content={'html': html} if content is None else content)
        if imported:
            StepikImportSource.objects.create(block=block, method='file', identity_status='unknown',
                                             converter_version='1')
        return block

    def review(self, block, *, approved_legacy=False):
        args = ['--approve-legacy-block', str(block.pk)] if approved_legacy else []
        output = StringIO()
        call_command('plan_stepik_image_backfill', '--course', str(self.course.pk), *args, stdout=output)
        findings = [item for item in json.loads(output.getvalue())['findings']
                    if item['block'] == str(block.pk) and item['classification'] == 'eligible_external']
        refs = tuple(ReviewedReference(item['field'], item['element'], item['reference_hash']) for item in findings)
        item = findings[0]
        return ReviewedBlock(self.course.pk, UUID(item['lesson']), block.pk, item['block_type'],
                             item['provenance'], item['content_fingerprint'], refs)

    def run_reviews(self, *reviews):
        return backfill_reviewed_images(self.course.pk, reviews)

    def image_path(self, block):
        return reverse('stepik-image', kwargs={'block_id': block.pk, 'digest': self.result['sha256']})

    def write_stored_json(self, block, serialized):
        # A database-side write can preserve valid JSON formatting that the ORM would normalize.
        Block.objects.filter(pk=block.pk).update(content=models.Value(serialized, output_field=models.TextField()))

    def test_apply_accepts_noncanonical_json_and_resolves_private_images(self):
        if connection.vendor != 'sqlite':
            self.skipTest('Exercises SQLite JSON text storage')
        client = APIClient()
        client.force_authenticate(self.author)
        content = {'metadata': {'z': 'é', 'a': True}, 'html': img(GOOD)}
        serializations = (
            json.dumps(content, indent=2),
            '\r\n' + json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\t',
        )
        for number, serialized in enumerate(serializations, start=1):
            with self.subTest(serialization=number):
                block = self.block(number=number, content=content)
                review = self.review(block)
                self.write_stored_json(block, serialized)
                self.assertEqual(self.review(block), review)

                outcome, = self.run_reviews(review)
                self.assertEqual((outcome.status, outcome.reason), ('applied', 'localized'))
                block.refresh_from_db()
                self.assertEqual(block.content, {**content, 'html': img(self.image_path(block))})
                response = client.get(self.image_path(block))
                self.assertEqual((response.status_code, response.content), (200, self.png))

    def test_stale_review_rejects_changed_noncanonical_json_before_download(self):
        if connection.vendor != 'sqlite':
            self.skipTest('Exercises SQLite JSON text storage')
        block = self.block()
        review = self.review(block)
        edited = {'html': img(GOOD) + '<p>Author edit</p>'}
        self.write_stored_json(block, json.dumps(edited, indent=2))

        outcome, = self.run_reviews(review)
        self.assertEqual((outcome.status, outcome.reason), ('conflicted', 'stale-content-review'))
        self.assertEqual(Block.objects.get(pk=block.pk).content, edited)
        self.downloads.assert_not_called()

    def test_conditional_write_rejects_reserialization_after_guarded_read(self):
        if connection.vendor != 'sqlite':
            self.skipTest('Exercises SQLite JSON text storage')
        block = self.block(content={'html': img(GOOD), 'metadata': {'z': True, 'a': 1}})
        review = self.review(block)

        @contextmanager
        def racing_download(url, **options):
            with self.download(url, **options) as result:
                self.write_stored_json(block, json.dumps(block.content, indent=2, sort_keys=True))
                yield result

        self.downloads.side_effect = racing_download
        outcome, = self.run_reviews(review)
        self.assertEqual((outcome.status, outcome.reason), ('conflicted', 'block-changed'))
        self.assertEqual(Block.objects.get(pk=block.pk).content, block.content)

    def test_only_approved_occurrence_changes_and_exact_sources_are_preserved(self):
        html = img(GOOD) + f"<IMG width=8 SRC='{GOOD}' alt='original'>" + img(OTHER)
        untouched = {'keep': [{'html': img(GOOD)}]}
        block = self.block(content={'html': html, **untouched})
        review = self.review(block)
        result = self.run_reviews(replace(review, references=(review.references[1],)))
        self.assertEqual([item.status for item in result], ['applied'])
        self.assertNotIn('secret', str(result))
        self.assertEqual(self.downloads.call_count, 1)
        refreshed = Block.objects.get(pk=block.pk)
        self.assertEqual((refreshed.pk, refreshed.lesson_id, refreshed.order_index, refreshed.updated_at),
                         (block.pk, block.lesson_id, block.order_index, block.updated_at))
        self.assertEqual(refreshed.content, {
            'html': img(GOOD) + f"<IMG width=8 SRC='{self.image_path(block)}' alt='original'>" + img(OTHER),
            **untouched,
        })
        self.assertFalse(CourseEdit.objects.exists())

    def test_partial_failure_replan_and_stale_replay(self):
        block = self.block(img(GOOD) + img(BAD))
        review = self.review(block)
        first = self.run_reviews(review)
        self.assertEqual([item.status for item in first], ['applied', 'failed'])
        self.assertEqual(Block.objects.get(pk=block.pk).content['html'], img(self.image_path(block)) + img(BAD))
        self.downloads.reset_mock()
        self.assertTrue(all(item.status == 'conflicted' for item in self.run_reviews(review)))
        self.downloads.assert_not_called()
        retry = self.review(block)
        self.assertEqual([ref.reference_hash for ref in retry.references], [reference_key(BAD)])
        self.downloads.side_effect = None
        self.downloads.return_value = self.download(GOOD)
        self.assertEqual(self.run_reviews(retry)[0].status, 'applied')
        self.assertEqual(Block.objects.get(pk=block.pk).content['html'], img(self.image_path(block)) * 2)
        self.assertEqual(len(list(self.private.rglob('*.png'))), 1)

    def test_rejects_stale_scope_fingerprint_and_reference_review(self):
        block = self.block()
        review = self.review(block)
        for changed in (
            replace(review, course_id=UUID(int=1)), replace(review, lesson_id=UUID(int=1)),
            replace(review, block_type='CODE'), replace(review, content_fingerprint='0' * 64),
            replace(review, references=(replace(review.references[0], reference_hash='0' * 64),)),
        ):
            self.assertIn(self.run_reviews(changed)[0].status, {'skipped', 'conflicted'})
        block.content['extra'] = 'author edit'
        Block.objects.filter(pk=block.pk).update(content=block.content)
        self.assertEqual(self.run_reviews(review)[0].reason, 'stale-content-review')
        self.downloads.assert_not_called()

    def test_legacy_approval_and_published_restrictions(self):
        block = self.block(imported=False)
        self.assertEqual(self.run_reviews(self.review(block))[0].reason, 'origin-review-required')
        approved = self.review(block, approved_legacy=True)
        self.course.is_published = True
        self.course.save(update_fields=['is_published'])
        self.assertEqual(self.run_reviews(approved)[0].reason, 'course-unavailable')
        self.downloads.assert_not_called()
        self.course.is_published = False
        self.course.save(update_fields=['is_published'])
        self.assertEqual(self.run_reviews(approved)[0].status, 'applied')
        self.assertFalse(StepikImportSource.objects.filter(block=block).exists())

    def test_conditional_write_rejects_edits_moves_publication_and_provenance_loss(self):
        destination = Lesson.objects.create(course=self.course, title='Moved', order_index=2)
        for number, mutation in enumerate((
            lambda block: Block.objects.filter(pk=block.pk).update(content={'html': 'new author text'}),
            lambda block: Block.objects.filter(pk=block.pk).update(lesson=destination),
            lambda _: Course.objects.filter(pk=self.course.pk).update(is_published=True),
            lambda block: StepikImportSource.objects.filter(block=block).delete(),
        ), start=1):
            with self.subTest(number=number):
                block = self.block(number=number)
                review = self.review(block)

                @contextmanager
                def racing_download(url, **options):
                    with self.download(url, **options) as result:
                        mutation(block)
                        yield result

                self.downloads.side_effect = racing_download
                outcome, = self.run_reviews(review)
                self.assertEqual((outcome.status, outcome.reason), ('conflicted', 'block-changed'))
                current = Block.objects.get(pk=block.pk)
                self.assertNotIn('/stepik-images/', current.content['html'])
                if number == 1:
                    self.assertEqual(current.content['html'], 'new author text')
                if number == 2:
                    self.assertEqual(current.lesson_id, destination.pk)
                Course.objects.filter(pk=self.course.pk).update(is_published=False)
        self.assertEqual(len(list(self.private.rglob('*.png'))), 1)

    def test_cumulative_budget_and_normalized_url_deduplication(self):
        reviews = tuple(self.review(self.block(img(url), number=number)) for number, url in enumerate((
            GOOD, OTHER, '//UCARECDN.STEPIK.NET:443/first?signature=secret',
        ), start=1))
        with patch.object(localization, 'OPERATION_BYTES', 8):
            self.assertEqual([item.status for item in self.run_reviews(*reviews)], ['applied', 'deferred', 'applied'])
        self.downloads.assert_called_once()
        self.assertEqual(self.downloads.call_args.kwargs['byte_budget'], 8)

    def test_shared_localization_and_restore_lock_and_marker(self):
        review = self.review(self.block())
        with localization.localization_slot() as fd:
            self.assertIsNotNone(fd)
            self.assertEqual(self.run_reviews(review)[0].reason, 'localization-busy')
        with localization.volume_lock(self.root / '.uchebus-service.lock') as fd:
            self.assertIsNotNone(fd)
            self.assertEqual(self.run_reviews(review)[0].reason, 'restore-interlock')
        with (self.root / '.uchebus-restore-in-progress').open('w'):
            self.assertEqual(self.run_reviews(review)[0].reason, 'restore-interlock')
        self.downloads.assert_not_called()

    def test_refuses_ambient_transactions(self):
        review = self.review(self.block())
        with transaction.atomic(), self.assertRaisesRegex(RuntimeError, 'outside a database transaction'):
            self.run_reviews(review)
        self.downloads.assert_not_called()

    def test_quiz_and_fill_template_deferred_and_student_records_preserved(self):
        quiz = self.block(number=1, kind='QUIZ', content={'question': img(GOOD), 'options': [img(OTHER), 'B'],
                                                        'correct_answer': 0})
        fill = self.block(number=2, kind='FILL', content={
            'prompt': img(GOOD), 'template_format': 'html', 'template': '<p>{{yes}}</p>' + img(OTHER),
            'case_sensitive': True,
        })
        snapshot = {'quiz_snapshot': {'question': img(GOOD), 'options': [img(OTHER), 'B']},
                    'sample_image_proof': 'unmodified-test-proof', 'selected': 0}
        Progress.objects.create(block=quiz, lesson=self.lesson, student=self.student, answer=snapshot, is_correct=True)
        Attempt.objects.create(block=quiz, student=self.student, answer=snapshot, is_correct=True)
        Progress.objects.create(block=fill, lesson=self.lesson, student=self.student, answer={'blanks': ['yes']})
        progress, attempts = list(Progress.objects.order_by('pk').values()), list(Attempt.objects.values())
        before_grade = grade_fill(fill.content, {'blanks': ['yes']})
        result = self.run_reviews(self.review(quiz), self.review(fill))
        self.assertEqual([item.status for item in result], ['deferred', 'deferred', 'applied', 'deferred'])
        self.downloads.assert_called_once()
        current = Block.objects.get(pk=fill.pk)
        self.assertEqual(current.content, {**fill.content, 'prompt': img(self.image_path(fill))})
        self.assertTrue(before_grade)
        self.assertEqual(grade_fill(current.content, {'blanks': ['yes']}), before_grade)
        self.assertEqual(Block.objects.get(pk=quiz.pk).content, quiz.content)
        self.assertEqual(list(Progress.objects.order_by('pk').values()), progress)
        self.assertEqual(list(Attempt.objects.values()), attempts)

    def test_private_delivery_and_offline_export_accept_existing_block_url(self):
        block = self.block()
        self.assertEqual(self.run_reviews(self.review(block))[0].status, 'applied')
        client = APIClient()
        url = self.image_path(block)
        self.assertIn(client.get(url).status_code, (401, 403))
        client.force_authenticate(self.student)
        self.assertEqual(client.get(url).status_code, 404)
        client.force_authenticate(self.author)
        response = client.get(url)
        self.assertEqual((response.status_code, response.content), (200, self.png))
        snapshot = extract_course(str(self.course.pk), False, self.fail)
        stream = BytesIO()
        write_zip(stream, snapshot, self.fail, lambda message: None)
        with ZipFile(stream) as archive:
            path = f'assets/{self.result["sha256"]}.png'
            self.assertEqual(archive.read(path), self.png)
            self.assertEqual(json.loads(archive.read('course.json'))['assets'][url], path)

    def test_table_prompt_preserves_grading_open_revision_and_saved_snapshot(self):
        row_id, column_id = str(uuid4()), str(uuid4())
        block = self.block(kind='TABLE', content={
            'prompt': img(GOOD), 'rows': [{'id': row_id, 'text': 'Row'}],
            'columns': [{'id': column_id, 'text': 'Column'}], 'correct_cells': {row_id: [column_id]},
        })
        raw = {'selected': {row_id: [column_id]}, 'table_revision': block.updated_at.isoformat()}
        answer, correct = prepare_table_answer(block, raw)
        self.assertTrue(correct)
        saved = Progress.objects.create(block=block, lesson=self.lesson, student=self.student,
                                        answer=answer, is_correct=correct)
        self.assertEqual(self.run_reviews(self.review(block))[0].status, 'applied')
        current = Block.objects.get(pk=block.pk)
        current_answer, current_correct = prepare_table_answer(current, raw)
        self.assertEqual(current_correct, correct)
        self.assertEqual(current_answer, {
            **answer, 'table_snapshot': {**answer['table_snapshot'], 'prompt': img(self.image_path(block))},
        })
        saved.refresh_from_db()
        self.assertEqual(saved.answer, answer)
