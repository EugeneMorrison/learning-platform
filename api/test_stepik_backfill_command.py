from codecs import BOM_UTF8
from contextlib import contextmanager
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID

from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TransactionTestCase
from PIL import Image

from .management.commands import backfill_stepik_images as command
from .models import Block, Course, Lesson, StepikImportSource, User
from .stepik_media import backfill_manifest, localization
from .test_stepik_downloader import normalize_fixture_png


GOOD = 'https://ucarecdn.stepik.net/private-path?token=secret-query'
BAD = 'https://ucarecdn.stepik.net/unavailable?token=secret-query'


class BackfillCommandTests(TransactionTestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username='manifest-owner', role='AUTHOR')
        self.course = Course.objects.create(author=self.owner, title='Manifest course')
        self.lesson = Lesson.objects.create(course=self.course, title='Draft lesson', order_index=1)
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.private = self.root / 'private'
        self.path = self.root / 'manifest.json'
        self.enterContext(self.settings(DB_DIR=self.root, STEPIK_IMAGE_ROOT=self.private))
        source, png = self.root / 'fixture.jpg', self.root / 'fixture.png'
        Image.new('RGB', (8, 8), 'blue').save(source)
        self.image = {**normalize_fixture_png(source, png), 'path': str(png), 'downloaded_bytes': 8}
        self.download = self.enterContext(patch.object(localization, 'download_image', side_effect=self.mock_download))

    @contextmanager
    def mock_download(self, url, **options):
        self.assertFalse(connection.in_atomic_block)
        yield self.image if url == GOOD else {'error': 'http_status'}

    def block(self, *urls, lesson=None, number=1, imported=True):
        block = Block.objects.create(lesson=lesson or self.lesson, order_index=number, type='TEXT',
                                     content={'html': ''.join(f'<img src="{url}">' for url in urls)})
        if imported:
            StepikImportSource.objects.create(block=block, method='file', identity_status='unknown',
                                             converter_version='1')
        return block

    def manifest(self, *blocks, course=None, approved_legacy=()):
        course = course or self.course
        output = StringIO()
        args = [part for block in approved_legacy for part in ('--approve-legacy-block', str(block.pk))]
        call_command('plan_stepik_image_backfill', '--course', str(course.pk), *args, stdout=output)
        findings = json.loads(output.getvalue())['findings']
        manifest = {'schema_version': 1, 'course': str(course.pk), 'blocks': []}
        for block in blocks:
            matching = [value for value in findings
                        if value['block'] == str(block.pk) and value['classification'] == 'eligible_external']
            entry = {key: matching[0][key] for key in ('block', 'lesson', 'block_type', 'provenance', 'content_fingerprint')}
            entry['references'] = [{key: value[key] for key in ('field', 'element', 'reference_hash')} for value in matching]
            manifest['blocks'].append(entry)
        return manifest

    def run_manifest(self, manifest=None, *, apply=False, code=0):
        if manifest is not None:
            self.path.write_text(json.dumps(manifest), encoding='utf-8')
        args = ['--course', str(self.course.pk), '--manifest', str(self.path)]
        if apply:
            args.append('--apply')
        output = StringIO()
        if code:
            with self.assertRaises(CommandError) as error:
                call_command('backfill_stepik_images', *args, stdout=output)
            self.assertEqual(error.exception.returncode, code)
            self.assertNotIn('secret-query', str(error.exception))
        else:
            call_command('backfill_stepik_images', *args, stdout=output)
        report = json.loads(output.getvalue())
        self.assertEqual(report['exit_code'], code)
        for secret in (GOOD, BAD, 'private-path', 'secret-query', str(self.path)):
            self.assertNotIn(secret, output.getvalue())
        return report

    def test_default_is_read_only_and_apply_requires_explicit_flag(self):
        block = self.block(GOOD, BAD)
        manifest = self.manifest(block)
        manifest['blocks'][0]['references'] = manifest['blocks'][0]['references'][:1]

        def select_only(execute, sql, params, many, context):
            self.assertEqual(sql.lstrip().split()[0].upper(), 'SELECT')
            return execute(sql, params, many, context)

        with connection.execute_wrapper(select_only), \
                patch.object(command, 'backfill_reviewed_images') as apply, \
                patch.object(localization, 'volume_lock', side_effect=AssertionError('lock')), \
                patch.object(localization, '_private_root', side_effect=AssertionError('private storage')), \
                patch('socket.getaddrinfo', side_effect=AssertionError('DNS')), \
                patch('socket.socket.connect', side_effect=AssertionError('network')):
            report = self.run_manifest(manifest)
        apply.assert_not_called()
        self.download.assert_not_called()
        self.assertFalse(self.private.exists())
        self.assertEqual((report['mode'], report['phase']), ('dry-run', 'validation'))
        self.assertEqual(report['outcomes'][0]['reason'], 'dry-run')
        self.assertEqual(Block.objects.get(pk=block.pk).content, block.content)

        with patch.object(command, 'backfill_reviewed_images', wraps=command.backfill_reviewed_images) as apply:
            applied = self.run_manifest(apply=True)
        apply.assert_called_once()
        course_id, reviews = apply.call_args.args
        self.assertEqual(course_id, self.course.pk)
        self.assertEqual((reviews[0].block_id, reviews[0].references[0].element), (block.pk, 1))
        self.assertEqual((applied['phase'], applied['counts']['applied']), ('apply', 1))
        current_html = Block.objects.get(pk=block.pk).content['html']
        self.assertIn(f'/api/blocks/{block.pk}/stepik-images/', current_html)
        self.assertIn(BAD, current_html)
        self.download.assert_called_once()

    def test_explicit_course_and_manifest_required(self):
        for args in ([], ['--course', str(self.course.pk)], ['--manifest', str(self.path)]):
            with self.subTest(args=args), self.assertRaises(CommandError):
                call_command('backfill_stepik_images', *args, stdout=StringIO())

    def test_utf8_manifest_with_and_without_bom(self):
        block = self.block(GOOD)
        raw = json.dumps(self.manifest(block)).encode('utf-8')
        for prefix in (b'', BOM_UTF8):
            with self.subTest(prefix=prefix):
                self.path.write_bytes(prefix + raw)
                self.assertEqual(self.run_manifest()['outcomes'][0]['reason'], 'dry-run')
        self.download.assert_not_called()
        self.assertEqual(self.run_manifest(apply=True)['counts']['applied'], 1)

    def test_bom_preserves_strict_parsing_and_counts_toward_byte_limit(self):
        manifest = self.manifest(self.block(GOOD))
        raw = BOM_UTF8 + json.dumps(manifest).encode('utf-8')
        self.path.write_bytes(raw)
        with patch.object(backfill_manifest, 'MAX_MANIFEST_BYTES', len(raw)):
            self.assertEqual(self.run_manifest()['outcomes'][0]['reason'], 'dry-run')
        with patch.object(backfill_manifest, 'MAX_MANIFEST_BYTES', len(raw) - 1):
            self.assertEqual(self.run_manifest(code=2)['error'], 'manifest-too-large')
        invalid = (
            (b'{"secret-query": 1, "secret-query": 2}', 'duplicate-json-key'),
            (b'{"secret-query":', 'malformed-json'),
            (b'\xff', 'malformed-json'),
            (BOM_UTF8 + b'{}', 'malformed-json'),
            (json.dumps({**manifest, 'secret-query': True}).encode('utf-8'), 'invalid-manifest-structure'),
        )
        for payload, reason in invalid:
            with self.subTest(reason=reason):
                self.path.write_bytes(BOM_UTF8 + payload)
                self.assertEqual(self.run_manifest(apply=True, code=2)['error'], reason)
        self.download.assert_not_called()

    def test_strict_manifest_rejects_malformed_unapproved_and_unsupported_entries(self):
        valid = self.manifest(self.block(GOOD))
        invalid_entries = (
            ('unsupported-manifest-version', lambda m: m.update(schema_version=True)),
            ('invalid-manifest-structure', lambda m: m.update(extra='secret-query')),
            ('invalid-block-uuid', lambda m: m['blocks'][0].update(block='malformed')),
            ('origin-review-required', lambda m: m['blocks'][0].update(provenance='unverified_origin')),
            ('unsupported-block-type', lambda m: m['blocks'][0].update(block_type='QUIZ')),
            ('unsupported-execution-field', lambda m: m['blocks'][0]['references'][0].update(field='template')),
            ('invalid-reference-element', lambda m: m['blocks'][0]['references'][0].update(element=True)),
            ('invalid-reference-hash', lambda m: m['blocks'][0]['references'][0].update(reference_hash=GOOD)),
            ('invalid-content-fingerprint', lambda m: m['blocks'][0].update(content_fingerprint='short')),
            ('invalid-block-entry', lambda m: m['blocks'][0].pop('content_fingerprint')),
        )
        for reason, modify in invalid_entries:
            with self.subTest(reason=reason):
                manifest = deepcopy(valid)
                modify(manifest)
                self.assertEqual(self.run_manifest(manifest, apply=True, code=2)['error'], reason)
        for raw, reason in ((b'{"secret-query": 1, "secret-query": 2}', 'duplicate-json-key'),
                            (b'{"bad":', 'malformed-json'), (b'\xff', 'malformed-json')):
            self.path.write_bytes(raw)
            self.assertEqual(self.run_manifest(code=2)['error'], reason)
        self.download.assert_not_called()

    def test_duplicates_conflicts_and_input_limits(self):
        block = self.block(GOOD, BAD)
        second = self.block(GOOD, number=2)
        valid = self.manifest(block, second)
        duplicate = deepcopy(valid)
        duplicate['blocks'].append(deepcopy(duplicate['blocks'][0]))
        self.assertEqual(self.run_manifest(duplicate, code=2)['error'], 'duplicate-block-entry')
        for hash_value in (valid['blocks'][0]['references'][0]['reference_hash'], 'a' * 64):
            duplicate = deepcopy(valid)
            refs = duplicate['blocks'][0]['references']
            refs.append({**refs[0], 'reference_hash': hash_value})
            self.assertEqual(self.run_manifest(duplicate, code=2)['error'], 'duplicate-reference-occurrence')
        with patch.object(backfill_manifest, 'MAX_MANIFEST_BYTES', 16):
            self.assertEqual(self.run_manifest(valid, code=2)['error'], 'manifest-too-large')
        for key, reason in (('max_blocks', 'manifest-block-limit'), ('max_findings', 'manifest-reference-limit')):
            with patch.dict(backfill_manifest.SCAN_LIMITS, {key: (1, None)}):
                self.assertEqual(self.run_manifest(valid, code=2)['error'], reason)
        self.download.assert_not_called()

    def test_wrong_course_and_mixed_stale_review_block_entire_apply(self):
        valid_block = self.block(GOOD)
        stale_block = self.block(GOOD, number=2)
        reviewed = self.manifest(valid_block, stale_block)
        mismatched = {**reviewed, 'course': str(UUID(int=1))}
        self.assertEqual(self.run_manifest(mismatched, apply=True, code=2)['error'], 'manifest-course-mismatch')
        other = Course.objects.create(title='Other course', author=self.owner)
        other_lesson = Lesson.objects.create(course=other, title='Other lesson', order_index=1)
        foreign_block = self.block(GOOD, lesson=other_lesson)
        foreign_entry = self.manifest(foreign_block, course=other)['blocks'][0]
        wrong = self.run_manifest({**reviewed, 'blocks': [foreign_entry]}, apply=True, code=2)
        self.assertEqual(wrong['outcomes'][0]['reason'], 'block-scope-changed')
        Block.objects.filter(pk=stale_block.pk).update(content={**stale_block.content, 'extra': 'new text'})
        with patch.object(command, 'backfill_reviewed_images') as apply:
            report = self.run_manifest(reviewed, apply=True, code=2)
        apply.assert_not_called()
        self.assertEqual([item['reason'] for item in report['outcomes']], ['dry-run', 'stale-content-review'])
        self.assertEqual(Block.objects.get(pk=valid_block.pk).content, valid_block.content)
        self.download.assert_not_called()

    def test_reference_must_match_and_legacy_and_publication_are_checked(self):
        block = self.block(GOOD, imported=False)
        reviewed = self.manifest(block, approved_legacy=(block,))
        forged_origin = deepcopy(reviewed)
        forged_origin['blocks'][0]['provenance'] = 'recorded_import'
        rejected = self.run_manifest(forged_origin, apply=True, code=2)
        self.assertEqual(rejected['outcomes'][0]['reason'], 'origin-changed')
        wrong_hash = deepcopy(reviewed)
        wrong_hash['blocks'][0]['references'][0]['reference_hash'] = 'a' * 64
        rejected = self.run_manifest(wrong_hash, apply=True, code=2)
        self.assertEqual(rejected['outcomes'][0]['reason'], 'reference-review-mismatch')
        Course.objects.filter(pk=self.course.pk).update(is_published=True)
        rejected = self.run_manifest(reviewed, apply=True, code=2)
        self.assertEqual(rejected['outcomes'][0]['reason'], 'course-unavailable')
        self.download.assert_not_called()
        Course.objects.filter(pk=self.course.pk).update(is_published=False)
        self.assertEqual(self.run_manifest(reviewed, apply=True)['counts']['applied'], 1)
        self.assertFalse(StepikImportSource.objects.filter(block=block).exists())

    def test_partial_outcomes_stale_replay_fresh_review_and_lock_contention(self):
        block = self.block(GOOD, BAD)
        manifest = self.manifest(block)
        with localization.localization_slot() as fd:
            self.assertIsNotNone(fd)
            busy = self.run_manifest(manifest, apply=True, code=3)
        self.assertEqual(busy['phase'], 'apply')
        self.assertEqual({item['reason'] for item in busy['outcomes']}, {'localization-busy'})
        self.assertEqual(busy['counts']['deferred'], 2)
        self.download.assert_not_called()

        result = self.run_manifest(manifest, apply=True, code=3)
        self.assertEqual((result['counts']['applied'], result['counts']['failed']), (1, 1))
        self.download.reset_mock()
        stale = self.run_manifest(manifest, apply=True, code=2)
        self.assertEqual(stale['counts']['conflicted'], 2)
        self.download.assert_not_called()
        fresh = self.manifest(block)
        self.assertEqual(len(fresh['blocks'][0]['references']), 1)
        self.assertEqual(self.run_manifest(fresh)['outcomes'][0]['reason'], 'dry-run')
