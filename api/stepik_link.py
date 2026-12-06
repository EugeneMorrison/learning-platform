"""Short-lived OAuth and preview state for Stepik step and lesson imports."""
import re
import secrets
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.core.cache import cache, caches
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from rest_framework.exceptions import Throttled, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import stepik_client
from .permissions import IsAuthor
from .serializers import LessonSerializer
from .stepik_lesson import PREVIEW_SLOTS, import_lesson, lesson_preview, owned_draft_course
from .stepik_import_views import append_step, owned_draft, prepare_step
from .stepik_provenance import source_identity

TTL = 600
CALLBACK = '/api/stepik/oauth/callback/'
EXPIRED = 'Срок подтверждения истёк или запрос уже использован. Проверьте ссылку ещё раз.'


def opaque_id():
    return secrets.token_urlsafe(32)


def handle(value):
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{43}', value)


def consume(key, validate=None, storage=cache):
    record = storage.get(key)
    if record is None:
        raise ValidationError({'detail': EXPIRED})
    if validate:
        validate(record)
    # Only the caller that deleted the entry can exchange the code or append.
    if not storage.delete(key):
        raise ValidationError({'detail': EXPIRED})
    return record


def begin_authorization(request, target, destination, address):
    uri = settings.STEPIK_REDIRECT_URI
    if not settings.STEPIK_CLIENT_ID or not settings.STEPIK_CLIENT_SECRET:
        raise ValidationError({'detail': 'Подключение Stepik не настроено. Укажите STEPIK_CLIENT_ID и STEPIK_CLIENT_SECRET на сервере.'})
    callback = urlsplit(uri)
    origin = f'{callback.scheme}://{callback.netloc}'
    if request.headers.get('Origin', request.build_absolute_uri('/')[:-1]) != origin:
        raise ValidationError({'detail': f'Откройте редактор урока на {origin}, чтобы вернуться в тот же аккаунт после входа в Stepik.'})
    state, browser = opaque_id(), opaque_id()
    cache.set('stepik:state:' + state, (str(request.user.pk), destination, str(target.pk), address, browser), TTL)
    query = urlencode({'response_type': 'code', 'client_id': settings.STEPIK_CLIENT_ID,
                       'redirect_uri': uri, 'scope': 'read', 'state': state})
    response = Response({'authorize_url': 'https://stepik.org/oauth2/authorize/?' + query})
    response.set_cookie('stepik_' + state, browser, max_age=TTL, path=CALLBACK,
                        secure=callback.scheme == 'https', httponly=True, samesite='Lax')
    return response


@require_GET
@never_cache
def oauth_callback(request):
    # The top-level redirect carries no local JWT. Only stage the code here.
    # Its exchange requires the initiating author's JWT back in the lesson.
    state = request.GET.get('state')
    key = 'stepik:state:' + state if handle(state) else None
    record = cache.get(key) if key else None
    proof = request.COOKIES.get('stepik_' + state, '') if record else ''
    if not record or not handle(proof) or not secrets.compare_digest(proof, record[-1]) or not cache.delete(key):
        response = HttpResponse('Запрос авторизации устарел. Вернитесь в редактор урока и проверьте ссылку снова.',
                                status=400, content_type='text/plain; charset=utf-8')
    else:
        owner, destination, target_id, address, _ = record
        code = request.GET.get('code', '')
        if request.GET.get('error') or not 0 < len(code) <= 2048:
            code = None
        receipt = opaque_id()
        cache.set(f'stepik:return:{owner}:{destination}:{target_id}:{receipt}', (address, code), TTL)
        path = f'/courses/{target_id}/' if destination == 'course' else f'/lesson/{target_id}/edit/'
        response = HttpResponseRedirect(f'{path}#stepik-return={receipt}')
        response.delete_cookie('stepik_' + state, path=CALLBACK, samesite='Lax')
    response['Referrer-Policy'] = 'no-referrer'
    return response


class StepikImportLinkView(APIView):
    preview_cache = cache
    permission_classes = [IsAuthenticated, IsAuthor]
    parser_classes = [JSONParser]

    def confirm_preview(self, request, target, key):
        return self.confirm(request, target, *consume(key))

    def finalize_response(self, *args, **kwargs):
        response = super().finalize_response(*args, **kwargs)
        response['Cache-Control'] = 'no-store'
        return response

    def post(self, request, **kwargs):
        target = self.owned_target(request, **kwargs)
        if not isinstance(request.data, dict):
            raise ValidationError({'detail': 'Нужен объект JSON с режимом импорта.'})
        owner = request.user.pk
        scope = f'{owner}:{self.destination}:{target.pk}:'
        token_key = f'stepik:access:{owner}'
        mode = request.data.get('mode')
        try:
            if mode == 'import':
                preview = request.data.get('preview_id')
                if not handle(preview):
                    raise ValidationError({'detail': EXPIRED})
                return self.confirm_preview(request, target, 'stepik:preview:' + scope + preview)
            if mode == 'resume':
                receipt = request.data.get('receipt')
                if not handle(receipt):
                    raise ValidationError({'detail': EXPIRED})
                address, code = consume('stepik:return:' + scope + receipt)
                if code is None:
                    raise ValidationError({'detail': 'Stepik не предоставил доступ. Урок не изменён.'})
                token, ttl = stepik_client.exchange_code(code)
                cache.set(token_key, token, ttl)
            elif mode == 'preview':
                address = self.parse_address(request.data.get('url'))
                token = cache.get(token_key)
                if token is None:
                    return begin_authorization(request, target, self.destination, address)
            else:
                raise ValidationError({'detail': 'Неизвестный режим импорта.'})

            try:
                data, payload = self.preview(address, token)
            except stepik_client.ExpiredAuthorization:
                cache.delete(token_key)
                return begin_authorization(request, target, self.destination, address)
            if data['report'].get('authorization_expired'):
                cache.delete(token_key)
        except stepik_client.StepikAPIError as exc:
            raise ValidationError({'detail': str(exc)}) from None
        if payload is not None:
            preview = opaque_id()
            self.preview_cache.set('stepik:preview:' + scope + preview, payload, TTL)
            data['preview_id'] = preview
        return Response(data)


class StepikLinkView(StepikImportLinkView):
    destination = 'lesson'
    owned_target = staticmethod(owned_draft)
    parse_address = staticmethod(stepik_client.step_address)
    confirm = staticmethod(append_step)

    def preview(self, address, token):
        source = stepik_client.author_source(address, token)
        content, report = prepare_step(source)
        lesson_number, step = address
        path = f'lesson/{lesson_number}/step/{step}' if lesson_number else f'step/{step}'
        identity = source_identity(source, 'link', lesson_id=lesson_number,
                                   position=step if lesson_number else None)
        return {'report': report, 'url': 'https://stepik.org/' + path}, (content, report, identity)


class StepikLessonLinkView(StepikImportLinkView):
    @property
    def preview_cache(self):
        return caches['stepik_lessons']

    destination = 'course'
    owned_target = staticmethod(owned_draft_course)
    parse_address = staticmethod(stepik_client.lesson_address)
    confirm = staticmethod(import_lesson)

    def confirm_preview(self, request, target, key):
        # A lost success response can be retried with the same receipt. Keep
        # the lesson ID and its localization warnings after commit.
        completed = key + ':created'
        receipt = cache.get(completed)
        if receipt:
            lesson_id, warnings = receipt if isinstance(receipt, tuple) else (receipt, [])
            lesson = get_object_or_404(target.lessons, pk=lesson_id)
            return Response({'lesson': LessonSerializer(lesson).data, **({'warnings': warnings} if warnings else {})})
        def verify_skips(payload):
            expected = [row['position'] for row in payload[2]]
            positions = request.data.get('skip_positions', [])
            if (not isinstance(positions, list) or any(type(n) is not int for n in positions)
                    or positions != expected):
                raise ValidationError({'detail': 'Подтвердите пропуск всех перечисленных шагов в предпросмотре.'})

        payload = consume(key, verify_skips, self.preview_cache)
        try:
            response = self.confirm(request, target, *payload)
        except Exception:
            # import_lesson has rolled back. The reviewed selection can be retried.
            self.preview_cache.set(key, payload, TTL)
            raise
        cache.set(completed, (response.data['lesson']['id'], response.data.get('warnings', [])), TTL)
        return response

    def preview(self, address, token):
        if not PREVIEW_SLOTS.acquire(blocking=False):
            raise Throttled(wait=5, detail='Сейчас проверяются другие уроки Stepik. Попробуйте позже.')
        try:
            report, payload = lesson_preview(address, token)
        finally:
            PREVIEW_SLOTS.release()
        return {'report': report, 'url': f'https://stepik.org/lesson/{address}'}, payload
