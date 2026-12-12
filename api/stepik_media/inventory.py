"""Shared read-only limits and row selection for Stepik image discovery."""
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from django.db import connection, models
from django.db.models.functions import Cast, Length

from api.models import StepikImportSource

from .references import MAX_HTML_FIELD_CHARS


SCAN_LIMITS = {
    'max_blocks': (1000, None),
    'max_findings': (10000, 'References plus diagnostic findings'),
    'max_field_chars': (MAX_HTML_FIELD_CHARS, None),
    'max_content_bytes': (1024 * 1024, 'Per block'),
    'max_total_bytes': (32 * 1024 * 1024, None),
    'max_seconds': (30, None),
}


def add_scan_limits(parser):
    for name, (default, help_text) in SCAN_LIMITS.items():
        parser.add_argument('--' + name.replace('_', '-'), type=int, default=default, help=help_text)


def sqlite_database_error(*, require_safe_uri=False):
    if connection.vendor != 'sqlite':
        return None
    name = str(connection.settings_dict['NAME'])
    if name == ':memory:':
        return None
    if name.startswith('file:'):
        if require_safe_uri and parse_qs(urlsplit(name).query).get('mode') not in (['memory'], ['ro']):
            return 'Use an existing SQLite file or a SQLite URI opened in memory or read-only mode.'
    elif not Path(name).is_file():
        return 'Database file does not exist; inventory will not create it.'
    return None


def provenance_schema_available():
    return StepikImportSource._meta.db_table in connection.introspection.table_names()


def bounded_image_rows(blocks, *, max_blocks, max_content_bytes, include_provenance, raw_content=False):
    fields = ['id', 'lesson_id', 'lesson__course_id', 'type', 'order_index', 'updated_at',
              'content_bytes', 'inventory_content']
    if include_provenance:
        fields += ['stepik_import_source__method', 'stepik_import_source__identity_status']
    content_blob = Cast('content', models.BinaryField())
    # SQLite backfill compares the same bytes it read, without fetching a second copy.
    content = content_blob if raw_content else models.F('content')
    content_field = models.BinaryField() if raw_content else models.JSONField()
    # Skip transfer and decoding of oversized JSON. Include one lookahead row for pagination.
    return blocks.order_by('pk').annotate(
        content_bytes=Length(content_blob),
    ).annotate(inventory_content=models.Case(
        models.When(content_bytes__lte=max_content_bytes, then=content),
        default=None, output_field=content_field,
    )).values(*fields)[:max_blocks + 1]
