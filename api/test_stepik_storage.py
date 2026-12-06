"""Use synthetic Stage C output and an isolated filesystem."""
from concurrent.futures import ThreadPoolExecutor
import errno
import os
from pathlib import Path
import subprocess
import tempfile
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase
from PIL import Image

from .stepik_media import storage
from .stepik_media.image_validation import validate


class StepikImageStorageTests(SimpleTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.private = root / 'private'
        self.public = root / 'media'
        self.public.mkdir()
        self.enterContext(self.settings(
            STEPIK_IMAGE_ROOT=self.private, MEDIA_ROOT=self.public,
        ))
        self.course_id = uuid4()
        self.source = root / 'source.jpg'
        Image.new('RGB', (8, 8), 'blue').save(self.source)
        self.normalized = root / 'image.png'
        with patch.object(Image, 'MAX_IMAGE_PIXELS', Image.MAX_IMAGE_PIXELS):
            self.result = validate(self.source, self.normalized)
        self.result['path'] = str(self.normalized)
        self.key = f"courses/{self.course_id}/{self.result['sha256']}.png"
        self.file = self.private / self.key

    def test_stores_normalized_bytes_after_source_disappears(self):
        expected = self.normalized.read_bytes()
        self.assertEqual(storage.store_image(self.course_id, self.result), self.key)
        self.normalized.unlink()
        self.assertEqual(self.file.read_bytes(), expected)
        self.assertEqual(list(self.public.iterdir()), [])
        if os.name == 'posix':
            self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.file.parent.stat().st_mode & 0o777, 0o700)

    def test_concurrent_duplicates_reuse_single_file(self):
        ready = Barrier(2)
        link = os.link

        def simultaneous_link(source, target):
            ready.wait(5)
            link(source, target)

        with patch.object(storage.os, 'link', side_effect=simultaneous_link):
            with ThreadPoolExecutor(max_workers=2) as pool:
                keys = list(pool.map(lambda _: storage.store_image(self.course_id, self.result), range(2)))
        self.assertEqual(keys, [self.key, self.key])
        self.assertEqual(list(self.file.parent.iterdir()), [self.file])
        self.assertEqual(list((self.private / '.pending').iterdir()), [])
        before = self.file.stat()
        self.assertEqual(storage.store_image(str(self.course_id), self.result), self.key)
        self.assertEqual(self.file.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(self.file.stat().st_ino, before.st_ino)

    def test_identical_bytes_have_separate_files_in_separate_courses(self):
        first = self.private / storage.store_image(self.course_id, self.result)
        second = self.private / storage.store_image(uuid4(), self.result)
        self.assertEqual(first.name, second.name)
        self.assertNotEqual(first.parent, second.parent)
        self.assertFalse(first.samefile(second))

    def test_rejects_path_components_and_failed_download_results(self):
        for course in ('../escape', 'C:\\escape', '/escape', str(self.course_id) + '/..'):
            with self.subTest(course=course), self.assertRaisesMessage(storage.ImageStorageError, 'invalid_course'):
                storage.store_image(course, self.result)
        for result in ({'error': 'network'}, dict(self.result, sha256='../escape'),
                       dict(self.result, path='image.png')):
            with self.subTest(result=result), self.assertRaisesMessage(storage.ImageStorageError, 'invalid_result'):
                storage.store_image(self.course_id, result)
        self.assertFalse(self.private.exists())

    def test_rejects_public_roots(self):
        for settings in (
            {'STEPIK_IMAGE_ROOT': self.public / 'stepik'},
            {'STEPIK_IMAGE_ROOT': self.public.parent},
            {'STATIC_ROOT': self.private},
            {'STATICFILES_DIRS': [self.private]},
        ):
            with self.subTest(settings=settings), self.settings(**settings):
                with self.assertRaisesMessage(storage.ImageStorageError, 'unsafe_path'):
                    storage.store_image(self.course_id, self.result)
        self.assertEqual(list(self.public.iterdir()), [])

    def test_rejects_linked_course_and_linked_target(self):
        self.file.parent.parent.mkdir(mode=0o700, parents=True)
        if os.name == 'posix':
            self.private.chmod(0o700)
        self.link_directory(self.file.parent)
        with self.assertRaisesMessage(storage.ImageStorageError, 'unsafe_path'):
            storage.store_image(self.course_id, self.result)
        self.assertEqual(list(self.public.iterdir()), [])
        remove = Path.rmdir if os.name == 'nt' else Path.unlink
        remove(self.file.parent)
        self.file.parent.mkdir(mode=0o700)
        if os.name == 'nt':
            self.link_directory(self.file)
        else:
            self.file.symlink_to(self.normalized)
        with self.assertRaisesMessage(storage.ImageStorageError, 'unsafe_path'):
            storage.store_image(self.course_id, self.result)
        self.assertTrue(self.file.exists())
        remove(self.file)

    def link_directory(self, path):
        if os.name == 'nt':
            # Junctions can be created without the Windows symlink privilege.
            subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(path), str(self.public)],
                           check=True, capture_output=True)
        else:
            path.symlink_to(self.public, target_is_directory=True)

    def test_integrity_failure_never_overwrites_existing_content(self):
        with self.assertRaisesMessage(storage.ImageStorageError, 'integrity'):
            storage.store_image(self.course_id, dict(self.result, sha256='0' * 64))
        self.assertEqual(list(self.file.parent.iterdir()), [])
        self.file.write_bytes(b'corrupt')
        with self.assertRaisesMessage(storage.ImageStorageError, 'integrity'):
            storage.store_image(self.course_id, self.result)
        self.assertEqual(self.file.read_bytes(), b'corrupt')
        self.assertEqual(list((self.private / '.pending').iterdir()), [])

    def test_failed_flush_or_publish_leaves_no_partial_file_and_can_retry(self):
        for operation in ('fsync', 'link'):
            with self.subTest(operation=operation):
                with patch.object(storage.os, operation, side_effect=OSError(errno.ENOSPC, 'disk full')):
                    with self.assertRaisesMessage(storage.ImageStorageError, 'storage_io'):
                        storage.store_image(self.course_id, self.result)
                self.assertEqual(list(self.file.parent.iterdir()), [])
                self.assertEqual(list((self.private / '.pending').iterdir()), [])
        self.assertEqual(storage.store_image(self.course_id, self.result), self.key)
