"""Bounded, read-only inventory of current native block content."""
from collections import Counter
import json
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit
from uuid import UUID

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, models
from django.db.models.functions import Cast, Length

from api.models import Block, StepikImportSource
from api.stepik_media.references import (
    EnumerationLimit, classify_reference, enumerate_images, origin, public_reference, reference_key,
)


class Command(BaseCommand):
    help = 'Read-only image candidates; no downloads, writes, or inferred Stepik provenance.'
    requires_system_checks = []

    def add_arguments(self, parser):
        for name in ('course', 'lesson', 'block'):
            parser.add_argument('--' + name, action='append', type=UUID, default=[], help='UUID; repeatable')
        parser.add_argument('--all-current', action='store_true', help='Explicitly scan current content across courses')
        parser.add_argument('--hostname', action='append', default=[], help='Exact hostname; repeatable; no DNS lookup')
        parser.add_argument('--local-origin', action='append', default=[], help='Explicit local origin, e.g. https://uchebus.ru')
        parser.add_argument('--format', choices=['text', 'json'], default='text')
        parser.add_argument('--max-blocks', type=int, default=1000)
        parser.add_argument('--max-findings', type=int, default=10000, help='References plus diagnostic findings')
        parser.add_argument('--max-field-chars', type=int, default=65536)
        parser.add_argument('--max-content-bytes', type=int, default=1024 * 1024, help='Per block')
        parser.add_argument('--max-total-bytes', type=int, default=32 * 1024 * 1024)
        parser.add_argument('--max-seconds', type=int, default=30)

    def handle(self, *args, **options):
        database_name = str(connection.settings_dict['NAME'])
        if (connection.vendor == 'sqlite' and database_name != ':memory:'
                and not database_name.startswith('file:') and not Path(database_name).is_file()):
            raise CommandError('Database file does not exist; inventory will not create it.')
        if not options['all_current'] and not any(options[name] for name in ('course', 'lesson', 'block')):
            raise CommandError('Specify --course, --lesson, --block or --all-current. No implicit global scan.')
        for name in ('max_blocks', 'max_findings', 'max_field_chars', 'max_content_bytes', 'max_total_bytes', 'max_seconds'):
            if options[name] <= 0:
                raise CommandError(f'--{name.replace("_", "-")} must be positive.')
        hosts, origins = set(), set()
        try:
            for value in options['hostname']:
                parsed = urlsplit('https://' + value)
                if parsed.path or parsed.query or parsed.fragment or parsed.netloc != value or ':' in value:
                    raise ValueError()
                hosts.add(origin('https://' + value)[1])
            for value in options['local_origin']:
                parsed = urlsplit(value)
                if parsed.path not in ('', '/') or parsed.query or parsed.fragment:
                    raise ValueError()
                origins.add(origin(value))
            prefixes = []
            for value in (settings.MEDIA_URL, settings.STATIC_URL):
                parsed = urlsplit(value)
                prefixes.append('/' + parsed.path.strip('/') + '/')
                if parsed.scheme:
                    origins.add(origin(value))
        except ValueError:
            raise CommandError('Invalid hostname or local origin.') from None

        schema_available = StepikImportSource._meta.db_table in connection.introspection.table_names()
        blocks = Block.objects.order_by('pk')
        for name, field in (('course', 'lesson__course_id'), ('lesson', 'lesson_id'), ('block', 'pk')):
            if options[name]:
                blocks = blocks.filter(**{field + '__in': options[name]})
        fields = ['id', 'lesson_id', 'lesson__course_id', 'type', 'content_bytes', 'inventory_content']
        if schema_available:
            fields += ['stepik_import_source__method', 'stepik_import_source__identity_status']
        # Do not transfer or decode oversized JSON. No database or media writes.
        blocks = blocks.annotate(content_bytes=Length(Cast('content', models.BinaryField())))
        blocks = blocks.annotate(inventory_content=models.Case(
            models.When(content_bytes__lte=options['max_content_bytes'], then=models.F('content')),
            default=None, output_field=models.JSONField(),
        )).values(*fields)[:options['max_blocks'] + 1]

        started = monotonic()
        references, diagnostics = [], []
        distinct, affected_blocks, lessons, courses = set(), set(), set(), set()
        host_counts, category_counts, provenance_counts = Counter(), Counter(), Counter()
        scanned = total_bytes = inspected_findings = 0
        stop = None
        for row in blocks.iterator(chunk_size=1):
            if scanned >= options['max_blocks']:
                stop = 'max-blocks'
                break
            if monotonic() - started >= options['max_seconds']:
                stop = 'max-seconds'
                break
            if total_bytes + row['content_bytes'] > options['max_total_bytes']:
                stop = 'max-total-bytes'
                break
            scanned += 1
            total_bytes += row['content_bytes']
            location = {'block': str(row['id']), 'lesson': str(row['lesson_id']), 'course': str(row['lesson__course_id'])}
            method = row.get('stepik_import_source__method')
            provenance = 'confirmed_import' if method else 'unverified_candidate'
            identity_status = row.get('stepik_import_source__identity_status') or 'unrecorded'
            if row['inventory_content'] is None:
                findings = None
                diagnostics.append({**location, 'construct': 'unscanned:content-size-limit'})
                inspected_findings += 1
            else:
                try:
                    findings = enumerate_images(row['type'], row['inventory_content'],
                                                max_field_chars=options['max_field_chars'],
                                                max_findings=options['max_findings'] - inspected_findings)
                except EnumerationLimit:
                    diagnostics.append({**location, 'construct': 'unscanned:block-findings-limit'})
                    stop = 'max-findings'
                    break
            for finding in findings or []:
                inspected_findings += 1
                item = {**location, 'field': finding.field, 'element': finding.element, 'construct': finding.construct}
                if finding.reference is None:
                    diagnostics.append(item)
                    continue
                category, host = classify_reference(finding.reference, local_origins=origins, local_prefixes=prefixes)
                if hosts and host not in hosts:
                    continue
                key = reference_key(finding.reference)
                references.append({**item, 'reference': public_reference(finding.reference), 'reference_key': key,
                                   'category': category, 'hostname': host, 'provenance': provenance,
                                   'import_method': method, 'identity_status': identity_status})
                distinct.add(key)
                affected_blocks.add(location['block'])
                lessons.add(location['lesson'])
                courses.add(location['course'])
                if host:
                    host_counts[host] += 1
                category_counts[category] += 1
                provenance_counts[provenance] += 1
            if inspected_findings >= options['max_findings']:
                stop = 'max-findings'
                break
        report = {
            'schema_version': 1, 'read_only': True, 'remote_images_verified': False,
            'provenance_schema_available': schema_available,
            'scope': {name: [str(value) for value in options[name]] for name in ('course', 'lesson', 'block')},
            'all_current': options['all_current'],
            'hostname_filter': sorted(hosts),
            'limits': {key: value for key, value in options.items() if key.startswith('max_')},
            'stop_reason': stop,
            'complete': stop is None and not any(d['construct'].startswith('unscanned:') for d in diagnostics),
            'counts': {'scanned_blocks': scanned, 'content_bytes': total_bytes, 'references': len(references),
                       'distinct_references': len(distinct), 'hostnames': len(host_counts),
                       'affected_blocks': len(affected_blocks), 'affected_lessons': len(lessons),
                       'affected_courses': len(courses), 'diagnostics': len(diagnostics)},
            'hostnames': dict(sorted(host_counts.items())), 'categories': dict(sorted(category_counts.items())),
            'provenance': dict(sorted(provenance_counts.items())),
            'references': references, 'diagnostics': diagnostics,
        }
        if options['format'] == 'json':
            self.stdout.write(json.dumps(report, ensure_ascii=True, indent=2))
        else:
            self.stdout.write('Current-content image inventory (read-only; remote files NOT verified).')
            self.stdout.write('Unverified candidates require author review; image hosts do not establish provenance.')
            if not schema_available:
                self.stdout.write('Provenance table absent; all candidates are unverified. No migration was run.')
            self.stdout.write(json.dumps(report['counts'], sort_keys=True))
            self.stdout.write('Hostnames: ' + json.dumps(report['hostnames'], sort_keys=True))
            self.stdout.write('Categories: ' + json.dumps(report['categories'], sort_keys=True))
            self.stdout.write('Provenance (reference occurrences): ' + json.dumps(report['provenance'], sort_keys=True))
            self.stdout.write(f'Complete: {report["complete"]}; stop reason: {stop or "none"}')
            for row in references:
                self.stdout.write(f'{row["block"]} {row["field"]} element {row["element"]}: '
                                  f'{row["category"]} {row["reference"]} [{row["provenance"]}; {row["identity_status"]}]')
            for row in diagnostics:
                self.stdout.write(f'{row["block"]} {row.get("field", "content")}: {row["construct"]}')
