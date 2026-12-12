"""Validate or execute an operator-reviewed Stepik image manifest."""
from collections import Counter
from dataclasses import asdict
import json

from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder

from api.stepik_media.backfill import backfill_reviewed_images, validate_reviewed_images
from api.stepik_media.backfill_manifest import ManifestError, canonical_uuid, read_review_manifest
from api.stepik_media.inventory import sqlite_database_error

VALIDATION_FAILURE = 2
INCOMPLETE_APPLY = 3


class Command(BaseCommand):
    help = 'Validate a reviewed Stepik image manifest. Use --apply to execute it on an unpublished course.'
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument('--course', required=True, help='Local course UUID')
        parser.add_argument('--manifest', required=True, help='Path to the reviewed UTF-8 JSON manifest')
        parser.add_argument('--apply', action='store_true', help='Apply after the entire manifest passes validation')

    def _finish(self, course, mode, phase, code, outcomes=(), *, error=None):
        count = Counter(outcome.status for outcome in outcomes)
        report = {
            'schema_version': 1, 'course': str(course) if course else None, 'mode': mode, 'phase': phase,
            'exit_code': code, 'error': error,
            'counts': {status: count[status] for status in ('applied', 'skipped', 'failed', 'conflicted', 'deferred')},
            'outcomes': [asdict(outcome) for outcome in outcomes],
        }
        self.stdout.write(json.dumps(report, cls=DjangoJSONEncoder, ensure_ascii=True))
        if code:
            message = 'Backfill validation failed.' if code == VALIDATION_FAILURE else 'Backfill execution was incomplete.'
            raise CommandError(message, returncode=code)

    def handle(self, *args, **options):
        apply = options['apply'] is True
        mode = 'apply' if apply else 'dry-run'
        course = None
        try:
            course = canonical_uuid(str(options['course']), 'invalid-course-uuid')
            reviews = read_review_manifest(options['manifest'], course)
            if sqlite_database_error(require_safe_uri=True):
                raise ManifestError('database-unavailable')
        except ManifestError as error:
            self._finish(course, mode, 'validation', VALIDATION_FAILURE, error=str(error))
            return

        checks = validate_reviewed_images(course, reviews)
        if any(outcome.reason != 'dry-run' for outcome in checks):
            self._finish(course, mode, 'validation', VALIDATION_FAILURE, checks, error='review-validation-failed')
        elif not apply:
            self._finish(course, mode, 'validation', 0, checks)
        else:
            outcomes = backfill_reviewed_images(course, reviews)
            code = INCOMPLETE_APPLY if any(outcome.status != 'applied' for outcome in outcomes) else 0
            self._finish(course, mode, 'apply', code, outcomes)
