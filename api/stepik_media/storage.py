"""Private, write-once storage for successful Stage C results."""
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
from uuid import UUID

from django.conf import settings

from .image_validation import MAX_BYTES


class ImageStorageError(Exception):
    """A categorized failure without filesystem paths or source details."""


def _is_link(info):
    return stat.S_ISLNK(info.st_mode) or (
        getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _private_directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if _is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise ImageStorageError('unsafe_path')
    if os.name == 'posix' and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise ImageStorageError('unsafe_path')


def _fingerprint(path, limit, destination=None):
    info = path.lstat()
    if _is_link(info) or not stat.S_ISREG(info.st_mode):
        raise ImageStorageError('unsafe_path')

    digest = hashlib.sha256()
    size = 0
    with path.open('rb') as stream:
        while chunk := stream.read(min(65536, limit + 1 - size)):
            size += len(chunk)
            if size > limit:
                break
            digest.update(chunk)
            if destination is not None:
                destination.write(chunk)
    return size, digest.hexdigest()


def _sync_directories(*directories):
    if os.name == 'posix':
        for directory in directories:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


def store_image(course_id, result):
    """Store a successful download inside its context and return a private key.

    Accepts a local Course UUID (or its canonical string). The result must come
    from download_image(), never from request data. Raises ImageStorageError.
    """
    if isinstance(course_id, UUID):
        course_id = str(course_id)
    if not isinstance(course_id, str) or not re.fullmatch(
        r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', course_id
    ):
        raise ImageStorageError('invalid_course')
    if not isinstance(result, dict) or 'error' in result or result.get('format') != 'PNG':
        raise ImageStorageError('invalid_result')
    size, digest, source = result.get('bytes'), result.get('sha256'), result.get('path')
    if (type(size) is not int or not 0 < size <= MAX_BYTES
            or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
            or not isinstance(source, str) or not Path(source).is_absolute()):
        raise ImageStorageError('invalid_result')

    key = f'courses/{course_id}/{digest}.png'
    try:
        configured_root = Path(settings.STEPIK_IMAGE_ROOT)
        root = configured_root.resolve()
        public_roots = (settings.MEDIA_ROOT, settings.STATIC_ROOT, *settings.STATICFILES_DIRS)
        for public in public_roots:
            if public:
                public = Path(public).resolve()
                if root.is_relative_to(public) or public.is_relative_to(root):
                    raise ImageStorageError('unsafe_path')
        # Check the configured entry itself, before using its canonical path.
        _private_directory(configured_root)
        courses = root / 'courses'
        course = courses / course_id
        pending = root / '.pending'
        for directory in (courses, course, pending):
            _private_directory(directory)

        target = root / key
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=pending, delete=False) as output:
                temporary = Path(output.name)
                if _fingerprint(Path(source), size, output) != (size, digest):
                    raise ImageStorageError('integrity')
                output.flush()
                os.fsync(output.fileno())
            try:
                # The completed file appears at its final name in one operation.
                # A hard link never overwrites an existing name, even across processes.
                os.link(temporary, target)
            except FileExistsError:
                if _fingerprint(target, size) != (size, digest):
                    raise ImageStorageError('integrity') from None
            _sync_directories(course, courses, root, root.parent)
        finally:
            if temporary is not None:
                temporary.unlink()
    except (OSError, RuntimeError, ValueError):
        raise ImageStorageError('storage_io') from None
    return key
