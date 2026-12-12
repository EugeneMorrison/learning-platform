"""Plan changes to current Stepik image references without mutating state."""
from collections import Counter
import json
from time import monotonic

from django.db.models import Case, Value, When
from django.utils.crypto import salted_hmac

from api.models import Attempt, Block, Progress

from .image_validation import Failure, normalized_url
from .inventory import bounded_image_rows, provenance_schema_available
from .references import (
    MAX_FINDINGS_PER_BLOCK, PRIVATE_IMAGE_URL, EnumerationLimit, Finding, classify_reference, enumerate_images,
    reference_key,
)

BACKFILL_FIELDS = {
    'TEXT': 'html', 'CODE': 'prompt', 'FILL': 'prompt', 'SORT': 'prompt',
    'MATCH': 'prompt', 'TABLE': 'prompt', 'NUMBER': 'prompt',
}


def reviewed_content_fingerprint(content, updated_at):
    """Bind a review to the entire JSON document and the author revision."""
    payload = json.dumps([updated_at.isoformat(), content], ensure_ascii=True,
                         sort_keys=True, separators=(',', ':'))
    # Reports can include a commitment to answer-bearing content. Key the
    # fingerprint so someone with the report cannot test guessed answer keys.
    return salted_hmac('stepik-backfill-review-v1', payload, algorithm='sha256').hexdigest()


def block_provenance(row, approved_legacy):
    if row.get('stepik_import_source__method'):
        return 'recorded_import'
    if row['id'] in approved_legacy:
        return 'approved_legacy'
    return 'unverified_origin'


def classify_finding(finding, block_id, ambiguous_elements):
    """Use the downloader's syntactic URL policy without resolving or fetching."""
    construct = finding.construct
    if construct.startswith('unscanned:'):
        return 'unscanned', construct
    if construct.startswith('duplicate-attribute:'):
        # An attribute name can contain arbitrary input.
        return 'ambiguous_reference', 'duplicate-attribute'
    if construct != 'img[src]':
        # Unsupported constructs can include a custom tag name from the HTML.
        reason = 'missing-src' if construct == 'img:missing-src' else 'unsupported-html-construct'
        return 'unsupported_reference', reason
    if not finding.reference:
        return 'unsupported_reference', 'empty-src'
    if finding.span is None or (finding.field, finding.element) in ambiguous_elements:
        return 'ambiguous_reference', 'ambiguous-img-src'
    if private := PRIVATE_IMAGE_URL.fullmatch(finding.reference):
        if private['block_id'] == str(block_id):
            return 'already_localized', 'same-block-private-url'
        return 'unsupported_reference', 'other-block-private-url'
    if classify_reference(finding.reference)[0] == 'local':
        return 'local_reference', 'local-media-or-static'
    try:
        normalized_url(finding.reference)
    except Failure:
        return 'unsupported_reference', 'outside-stepik-fetch-policy'
    return 'eligible_external', 'stepik-cdn-img-src'


def classified_findings(block_id, findings):
    ambiguous_elements = {(finding.field, finding.element) for finding in findings
                          if finding.construct.startswith(('duplicate-attribute:', 'unsupported:img['))}
    for finding in findings:
        classification, reason = classify_finding(finding, block_id, ambiguous_elements)
        yield finding, classification, reason


def report_findings(row, findings, provenance):
    fingerprint = None
    for finding, classification, reason in classified_findings(row['id'], findings):
        item = {
            'block': str(row['id']), 'field': finding.field, 'element': finding.element,
            'classification': classification, 'reason': reason, 'provenance': provenance,
        }
        if finding.reference is not None:
            item['reference_hash'] = reference_key(finding.reference)
        if provenance == 'recorded_import':
            item['import_method'] = row['stepik_import_source__method']
            item['identity_status'] = row['stepik_import_source__identity_status']
        if classification == 'eligible_external':
            if fingerprint is None:
                fingerprint = reviewed_content_fingerprint(row['inventory_content'], row['updated_at'])
            item.update(lesson=str(row['lesson_id']), block_type=row['type'], content_fingerprint=fingerprint,
                        execution_supported=BACKFILL_FIELDS.get(row['type']) == finding.field)
            item['review'] = ('legacy_approval_required' if provenance == 'unverified_origin'
                              else 'candidate_review_required')
        yield item


def snapshot_risk(block_id, remaining, deadline):
    """Project only key presence from a bounded sample of student records."""
    inspected = 0
    for model in (Progress, Attempt):
        if not remaining or monotonic() >= deadline:
            return 'unknown_budget', inspected
        matches = model.objects.filter(block_id=block_id).order_by().annotate(
            has_snapshot=Case(When(answer__has_key='quiz_snapshot', then=Value(True)), default=Value(False)),
        ).values_list('has_snapshot', flat=True)[:remaining]
        flags = list(matches)
        inspected += len(flags)
        remaining -= len(flags)
        if any(flags):
            return 'may_be_affected', inspected
        if not remaining or monotonic() >= deadline:
            return 'unknown_budget', inspected
    return 'no_snapshot_found', inspected


def plan_course_images(course, *, after, approved_legacy, limits, max_snapshot_rows):
    """Return one redacted, block-ordered page for an explicitly selected course."""
    deadline = monotonic() + limits['max_seconds']
    schema_available = provenance_schema_available()
    blocks = Block.objects.filter(lesson__course_id=course.pk)
    if after is not None:
        blocks = blocks.filter(pk__gt=after)
    max_content_bytes = min(limits['max_content_bytes'], limits['max_total_bytes'])
    rows = bounded_image_rows(blocks, max_blocks=limits['max_blocks'], max_content_bytes=max_content_bytes,
                              include_provenance=schema_available)

    items, quizzes = [], []
    provenance_counts = Counter()
    scanned = content_bytes = snapshot_rows = 0
    last_block, stop = after, None
    for row in rows.iterator(chunk_size=1):
        if scanned == limits['max_blocks']:
            stop = 'max-blocks'
            break
        if monotonic() >= deadline:
            stop = 'max-seconds'
            break
        remaining = limits['max_findings'] - len(items)
        if not remaining:
            stop = 'max-findings'
            break
        content = row['inventory_content']
        size = row['content_bytes'] if row['content_bytes'] <= max_content_bytes else 0
        if content_bytes + size > limits['max_total_bytes']:
            stop = 'max-total-bytes'
            break
        if not size:
            findings = [Finding('content', 0, 'unscanned:content-size-limit')]
        elif not isinstance(content, dict):
            findings = [Finding('content', 0, 'unscanned:invalid-content')]
        else:
            try:
                findings = enumerate_images(row['type'], content, source_spans=True,
                                            max_field_chars=limits['max_field_chars'],
                                            max_findings=min(remaining, MAX_FINDINGS_PER_BLOCK))
            except EnumerationLimit:
                if remaining < min(limits['max_findings'], MAX_FINDINGS_PER_BLOCK):
                    stop = 'max-findings'
                    break  # Retry this entire block on the next page.
                findings = [Finding('content', 0, 'unscanned:block-findings-limit')]

        scanned += 1
        content_bytes += size
        last_block = row['id']
        provenance = block_provenance(row, approved_legacy)
        provenance_counts[provenance] += 1
        block_items = list(report_findings(row, findings, provenance))
        items.extend(block_items)
        if row['type'] == 'QUIZ' and any(item['classification'] == 'eligible_external' for item in block_items):
            risk, inspected = snapshot_risk(row['id'], max_snapshot_rows - snapshot_rows, deadline)
            quizzes.append({'block': str(row['id']), 'snapshot_risk': risk})
            snapshot_rows += inspected

    counts = Counter(item['classification'] for item in items)
    return {
        'schema_version': 2, 'read_only': True, 'remote_images_verified': False,
        'course': str(course.pk), 'published': course.is_published,
        'published_course_excluded_from_initial_apply': course.is_published,
        'candidate_review_required': True, 'provenance_schema_available': schema_available,
        'provenance_is_block_origin_only': True,
        'limits': {**limits, 'max_snapshot_rows': max_snapshot_rows},
        'continuation': {
            'after': str(after) if after else None, 'has_more': stop is not None,
            'next_after': str(last_block) if stop and last_block else None, 'stop_reason': stop,
            'first_deferred_block': str(row['id']) if stop else None,
        },
        'counts': {
            'scanned_blocks': scanned, 'content_bytes': content_bytes, 'findings': len(items),
            'distinct_references': len({item['reference_hash'] for item in items if 'reference_hash' in item}),
            'by_classification': dict(counts), 'blocks_by_provenance': dict(provenance_counts),
            'quiz_snapshot_risk': dict(Counter(quiz['snapshot_risk'] for quiz in quizzes)),
        },
        'findings': items, 'quizzes': quizzes,
    }
