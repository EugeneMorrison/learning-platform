"""Course-scoped, read-only Stepik image backfill dry run."""
import json
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from api.models import Course
from api.stepik_media.backfill_plan import plan_course_images
from api.stepik_media.inventory import SCAN_LIMITS, add_scan_limits, sqlite_database_error
from api.stepik_media.references import MAX_HTML_FIELD_CHARS


class Command(BaseCommand):
    help = 'Plan Stepik image backfill for one course. Reports contain hashes and require candidate review.'
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument('--course', required=True, type=UUID, help='Local course UUID')
        parser.add_argument('--after', type=UUID, help='Exclusive block UUID cursor from the previous page')
        parser.add_argument('--approve-legacy-block', action='append', type=UUID, default=[],
                            help='Explicitly approved legacy block UUID in this course. Repeatable.')
        parser.add_argument('--max-snapshot-rows', type=int, default=1000,
                            help='Max Progress and Attempt rows checked for snapshot presence. Zero skips this check.')
        add_scan_limits(parser)

    def handle(self, *args, **options):
        limits = {name: options[name] for name in SCAN_LIMITS}
        for name, value in limits.items():
            if value <= 0:
                raise CommandError(f'--{name.replace("_", "-")} must be positive.')
        if limits['max_field_chars'] > MAX_HTML_FIELD_CHARS:
            raise CommandError(f'--max-field-chars must fit the private image delivery limit ({MAX_HTML_FIELD_CHARS}).')
        if options['max_snapshot_rows'] < 0:
            raise CommandError('--max-snapshot-rows cannot be negative.')
        if problem := sqlite_database_error(require_safe_uri=True):
            raise CommandError(problem)
        try:
            course = Course.objects.only('pk', 'is_published').get(pk=options['course'])
        except Course.DoesNotExist:
            raise CommandError('Course UUID not found.') from None
        report = plan_course_images(course, after=options['after'],
                                    approved_legacy=set(options['approve_legacy_block']), limits=limits,
                                    max_snapshot_rows=options['max_snapshot_rows'])
        self.stdout.write(json.dumps(report, ensure_ascii=True, indent=2))
