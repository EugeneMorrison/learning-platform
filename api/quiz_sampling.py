"""Issue reproducible quiz draws without sending the answer key or pool indices."""
import json
import random
import secrets

from django.core import signing
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import ParseError
from .block_content import sample_indices
from .models import Progress


def sample_image_proof(block, user, options):
    # Other block types may accept arbitrary answer metadata. Only the quiz
    # grader can vouch that these options were issued to this learner.
    return salted_hmac(f'quiz-sample-images:{block.pk}:{user.pk}', json.dumps(options),
                       algorithm='sha256').hexdigest()


def sample_signer(block, user):
    return signing.Signer(salt=f'quiz-sample:{block.pk}:{block.updated_at.isoformat()}:{user.pk}')


def attempt_nonce(block, user):
    progress = Progress.objects.filter(block=block, student=user).values('is_correct', 'attempts').first()
    if progress and progress['is_correct']:
        return None  # Practice cannot change the recorded first success.
    return str(progress['attempts'] if progress else 0)


def ticket_indices(block, ticket):
    seed = salted_hmac('quiz-sample-draw', ticket, algorithm='sha256').digest()
    return sample_indices(block.content, random.Random(seed))


def issued_indices(block, user, ticket):
    if not isinstance(ticket, str) or len(ticket) > 160:
        raise ParseError('Получите выборку вариантов для этой попытки.')
    try:
        nonce = sample_signer(block, user).unsign(ticket)
    except signing.BadSignature:
        raise ParseError('Выборка недействительна. Обновите задание.') from None
    expected = attempt_nonce(block, user)
    if (expected is None and not nonce.startswith('practice-')) or (expected is not None and nonce != expected):
        raise ParseError('Эта попытка уже завершена. Обновите задание.')
    return ticket_indices(block, ticket)


def issue_sample(block, user):
    nonce = attempt_nonce(block, user)
    if nonce is None:
        nonce = 'practice-' + secrets.token_urlsafe(24)
    ticket = sample_signer(block, user).sign(nonce)
    indices = ticket_indices(block, ticket)
    return {'question': block.content['question'], 'multiple_answers': True, 'shuffle_options': False,
            'options': [block.content['options'][i] for i in indices], 'sample_ticket': ticket,
            'quiz_revision': block.updated_at.isoformat()}
