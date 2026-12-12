"""Best-effort image localization for one confirmed Stepik import."""
from contextlib import contextmanager
import os
from pathlib import Path
from stat import S_ISREG
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from django.conf import settings
from django.urls import reverse

from api.exercise_html import ExerciseFormatError, validate_rich_fill

from .downloader import download_image
from .image_validation import Failure, HOST, MAX_BYTES, normalized_url
from .references import EnumerationLimit, classify_reference, enumerate_images, html_fields, replace_image_sources
from .storage import ImageStorageError, _private_root, store_image

OPERATION_SECONDS = 60
OPERATION_URLS = 32
OPERATION_BYTES = 20 * 1024**2
UNAVAILABLE = 'Некоторые изображения не удалось скопировать. Исходные ссылки сохранены.'
BUSY = 'Копирование изображений сейчас недоступно. Исходные ссылки сохранены.'
TIME_LIMIT = 'Достигнут лимит времени копирования изображений. Остальные ссылки сохранены.'
URL_LIMIT = 'Достигнут лимит числа изображений. Остальные ссылки сохранены.'
BYTE_LIMIT = 'Достигнут лимит объёма загрузки изображений. Остальные ссылки сохранены.'


@contextmanager
def volume_lock(path, *, shared=False):
    """Acquire the same flock inode as the service scripts on POSIX."""
    fd = None
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        if not S_ISREG(os.fstat(fd).st_mode):
            raise OSError('Not a regular lock file')
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except (OSError, ValueError):
        if fd is not None:
            os.close(fd)
        yield None
        return
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def localization_slot():
    """One nonblocking OS lock on the shared private volume, released on close."""
    try:
        lock = _private_root(create=True) / '.localize.lock'
    except (OSError, ImageStorageError, RuntimeError, ValueError):
        yield None
        return
    with volume_lock(lock) as fd:
        yield fd


@contextmanager
def restore_interlock():
    """Share restore.sh's service lock and refuse an incomplete restore."""
    root = Path(settings.DB_DIR)
    with volume_lock(root / '.uchebus-service.lock', shared=True) as fd:
        if fd is None:
            yield False
            return
        try:
            (root / '.uchebus-restore-in-progress').lstat()
        except FileNotFoundError:
            yield True
        except OSError:
            yield False
        else:
            yield False


def canonical_image_url(reference):
    parsed = urlsplit(normalized_url(reference))
    # Deduplicate protocol-relative, host case and explicit default port aliases.
    return parsed._replace(netloc=HOST, path=parsed.path or '/').geturl()


def _candidates(kind, content, warnings):
    try:
        findings = enumerate_images(kind, content, source_spans=True)
    except EnumerationLimit:
        warnings.add(UNAVAILABLE)
        return []
    candidates = []
    for finding in findings:
        if finding.construct.startswith(('unsupported:', 'unscanned:')):
            warnings.add(UNAVAILABLE)
        if finding.construct != 'img[src]' or not finding.reference:
            continue
        if classify_reference(finding.reference)[0] == 'local':
            continue
        try:
            url = canonical_image_url(finding.reference)
        except Failure:
            warnings.add(UNAVAILABLE)
            continue
        if finding.span is None:
            warnings.add(UNAVAILABLE)
            continue
        candidates.append((finding, url))
    return candidates


def _download(course_id, url, deadline, remaining, lock_fd):
    budget = min(MAX_BYTES + 1, remaining)
    charged = budget  # Failed/interrupted transfers may have consumed the full allowance.
    try:
        with download_image(url, deadline=deadline, byte_budget=budget, lock_fd=lock_fd) as result:
            size = result.get('downloaded_bytes')
            if type(size) is int and 0 <= size <= budget:
                charged = size
            if monotonic() >= deadline:
                reason = 'time-limit'
            elif result.get('error') == 'download_size' and budget < MAX_BYTES + 1:
                reason = 'byte-limit'
            elif result.get('error') == 'busy':
                reason = 'downloader-busy'
            elif 'error' in result:
                reason = 'image-unavailable'
            else:
                store_image(course_id, result)
                return result['sha256'], None, charged
    except (ImageStorageError, OSError):
        reason = 'image-unavailable'
    return None, reason, charged


class LocalizationBatch:
    """Share admission, URL deduplication and cumulative budgets across blocks."""

    def __init__(self, course_id, lock_fd, deadline):
        self.course_id = course_id
        self.lock_fd = lock_fd
        self.deadline = deadline
        self.remaining = OPERATION_BYTES
        self.results = {}

    def image(self, url):
        if url in self.results:
            return self.results[url]
        if monotonic() >= self.deadline:
            return None, 'time-limit'
        if len(self.results) >= OPERATION_URLS:
            return None, 'url-limit'
        if self.remaining <= 0:
            return None, 'byte-limit'
        digest, reason, charged = _download(self.course_id, url, self.deadline, self.remaining, self.lock_fd)
        self.remaining -= charged
        self.results[url] = digest, reason
        return digest, reason


def rewrite_block_images(kind, content, block_id, images):
    """Rewrite only the supplied source spans and return the ones that changed."""
    replacements = [(finding, reverse('stepik-image', kwargs={'block_id': block_id, 'digest': digest}))
                    for finding, digest in images]
    rewritten, _ = replace_image_sources(kind, content, replacements)
    if kind == 'FILL' and rewritten.get('template') != content.get('template'):
        try:
            # FILL validation also bounds the template after replacing answers
            # with longer internal markers. The raw HTML limit alone cannot.
            validate_rich_fill(rewritten['template'], set())
        except ExerciseFormatError:
            rewritten['template'] = content['template']
    original_fields = dict(html_fields(kind, content))
    changed = {field for field, value in html_fields(kind, rewritten) if value != original_fields[field]}
    return rewritten, {finding for finding, _ in replacements if finding.field in changed}


def localize_blocks(course_id, blocks):
    """Prepare block content and optional fixed IDs before any write transaction."""
    deadline = monotonic() + OPERATION_SECONDS
    warnings = set()
    original = [(kind, content, identity, None) for kind, content, identity in blocks]
    plans = [_candidates(kind, content, warnings) for kind, content, _ in blocks]
    if not any(plans):
        return original, sorted(warnings)

    digests = {}
    warning_for = {'time-limit': TIME_LIMIT, 'url-limit': URL_LIMIT, 'byte-limit': BYTE_LIMIT}
    with localization_slot() as fd:
        if fd is None:
            return original, sorted(warnings | {BUSY})
        batch = LocalizationBatch(course_id, fd, deadline)
        for candidates in plans:
            for _, url in candidates:
                digest, reason = batch.image(url)
                if digest:
                    digests[url] = digest
                else:
                    warnings.add(warning_for.get(reason, UNAVAILABLE))

    localized = []
    for (kind, content, identity), candidates in zip(blocks, plans):
        block_id = uuid4()
        images = [(finding, digests[url]) for finding, url in candidates if url in digests]
        content, applied = rewrite_block_images(kind, content, block_id, images)
        if len(applied) < len(images):
            warnings.add(UNAVAILABLE)
        localized.append((kind, content, identity, block_id if applied else None))
    return localized, sorted(warnings)
