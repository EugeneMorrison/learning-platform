from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils.crypto import constant_time_compare
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.vary import vary_on_headers
from rest_framework.exceptions import NotFound, ParseError
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from api.block_content import student_content
from api.models import Block, Progress
from api.quiz_sampling import issued_indices, sample_image_proof
from api.quiz_state import saved_quiz_snapshot

from .references import EnumerationLimit, enumerate_images
from .storage import ImageStorageError, read_image


def _references_image(kind, content, url):
    return any(image.construct == 'img[src]' and image.reference == url
               for image in enumerate_images(kind, content))


def _sampled_image_visible(block, request):
    content = block.content
    if _references_image('QUIZ', {'question': content.get('question')}, request.path):
        return True
    if ticket := request.headers.get('X-Quiz-Sample'):
        try:
            options = [content['options'][index] for index in issued_indices(block, request.user, ticket)]
        except ParseError:
            pass
        else:
            if _references_image('QUIZ', {'options': options}, request.path):
                return True

    # Accept only snapshots vouched for by the quiz grader. Retain the
    # current-reference requirement even when the block has since changed.
    answer = Progress.objects.filter(block=block, student=request.user).values_list('answer', flat=True).first()
    snapshot = saved_quiz_snapshot(answer)
    if not snapshot or not _references_image('QUIZ', {'options': snapshot['options']}, request.path):
        return False
    proof = answer.get('sample_image_proof')
    return bool(isinstance(proof, str) and proof.isascii() and len(proof) == 64
                and constant_time_compare(proof, sample_image_proof(block, request.user, snapshot['options']))
                and _references_image('QUIZ', {'options': content['options']}, request.path))


@method_decorator([never_cache, vary_on_headers('Authorization', 'X-Quiz-Sample')], name='dispatch')
class StepikImageView(APIView):
    permission_classes = [IsAuthenticated]
    renderer_classes = [JSONRenderer]

    def perform_content_negotiation(self, request, force=False):
        # Successful requests return PNG directly. DRF only renders errors.
        return super().perform_content_negotiation(request, force=True)

    def get(self, request, block_id, digest):
        block = get_object_or_404(
            Block.objects.visible_to(request.user).select_related('lesson__course'), pk=block_id,
        )
        course = block.lesson.course
        try:
            if course.author_id == request.user.pk:
                visible = _references_image(block.type, block.content, request.path)
            elif block.type == 'QUIZ' and 'sample_size' in block.content:
                visible = _sampled_image_visible(block, request)
            else:
                visible = _references_image(block.type, student_content(block.type, block.content), request.path)
            if not visible:
                raise NotFound()
            data = read_image(course.pk, digest)
        except (EnumerationLimit, ImageStorageError):
            raise NotFound() from None

        response = HttpResponse(data, content_type='image/png')
        response['X-Content-Type-Options'] = 'nosniff'
        return response
