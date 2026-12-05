import http.client
import json
from unittest.mock import Mock, patch
from django.core.cache import cache
from rest_framework.test import APITestCase

from . import stepik_client
from .models import Block, CourseEdit, Lesson
from .stepik_lesson import PREVIEW_SLOTS
from .stepik_import_views import create_imported_block
from .test_stepik_import import StepikUploadSetup, theory_fixture, choice_fixture, structured_fixture, fixture


class LessonImportTests(StepikUploadSetup, APITestCase):
    def setUp(self):
        super().setUp()
        self.endpoint = f'/api/courses/{self.course.pk}/import-stepik/lesson/'
        cache.set(f'stepik:access:{self.author.pk}', 'lesson-test-token')

    def post(self, mode, **kwargs):
        return self.client.post(self.endpoint, {'mode': mode, **kwargs}, format='json')

    def preview(self, *sources, title='Mixed lesson'):
        ids = [91, 15, 62][:len(sources)]
        lesson = {'id': 812, 'title': title, 'steps': ids}
        replies = [{'lessons': [lesson]}]
        for pk, src in zip(ids, sources):
            replies.append(src if isinstance(src, Exception) else {'step-sources': [{**src, 'id': pk}]})
        with patch.object(stepik_client, 'request_json', side_effect=replies) as network:
            response = self.post('preview', url='https://stepik.org/lesson/example-812/step/2?unit=3')
            paths = [call.args[1] for call in network.call_args_list]
            self.assertEqual(paths, ['/api/lessons/812'] + [f'/api/step-sources/{pk}' for pk in ids])
            self.assertEqual(response.status_code, 200, response.data)
            return response.data

    def assert_original(self):
        self.assert_untouched()
        self.assertEqual(list(self.course.lessons.values_list('pk', flat=True)), [self.lesson.pk])

    def test_preview_resource_limits_precede_confirmation(self):
        lesson = {'lessons': [{'id': 12, 'title': 'Budget', 'steps': [30, 31]}]}
        source = {'step-sources': [{'id': 30, **theory_fixture()}]}
        with PREVIEW_SLOTS, PREVIEW_SLOTS, patch.object(stepik_client, 'request_json') as network:
            response = self.post('preview', url='https://stepik.org/lesson/12')
            self.assertEqual(response.status_code, 429)
            network.assert_not_called()
        with patch('api.stepik_lesson.MAX_LESSON_STEPS', 1), patch.object(
                stepik_client, 'request_json', side_effect=[lesson]) as network:
            response = self.post('preview', url='https://stepik.org/lesson/12')
            self.assertEqual(response.status_code, 400)
            self.assertEqual(network.call_count, 1)
        with patch('api.stepik_lesson.MAX_PREVIEW_BYTES', 1), patch.object(
                stepik_client, 'request_json', side_effect=[lesson, source]):
            response = self.post('preview', url='https://stepik.org/lesson/12')
            self.assertEqual(response.status_code, 400)
            self.assertNotIn('preview_id', response.data)
        with patch('api.stepik_lesson.monotonic', side_effect=[0, 1, 121]), patch.object(
                stepik_client, 'request_json', side_effect=[lesson, source]) as network:
            response = self.post('preview', url='https://stepik.org/lesson/12')
            self.assertEqual(network.call_count, 2)
            self.assertEqual(response.status_code, 200)
            first, second = response.data['report']['rows']
            self.assertTrue(first['ready'])
            self.assertEqual((second['position'], second['stage'], second['retryable']), (2, 'request', True))
        self.assert_original()

    def test_fourteen_steps_recover_timeout_and_grade_dropdown_and_sample(self):
        dropdown = structured_fixture('fill-blanks')
        components = dropdown['block']['source']['components']
        components[0]['text'] = '<p><code>flag</code><br></p>'
        components[1] = {'type': 'select', 'text': '', 'options': [
            {'text': 'off', 'is_correct': False}, {'text': 'on', 'is_correct': True}]}
        components.append({**components[1], 'options': [
            {'text': 'off', 'is_correct': True}, {'text': 'on', 'is_correct': False}]})
        quiz = choice_fixture(True)
        quiz['block']['source'].update(sample_size='5', preserve_order=True, options=[
            {'text': f'Option {20 if i == 21 else i}', 'is_correct': i < 14, 'feedback': ''} for i in range(25)])
        sources = [theory_fixture(), structured_fixture('fill-blanks'), dropdown, choice_fixture(),
                   choice_fixture(), choice_fixture(True), structured_fixture('fill-blanks'),
                   structured_fixture('matching'), structured_fixture('sorting'), quiz,
                   fixture(), theory_fixture(), fixture(), fixture()]
        ids = list(range(121, 135))
        replies = [{'lessons': [{'id': 12, 'steps': ids, 'title': 'Synthetic 14'}]}]
        for i, (pk, source) in enumerate(zip(ids, sources), 1):
            if i == 7:
                replies.append(stepik_client.StepikAPIError('TimeoutError', stage='request', retryable=True))
            replies.append({'step-sources': [{**source, 'id': pk}]})
        with patch.object(stepik_client, 'request_json', side_effect=replies) as network, patch.object(stepik_client.time, 'sleep') as sleep:
            res = self.post('preview', url='https://stepik.org/lesson/12')
            self.assertEqual(res.status_code, 200, res.data)
            self.assertEqual([r['position'] for r in res.data['report']['rows'] if r['ready']], list(range(1, 15)))
            sleep.assert_called_once_with(0.25)
            self.assertEqual([call.args[1] for call in network.call_args_list][7:9], ['/api/step-sources/127'] * 2)
            self.assert_original()
            confirmation = res.data['preview_id']
            imported = self.post('import', preview_id=confirmation)
            self.assertEqual(imported.status_code, 201)
            self.assertEqual(self.post('import', preview_id=confirmation).status_code, 200)
        blocks = list(Lesson.objects.get(pk=imported.data['lesson']['id']).blocks.order_by('order_index'))
        self.assertEqual(len(blocks), 14)
        fill, quiz = blocks[2], blocks[9]
        self.assertEqual(len(quiz.content['options']), 25)
        self.assertEqual(quiz.content['options'].count('Option 20'), 2)
        self.client.force_authenticate(self.student)
        def submit(block, answer):
            return self.client.post('/api/progress/submit/', {'block': str(block.pk), 'answer': answer}, format='json')
        public = self.client.get(f'/api/blocks/{fill.pk}/').data['content']
        self.assertEqual(public['blank_options'], [['off', 'on'], ['off', 'on']])
        self.assertEqual(public['template'].count('{{}}'), 2)
        partial = submit(fill, {'blanks': ['off', 'off']}).data
        self.assertFalse(partial['is_correct'])
        self.assertEqual(partial['feedback']['blanks_correct'], [False, True])
        self.assertTrue(submit(fill, {'blanks': ['on', 'off']}).data['is_correct'])

        url = f'/api/blocks/{quiz.pk}/quiz-sample/'
        public = self.client.get(f'/api/blocks/{quiz.pk}/').data['content']
        def current_answer():
            draw = self.client.get(url).data
            indices = [int(label.split()[-1]) for label in draw['options']]
            self.assertEqual(len(indices), 5)
            self.assertEqual(indices, sorted(indices))
            self.assertNotIn('correct_answers', draw)
            selected = [j for j, i in enumerate(indices) if i < 14]
            self.assertTrue(selected)
            return draw, {'sample_ticket': draw['sample_ticket'], 'quiz_revision': draw['quiz_revision'],
                          'display_order': list(range(5)), 'selected': selected}
        draw, answer = current_answer()
        self.assertEqual(public['options'], draw['options'])
        self.assertEqual(public['sample_ticket'], answer['sample_ticket'])
        self.assertNotIn('correct_answers', public)
        for ticket in (None, answer['sample_ticket'] + 'x'):
            self.assertEqual(submit(quiz, {**answer, 'sample_ticket': ticket}).status_code, 400)
        self.client.force_authenticate(self.author)
        self.assertEqual(submit(quiz, answer).status_code, 400)
        self.client.force_authenticate(self.student)
        wrong = answer['selected'][:-1] or [next(i for i in range(5) if i not in answer['selected'])]
        res = submit(quiz, {**answer, 'selected': wrong}).data
        self.assertFalse(res['is_correct'])
        self.assertEqual(res['answer']['quiz_snapshot']['options'], draw['options'])
        self.assertEqual(submit(quiz, answer).status_code, 400)
        draw, answer = current_answer()
        correct = submit(quiz, answer).data
        self.assertTrue(correct['is_correct'])
        self.assertEqual(correct['answer']['quiz_snapshot']['options'], draw['options'])
        self.assertNotIn('correct_answers', str(correct))
        practice, answer = current_answer()
        self.client.force_authenticate(self.author)
        edited = self.client.patch(f'/api/blocks/{quiz.pk}/', {'content': {**quiz.content, 'question': 'Revised'}}, format='json')
        self.assertEqual(edited.status_code, 200, edited.data)
        self.client.force_authenticate(self.student)
        self.assertEqual(submit(quiz, answer).status_code, 400)

    def test_bounded_get_retries_and_server_wait(self):
        transient = stepik_client.StepikAPIError('HTTP 503', stage='http', retryable=True)
        budget = iter(range(stepik_client.LESSON_EXTRA_REQUESTS))
        with patch.object(stepik_client, 'request_json', side_effect=transient) as get, patch.object(stepik_client.time, 'sleep') as sleep:
            for expected in [3, 3, 1]:
                get.reset_mock()
                with self.assertRaises(stepik_client.StepikAPIError):
                    stepik_client.get_one('step-sources', 17, 'synthetic', budget)
                self.assertEqual(get.call_count, expected)
            self.assertEqual(sleep.call_count, 4)
        for status, after, attempts in [(503, '1', 2), (429, '60', 1), (403, None, 1), (400, None, 1)]:
            with self.subTest(status=status), patch.object(stepik_client.http.client, 'HTTPSConnection') as https, patch.object(stepik_client.time, 'sleep') as sleep:
                failed = Mock(status=status)
                failed.getheader.return_value = after
                success = Mock(status=200, length=0)
                success.read.return_value = b'{"step-sources":[{"id":17}]}'
                https.return_value.getresponse.side_effect = [failed, success]
                if attempts == 2:
                    self.assertEqual(stepik_client.get_one('step-sources', 17, 'synthetic')['id'], 17)
                    sleep.assert_called_once_with(1)
                else:
                    with self.assertRaises(stepik_client.StepikAPIError):
                        stepik_client.get_one('step-sources', 17, 'synthetic')
                    sleep.assert_not_called()
                self.assertEqual(https.call_count, attempts)
        with patch.object(stepik_client.http.client, 'HTTPSConnection') as https:
            https.return_value.request.side_effect = TimeoutError()
            with self.assertRaises(stepik_client.StepikAPIError):
                stepik_client.exchange_code('synthetic')
            https.assert_called_once()

    def test_long_retry_after_defers_remaining_sources_without_writes(self):
        lesson = {'lessons': [{'id': 12, 'steps': [18, 19], 'title': 'Synthetic'}]}
        error = stepik_client.StepikAPIError('HTTP 429', stage='http', retryable=True, retry_after=60)
        with patch.object(stepik_client, 'request_json', side_effect=[lesson, error]) as network:
            result = self.post('preview', url='https://stepik.org/lesson/12').data
        self.assertEqual(network.call_count, 2)
        self.assertNotIn('preview_id', result)
        first, second = result['report']['rows']
        self.assertIn('429', first['reason'])
        self.assertTrue(second['retryable'])
        self.assertIn('пропущен', second['reason'])
        self.assert_original()

    def test_preview_then_append_mixed_lesson_once(self):
        result = self.preview(theory_fixture(), choice_fixture(True), fixture())
        self.assert_original()
        self.assertEqual([(r['position'], r['type'], r['native_type']) for r in result['report']['rows']],
                         [(1, 'text', 'TEXT'), (2, 'choice', 'QUIZ'), (3, 'code', 'CODE')])
        self.assertTrue(all(r['ready'] for r in result['report']['rows']))
        self.assertNotIn('test_cases', str(result))
        self.assertNotIn('correct_answers', str(result))
        preview = result['preview_id']
        with patch.object(stepik_client, 'request_json', side_effect=AssertionError('Confirmation must use preview')):
            response = self.post('import', preview_id=preview)
        self.assertEqual(response.status_code, 201, response.data)
        lesson = Lesson.objects.get(pk=response.data['lesson']['id'])
        self.assertEqual((lesson.title, lesson.order_index, lesson.course, lesson.is_preview),
                         ('Mixed lesson', self.lesson.order_index + 1, self.course, False))
        self.assertEqual(list(lesson.blocks.values_list('order_index', 'type')), [(1, 'TEXT'), (2, 'QUIZ'), (3, 'CODE')])
        replay = self.post('import', preview_id=preview)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.data['lesson']['id'], response.data['lesson']['id'])
        self.assertEqual(self.course.lessons.count(), 2)
        self.assertEqual(CourseEdit.objects.filter(course=self.course, action='created').count(), 4)

    def test_partial_and_denied_steps_require_explicit_agreement(self):
        choice = choice_fixture()
        choice['block']['source']['sample_size'] = 1
        result = self.preview(stepik_client.StepikAPIError('Нет прав на исходник.'), choice, theory_fixture())
        receipt = result['preview_id']
        rows = result['report']['rows']
        self.assertEqual([(r['position'], r['ready']) for r in rows], [(1, False), (2, False), (3, True)])
        self.assertEqual(rows[0]['reason'], 'Нет прав на исходник.')
        self.assertIsNone(rows[0]['type'])
        self.assertIn('выборки', rows[1]['reason'])
        self.assertEqual(rows[1]['stage'], 'compatibility')
        self.assertFalse(rows[1]['retryable'])
        self.assertEqual(self.post('import', report=result).status_code, 400)
        for invalid in [[], [2], [1, 2, 3], [True, 2], '1,2']:
            self.assertEqual(self.post('import', preview_id=receipt, skip_positions=invalid).status_code, 400)
        self.assertEqual(self.post('import', preview_id=receipt).status_code, 400)
        self.assert_original()
        confirmed = self.post('import', preview_id=receipt, skip_positions=[1, 2])
        self.assertEqual(confirmed.status_code, 201)
        self.assertEqual(Lesson.objects.get(pk=confirmed.data['lesson']['id']).blocks.count(), 1)

    def test_partial_receipt_ownership_rollback_retry_order_edit_and_private_record(self):
        result = self.preview(theory_fixture(), {'block': {'name': 'number'}}, choice_fixture(True))
        receipt = result['preview_id']
        self.assert_original()
        def confirm():
            return self.post('import', preview_id=receipt, skip_positions=[2])
        self.client.force_authenticate(self.other)
        self.assertEqual(confirm().status_code, 404)
        self.client.force_authenticate(self.student)
        self.assertEqual(confirm().status_code, 403)
        self.client.force_authenticate(self.author)
        self.course.is_published = True
        self.course.save()
        self.assertEqual(confirm().status_code, 400)
        self.course.is_published = False
        self.course.save()
        def fail_second(request, lesson, order, content, kind, identity):
            if order == 2:
                raise RuntimeError('Synthetic failure')
            return create_imported_block(request, lesson, order, content, kind, identity)
        with patch('api.stepik_lesson.create_imported_block', side_effect=fail_second):
            with self.assertRaises(RuntimeError):
                confirm()
        self.assert_original()
        response = confirm()
        self.assertEqual(response.status_code, 201, response.data)
        lesson = Lesson.objects.get(pk=response.data['lesson']['id'])
        replay = confirm()
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.data['lesson']['id'], str(lesson.pk))
        self.assertEqual(self.course.lessons.count(), 2)
        self.assertEqual(list(lesson.blocks.values_list('order_index', 'type')), [(1, 'TEXT'), (2, 'QUIZ')])
        self.assertEqual(CourseEdit.objects.filter(lesson_id=lesson.pk).count(), 3)
        cache.clear()
        url = f'/api/lessons/{lesson.pk}/'
        self.assertEqual(self.client.patch(url, {'title': 'Edited'}, format='json').status_code, 200)
        skipped, = self.client.get(url).data['stepik_skipped']
        self.assertEqual(skipped, result['report']['rows'][1])
        self.assertEqual((skipped['position'], skipped['type'], skipped['stage'], skipped['url']),
                         (2, 'number', 'compatibility', 'https://stepik.org/lesson/812/step/2'))
        self.course.is_published = True
        self.course.save()
        self.assertEqual(self.client.get(url).data['stepik_skipped'], [skipped])
        self.client.force_authenticate(self.student)
        student = self.client.get(url)
        self.assertEqual(student.status_code, 200)
        self.assertNotIn('stepik_skipped', student.data)
        self.assertNotIn(skipped['url'], student.content.decode())
        self.assertNotEqual(self.client.get(f'/api/courses/{self.course.pk}/history/').status_code, 200)

    def test_no_ready_steps_cannot_be_confirmed(self):
        result = self.preview({'block': {'name': 'number'}}, {'block': {'name': 'parsons'}})
        self.assertNotIn('preview_id', result)
        self.assertEqual(self.post('import', report=result['report'], skip_positions=[1, 2]).status_code, 400)
        self.assert_original()

    def test_fetch_parse_and_source_diagnostics_stop_before_conversion(self):
        self.enterContext(patch.object(stepik_client, 'GET_RETRY_DELAYS', ()))
        private = 'PRIVATE-WIRE-CONTENT'
        lesson = {'lessons': [{'id': 812, 'title': 'Synthetic', 'steps': [207]}]}

        def reply(body, status=200, remaining=0):
            return Mock(status=status, length=remaining, read=Mock(return_value=body))

        cases = [
            (TimeoutError(private), None, 'request', 'TimeoutError', True),
            (None, http.client.BadStatusLine(private), 'headers', 'BadStatusLine', True),
            (None, Mock(status=200, read=Mock(side_effect=http.client.IncompleteRead(private.encode()))),
             'body', 'IncompleteRead', True),
            (None, reply(b'{}', remaining=12), 'body', 'Content-Length', True),
            (None, reply(private.encode(), 429), 'http', 'HTTP 429', True),
            (None, reply(private.encode(), 403), 'access', 'HTTP 403', False),
            (None, reply(private.encode()), 'json', 'JSON', False),
            (None, reply(b'{"step-sources": []}'), 'structure', 'ID', False),
            (None, reply(b'{"step-sources": [{"id": 207, "block": {}}]}'), 'structure', 'block.name', False),
        ]
        for send_error, source_response, stage, clue, retryable in cases:
            with self.subTest(stage=stage, clue=clue), patch.object(stepik_client.http.client, 'HTTPSConnection') as https, \
                    patch('api.stepik_lesson.prepare_step') as converter:
                conn = https.return_value
                conn.request.side_effect = [None, send_error]
                conn.getresponse.side_effect = [reply(json.dumps(lesson).encode()), source_response]
                res = self.post('preview', url='https://stepik.org/lesson/812')
                self.assertEqual(res.status_code, 200)
                row, = res.data['report']['rows']
                self.assertEqual((row['position'], row['stage'], row['type'], row['retryable']),
                                 (1, stage, None, retryable))
                self.assertIn(clue, row['reason'])
                self.assertNotIn(private, res.content.decode())
                self.assertNotIn('lesson-test-token', res.content.decode())
                self.assertNotIn('preview_id', res.data)
                converter.assert_not_called()
                self.assert_original()

    def test_rollback_includes_lesson_blocks_and_history(self):
        result = self.preview(theory_fixture(), choice_fixture())
        def fail_second(request, lesson, order, content, kind, identity):
            if order == 2:
                raise RuntimeError('test failure during import')
            return create_imported_block(request, lesson, order, content, kind, identity)
        with patch('api.stepik_lesson.create_imported_block', side_effect=fail_second):
            with self.assertRaises(RuntimeError):
                self.post('import', preview_id=result['preview_id'])
        self.assert_original()

    def test_binding_publication_and_permissions(self):
        result = self.preview(theory_fixture())
        # A course receipt cannot be spent at the original single-step endpoint.
        res = self.client.post(self.url + 'link/', {'mode': 'import', 'preview_id': result['preview_id']}, format='json')
        self.assertEqual(res.status_code, 400)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.post('import', preview_id=result['preview_id']).status_code, 404)
        self.client.force_authenticate(self.student)
        self.assertEqual(self.post('preview', url='https://stepik.org/lesson/812').status_code, 403)
        self.client.force_authenticate(self.author)
        self.course.is_published = True
        self.course.save()
        self.assertEqual(self.post('import', preview_id=result['preview_id']).status_code, 400)
        self.assert_original()

    def test_invalid_metadata_and_course_url(self):
        self.assertNotIn('preview_id', self.preview(theory_fixture(), title=' '))
        self.assertNotIn('preview_id', self.preview())
        self.assertEqual(self.post('preview', url='https://stepik.org/course/812').status_code, 400)
        self.assert_original()
