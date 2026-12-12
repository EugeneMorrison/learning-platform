"""Internal execution for explicitly reviewed Stepik image candidates.

Callers must coordinate an author-edit window and have editors reload before
resuming. The ordinary editor can still send stale full-content PATCHes after
the conditional update. This interface accepts reviews from trusted callers.
"""
from dataclasses import dataclass
import json
import re
from uuid import UUID

from django.db import OperationalError, connection
from django.db.models import BinaryField, Exists, OuterRef
from django.db.models.functions import Cast

from api.models import Block, Course, Lesson, StepikImportSource

from . import localization
from .backfill_plan import BACKFILL_FIELDS, block_provenance, classified_findings, reviewed_content_fingerprint
from .inventory import SCAN_LIMITS, bounded_image_rows, provenance_schema_available
from .references import EnumerationLimit, enumerate_images, reference_key

REVIEW_FIELD = re.compile(r'(?:html|prompt|template|question|options\[[0-9]{1,6}\])')
REVIEW_HASH = re.compile(r'[0-9a-f]{64}')


@dataclass(frozen=True)
class ReviewedReference:
    field: str
    element: int
    reference_hash: str


@dataclass(frozen=True)
class ReviewedBlock:
    course_id: UUID
    lesson_id: UUID
    block_id: UUID
    block_type: str
    provenance: str
    content_fingerprint: str
    references: tuple[ReviewedReference, ...]


@dataclass(frozen=True)
class BackfillOutcome:
    block_id: UUID
    reference: ReviewedReference
    status: str
    reason: str


def _outcomes(review, status, reason):
    return [BackfillOutcome(review.block_id, ref, status, reason) for ref in review.references]


def _load_block(review, byte_limit):
    blocks = Block.objects.filter(pk=review.block_id, type=review.block_type, lesson_id=review.lesson_id,
                                  lesson__course_id=review.course_id, lesson__course__is_published=False)
    raw_content = connection.vendor == 'sqlite'
    rows = bounded_image_rows(blocks, max_blocks=1, max_content_bytes=byte_limit,
                              include_provenance=True, raw_content=raw_content)
    row = next(iter(rows), None)
    if row is not None and raw_content:
        stored = row['inventory_content']
        row['stored_content'] = stored
        if stored is not None:
            try:
                row['inventory_content'] = json.loads(stored)
            except json.JSONDecodeError:
                # Unparseable content cannot pass the review check.
                row['inventory_content'] = None
    return row


def _commit_content(review, row, content):
    # Single guarded UPDATE, including related state, without a read/lock
    # transaction or model save. SQLite checks these conditions at write time.
    lesson = Lesson.objects.filter(pk=OuterRef('lesson_id'), course_id=review.course_id, course__is_published=False)
    source = StepikImportSource.objects.filter(block_id=OuterRef('pk'))
    origin = Exists(source) if review.provenance == 'recorded_import' else ~Exists(source)
    blocks = Block.objects.filter(
        Exists(lesson), origin, pk=review.block_id, lesson_id=review.lesson_id, type=review.block_type,
        updated_at=row['updated_at'], order_index=row['order_index'],
    )
    if 'stored_content' in row:
        blocks = blocks.alias(stored_content=Cast('content', BinaryField())).filter(stored_content=row['stored_content'])
    else:
        blocks = blocks.filter(content=row['inventory_content'])
    return blocks.update(content=content) == 1


def _approved_findings(review, content):
    eligible = {}
    for finding, classification, _ in classified_findings(
        review.block_id, enumerate_images(review.block_type, content, source_spans=True),
    ):
        if classification == 'eligible_external':
            ref = ReviewedReference(finding.field, finding.element, reference_key(finding.reference))
            eligible[ref] = finding
    wanted = set(review.references)
    if not wanted.issubset(eligible):
        return None
    return [(ref, finding) for ref, finding in eligible.items() if ref in wanted]


def _apply_approved(review, row, approved, batch):
    images, outcomes, staged = [], {}, {}
    for ref, finding in approved:
        if BACKFILL_FIELDS.get(review.block_type) != finding.field:
            outcomes[ref] = ('deferred', 'unsupported-execution-field')
            continue
        digest, reason = batch.image(localization.canonical_image_url(finding.reference))
        if digest:
            images.append((finding, digest))
            staged[finding] = ref
        else:
            outcomes[ref] = ('failed' if reason == 'image-unavailable' else 'deferred', reason)

    if images:
        content, applied = localization.rewrite_block_images(
            review.block_type, row['inventory_content'], review.block_id, images,
        )
        outcomes.update({staged[finding]: ('skipped', 'rewrite-limit') for finding in staged.keys() - applied})
        if applied:
            try:
                committed = _commit_content(review, row, content)
            except OperationalError:
                result = ('deferred', 'database-unavailable')
            else:
                result = ('applied', 'localized') if committed else ('conflicted', 'block-changed')
            outcomes.update({staged[finding]: result for finding in applied})
    return [BackfillOutcome(review.block_id, ref, *outcomes[ref]) for ref in review.references]


def _inspect_review(course_id, review, deadline, remaining_bytes):
    if review.course_id != course_id:
        return None, ('skipped', 'wrong-course'), 0
    if review.provenance not in {'recorded_import', 'approved_legacy'}:
        return None, ('skipped', 'origin-review-required'), 0
    if not remaining_bytes or localization.monotonic() >= deadline:
        reason = 'time-limit' if remaining_bytes else 'content-byte-limit'
        return None, ('deferred', reason), 0
    try:
        row = _load_block(review, min(remaining_bytes, SCAN_LIMITS['max_content_bytes'][0]))
    except OperationalError:
        return None, ('deferred', 'database-unavailable'), 0
    if row is None:
        return None, ('conflicted', 'block-scope-changed'), 0
    size = row['content_bytes']
    if size > SCAN_LIMITS['max_content_bytes'][0]:
        return None, ('deferred', 'block-content-size-limit'), 0
    if size > remaining_bytes:
        return None, ('deferred', 'content-byte-limit'), 0
    approved_legacy = {review.block_id} if review.provenance == 'approved_legacy' else set()
    if block_provenance(row, approved_legacy) != review.provenance:
        return None, ('conflicted', 'origin-changed'), size
    content = row['inventory_content']
    if (not isinstance(content, dict)
            or reviewed_content_fingerprint(content, row['updated_at']) != review.content_fingerprint):
        return None, ('conflicted', 'stale-content-review'), size
    try:
        approved = _approved_findings(review, content)
    except EnumerationLimit:
        return None, ('deferred', 'block-findings-limit'), size
    if approved is None:
        return None, ('conflicted', 'reference-review-mismatch'), size
    return (row, approved), None, size


def _validate_review_batch(course_id, reviews):
    if (len(reviews) > SCAN_LIMITS['max_blocks'][0]
            or sum(len(review.references) for review in reviews) > SCAN_LIMITS['max_findings'][0]):
        raise ValueError('Reviewed batch exceeds the block or reference limit.')
    if (len({review.block_id for review in reviews}) != len(reviews)
            or any(not review.references
                   or len({(ref.field, ref.element) for ref in review.references}) != len(review.references)
                   for review in reviews)):
        raise ValueError('Review each block and each selected occurrence once.')
    if not isinstance(course_id, UUID) or any(
        not all(isinstance(value, UUID) for value in (review.course_id, review.lesson_id, review.block_id))
        or any(not REVIEW_FIELD.fullmatch(ref.field) or not REVIEW_HASH.fullmatch(ref.reference_hash)
               or type(ref.element) is not int or ref.element <= 0 for ref in review.references)
        for review in reviews
    ):
        raise ValueError('Review identifiers must use planner field, hash, and UUID formats.')


def _course_problem(course_id):
    try:
        if not Course.objects.filter(pk=course_id, is_published=False).exists():
            return 'skipped', 'course-unavailable'
        if not provenance_schema_available():
            return 'deferred', 'provenance-schema-unavailable'
    except OperationalError:
        return 'deferred', 'database-unavailable'
    return None


def _inspect_batch(course_id, reviews, deadline):
    remaining_bytes = SCAN_LIMITS['max_total_bytes'][0]
    for review in reviews:
        inspected, problem, charged = _inspect_review(course_id, review, deadline, remaining_bytes)
        remaining_bytes -= charged
        yield review, inspected, problem


def validate_reviewed_images(course_id: UUID, reviews: tuple[ReviewedBlock, ...]) -> list[BackfillOutcome]:
    """Use the execution checks without downloading, locking or writing."""
    if not reviews:
        return []
    _validate_review_batch(course_id, reviews)
    deadline = localization.monotonic() + localization.OPERATION_SECONDS
    if problem := _course_problem(course_id):
        return [item for review in reviews for item in _outcomes(review, *problem)]
    outcomes = []
    for review, _, problem in _inspect_batch(course_id, reviews, deadline):
        if problem:
            outcomes.extend(_outcomes(review, *problem))
            continue
        for ref in review.references:
            status = ('skipped', 'dry-run') if BACKFILL_FIELDS.get(review.block_type) == ref.field else (
                'deferred', 'unsupported-execution-field'
            )
            outcomes.append(BackfillOutcome(review.block_id, ref, *status))
    return outcomes


def backfill_reviewed_images(course_id: UUID, reviews: tuple[ReviewedBlock, ...]) -> list[BackfillOutcome]:
    """Apply one bounded batch from an explicit, reviewed planner selection.

    Supply distinct blocks, each with distinct, explicitly selected reference
    occurrences. Opting into legacy origin requires 'approved_legacy'. After a
    partial commit, replan and review remaining occurrences on the new revision.
    """
    if not reviews:
        return []
    _validate_review_batch(course_id, reviews)
    deadline = localization.monotonic() + localization.OPERATION_SECONDS
    with localization.restore_interlock() as can_run:
        if not can_run:
            return [item for review in reviews for item in _outcomes(review, 'deferred', 'restore-interlock')]
        if connection.in_atomic_block or not connection.get_autocommit():
            raise RuntimeError('Run the backfill outside a database transaction.')
        if problem := _course_problem(course_id):
            return [item for review in reviews for item in _outcomes(review, *problem)]
        with localization.localization_slot() as fd:
            if fd is None:
                return [item for review in reviews for item in _outcomes(review, 'deferred', 'localization-busy')]
            batch = localization.LocalizationBatch(course_id, fd, deadline)
            outcomes = []
            for review, inspected, problem in _inspect_batch(course_id, reviews, deadline):
                if problem:
                    outcomes.extend(_outcomes(review, *problem))
                else:
                    row, approved = inspected
                    outcomes.extend(_apply_approved(review, row, approved, batch))
    return outcomes
