from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.urls import reverse
from PIL import Image
from rest_framework.test import APITestCase

from . import stepik_client
from .models import Block, Course, CourseEdit, Lesson
from .stepik_media import localization as media
from .test_stepik_downloader import normalize_fixture_png
from .test_stepik_import import StepikUploadSetup, choice_fixture, formatted_fill_fixture


GOOD = 'https://ucarecdn.stepik.net/synthetic?a=1&b=2'
BAD = 'https://ucarecdn.stepik.net/missing?private=query'


def theory(html):
    return {'id': 73, 'block': {'name': 'text', 'text': html, 'options': {}, 'source': {}}}


def img(url):
    return f'<img src="{url}">'


class StepikLocalizationTests(StepikUploadSetup, APITestCase):
    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.private = root / 'private'
        self.enterContext(self.settings(STEPIK_IMAGE_ROOT=self.private))
        source, normalized = root / 'fixture.jpg', root / 'fixture.png'
        Image.new('RGB', (8, 8), 'blue').save(source)
        self.result = {**normalize_fixture_png(source, normalized), 'path': str(normalized), 'downloaded_bytes': 8}
        self.png = normalized.read_bytes()
        self.atomic_depth = len(connection.atomic_blocks)
        self.downloads = self.enterContext(patch.object(media, 'download_image', side_effect=self.download))
        cache.set(f'stepik:access:{self.author.pk}', 'synthetic-token')

    @contextmanager
    def download(self, url, **options):
        self.assertEqual(len(connection.atomic_blocks), self.atomic_depth)
        yield {'error': 'http_status'} if url == BAD else self.result

    def image_path(self, block):
        return reverse('stepik-image', kwargs={'block_id': block.id, 'digest': self.result['sha256']})

    def test_file_preview_and_confirm_preserve_html_and_serve_normalized_png(self):
        source = ('<!-- <img src="https://ucarecdn.stepik.net/comment"> -->\n'
                  '<p><a href="' + GOOD + '">Link &amp; title</a></p>'
                  "<IMG alt='example src=untouched > still alt' SRC = '//UCARECDN.STEPIK.NET:443/synthetic?a=1&amp;b=2' width=8 />"
                  '\n' + img(GOOD))
        response = self.upload(theory(source), 'preview')
        self.assertEqual(response.status_code, 200, response.data)
        self.downloads.assert_not_called()
        self.assertFalse(self.private.exists())
        response = self.upload(theory(source))
        self.assertEqual(response.status_code, 201, response.data)
        block = Block.objects.get(pk=response.data['block']['id'])
        path = self.image_path(block)
        expected = source.replace("'//UCARECDN.STEPIK.NET:443/synthetic?a=1&amp;b=2'", f"'{path}'")
        self.assertEqual(block.content['html'], expected.replace(f'src="{GOOD}"', f'src="{path}"'))
        self.assertEqual(block.stepik_import_source.source_step_id, 73)
        self.assertEqual(block.stepik_import_source.method, 'file')
        self.assertEqual([call.args for call in self.downloads.call_args_list], [(GOOD,)])
        self.client.force_authenticate(self.student)
        response = self.client.get(path)
        self.assertEqual((response.status_code, response.content), (200, self.png))

    def test_link_confirmation_keeps_failed_references_and_is_single_use(self):
        endpoint = self.url + 'link/'
        source = theory(img(GOOD) + img(BAD) * 2)
        with patch.object(stepik_client, 'request_json', return_value={'step-sources': [source]}):
            preview = self.client.post(endpoint, {'mode': 'preview', 'url': 'https://stepik.org/step/73'}, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.downloads.assert_not_called()
        confirmation = {'mode': 'import', 'preview_id': preview.data['preview_id']}
        response = self.client.post(endpoint, confirmation, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        block = Block.objects.get(pk=response.data['block']['id'])
        self.assertEqual(block.content['html'], img(self.image_path(block)) + img(BAD) * 2)
        self.assertEqual(block.stepik_import_source.identity_status, 'api_verified')
        self.assertIn(media.UNAVAILABLE, response.data['report']['warnings'])
        self.assertNotIn('private=query', str(response.data['report']['warnings']))
        self.assertEqual(self.client.post(endpoint, confirmation, format='json').status_code, 400)
        self.assertEqual([call.args for call in self.downloads.call_args_list], [(GOOD,), (BAD,)])

    def test_lesson_shares_downloads_and_replays_warnings_without_creating_again(self):
        endpoint = f'/api/courses/{self.course.pk}/import-stepik/lesson/'
        quiz = choice_fixture()
        quiz['block']['source']['options'][0]['text'] = img(GOOD)
        replies = [{'lessons': [{'id': 9, 'title': 'Localized lesson', 'steps': [73, 74]}]},
                   {'step-sources': [theory(img(GOOD) + img(BAD))]}, {'step-sources': [{**quiz, 'id': 74}]}]
        with patch.object(stepik_client, 'request_json', side_effect=replies):
            preview = self.client.post(endpoint, {'mode': 'preview', 'url': 'https://stepik.org/lesson/9'}, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.downloads.assert_not_called()
        confirmation = {'mode': 'import', 'preview_id': preview.data['preview_id']}
        response = self.client.post(endpoint, confirmation, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        blocks = list(Lesson.objects.get(pk=response.data['lesson']['id']).blocks.order_by('order_index'))
        self.assertEqual([block.stepik_import_source.source_position for block in blocks], [1, 2])
        self.assertEqual(blocks[0].content['html'], img(self.image_path(blocks[0])) + img(BAD))
        self.assertEqual(blocks[1].content['options'][0], img(self.image_path(blocks[1])))
        self.assertEqual(blocks[1].content['correct_answer'], 1)
        self.assertEqual(len(list(self.private.rglob('*.png'))), 1)
        replay = self.client.post(endpoint, confirmation, format='json')
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.data, response.data)
        self.assertEqual([call.args for call in self.downloads.call_args_list], [(GOOD,), (BAD,)])

    def test_formatted_fill_preserves_literal_answers_and_sampled_options_localize(self):
        source = formatted_fill_fixture()
        template = source['block']['source']['components']
        text = next(component for component in template if component['type'] == 'text')
        text['text'] += '\n' + img(GOOD)
        response = self.upload(source)
        self.assertEqual(response.status_code, 201, response.data)
        block = Block.objects.get(pk=response.data['block']['id'])
        self.assertIn(img(self.image_path(block)), block.content['template'])
        self.assertIn('{{', block.content['template'])

        self.downloads.reset_mock()
        quiz = choice_fixture(multiple=True)
        quiz['block']['source']['sample_size'] = 2
        quiz['block']['source']['options'][0]['text'] = img(GOOD)
        response = self.upload(quiz)
        self.assertEqual(response.status_code, 201, response.data)
        quiz_block = Block.objects.get(pk=response.data['block']['id'])
        self.assertEqual(quiz_block.content['options'][0], img(self.image_path(quiz_block)))
        self.assertEqual(quiz_block.content['sample_size'], 2)
        self.assertEqual([call.args for call in self.downloads.call_args_list], [(GOOD,)])

    def test_fill_localization_keeps_original_template_if_rewrite_exceeds_masked_limit(self):
        from .stepik_import import convert_step_source

        source = formatted_fill_fixture()
        components = source['block']['source']['components']
        components[-1]['text'] += img(GOOD)
        original, _ = convert_step_source(source)
        target_length = 65535 - (len(self.image_path(self.existing)) - len(GOOD))
        components[-1]['text'] += 'x' * (target_length - len(original['template']))
        original, _ = convert_step_source(source)
        response = self.upload(source)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['block']['content'], original)
        self.assertIn(media.UNAVAILABLE, response.data['report']['warnings'])

    def test_course_state_is_rechecked_after_download(self):
        @contextmanager
        def publish(*args, **kwargs):
            Course.objects.filter(pk=self.course.pk).update(is_published=True)
            yield self.result

        self.downloads.side_effect = publish
        response = self.upload(theory(img(GOOD)))
        self.assertEqual(response.status_code, 400, response.data)
        self.assert_untouched()
        self.assertFalse(CourseEdit.objects.exists())

    def test_storage_failure_keeps_the_reference_and_imports_the_block(self):
        with patch.object(media, 'store_image', side_effect=media.ImageStorageError('storage_io')):
            response = self.upload(theory(img(GOOD)))
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['block']['content']['html'], img(GOOD))
        self.assertIn(media.UNAVAILABLE, response.data['report']['warnings'])

    def test_distinct_url_budget_preserves_remaining_references(self):
        other = 'https://ucarecdn.stepik.net/other'
        with patch.object(media, 'OPERATION_URLS', 1):
            response = self.upload(theory(img(GOOD) + img(other) + img(GOOD)))
        self.assertEqual(response.status_code, 201, response.data)
        block = Block.objects.get(pk=response.data['block']['id'])
        self.assertEqual(block.content['html'], img(self.image_path(block)) + img(other) + img(self.image_path(block)))
        self.assertIn(media.URL_LIMIT, response.data['report']['warnings'])
        self.assertEqual(self.downloads.call_count, 1)

    def test_byte_budget_charges_failed_transfers_and_clips_last_worker(self):
        with patch.object(media, 'OPERATION_BYTES', 12):
            response = self.upload(theory(img(GOOD) + img(BAD) + img('https://ucarecdn.stepik.net/third')))
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual([call.kwargs['byte_budget'] for call in self.downloads.call_args_list], [12, 4])
        self.assertIn(media.BYTE_LIMIT, response.data['report']['warnings'])
        self.assertIn(img(BAD), response.data['block']['content']['html'])

    def test_deadline_prevents_storing_late_results_and_starting_more_workers(self):
        now = [100.0]

        @contextmanager
        def late(*args, **kwargs):
            now[0] = kwargs['deadline']
            yield self.result

        self.downloads.side_effect = late
        with patch.object(media, 'monotonic', side_effect=lambda: now[0]):
            response = self.upload(theory(img(GOOD) + img(BAD)))
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIn(media.TIME_LIMIT, response.data['report']['warnings'])
        self.assertEqual(response.data['block']['content']['html'], img(GOOD) + img(BAD))
        self.assertEqual(self.downloads.call_args.kwargs['deadline'], 160)
        self.assertEqual(self.downloads.call_count, 1)
        self.assertFalse(list(self.private.rglob('*.png')))

    def test_cross_process_admission_and_busy_import_fallback(self):
        child = '''
import sys
from django.conf import settings
from api.stepik_media.localization import localization_slot
settings.STEPIK_IMAGE_ROOT = sys.argv[1]
with localization_slot() as fd:
    print('acquired' if fd is not None else 'busy')
'''

        def child_status():
            return subprocess.check_output([sys.executable, '-c', child, str(self.private)], timeout=20, text=True).strip()

        with media.localization_slot() as slot:
            self.assertIsNotNone(slot)
            self.assertEqual(child_status(), 'busy')
            response = self.upload(theory(img(GOOD)))
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIn(media.BUSY, response.data['report']['warnings'])
        self.assertEqual(response.data['block']['content']['html'], img(GOOD))
        self.downloads.assert_not_called()
        self.assertEqual(child_status(), 'acquired')
