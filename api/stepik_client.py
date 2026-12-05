"""Stepik's read-only, user-authorized lesson and step API client."""
import base64
import http.client
import json
import re
import ssl
import time
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlsplit

from django.conf import settings

from .stepik_import import MAX_UPLOAD_BYTES


GET_RETRY_DELAYS = (0.25, 0.75)
MAX_RETRY_WAIT = 2
LESSON_EXTRA_REQUESTS = 4


class StepikAPIError(ValueError):
    def __init__(self, message='', *, stage='source', retryable=False, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after
        self.stage = stage
        self.retryable = retryable


class ExpiredAuthorization(StepikAPIError):
    pass


def stepik_path(url):
    if isinstance(url, str) and len(url) <= 2048:
        try:
            parsed = urlsplit(url.strip())
        except ValueError:
            return ''
        if parsed.scheme == 'https' and parsed.netloc.lower() == 'stepik.org':
            return parsed.path
    return ''


def lesson_address(url):
    # Stepik also opens lessons at /lesson/<id>/step/1?unit=... .
    match = re.fullmatch(r'/lesson/(?:[^/]+-)?([1-9][0-9]{0,12})(?:/step/[1-9][0-9]{0,8})?/?', stepik_path(url))
    if not match:
        raise StepikAPIError('Нужна ссылка на урок вида https://stepik.org/lesson/123 или на шаг этого урока.')
    return int(match[1])


def step_address(url):
    path = stepik_path(url)
    if path:
        lesson = re.fullmatch(r'/lesson/(?:[^/]+-)?([1-9][0-9]{0,12})/step/([1-9][0-9]{0,8})/?', path)
        if lesson:
            return (int(lesson[1]), int(lesson[2]))
        direct = re.fullmatch(r'/step/([1-9][0-9]{0,12})/?', path)
        if direct:
            return (None, int(direct[1]))
    raise StepikAPIError('Нужна ссылка https://stepik.org/lesson/123/step/1 или https://stepik.org/step/456.')


def request_json(method, path, headers, body=None):
    # The host and paths are built here. Never follow redirects with credentials.
    connection = http.client.HTTPSConnection('stepik.org', timeout=10)
    phase = 'request'
    status = None
    try:
        connection.request(method, path, body=body, headers=headers)
        phase = 'headers'
        response = connection.getresponse()
        status = response.status
        if status == 401 and method == 'GET':
            raise ExpiredAuthorization('HTTP 401. Доступ Stepik истёк. Авторизуйтесь ещё раз.', stage='access')
        if status in (403, 404):
            raise StepikAPIError(f'HTTP {status}. Проверьте ссылку и права на чтение авторского исходника.', stage='access')
        if status != 200:
            retry_after = response.getheader('Retry-After')
            wait = 0
            if isinstance(retry_after, str):
                try:
                    wait = int(retry_after) if retry_after.isascii() and retry_after.isdecimal() else (
                        parsedate_to_datetime(retry_after).timestamp() - time.time())
                except (OverflowError, OSError, TypeError, ValueError):
                    wait = 0
            raise StepikAPIError(f'Stepik вернул HTTP {status}.', stage='http',
                                 retryable=status in (408, 429, 500, 502, 503, 504), retry_after=wait)
        phase = 'body'
        raw = response.read(MAX_UPLOAD_BYTES + 1)
        if len(raw) > MAX_UPLOAD_BYTES:
            raise StepikAPIError('Полученный ответ Stepik превышает ограничение 1 МиБ.', stage='size')
        # HTTPResponse.read(n) can return a short body without raising IncompleteRead.
        if isinstance(response.length, int) and response.length > 0:
            raise StepikAPIError('Чтение тела ответа (HTTP 200): получено меньше данных, чем указано в Content-Length.',
                                 stage='body', retryable=True)
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            raise StepikAPIError('Разбор ответа Stepik (HTTP 200): некорректный JSON.', stage='json') from None
        if not isinstance(data, dict):
            raise StepikAPIError('Структура ответа Stepik (HTTP 200): ожидался объект JSON.', stage='structure')
        return data
    except (OSError, http.client.HTTPException) as exc:
        # Exception messages (e.g. BadStatusLine) may contain actual wire data.
        # Show the local exception class and numeric OS code only.
        label = {'request': 'Соединение и отправка запроса', 'headers': 'Получение HTTP-заголовков',
                 'body': 'Чтение тела ответа'}[phase]
        details = [type(exc).__name__]
        os_code = getattr(exc, 'winerror', None) or getattr(exc, 'errno', None)
        if type(os_code) is int:
            details.append(f'код ОС {os_code}')
        if status is not None:
            details.append(f'HTTP {status}')
        retryable = not isinstance(exc, (ssl.SSLCertVerificationError, http.client.LineTooLong,
                                         http.client.InvalidURL))
        raise StepikAPIError(f'{label}: сбой ({", ".join(details)}).', stage=phase, retryable=retryable) from None
    finally:
        connection.close()


def exchange_code(code):
    credentials = f'{settings.STEPIK_CLIENT_ID}:{settings.STEPIK_CLIENT_SECRET}'.encode()
    headers = {'Authorization': 'Basic ' + base64.b64encode(credentials).decode('ascii'),
               'Content-Type': 'application/x-www-form-urlencoded'}
    body = urlencode({'grant_type': 'authorization_code', 'code': code, 'redirect_uri': settings.STEPIK_REDIRECT_URI})
    data = request_json('POST', '/oauth2/token/', headers, body)
    token = data.get('access_token')
    lifetime = data.get('expires_in')
    if (not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9._~+/=-]{1,4096}', token)
            or str(data.get('token_type', '')).lower() != 'bearer'
            or type(lifetime) is not int or lifetime <= 0):
        raise StepikAPIError('Stepik не выдал действующий токен доступа.')
    return token, min(lifetime, 3600)


def get_one(resource, pk, token, retry_budget=None):
    # Only idempotent reads enter this loop. Each attempt opens a new connection.
    for attempt in range(len(GET_RETRY_DELAYS) + 1):
        try:
            data = request_json('GET', f'/api/{resource}/{pk}', {'Authorization': f'Bearer {token}'})
            break
        except StepikAPIError as exc:
            exhausted = attempt == len(GET_RETRY_DELAYS)
            if (not exc.retryable or exhausted or exc.retry_after > MAX_RETRY_WAIT
                    or (retry_budget is not None and next(retry_budget, None) is None)):
                if attempt and exc.retryable:
                    raise StepikAPIError(f'{exc} Попыток: {attempt + 1}.', stage=exc.stage,
                                         retryable=True, retry_after=exc.retry_after) from None
                raise
            time.sleep(max(exc.retry_after, GET_RETRY_DELAYS[attempt]))
    rows = data.get(resource)
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict) or rows[0].get('id') != pk:
        raise StepikAPIError('Структура ответа Stepik (HTTP 200): отсутствует единственный объект с запрошенным ID.',
                             stage='structure')
    return rows[0]


def author_source(address, token):
    lesson_id, number = address
    lesson = None
    if lesson_id is not None:
        lesson = get_one('lessons', lesson_id, token)
        steps = lesson.get('steps')
        if not isinstance(steps, list) or not 1 <= number <= len(steps):
            raise StepikAPIError('В уроке Stepik нет шага с такой позицией.')
        number = steps[number - 1]
        if type(number) is not int or number <= 0:
            raise StepikAPIError('В списке шагов Stepik отсутствует идентификатор.')
    source = get_one('step-sources', number, token)
    if lesson is not None:
        # Preserve identity already established by the ordered lesson response.
        source = {**source, 'lesson': lesson_id, 'position': address[1]}
        if type(lesson.get('course')) is int and 0 < lesson['course'] <= 2**63 - 1:
            source['course'] = lesson['course']
    return source
