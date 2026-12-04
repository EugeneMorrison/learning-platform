import base64
import logging
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from . import stepik_client
from .checks import stepik_deployment_check
from .models import Block, CourseEdit, Lesson
from .stepik_link import CALLBACK
from .test_stepik_import import StepikUploadSetup, formatted_fill_fixture


@override_settings(STEPIK_CLIENT_ID='example-id', STEPIK_CLIENT_SECRET='example-private-secret',
                   STEPIK_REDIRECT_URI='http://testserver' + CALLBACK)
class LinkImportTests(StepikUploadSetup, APITestCase):
    @override_settings(ALLOWED_HOSTS=['uchebus.ru', 'localhost'], STEPIK_REDIRECT_URI='https://uchebus.ru' + CALLBACK)
    def test_production_oauth_preflight(self):
        self.assertEqual(stepik_deployment_check(None), [])
        start = self.client.post(self.url + 'link/', {'mode': 'preview', 'url': 'https://stepik.org/step/24'},
                                 format='json', HTTP_HOST='uchebus.ru', HTTP_ORIGIN='https://uchebus.ru',
                                 HTTP_X_FORWARDED_PROTO='https')
        self.assertEqual(start.status_code, 200, start.data)
        params = parse_qs(urlsplit(start.data['authorize_url']).query)
        self.assertEqual(params['redirect_uri'], ['https://uchebus.ru' + CALLBACK])
        state = params['state'][0]
        cookie = start.cookies['stepik_' + state]
        self.assertTrue(cookie['secure'] and cookie['httponly'])
        self.assertEqual((cookie['path'], cookie['samesite']), (CALLBACK, 'Lax'))
        returned = self.client.get(CALLBACK, {'state': state, 'code': 'synthetic'},
                                   HTTP_HOST='uchebus.ru', HTTP_X_FORWARDED_PROTO='https')
        self.assertEqual(returned.status_code, 302)
        self.assertTrue(returned.url.startswith(f'/lesson/{self.lesson.pk}/edit/#stepik-return='))
        for uri in ['http://localhost:8000' + CALLBACK, 'https://localhost' + CALLBACK, 'https://other.invalid' + CALLBACK,
                    'https://uchebus.ru' + CALLBACK.rstrip('/'), 'https://uchebus.ru' + CALLBACK + '?code=dummy']:
            with self.subTest(uri=uri), override_settings(STEPIK_REDIRECT_URI=uri):
                self.assertEqual(stepik_deployment_check(None)[0].id, 'api.E002')
        with override_settings(STEPIK_CLIENT_SECRET=''):
            self.assertEqual(stepik_deployment_check(None)[0].id, 'api.E001')
        with override_settings(STEPIK_CLIENT_ID='', STEPIK_CLIENT_SECRET=''):
            self.assertEqual(stepik_deployment_check(None)[0].id, 'api.W002')

    def post(self, mode, lesson=None, **data):
        url = self.url if lesson is None else f'/api/lessons/{lesson.pk}/import-stepik/'
        return self.client.post(url + 'link/', {'mode': mode, **data}, format='json')

    def start(self):
        response = self.post('preview', url='https://stepik.org/lesson/812/step/2?unit=691')
        self.assertEqual(response.status_code, 200, response.data)
        parsed = urlsplit(response.data['authorize_url'])
        self.assertEqual((parsed.scheme, parsed.netloc, parsed.path), ('https', 'stepik.org', '/oauth2/authorize/'))
        params = parse_qs(parsed.query)
        self.assertEqual(params['response_type'], ['code'])
        self.assertEqual(params['scope'], ['read'])
        self.assertEqual(params['redirect_uri'], ['http://testserver' + CALLBACK])
        self.assertNotIn('example-private-secret', response.content.decode())
        state = params['state'][0]
        self.assertTrue(response.cookies['stepik_' + state]['httponly'])
        return state

    def callback(self, state, **query):
        res = self.client.get(CALLBACK, {'state': state, **query})
        self.assertEqual(res.status_code, 302)
        self.assertTrue(res.url.startswith(f'/lesson/{self.lesson.pk}/edit/#stepik-return='))
        self.assertNotIn('example-code', res.url)
        self.assertEqual(res['Referrer-Policy'], 'no-referrer')
        return res.url.split('=')[-1]

    def test_oauth_position_preview_confirm_file_parity_and_grading(self):
        data = formatted_fill_fixture()
        state = self.start()
        self.assert_untouched()
        receipt = self.callback(state, code='example-code')
        self.assert_untouched()
        token = 'example-private-token'
        def provider(method, path, headers, body=None):
            if method == 'POST':
                self.assertEqual(path, '/oauth2/token/')
                self.assertEqual(headers['Authorization'], 'Basic ' + base64.b64encode(b'example-id:example-private-secret').decode())
                self.assertEqual(parse_qs(body), {'grant_type': ['authorization_code'], 'code': ['example-code'],
                                                  'redirect_uri': ['http://testserver' + CALLBACK]})
                return {'token_type': 'Bearer', 'access_token': token, 'expires_in': 300, 'refresh_token': 'unused'}
            self.assertEqual(headers['Authorization'], 'Bearer ' + token)
            if path == '/api/lessons/812':
                return {'lessons': [{'id': 812, 'steps': [691, 24]}]}
            self.assertEqual(path, '/api/step-sources/24')
            return {'step-sources': [{'id': 24, **data}]}

        with patch.object(stepik_client, 'request_json', side_effect=provider) as network:
            preview = self.post('resume', receipt=receipt)
            self.assertEqual(network.call_count, 3)
            self.assertEqual(preview.status_code, 200, preview.data)
            self.assertEqual(preview.data['report'], self.upload(data, 'preview').data['report'])
            for secret in (token, 'unused', 'example-code', 'example-private-secret', 'PrivateAlt'):
                self.assertNotIn(secret, preview.content.decode())
            self.assert_untouched()
            key = preview.data['preview_id']
            self.assertEqual(self.post('resume', receipt=receipt).status_code, 400)
            self.client.force_authenticate(self.other)
            self.assertEqual(self.post('import', preview_id=key).status_code, 404)
            self.client.force_authenticate(self.author)
            imported = self.post('import', preview_id=key)
            self.assertEqual(imported.status_code, 201)
            self.assertEqual(imported.data['block']['order_index'], 8)
            self.assertEqual(self.post('import', preview_id=key).status_code, 400)
            self.assertEqual(Block.objects.count(), 2)
            self.assertEqual(CourseEdit.objects.count(), 1)
            self.assertEqual(network.call_count, 3)
            self.assertEqual(self.post('preview', url='https://stepik.org/step/24').status_code, 200)
            self.assertEqual(network.call_count, 4)
        file_block = self.upload(data).data['block']
        linked = imported.data['block']
        self.assertEqual(file_block['content'], linked['content'])
        for block in (linked, file_block):
            self.client.force_authenticate(self.author)
            content = dict(block['content'], prompt='<p>Edited</p>')
            url = f"/api/blocks/{block['id']}/"
            self.assertEqual(self.client.patch(url, {'content': content}, format='json').data['content'], content)
            self.assertEqual(self.client.get(url).data['content'], content)
            self.client.force_authenticate(self.student)
            self.assertNotIn('PrivateAlt', self.client.get(url).content.decode())
            for answer, verdict in [('privatealt', False), ('PrivateAlt', True)]:
                res = self.client.post('/api/progress/submit/', {'block': block['id'],
                    'answer': {'blanks': [answer, '<PrivateTwo>']}}, format='json')
                self.assertIs(res.data['is_correct'], verdict)
                self.assertEqual(res.data['feedback']['blanks_correct'], [verdict, True])

    def test_state_browser_owner_lesson_and_denial(self):
        state = self.start()
        cookie = self.client.cookies.pop('stepik_' + state)
        self.assertEqual(self.client.get(CALLBACK, {'state': state, 'code': 'x'}).status_code, 400)
        self.client.cookies['stepik_' + state] = cookie
        receipt = self.callback(state, error='access_denied')
        self.assertEqual(self.client.get(CALLBACK, {'state': state, 'code': 'x'}).status_code, 400)
        with patch.object(stepik_client, 'request_json') as network:
            self.client.force_authenticate(self.other)
            self.assertEqual(self.post('resume', receipt=receipt).status_code, 404)
            self.client.force_authenticate(self.author)
            other_lesson = Lesson.objects.create(course=self.course, title='Elsewhere', order_index=2)
            self.assertEqual(self.post('resume', lesson=other_lesson, receipt=receipt).status_code, 400)
            res = self.post('resume', receipt=receipt)
            self.assertIn('не предоставил доступ', str(res.data))
            network.assert_not_called()
        self.assert_untouched()

    def test_unsupported_source_permission_failure_and_publish_after_preview(self):
        cache.set(f'stepik:access:{self.author.pk}', 'user-token')
        url = 'https://stepik.org/step/24'
        with patch.object(stepik_client, 'author_source', side_effect=stepik_client.StepikAPIError('Нет доступа.')):
            self.assertEqual(self.post('preview', url=url).status_code, 400)
        with patch.object(stepik_client, 'author_source', return_value={'block': {'name': 'unknown'}}):
            self.assertIn('не поддерживается', str(self.post('preview', url=url).data))
        with patch.object(stepik_client, 'author_source', return_value=formatted_fill_fixture()):
            key = self.post('preview', url=url).data['preview_id']
        self.course.is_published = True
        self.course.save()
        self.assertEqual(self.post('import', preview_id=key).status_code, 400)
        self.assert_untouched()

    def test_invalid_addresses_positions_and_expired_access(self):
        for url in ['https://stepik.org/course/1', 'https://stepik.org.invalid/step/1',
                    'https://elsewhere.invalid/lesson/1/step/1', 'https://stepik.org/lesson/1/step/0']:
            self.assertEqual(self.post('preview', url=url).status_code, 400)
        url = 'https://stepik.org/lesson/812/step/2'
        cache.set(f'stepik:access:{self.author.pk}', 'expired-token')
        with patch.object(stepik_client, 'request_json', return_value={'lessons': [{'id': 812, 'steps': [2]}]}):
            self.assertIn('позици', str(self.post('preview', url=url).data))
        with patch.object(stepik_client, 'request_json', side_effect=stepik_client.ExpiredAuthorization()):
            self.assertIn('authorize_url', self.post('preview', url=url).data)
        self.assert_untouched()

    def test_callback_query_absent_from_access_log(self):
        logger = logging.getLogger('django.channels.server')
        with self.assertLogs(logger, 'INFO') as logs:
            logger.info('HTTP %(path)s %(status)s', {'path': CALLBACK + '?code=private-code&state=private-state', 'status': 302})
        self.assertIn(CALLBACK, logs.output[0])
        self.assertNotIn('private-', logs.output[0])

    def test_provider_http_denial_and_redirect_are_final_and_keep_preview_empty(self):
        cache.set(f'stepik:access:{self.author.pk}', 'private-test-token')
        with patch.object(stepik_client.http.client, 'HTTPSConnection') as https:
            connection = https.return_value
            for status in (403, 404, 302):
                connection.reset_mock()
                remote = connection.getresponse.return_value
                remote.status = status
                res = self.post('preview', url='https://stepik.org/step/24')
                self.assertEqual(res.status_code, 400)
                self.assertNotIn('private-test-token', res.content.decode())
                https.assert_called_with('stepik.org', timeout=10)
                connection.request.assert_called_once_with('GET', '/api/step-sources/24', body=None,
                                                           headers={'Authorization': 'Bearer private-test-token'})
                remote.read.assert_not_called()
                self.assert_untouched()
