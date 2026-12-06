"""Preview one Stepik lesson without writes, then create its reviewed blocks together."""
import pickle
from threading import BoundedSemaphore
from time import monotonic

from django.db import transaction
from django.db.models import Max
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from . import stepik_client
from .edit_history import record_edit, snapshot
from .models import Course
from .serializers import LessonSerializer, block_content_error
from .stepik_import_views import create_imported_block, prepare_step
from .stepik_media.localization import localize_blocks
from .stepik_provenance import source_identity

MAX_LESSON_STEPS = 100
MAX_PREVIEW_BYTES = 2 * 1024 * 1024
FETCH_BUDGET_SECONDS = 120
# A disconnected HTTP client may leave its blocking Stepik read in progress.
PREVIEW_SLOTS = BoundedSemaphore(2)


def owned_draft_course(request, course_id, *, lock=False):
    if not request.user.is_active:
        raise PermissionDenied()
    courses = Course.objects.select_for_update() if lock else Course.objects.all()
    course = get_object_or_404(courses, pk=course_id, author=request.user,
                               author__is_active=True, author__role='AUTHOR')
    if course.is_published:
        raise ValidationError({'detail': 'Импорт доступен только в неопубликованный курс.'})
    return course


def lesson_preview(lesson_id, token):
    deadline = monotonic() + FETCH_BUDGET_SECONDS
    retry_budget = iter(range(stepik_client.LESSON_EXTRA_REQUESTS))
    lesson = stepik_client.get_one('lessons', lesson_id, token, retry_budget)
    title = lesson.get('title')
    ids = lesson.get('steps')
    if not isinstance(ids, list):
        raise stepik_client.StepikAPIError('Stepik не вернул упорядоченный список шагов урока.')
    if len(ids) > MAX_LESSON_STEPS:
        raise stepik_client.StepikAPIError(f'В уроке больше {MAX_LESSON_STEPS} шагов. Импортируйте нужные шаги по одному.')

    rows, blocks = [], []
    report = {'title': title if isinstance(title, str) else '', 'rows': rows}
    serializer = LessonSerializer()
    try:
        if not isinstance(title, str):
            raise ValidationError('Отсутствует название урока.')
        title = serializer.validate_title(serializer.fields['title'].run_validation(title))
    except ValidationError as exc:
        report['problem'] = 'Название урока: ' + str(exc.detail[0])
    if not ids:
        report['problem'] = 'В уроке Stepik нет шагов.'

    defer_remaining = False
    preview_bytes = 0
    for position, step_id in enumerate(ids, 1):
        row = {'position': position, 'type': None, 'ready': False}
        rows.append(row)
        if monotonic() >= deadline:
            row.update(reason='Время проверки урока истекло. Повторите проверку позже.',
                       stage='request', retryable=True)
            continue
        if defer_remaining:
            row.update(reason='Запрос пропущен: Stepik попросил подождать перед следующим запросом.',
                       stage='http', retryable=True)
            continue
        try:
            if type(step_id) is not int or step_id < 1:
                raise stepik_client.StepikAPIError('В списке шагов отсутствует корректный идентификатор.')
            if report.get('authorization_expired'):
                raise stepik_client.ExpiredAuthorization('Запрос пропущен: доступ Stepik истёк. Проверьте урок после повторного входа.',
                                                        stage='access')
            source = stepik_client.get_one('step-sources', step_id, token, retry_budget)
            raw_block = source.get('block')
            if not isinstance(raw_block, dict) or not isinstance(raw_block.get('name'), str) or not raw_block['name'].strip():
                raise stepik_client.StepikAPIError('Структура исходника: отсутствует тип шага (block.name).',
                                                  stage='structure')
            row['type'] = raw_block['name']
            content, step_report = prepare_step(source)
            kind = step_report['type']
            problem = block_content_error(kind, content)
            if problem:
                raise ValidationError({'detail': problem})
            identity = source_identity(source, 'link', lesson_id=lesson_id, position=position,
                                       course_id=lesson.get('course'))
            blocks.append((kind, content, identity))
            row.update(ready=True, native_type=kind, warnings=step_report['warnings'])
        except stepik_client.StepikAPIError as exc:
            row.update(reason=str(exc), stage=exc.stage, retryable=exc.retryable)
            defer_remaining = exc.retryable and exc.retry_after > 0
            if isinstance(exc, stepik_client.ExpiredAuthorization):
                report['authorization_expired'] = True
        except ValidationError as exc:
            row.update(reason=str(exc.detail['detail']), stage='compatibility', retryable=False)
        # Count each row once, in the same representation as the process cache.
        preview_bytes += len(pickle.dumps((row, blocks[-1] if row['ready'] else None)))
        if preview_bytes > MAX_PREVIEW_BYTES:
            raise stepik_client.StepikAPIError('Предпросмотр урока превышает 2 МиБ. Импортируйте нужные шаги по одному.')
    skipped = [row for row in rows if not row['ready']]
    for row in skipped:
        row['url'] = f'https://stepik.org/lesson/{lesson_id}/step/{row["position"]}'
    return report, (title, blocks, skipped) if blocks and 'problem' not in report else None


def import_lesson(request, course, title, blocks, skipped):
    blocks, warnings = localize_blocks(course.pk, blocks)
    with transaction.atomic():
        serializer = save_lesson(request, course, title, blocks, skipped)
    return Response({'lesson': serializer.data, **({'warnings': warnings} if warnings else {})}, status=201)


def save_lesson(request, course, title, blocks, skipped):
    course = owned_draft_course(request, course.pk, lock=True)
    order = (course.lessons.aggregate(last=Max('order_index'))['last'] or 0) + 1
    serializer = LessonSerializer(data={'course': course.pk, 'title': title, 'order_index': order})
    serializer.is_valid(raise_exception=True)
    lesson = serializer.save()
    created = snapshot(lesson)
    if skipped:
        created['stepik_skipped'] = skipped
    record_edit(request.user, lesson, 'created', None, created)
    for position, (kind, content, identity, block_id) in enumerate(blocks, 1):
        if block_id:
            create_imported_block(request, lesson, position, content, kind, identity, block_id=block_id)
        else:
            create_imported_block(request, lesson, position, content, kind, identity)
    return serializer
