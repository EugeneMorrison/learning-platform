"""Owner-only, single-step import into a draft lesson. No uploaded source is stored."""
import json

from bs4 import BeautifulSoup

from django.db import transaction
from django.db.models import Max
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .edit_history import record_edit, snapshot
from .exercise_html import EXTERNAL_IMAGE_NOTICE
from .models import Block, Course, Lesson, StepikImportSource
from .permissions import IsAuthor
from .serializers import BlockSerializer, block_content_error
from .stepik_import import MAX_UPLOAD_BYTES, StepikImportError, convert_step_source
from .stepik_media.localization import localize_blocks
from .stepik_provenance import source_identity


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate key')
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError('non-finite JSON number')


def owned_draft(request, lesson_id):
    if not request.user.is_active:
        raise PermissionDenied()
    lesson = get_object_or_404(Lesson, pk=lesson_id, course__author=request.user)
    if lesson.course.is_published:
        raise ValidationError({'detail': 'Импорт доступен только в неопубликованный курс.'})
    return lesson


def prepare_step(data):
    try:
        content, report = convert_step_source(data)
    except StepikImportError as exc:
        raise ValidationError({'detail': str(exc)}) from None
    except (ValueError, RecursionError):
        raise ValidationError({'detail': 'Не удалось разобрать исходник шага Stepik.'}) from None
    # The runner image has no Django dependencies; these constants describe
    # its existing contract (api.runner.TIMEOUT_SECONDS / runner.sandbox).
    if report['type'] == 'CODE':
        from .runner import TIMEOUT_SECONDS
        report['local_limits'] = {'time': TIMEOUT_SECONDS, 'memory': 256}
    prompt = data['block'].get('text')
    if prompt:
        report['excerpt'] = BeautifulSoup(prompt, 'html.parser').get_text(' ', strip=True)[:240]
    return content, report


@transaction.atomic
def create_imported_block(request, lesson, order, content, kind, identity, *, block_id=None):
    serializer = BlockSerializer(data={'lesson': str(lesson.pk), 'type': kind,
                                       'order_index': order, 'content': content},
                                 context={'request': request})
    serializer.is_valid(raise_exception=True)
    block = serializer.save(id=block_id) if block_id else serializer.save()
    StepikImportSource.objects.create(block=block, **identity)
    record_edit(request.user, block, 'created', None, snapshot(block))
    return serializer


def append_step(request, lesson, content, report, identity):
    kind = report['type']
    if problem := block_content_error(kind, content):
        raise ValidationError({'content': [problem]})
    [(kind, content, identity, block_id)], warnings = localize_blocks(lesson.course_id, [(kind, content, identity)])
    with transaction.atomic():
        course = get_object_or_404(Course.objects.select_for_update(), pk=lesson.course_id,
                                   author=request.user, author__is_active=True, author__role='AUTHOR')
        if course.is_published:
            raise ValidationError({'detail': 'Курс уже опубликован. Импорт отменён.'})
        lesson = get_object_or_404(Lesson.objects.select_for_update(), pk=lesson.pk, course=course)
        order = (Block.objects.filter(lesson=lesson).aggregate(last=Max('order_index'))['last'] or 0) + 1
        serializer = create_imported_block(request, lesson, order, content, kind, identity, block_id=block_id)
    report = {**report, 'warnings': [message for message in report['warnings'] if message != EXTERNAL_IMAGE_NOTICE]
                                     + warnings}
    return Response({'block': serializer.data, 'report': report}, status=201)


class ImportStepikStepView(APIView):
    permission_classes = [IsAuthenticated, IsAuthor]
    parser_classes = [MultiPartParser]

    def post(self, request, lesson_id):
        lesson = owned_draft(request, lesson_id)
        upload = request.FILES.get('file')
        if (len(request.FILES) != 1 or len(request.FILES.getlist('file')) != 1
                or not upload or not upload.name.lower().endswith('.step')):
            raise ValidationError({'detail': 'Выберите один файл Stepik .step.'})
        raw = upload.read(MAX_UPLOAD_BYTES + 1)
        if len(raw) > MAX_UPLOAD_BYTES:
            raise ValidationError({'detail': 'Файл больше 1 МиБ.'})
        mode = request.data.get('mode', 'preview')
        if mode not in ('preview', 'import'):
            raise ValidationError({'detail': 'Неизвестный режим импорта.'})
        try:
            data = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=unique_object,
                              parse_constant=reject_constant)
        except (UnicodeError, ValueError, RecursionError):
            raise ValidationError({'detail': 'Файл должен содержать корректный UTF-8 JSON Stepik.'})
        content, report = prepare_step(data)
        if mode == 'preview':
            return Response({'report': report})
        return append_step(request, lesson, content, report, source_identity(data, 'file'))
