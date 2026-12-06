"""Best-effort image localization for one confirmed Stepik import."""
from contextlib import contextmanager
import os
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from django.urls import reverse

from api.exercise_html import ExerciseFormatError, validate_rich_fill

from .downloader import download_image
from .image_validation import Failure, HOST, MAX_BYTES, normalized_url
from .references import EnumerationLimit, classify_reference, enumerate_images, replace_image_sources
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
def localization_slot():
    """One nonblocking OS lock on the shared private volume, released on close."""
    fd = None
    try:
        lock = _private_root(create=True) / '.localize.lock'
        fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, ImageStorageError, RuntimeError, ValueError):
        if fd is not None:
            os.close(fd)
        yield None
        return
    try:
        yield fd
    finally:
        os.close(fd)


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
            parsed = urlsplit(normalized_url(finding.reference))
        except Failure:
            warnings.add(UNAVAILABLE)
            continue
        if finding.span is None:
            warnings.add(UNAVAILABLE)
            continue
        # The downloader uses a fixed HTTPS host and default port. Deduplicate
        # protocol-relative, host case and explicit default port aliases.
        url = parsed._replace(netloc=HOST, path=parsed.path or '/').geturl()
        candidates.append((finding, url))
    return candidates


def _download(course_id, url, deadline, remaining, lock_fd, warnings):
    budget = min(MAX_BYTES + 1, remaining)
    charged = budget  # Failed/interrupted transfers may have consumed the full allowance.
    try:
        with download_image(url, deadline=deadline, byte_budget=budget, lock_fd=lock_fd) as result:
            size = result.get('downloaded_bytes')
            if type(size) is int and 0 <= size <= budget:
                charged = size
            if monotonic() >= deadline:
                warnings.add(TIME_LIMIT)
            elif result.get('error') == 'download_size' and budget < MAX_BYTES + 1:
                warnings.add(BYTE_LIMIT)
            elif 'error' in result:
                warnings.add(UNAVAILABLE)
            else:
                store_image(course_id, result)
                return result['sha256'], charged
    except (ImageStorageError, OSError):
        warnings.add(UNAVAILABLE)
    return None, charged


def _rewrite(kind, content, candidates, digests, warnings):
    replacements = []
    block_id = uuid4()
    for finding, url in candidates:
        if digest := digests.get(url):
            src = reverse('stepik-image', kwargs={'block_id': block_id, 'digest': digest})
            replacements.append((finding, src))
    rewritten, skipped = replace_image_sources(kind, content, replacements)
    if kind == 'FILL' and rewritten.get('template') != content.get('template'):
        try:
            # FILL validation also bounds the template after replacing answers
            # with longer internal markers. The raw HTML limit alone cannot.
            validate_rich_fill(rewritten['template'], set())
        except ExerciseFormatError:
            rewritten['template'] = content['template']
            skipped = True
    if skipped:
        warnings.add(UNAVAILABLE)
    return rewritten, block_id if rewritten != content else None


def localize_blocks(course_id, blocks):
    """Prepare block content and optional fixed IDs before any write transaction."""
    deadline = monotonic() + OPERATION_SECONDS
    warnings = set()
    original = [(kind, content, identity, None) for kind, content, identity in blocks]
    plans = [_candidates(kind, content, warnings) for kind, content, _ in blocks]
    if not any(plans):
        return original, sorted(warnings)

    digests = {}
    remaining = OPERATION_BYTES
    with localization_slot() as fd:
        if fd is None:
            return original, sorted(warnings | {BUSY})
        for candidates in plans:
            for _, url in candidates:
                if url in digests:
                    continue
                if monotonic() >= deadline:
                    warnings.add(TIME_LIMIT)
                elif len(digests) >= OPERATION_URLS:
                    warnings.add(URL_LIMIT)
                elif remaining <= 0:
                    warnings.add(BYTE_LIMIT)
                else:
                    digests[url], charged = _download(course_id, url, deadline, remaining, fd, warnings)
                    remaining -= charged

    localized = []
    for (kind, content, identity), candidates in zip(blocks, plans):
        content, block_id = _rewrite(kind, content, candidates, digests, warnings)
        localized.append((kind, content, identity, block_id))
    return localized, sorted(warnings)
