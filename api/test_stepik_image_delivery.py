import os
from pathlib import Path
import subprocess
import tempfile
from unittest.mock import patch

from django.urls import reverse
from PIL import Image
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from .models import Block, Course, Enrollment, Lesson, Progress, User
from .stepik_media.storage import store_image
from .test_stepik_downloader import normalize_fixture_png


class StepikImageDeliveryTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username='owner', role='AUTHOR')
        cls.learner = User.objects.create_user(username='learner')
        cls.other = User.objects.create_user(username='other', role='AUTHOR')
        cls.course = Course.objects.create(title='Paid course', author=cls.owner, price=10, is_published=True)
        cls.lesson = Lesson.objects.create(course=cls.course, title='Lesson', order_index=1, is_preview=True)
        cls.block = Block.objects.create(lesson=cls.lesson, type='TEXT', order_index=1, content={})
        Enrollment.objects.create(student=cls.learner, course=cls.course)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.private = root / 'private'
        self.root = root
        self.enterContext(self.settings(STEPIK_IMAGE_ROOT=self.private))
        source, normalized = root / 'source.jpg', root / 'image.png'
        Image.new('RGB', (8, 8), 'blue').save(source)
        result = normalize_fixture_png(source, normalized)
        self.digest = result['sha256']
        self.expected = normalized.read_bytes()
        self.stored = self.private / store_image(self.course.pk, {**result, 'path': str(normalized)})
        self.url = self.image_url(self.block)
        self.set_content(self.block, 'TEXT', {'html': self.image(self.url)})

    def authenticate(self, user):
        token = str(AccessToken.for_user(user))
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
        return token

    def image_url(self, block):
        return reverse('stepik-image', kwargs={'block_id': block.pk, 'digest': self.digest})

    @staticmethod
    def image(url):
        return f'<img src="{url}" alt="synthetic image">'

    @staticmethod
    def set_content(block, kind, content):
        Block.objects.filter(pk=block.pk).update(type=kind, content=content)

    def assert_private_png(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.expected)
        self.assertEqual(response['Content-Type'], 'image/png')
        self.assertEqual(response['X-Content-Type-Options'], 'nosniff')
        self.assertIn('Authorization', response['Vary'])
        self.assertIn('private', response['Cache-Control'])
        self.assertIn('no-store', response['Cache-Control'])

    def test_owner_and_enrolled_learner_use_bearer_auth(self):
        for user in (self.owner, self.learner):
            with self.subTest(user=user):
                self.authenticate(user)
                self.assert_private_png(self.client.get(self.url, HTTP_ACCEPT='image/png'))
                self.assertEqual(self.client.head(self.url).content, b'')

    def test_anonymous_query_token_and_unenrolled_user_are_denied(self):
        token = self.authenticate(self.owner)
        self.client.credentials()
        for query in ({}, {'token': token}):
            response = self.client.get(self.url, query)
            self.assertEqual(response.status_code, 401)
            self.assertIn('no-store', response['Cache-Control'])
        self.authenticate(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_enrollment_revocation_is_checked_again(self):
        self.authenticate(self.learner)
        self.assert_private_png(self.client.get(self.url))
        Enrollment.objects.filter(student=self.learner, course=self.course).delete()
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_unpublished_course_keeps_existing_lesson_access_policy(self):
        Course.objects.filter(pk=self.course.pk).update(is_published=False)
        self.authenticate(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        for user in (self.owner, self.learner):
            self.authenticate(user)
            self.assert_private_png(self.client.get(self.url))

    def test_restricted_fields_and_sampled_options_do_not_grant_access(self):
        image = self.image(self.url)
        self.authenticate(self.learner)
        for kind, content in (
            ('QUIZ', {'question': 'Prompt', 'explanation': image}),
            ('QUIZ', {'question': 'Prompt', 'options': [image], 'sample_size': 1}),
            ('CODE', {'prompt': 'Prompt', 'solution': image, 'tests': []}),
            ('FILL', {'prompt': 'Prompt', 'template_format': 'html', 'template': '{{' + image + '}}'}),
        ):
            with self.subTest(kind=kind, content=content):
                self.set_content(self.block, kind, content)
                self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_visible_quiz_options_and_sampled_quiz_prompt_are_allowed(self):
        image = self.image(self.url)
        self.authenticate(self.learner)
        for content in ({'question': 'Prompt', 'options': [image]}, {'question': image, 'sample_size': 1}):
            self.set_content(self.block, 'QUIZ', content)
            self.assert_private_png(self.client.get(self.url))

    def test_sample_ticket_and_recorded_draw_authorize_only_disclosed_options(self):
        source, normalized = self.root / 'hidden.jpg', self.root / 'hidden.png'
        Image.new('RGB', (8, 8), 'red').save(source)
        hidden = normalize_fixture_png(source, normalized)
        store_image(self.course.pk, {**hidden, 'path': str(normalized)})
        hidden_url = reverse('stepik-image', kwargs={'block_id': self.block.pk, 'digest': hidden['sha256']})
        quiz = {'question': 'Prompt', 'multiple_answers': True, 'sample_size': 2,
                'options': [self.image(self.url), self.image(hidden_url), 'Another option'], 'correct_answers': [0]}
        self.set_content(self.block, 'QUIZ', quiz)
        self.authenticate(self.owner)
        self.assertEqual(self.client.get(hidden_url).status_code, 200)

        self.authenticate(self.learner)
        with patch('api.quiz_sampling.ticket_indices', return_value=[0, 2]):
            response = self.client.get(f'/api/blocks/{self.block.pk}/quiz-sample/')
            self.assertEqual(response.status_code, 200, response.data)
            draw = response.data
            self.assertEqual(draw['options'], [self.image(self.url), 'Another option'])
            self.assertNotIn('correct_answers', draw)
            ticket = draw['sample_ticket']
            for headers in ({}, {'HTTP_X_QUIZ_SAMPLE': ticket + 'x'}):
                self.assertEqual(self.client.get(self.url, **headers).status_code, 404)
            with_ticket = self.client.get(self.url, HTTP_X_QUIZ_SAMPLE=ticket)
            self.assert_private_png(with_ticket)
            self.assertIn('X-Quiz-Sample', with_ticket['Vary'])
            self.assertEqual(self.client.get(hidden_url, HTTP_X_QUIZ_SAMPLE=ticket).status_code, 404)

            Enrollment.objects.create(student=self.other, course=self.course)
            self.authenticate(self.other)
            self.assertEqual(self.client.get(self.url, HTTP_X_QUIZ_SAMPLE=ticket).status_code, 404)
            self.authenticate(self.learner)
            result = self.client.post('/api/progress/submit/', {'block': self.block.pk, 'answer': {
                'selected': [0], 'display_order': [0, 1], 'quiz_revision': draw['quiz_revision'],
                'sample_ticket': ticket,
            }}, format='json')
            self.assertEqual(result.status_code, 200, result.data)
            self.assertTrue(result.data['is_correct'])
            self.assertNotIn('sample_image_proof', result.data['answer'])

        self.assert_private_png(self.client.get(self.url))
        self.assertEqual(self.client.get(hidden_url).status_code, 404)
        answer = Progress.objects.get(block=self.block, student=self.learner).answer
        answer['quiz_snapshot']['options'][0] = self.image(hidden_url)
        Progress.objects.filter(block=self.block, student=self.learner).update(answer=answer)
        self.assertEqual(self.client.get(hidden_url).status_code, 404)

    def test_duplicate_rebinds_image_without_copying_bytes_and_survives_source_deletion(self):
        self.authenticate(self.owner)
        image = self.image(self.url)
        self.set_content(self.block, 'QUIZ', {'question': image, 'multiple_answers': True, 'sample_size': 1,
                                              'options': [image, 'Plain'], 'correct_answers': [0]})
        response = self.client.post(f'/api/blocks/{self.block.pk}/duplicate/', {}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        copied = Block.objects.get(pk=response.data['id'])
        copied_url = self.image_url(copied)
        self.assertEqual(copied.content['question'], self.image(copied_url))
        self.assertEqual(copied.content['options'], [self.image(copied_url), 'Plain'])
        self.assertEqual(list(self.private.rglob('*.png')), [self.stored])
        self.set_content(self.block, 'TEXT', {'html': '<p>Edited</p>'})
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assert_private_png(self.client.get(copied_url))
        self.assertEqual(self.client.delete(f'/api/blocks/{self.block.pk}/').status_code, 204)
        self.authenticate(self.learner)
        self.assert_private_png(self.client.get(copied_url))
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_move_to_another_course_is_rejected_and_duplicate_stays_in_course(self):
        other_course = Course.objects.create(title='Second owned course', author=self.owner)
        other_lesson = Lesson.objects.create(course=other_course, title='Other lesson', order_index=1)
        self.authenticate(self.owner)
        destination = {'lesson': other_lesson.pk}
        self.assertEqual(self.client.post(f'/api/blocks/{self.block.pk}/move/', destination, format='json').status_code, 400)
        self.assertEqual(self.client.patch(f'/api/blocks/{self.block.pk}/', destination, format='json').status_code, 400)
        self.assertEqual(self.client.patch(f'/api/lessons/{self.lesson.pk}/', {'course': other_course.pk},
                                           format='json').status_code, 400)
        self.assert_private_png(self.client.get(self.url))
        result = self.client.post(f'/api/blocks/{self.block.pk}/duplicate/', destination, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data['lesson'], self.lesson.pk)
        self.assertFalse(other_lesson.blocks.exists())

    def test_public_preview_explicitly_replaces_private_images_and_keeps_public_images(self):
        html = self.image(self.url) + '<img src="https://example.org/public.png" alt="public">'
        self.set_content(self.block, 'TEXT', {'html': html})
        response = self.client.get(reverse('lesson_preview', kwargs={'slug': self.course.slug, 'lesson_id': self.lesson.pk}))
        self.assertContains(response, 'Изображение доступно в уроке после записи на курс.')
        self.assertContains(response, 'https://example.org/public.png')
        self.assertNotContains(response, self.url)
        self.assertEqual(self.client.get(self.url).status_code, 401)

    def test_cross_course_and_other_block_requests_cannot_reuse_the_file(self):
        other_course = Course.objects.create(title='Other course', author=self.other)
        other_lesson = Lesson.objects.create(course=other_course, title='Other lesson', order_index=1)
        other_block = Block.objects.create(lesson=other_lesson, type='TEXT', order_index=1, content={})
        self.set_content(other_block, 'TEXT', {'html': self.image(self.image_url(other_block))})
        self.authenticate(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.get(self.image_url(other_block)).status_code, 404)

        unrelated_block = Block.objects.create(lesson=self.lesson, type='TEXT', order_index=2, content={})
        self.set_content(unrelated_block, 'TEXT', {'html': self.image(self.url)})
        self.authenticate(self.owner)
        self.assertEqual(self.client.get(self.image_url(unrelated_block)).status_code, 404)

    def test_missing_corrupt_or_unreferenced_png_is_not_served(self):
        self.authenticate(self.owner)
        self.set_content(self.block, 'TEXT', {'html': '<p>Image removed</p>'})
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.set_content(self.block, 'TEXT', {'html': self.image(self.url)})
        self.stored.write_bytes(self.expected[:-1])
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.stored.unlink()
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_unsafe_url_paths_are_rejected(self):
        self.authenticate(self.owner)
        for component in ('../', '%2e%2e%2f', '..%5c', '%252e%252e%252f', '%00', 'C:%5c', 'f' * 65):
            with self.subTest(component=component):
                self.assertEqual(self.client.get(self.url.replace(self.digest, component)).status_code, 404)

    def test_linked_course_directory_is_rejected(self):
        self.authenticate(self.owner)
        course_dir = self.stored.parent
        outside = self.private.parent / 'outside'
        course_dir.rename(outside)
        if os.name == 'nt':
            subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(course_dir), str(outside)],
                           check=True, capture_output=True)
            self.addCleanup(course_dir.rmdir)
        else:
            course_dir.symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.client.get(self.url).status_code, 404)
