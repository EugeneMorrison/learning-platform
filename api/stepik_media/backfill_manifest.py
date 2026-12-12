"""Strict parsing for the operator-reviewed Stepik backfill manifest."""
import json
from pathlib import Path
from uuid import UUID

from .backfill import REVIEW_HASH, ReviewedBlock, ReviewedReference
from .backfill_plan import BACKFILL_FIELDS
from .inventory import SCAN_LIMITS
from .references import MAX_FINDINGS_PER_BLOCK, MAX_HTML_FIELD_CHARS

MAX_MANIFEST_BYTES = 4 * 1024**2


class ManifestError(ValueError):
    """Arguments contain only a fixed, report-safe reason."""


def canonical_uuid(value, error):
    if isinstance(value, str):
        try:
            parsed = UUID(value)
        except ValueError:
            pass
        else:
            if str(parsed) == value:
                return parsed
    raise ManifestError(error)


def _strict_object(pairs):
    obj = {}
    for name, value in pairs:
        if name in obj:
            raise ManifestError('duplicate-json-key')
        obj[name] = value
    return obj


def _require_keys(obj, keys, error):
    if not isinstance(obj, dict) or obj.keys() != keys:
        raise ManifestError(error)


def _require_hash(value, error):
    if not isinstance(value, str) or not REVIEW_HASH.fullmatch(value):
        raise ManifestError(error)
    return value


def _read_document(path):
    try:
        path = Path(path)
        if not path.is_file():
            raise ManifestError('manifest-unreadable')
        with path.open('rb') as source:
            raw = source.read(MAX_MANIFEST_BYTES + 1)
    except ManifestError:
        raise
    except (OSError, TypeError, ValueError):
        raise ManifestError('manifest-unreadable') from None
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestError('manifest-too-large')
    try:
        return json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_strict_object)
    except ManifestError:
        raise
    except (ValueError, RecursionError):
        raise ManifestError('malformed-json') from None


def _parse_block(course_id, entry):
    _require_keys(entry, {'block', 'lesson', 'block_type', 'provenance', 'content_fingerprint', 'references'},
                  'invalid-block-entry')
    block_id = canonical_uuid(entry['block'], 'invalid-block-uuid')
    lesson_id = canonical_uuid(entry['lesson'], 'invalid-lesson-uuid')
    kind = entry['block_type']
    if not isinstance(kind, str) or kind not in BACKFILL_FIELDS:
        raise ManifestError('unsupported-block-type')
    origin = entry['provenance']
    if origin not in ('recorded_import', 'approved_legacy'):
        raise ManifestError('origin-review-required')
    fingerprint = _require_hash(entry['content_fingerprint'], 'invalid-content-fingerprint')
    references = entry['references']
    if not isinstance(references, list) or not references:
        raise ManifestError('missing-reviewed-references')
    if len(references) > MAX_FINDINGS_PER_BLOCK:
        raise ManifestError('block-reference-limit')

    reviewed, seen = [], set()
    for ref in references:
        _require_keys(ref, {'field', 'element', 'reference_hash'}, 'invalid-reference-entry')
        field, element = ref['field'], ref['element']
        if field != BACKFILL_FIELDS[kind]:
            raise ManifestError('unsupported-execution-field')
        if type(element) is not int or not 1 <= element <= MAX_HTML_FIELD_CHARS:
            raise ManifestError('invalid-reference-element')
        if (field, element) in seen:
            raise ManifestError('duplicate-reference-occurrence')
        seen.add((field, element))
        reviewed.append(ReviewedReference(field, element, _require_hash(ref['reference_hash'], 'invalid-reference-hash')))
    return ReviewedBlock(course_id, lesson_id, block_id, kind, origin, fingerprint, tuple(reviewed))


def read_review_manifest(path, course_id):
    doc = _read_document(path)
    _require_keys(doc, {'schema_version', 'course', 'blocks'}, 'invalid-manifest-structure')
    if type(doc['schema_version']) is not int or doc['schema_version'] != 1:
        raise ManifestError('unsupported-manifest-version')
    if canonical_uuid(doc['course'], 'invalid-manifest-course') != course_id:
        raise ManifestError('manifest-course-mismatch')
    blocks = doc['blocks']
    if not isinstance(blocks, list) or not blocks:
        raise ManifestError('missing-reviewed-blocks')
    if len(blocks) > SCAN_LIMITS['max_blocks'][0]:
        raise ManifestError('manifest-block-limit')

    reviewed, seen = [], set()
    count = 0
    for entry in blocks:
        block = _parse_block(course_id, entry)
        if block.block_id in seen:
            raise ManifestError('duplicate-block-entry')
        seen.add(block.block_id)
        count += len(block.references)
        if count > SCAN_LIMITS['max_findings'][0]:
            raise ManifestError('manifest-reference-limit')
        reviewed.append(block)
    return tuple(reviewed)
