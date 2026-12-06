import base64
import json
import os
from unittest import skipUnless
from unittest.mock import patch
from email import policy
from email.parser import BytesParser
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urljoin
from zipfile import ZipFile

from bs4 import BeautifulSoup
from django.core.management import call_command, CommandError
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from api.course_export.assets import ExportTooLarge
from api.course_export.snapshot import extract_course
from api.course_export.writers import write_mhtml, write_zip
from api.models import Block, Course, Lesson, Progress, User
from api.stepik_media.storage import read_image, store_image
from api.test_stepik_downloader import normalize_fixture_png


PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jN1kAAAAASUVORK5CYII=')


class CourseExportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        author = User.objects.create_user(username='teacher')
        cls.course = Course.objects.create(title='Строки / Strings', description='About this course', author=author,
                                          price='1234.50', cover='covers/picture.png', tagline='Start here')
        cls.last = Lesson.objects.create(course=cls.course, title='CON / ..', order_index=12)
        cls.first = Lesson.objects.create(course=cls.course, title=cls.last.title, order_index=3, is_preview=True)
        cls.contents = {
            'TEXT': {'html': '<p><em>Theory</em><img src="http://testserver/media/lesson_images/picture.png"></p>'
                             '<img src="https://elsewhere.invalid/out.png" alt="external">'
                             '<img src="/media/absent.png" alt="missing"><script>BAD_SCRIPT()</script>'},
            'CODE': {'prompt': 'Print the result', 'starter_code': 'print("<code>")', 'solution': 'PRIVATE_SOLUTION',
                     'header': 'PRIVATE_HEADER', 'footer': 'PRIVATE_FOOTER', 'output_comparison': 'unordered_lines',
                     'tests': [{'input': 'example', 'expected': 'visible', 'visible': True, 'extra': 'PRIVATE_EXTRA'},
                               {'input': 'PRIVATE_INPUT', 'expected': 'PRIVATE_OUTPUT', 'visible': False}]},
            'QUIZ': {'question': '<b>Choose</b>', 'options': ['one', 'two'], 'multiple_answers': True,
                     'correct_answers': [1], 'shuffle_options': False, 'explanation': 'PRIVATE_EXPLANATION'},
            'FILL': {'prompt': 'Fill here', 'template': 'print({{PRIVATE_FILL}})', 'case_sensitive': True},
            'SORT': {'prompt': 'Sort here', 'items': [{'id': 'z', 'text': 'last'}, {'id': 'a', 'text': 'first'}],
                     'feedback_correct': 'PRIVATE_SORT'},
            'MATCH': {'prompt': 'Match here', 'pairs': [{'left': {'id': 'a', 'text': 'left item'},
                                                       'right': {'id': 'b', 'text': 'right item'}}]},
            'TABLE': {'prompt': 'Table here', 'columns': [{'id': 'c', 'text': 'column'}],
                      'rows': [{'id': 'r', 'text': 'row'}], 'correct_cells': {'r': ['c']}},
        }
        for index, (kind, content) in reversed(list(enumerate(cls.contents.items(), 1))):
            block = Block.objects.create(lesson=cls.first, order_index=index * 2, type=kind, content=content)
        learner = User.objects.create_user(username='PRIVATE_STUDENT')
        Progress.objects.create(student=learner, block=block, lesson=cls.first, answer={'code': 'PRIVATE_SUBMISSION'})
        Block.objects.create(lesson=cls.last, order_index=1, type='FUTURE', content={'raw': 'PRIVATE_FUTURE'})

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        media = self.root / 'media'
        self.enterContext(override_settings(MEDIA_ROOT=media, MEDIA_URL='/media/', ALLOWED_HOSTS=['testserver'],
                                            STEPIK_IMAGE_ROOT=self.root / 'private-images'))
        for name in ['covers/picture.png', 'lesson_images/picture.png']:
            file = media / name
            file.parent.mkdir(parents=True)
            file.write_bytes(PNG)
        self.err = StringIO()

    def private_png(self, *courses):
        source, output = self.root / 'source.jpg', self.root / 'normalized.png'
        Image.new('RGB', (8, 8), 'blue').save(source)
        result = normalize_fixture_png(source, output)
        for course in courses:
            store_image(course.pk, {**result, 'path': str(output.resolve())})
        return result['sha256'], output.read_bytes()

    @staticmethod
    def private_url(block, digest):
        return reverse('stepik-image', kwargs={'block_id': block.pk, 'digest': digest})

    def add_private_step(self, digest, *, position=70):
        block = Block.objects.create(lesson=self.first, order_index=position, type='TEXT', content={})
        url = self.private_url(block, digest)
        block.content = {'html': f'<p><b>Stepik diagram</b><img src="{url}" alt="offline Stepik fixture"></p>'}
        block.save(update_fields=['content'])
        return block, url

    def zip_snapshot(self, author=False, **options):
        stream = BytesIO()
        course = extract_course(str(self.course.pk), author, self.err.write)
        write_zip(stream, course, self.err.write, lambda _: None, **options)
        return ZipFile(stream)

    def export(self, fmt='folder', *flags, identifier=None):
        return Path(call_command('export_course', identifier or str(self.course.pk), '--format', fmt,
                                 '--output-dir', str(self.root / 'output'), *flags, stdout=StringIO(), stderr=self.err))

    def read_folder(self, root):
        manifest = json.loads((root / 'course.json').read_text('utf-8'))
        lessons = []
        steps = []
        for relative in manifest['lessons']:
            path = root / relative
            lesson = json.loads(path.read_text('utf-8'))
            lessons.append(lesson)
            steps.extend(json.loads((path.parent / name).read_text('utf-8')) for name in lesson['steps'])
        return manifest, lessons, steps

    def test_author_folder_preserves_metadata_order_and_original_configurations(self):
        root = self.export('folder', '--author-materials', identifier=self.course.slug)
        manifest, lessons, steps = self.read_folder(root)
        self.assertEqual((manifest['schema_version'], manifest['audience'], manifest['price']), (1, 'author', '1234.50'))
        self.assertEqual(manifest['id'], str(self.course.pk))
        self.assertEqual([row['id'] for row in lessons], [str(self.first.pk), str(self.last.pk)])
        self.assertEqual([row['order_index'] for row in lessons], [3, 12])
        self.assertTrue(lessons[0]['is_preview'])
        self.assertEqual(lessons[0]['steps'], ['01_text.step', '02_code.step', '03_choice.step', '04_fill-blanks.step',
                                              '05_sorting.step', '06_matching.step', '07_table.step'])
        self.assertEqual([s['order_index'] for s in steps[:-1]], [2, 4, 6, 8, 10, 12, 14])
        self.assertEqual({s['type']: s['content'] for s in steps[:-1]}, self.contents)
        self.assertEqual(steps[-1]['content'], {'raw': 'PRIVATE_FUTURE'})
        self.assertNotIn('PRIVATE_STUDENT', str((manifest, steps)))
        self.assertNotIn('PRIVATE_SUBMISSION', str((manifest, steps)))
        self.assertEqual(len(list((root / 'assets').iterdir())), 1)
        self.assertEqual((root / manifest['cover_asset']).read_bytes(), PNG)
        self.assertEqual(manifest['assets']['http://testserver/media/lesson_images/picture.png'], manifest['cover_asset'])
        self.assertIsNone(manifest['assets']['/media/absent.png'])
        self.assertIn(str(self.last.pk), self.err.getvalue())

    def test_learner_folder_only_keeps_display_fields(self):
        manifest, _, steps = self.read_folder(self.export())
        self.assertEqual(manifest['audience'], 'learner')
        self.assertNotIn('PRIVATE_', str(steps))
        self.assertEqual(steps[1]['content']['tests'], [{'input': 'example', 'expected': 'visible'}])
        self.assertNotIn('correct_answers', steps[2]['content'])
        self.assertEqual(steps[3]['content']['template'], 'print({{}})')
        self.assertEqual(steps[4]['content']['items'][0]['id'], 'a')
        self.assertNotIn('pairs', steps[5]['content'])
        self.assertNotIn('correct_cells', steps[6]['content'])
        self.assertIsNone(steps[-1]['content'])

    def test_formatted_fill_keeps_layout_and_masks_alternatives_in_learner_exports(self):
        content = {'template_format': 'html', 'template': '<p><code>result = {{PRIVATE_A|PRIVATE_B}}</code>'
                   '<br><img src="/media/lesson_images/picture.png" alt="diagram">{{PRIVATE_C}}</p>'}
        Block.objects.create(lesson=self.last, order_index=2, type='FILL', content=content)
        manifest, _, steps = self.read_folder(self.export())
        public = steps[-1]['content']
        self.assertEqual(public['template_format'], 'html')
        self.assertEqual(public['template'], content['template'].replace('PRIVATE_A|PRIVATE_B', '').replace('PRIVATE_C', ''))
        self.assertIn('/media/lesson_images/picture.png', manifest['assets'])
        archive = BytesParser(policy=policy.default).parsebytes(self.export('mhtml').read_bytes())
        doc = list(archive.iter_parts())[1].get_content()
        self.assertNotIn('PRIVATE_', doc)
        soup = BeautifulSoup(doc, 'html.parser')
        code = soup.find('code', string='result = ____')
        self.assertEqual(code.find_next_sibling().name, 'br')
        self.assertEqual(code.parent.img['alt'], 'diagram')
        self.assertEqual(code.parent.img.next_sibling, '____')
        _, _, author_steps = self.read_folder(self.export('folder', '--author-materials'))
        self.assertEqual(author_steps[-1]['content'], content)

    def test_mhtml_offline_resources_and_readable_content(self):
        archive = self.export('mhtml').read_bytes()
        msg = BytesParser(policy=policy.default).parsebytes(archive)
        self.assertEqual(msg.get_content_type(), 'multipart/related')
        root, document, image = list(msg.iter_parts())
        self.assertEqual(msg.get_param('start'), root['Content-ID'])
        shell = BeautifulSoup(root.get_content(), 'html.parser')
        self.assertEqual(shell.title.string, self.course.title)
        self.assertEqual(shell.iframe['src'], document['Content-Location'])
        html = document.get_content()
        soup = BeautifulSoup(html, 'html.parser')
        self.assertEqual(soup.title.string, self.course.title)
        for link, lesson in zip(soup.select('nav a'), [self.first, self.last], strict=True):
            anchor = f'lesson-{lesson.pk}'
            self.assertEqual(link['href'], '#' + anchor)
            self.assertEqual(len(soup.find_all(id=anchor)), 1)
            self.assertEqual(soup.find(id=anchor).name, 'h2')
        self.assertEqual(len(soup.select('article')), 8)
        self.assertEqual(soup.em.string, 'Theory')
        for expected in ['About this course', 'print("<code>")', 'example', 'visible', 'Choose', 'print(____)',
                         'Sort here', 'Match here', 'left item', 'Table here', 'column', 'external', 'missing']:
            self.assertIn(expected, soup.get_text())
        self.assertNotIn('PRIVATE_', html)
        self.assertNotIn('BAD_SCRIPT', html)
        self.assertEqual(len(soup.select('img')), 2)
        for img in soup.select('img'):
            self.assertEqual(urljoin(document['Content-Location'], img['src']), image['Content-Location'])
        self.assertEqual(image.get_content_type(), 'image/png')
        self.assertIn(b'Content-Location: ' + image['Content-Location'].encode('ascii') + b'\r\n', archive)
        self.assertEqual(image.get_payload(decode=True), PNG)
        self.assertFalse(soup.select('script, iframe, link, [srcset]'))
        self.assertIn('asset unavailable', self.err.getvalue())

    def test_private_png_is_available_offline_and_deduplicated_in_both_formats(self):
        digest, png = self.private_png(self.course)
        block, first = self.add_private_step(digest)
        quiz = Block.objects.create(lesson=self.first, order_index=71, type='QUIZ', content={})
        second = self.private_url(quiz, digest)
        quiz.content = {'question': 'Choose', 'options': [f'<img src="{second}" alt="sample">', 'other', 'undrawn'],
                        'multiple_answers': True, 'sample_size': 2, 'correct_answers': [0]}
        quiz.save(update_fields=['content'])
        Block.objects.create(lesson=self.first, order_index=69, type='TEXT',
                             content={'html': f'<img src="{first}" alt="wrong block">'})
        relative = f'assets/{digest}.png'
        with patch('api.block_content.sample_indices', return_value=[0, 1]), \
                patch('api.course_export.assets.read_image', wraps=read_image) as read:
            for author in (False, True):
                with self.zip_snapshot(author, asset_limit=len(PNG) + len(png)) as archive:
                    manifest = json.loads(archive.read('course.json'))
                    self.assertEqual(manifest['assets'][first], relative)
                    self.assertEqual(manifest['assets'][second], relative)
                    self.assertEqual(manifest['asset_types'][relative], 'image/png')
                    self.assertEqual(archive.read(relative), png)
                    steps = {row['id']: row['content'] for name in archive.namelist() if name.endswith('.step')
                             for row in [json.loads(archive.read(name))]}
                    self.assertEqual(steps[str(block.pk)], block.content)
                    self.assertEqual(steps[str(quiz.pk)]['options'][0], quiz.content['options'][0])
                    self.assertEqual('undrawn' in steps[str(quiz.pk)]['options'], author)
                    self.assertEqual('correct_answers' in steps[str(quiz.pk)], author)
            archive = BytesParser(policy=policy.default).parsebytes(self.export('mhtml').read_bytes())
        self.assertEqual(read.call_count, 3)  # Once per artifact despite two block URLs.
        _, document, *assets = archive.iter_parts()
        soup = BeautifulSoup(document.get_content(), 'html.parser')
        img_sources = [soup.find('img', alt=label)['src'] for label in ('offline Stepik fixture', 'sample')]
        self.assertEqual(img_sources, [relative, relative])
        location = urljoin(document['Content-Location'], relative)
        matching = [part for part in assets if part['Content-Location'] == location]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0].get_payload(decode=True), png)
        self.assertNotIn('/stepik-images/', document.get_content())
        self.assertNotIn('undrawn', document.get_content())
        self.assertIn('Изображение недоступно: wrong block', soup.get_text())

    def test_missing_and_out_of_scope_private_images_are_reported_without_reading_other_courses(self):
        other = Course.objects.create(author=self.course.author, title='Other course')
        lesson = Lesson.objects.create(course=other, title='Other lesson', order_index=1)
        foreign_block = Block.objects.create(lesson=lesson, order_index=1, type='TEXT', content={})
        digest, _ = self.private_png(other)
        foreign_url = self.private_url(foreign_block, digest)
        foreign_block.content = {'html': f'<img src="{foreign_url}">'}
        foreign_block.save(update_fields=['content'])
        block, missing = self.add_private_step(digest)
        block.content['html'] += f'<img src="{foreign_url}" alt="wrong course">'
        block.save(update_fields=['content'])

        with self.zip_snapshot() as archive:
            manifest = json.loads(archive.read('course.json'))
            self.assertIsNone(manifest['assets'][missing])
            self.assertIsNone(manifest['assets'][foreign_url])
            self.assertNotIn(f'assets/{digest}.png', archive.namelist())
        archive = BytesParser(policy=policy.default).parsebytes(self.export('mhtml').read_bytes())
        doc = list(archive.iter_parts())[1].get_content()
        self.assertIn('Изображение недоступно: offline Stepik fixture', doc)
        self.assertIn('Изображение недоступно: wrong course', doc)
        self.assertNotIn('/stepik-images/', doc)
        self.assertIn('private Stepik image missing or invalid', self.err.getvalue())
        self.assertIn('private Stepik image outside this step', self.err.getvalue())

    def test_private_pngs_count_toward_both_asset_budgets(self):
        digest, png = self.private_png(self.course)
        self.add_private_step(digest)
        options = {'asset_limit': len(PNG) + len(png) - 1}
        with self.assertRaises(ExportTooLarge):
            self.zip_snapshot(**options)
        course = extract_course(str(self.course.pk), False, self.err.write)
        with self.assertRaises(ExportTooLarge):
            write_mhtml(BytesIO(), course, self.err.write, lambda _: None, **options)

    def test_cli_learner_exports_with_private_images_refuse_public_output(self):
        digest, _ = self.private_png(self.course)
        self.add_private_step(digest)
        output = self.root / 'media' / 'exports'
        for fmt in ('folder', 'mhtml'):
            with self.assertRaisesMessage(CommandError, 'private output directory'):
                call_command('export_course', self.course.slug, '--format', fmt, '--output-dir', str(output))
        self.assertFalse(output.exists())

    @skipUnless(os.environ.get('UCHEBUS_TEST_MHTML_BROWSERS'), 'opt-in Chrome and Edge integration test')
    def test_syllabus_click_scrolls_in_the_same_offline_document(self):
        import asyncio
        from playwright.sync_api import sync_playwright

        digest, _ = self.private_png(self.course)
        self.add_private_step(digest)

        # Enough space before and after the heading to distinguish a real jump
        # from a click that merely leaves a short document in the viewport.
        for lesson in (self.first, self.last):
            Block.objects.create(lesson=lesson, order_index=100, type='TEXT',
                                 content={'html': '<p>Lesson material</p>' * 80})
        path = self.export('mhtml').rename(self.root / 'Курс offline.mhtml')
        if os.name == 'nt':
            # Daphne selects a Windows event loop without subprocess support.
            # Playwright launches a driver process; restore Daphne's policy after the test.
            self.addCleanup(asyncio.set_event_loop_policy, asyncio.get_event_loop_policy())
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        with sync_playwright() as playwright:
            for channel in os.environ['UCHEBUS_TEST_MHTML_BROWSERS'].split(','):
                with self.subTest(channel=channel):
                    browser = playwright.chromium.launch(channel=channel.strip())
                    try:
                        page = browser.new_page(offline=True, viewport={'width': 900, 'height': 600})
                        page.goto(path.as_uri())
                        opened_url = page.url
                        frame = page.frame_locator('iframe')
                        heading = frame.locator(f'h2[id="lesson-{self.last.pk}"]')
                        top = 'el => el.getBoundingClientRect().top'
                        self.assertGreater(heading.evaluate(top), 600)
                        self.assertGreater(frame.locator('img').first.evaluate('el => el.naturalWidth'), 0)
                        self.assertEqual(frame.get_by_alt_text('offline Stepik fixture').evaluate('el => el.naturalWidth'), 8)
                        document_requests = []
                        page.on('request', lambda r: document_requests.append(r.url) if r.is_navigation_request() else None)
                        frame.locator('nav a').last.click()
                        self.assertTrue(heading.evaluate('el => document.querySelector(":target") === el'))
                        self.assertAlmostEqual(heading.evaluate(top), 0, delta=2)
                        self.assertEqual(document_requests, [])
                        self.assertEqual(page.url, opened_url)
                        self.assertEqual(page.title(), self.course.title)
                    finally:
                        browser.close()

    def test_command_errors_and_existing_destination(self):
        with self.assertRaisesMessage(CommandError, 'only with --format folder'):
            self.export('mhtml', '--author-materials')
        with self.assertRaisesMessage(CommandError, 'Course not found'):
            self.export(identifier='unknown-course')
        self.export()
        with self.assertRaisesMessage(CommandError, 'already exists'):
            self.export()
        self.assertEqual(len(list((self.root / 'output').iterdir())), 1)

    def test_asset_boundaries_and_static_lookup(self):
        static = self.root / 'static'
        static.mkdir()
        (static / 'example.png').write_bytes(PNG)
        (self.root / 'secret.txt').write_bytes(b'PRIVATE_FILESYSTEM')
        Block.objects.create(lesson=self.last, order_index=2, type='TEXT', content={'html':
            '<img src="/media/%2e%2e/secret.txt"><img src="file:///secret.txt">'
            '<img src="https://other.invalid/media/lesson_images/picture.png"><img src="/static/example.png">'})
        with override_settings(STATICFILES_DIRS=[static]):
            manifest, _, _ = self.read_folder(self.export())
        refs = manifest['assets']
        self.assertEqual(refs['/static/example.png'], manifest['cover_asset'])
        for ref in ('/media/%2e%2e/secret.txt', 'file:///secret.txt', 'https://other.invalid/media/lesson_images/picture.png'):
            self.assertIsNone(refs[ref])

    def test_writer_error_leaves_no_partial_export(self):
        with patch('api.course_export.writers.write_json', side_effect=OSError('disk full')):
            with self.assertRaisesMessage(CommandError, 'disk full'):
                self.export()
        self.assertEqual(list((self.root / 'output').iterdir()), [])
        self.assertTrue(self.export().is_dir())

    def test_author_export_refuses_web_served_destination(self):
        with self.assertRaisesMessage(CommandError, 'private output directory'):
            call_command('export_course', self.course.slug, '--format', 'folder', '--author-materials',
                         '--output-dir', str(self.root / 'media' / 'exports'))


    def test_direct_zip_matches_folder_for_all_types_and_audiences(self):
        from io import BytesIO
        from zipfile import ZipFile
        from api.course_export.snapshot import extract_course
        from api.course_export.writers import write_folder, write_zip
        for private in (False, True):
            snapshot = extract_course(str(self.course.pk), private, lambda message: None)
            folder = self.root / ('author' if private else 'learner')
            write_folder(folder, snapshot, lambda message: None, lambda message: None)
            stream = BytesIO()
            write_zip(stream, snapshot, lambda message: None, lambda message: None)
            with ZipFile(stream) as archive:
                self.assertIsNone(archive.testzip())
                expected = {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob('*') if p.is_file()}
                self.assertEqual({name: archive.read(name) for name in archive.namelist()}, expected)
