"""Synthetic fixtures only: no Stepik requests, credentials, or database access."""
from contextlib import contextmanager, ExitStack
import hashlib
import io
import json
import os
from pathlib import Path
import random
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch
import zlib

from django.test import SimpleTestCase, override_settings
from PIL import Image, ImageCms, ImageFile, PngImagePlugin

from .stepik_media import downloader as d, image_validation as v

URL = 'https://ucarecdn.stepik.net/synthetic?private=value'


def fixture(fmt='PNG', size=(32, 24), mode='RGB', **kwargs):
    data = io.BytesIO()
    Image.new(mode, size, 'red').save(data, format=fmt, **kwargs)
    return data.getvalue()


def normalize_fixture_png(source, output):
    # Production validation runs in a separate process. In-process fixtures
    # must restore Pillow's globals before unrelated image tests run.
    with patch.object(Image, 'MAX_IMAGE_PIXELS', Image.MAX_IMAGE_PIXELS), \
            patch.object(ImageFile, 'LOAD_TRUNCATED_IMAGES', ImageFile.LOAD_TRUNCATED_IMAGES):
        return v.validate(source, output)


class PrivateFiles(SimpleTestCase):
    def setUp(self):
        self.addCleanup(setattr, Image, 'MAX_IMAGE_PIXELS', Image.MAX_IMAGE_PIXELS)
        self.addCleanup(setattr, ImageFile, 'LOAD_TRUNCATED_IMAGES', ImageFile.LOAD_TRUNCATED_IMAGES)
        self.temporary = tempfile.TemporaryDirectory(prefix='stepik-test-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def validate(self, data):
        source, output = self.root / 'source', self.root / 'output'
        source.write_bytes(data)
        output.unlink(missing_ok=True)
        return v.validate(source, output)

    def failure(self, category, func, *args):
        with self.assertRaises(v.Failure) as caught:
            func(*args)
        self.assertEqual(caught.exception.category, category)


class URLAndTransportTests(PrivateFiles):
    def test_allowed_urls(self):
        self.assertEqual(v.normalized_url('//ucarecdn.stepik.net/a'), 'https://ucarecdn.stepik.net/a')
        for url in (URL, 'https://UCARECDN.STEPIK.NET:443/a'):
            self.assertEqual(v.normalized_url(url), url)

    def test_unsafe_urls(self):
        for url in (None, '', '/a.png', 'a.png', 'http://ucarecdn.stepik.net/a',
                    'https://elsewhere.example/a', 'https://ucarecdn.stepik.net.evil/a',
                    'https://ucarecdn.stepik.net./a', 'https://ucarecdn.stepik.net:444/a',
                    'https://user:secret@ucarecdn.stepik.net/a', 'https://ucarecdn.stepik.net/a#fragment',
                    'https://ucarecdn.stepik.net\\@evil/a', 'https://ucarecdn.stepik.net/a\nHeader:evil',
                    'https://127.0.0.1/a', 'https://[::1]/a', 'https://ucarecdn.stepik.net/кириллица',
                    'https://ucarecdn.stepik.net:' + '0' * 9000):
            with self.subTest(url=url):
                self.failure('unsafe_url', v.normalized_url, url)

    def test_public_addresses(self):
        for address in ('8.8.8.8', '93.184.216.34', '2606:4700:4700::1111'):
            self.assertTrue(v.public_address(address), address)
        for address in ('127.0.0.1', '10.0.0.1', '172.16.0.1', '192.168.1.1', '169.254.169.254',
                        '100.64.0.1', '192.0.0.9', '192.88.99.2', '192.0.2.1', '0.0.0.0', '224.0.0.1', '240.0.0.1',
                        '::', '::1', 'fc00::1', 'fe80::1', 'ff02::1', '::ffff:8.8.8.8',
                        '64:ff9b::808:808', '2001:db8::1', '2002:0808:0808::1', 'invalid'):
            self.assertFalse(v.public_address(address), address)

    def record(self, address='8.8.8.8', family=socket.AF_INET):
        sockaddr = (address, 443) if family == socket.AF_INET else (address, 443, 0, 0)
        return family, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', sockaddr

    def test_dns_pinned_once_with_verified_tls_and_sni(self):
        for address, family in [('8.8.8.8', socket.AF_INET), ('2606:4700:4700::1111', socket.AF_INET6)]:
            record = self.record(address, family)
            raw = Mock()
            raw.getpeername.return_value = record[-1]
            context = ssl.create_default_context()
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            with patch.object(v.socket, 'getaddrinfo', side_effect=[[record], [self.record('127.0.0.1')]]) as dns, \
                    patch.object(v.socket, 'socket', return_value=raw), \
                    patch.object(v.ssl, 'create_default_context', return_value=context), \
                    patch.object(context, 'wrap_socket', return_value=Mock()) as tls:
                connection = v.PinnedConnection(v.HOST)
                connection.connect()
                self.assertEqual(dns.call_count, 1)
                raw.connect.assert_called_once_with(record[-1])
                tls.assert_called_once_with(raw, server_hostname=v.HOST)
                connection.close()

    def test_mixed_dns_answers_fail_before_connect(self):
        for records in ([], [self.record(), self.record('127.0.0.1')],
                        [self.record('::1', socket.AF_INET6)]):
            with patch.object(v.socket, 'getaddrinfo', return_value=records), \
                    patch.object(v.socket, 'socket') as create:
                self.failure('unsafe_dns', v.PinnedConnection(v.HOST).connect)
                create.assert_not_called()

    def test_peer_mismatch_and_tls_failure_close_socket(self):
        for peer, error in [('127.0.0.1', 'unsafe_peer'), ('8.8.8.8', 'tls')]:
            raw, context = Mock(), Mock()
            raw.getpeername.return_value = (peer, 443)
            context.wrap_socket.side_effect = ssl.SSLCertVerificationError('private URL')
            with patch.object(v.socket, 'getaddrinfo', return_value=[self.record()]), \
                    patch.object(v.socket, 'socket', return_value=raw), \
                    patch.object(v.ssl, 'create_default_context', return_value=context):
                self.failure(error, v.fetch, URL, self.root / 'download')
                raw.close.assert_called_once()

    def response(self, data, headers=None, status=200):
        response = Mock(status=status)
        response.getheader.side_effect = lambda key, default=None: (headers or {}).get(key, default)
        response.read.side_effect = io.BytesIO(data).read
        connection = Mock()
        connection.getresponse.return_value = response
        return connection

    def test_streaming_fixed_headers_and_no_proxy_credentials(self):
        data = fixture()
        connection = self.response(data, {'Content-Type': 'text/plain', 'Content-Length': str(len(data))})
        with patch.object(v, 'PinnedConnection', return_value=connection), \
                patch.dict(os.environ, HTTPS_PROXY='http://user:secret@localhost:1234'):
            v.fetch(URL, self.root / 'download')
        self.assertEqual((self.root / 'download').read_bytes(), data)
        args, kwargs = connection.request.call_args
        self.assertEqual(args, ('GET', '/synthetic?private=value'))
        self.assertEqual(kwargs['headers'], {'Accept': 'image/png,image/jpeg,image/webp',
                                             'Accept-Encoding': 'identity', 'Connection': 'close'})
        connection.close.assert_called_once()

    def test_redirect_http_encoding_length_and_stream_limits(self):
        cases = [({'Location': 'http://127.0.0.1/secret'}, 302, b'', 'redirect'),
                 ({}, 404, b'', 'http_status'), ({'Content-Encoding': 'gzip'}, 200, b'x', 'content_encoding'),
                 ({'Content-Length': '-1'}, 200, b'x', 'invalid_response'),
                 ({'Content-Length': str(v.MAX_BYTES + 1)}, 200, b'', 'download_size'),
                 ({}, 200, b'x' * (v.MAX_BYTES + 1), 'download_size'),
                 ({'Content-Length': '10'}, 200, b'x', 'truncated_download'),
                 ({}, 200, b'', 'truncated_download')]
        for headers, status, data, category in cases:
            with self.subTest(category=category):
                path = self.root / 'download'
                path.unlink(missing_ok=True)
                connection = self.response(data, headers, status)
                with patch.object(v, 'PinnedConnection', return_value=connection):
                    self.failure(category, v.fetch, URL, path)
                connection.close.assert_called_once()

    def test_worker_transfer_budget_never_reads_beyond_the_remaining_bytes(self):
        connection = self.response(b'0123456789')
        with patch.object(v, 'PinnedConnection', return_value=connection):
            self.failure('download_size', lambda: v.fetch(URL, self.root / 'limited', byte_budget=4))
        self.assertEqual((self.root / 'limited').read_bytes(), b'0123')
        connection.getresponse.return_value.read.assert_called_once_with(4)

        connection = self.response(b'0123', {'Content-Length': '4'})
        with patch.object(v, 'PinnedConnection', return_value=connection):
            v.fetch(URL, self.root / 'exact', byte_budget=4)
        self.assertEqual((self.root / 'exact').read_bytes(), b'0123')


class ValidationTests(PrivateFiles):
    def test_supported_formats_hash_and_lossless_decoded_pixels(self):
        for fmt in ('PNG', 'JPEG', 'WEBP'):
            with self.subTest(fmt=fmt):
                data = fixture(fmt)
                metadata = self.validate(data)
                output = (self.root / 'output').read_bytes()
                self.assertEqual(metadata['source_format'], fmt)
                self.assertEqual((metadata['width'], metadata['height']), (32, 24))
                self.assertEqual(metadata['bytes'], len(output))
                self.assertEqual(metadata['sha256'], hashlib.sha256(output).hexdigest())
                with Image.open(io.BytesIO(data)) as original, Image.open(io.BytesIO(output)) as normalized:
                    self.assertEqual(normalized.format, 'PNG')
                    self.assertEqual(original.convert('RGBA').tobytes(), normalized.convert('RGBA').tobytes())

    def test_transparency_and_metadata(self):
        image = Image.new('RGBA', (3, 2), (20, 30, 40, 90))
        text = PngImagePlugin.PngInfo()
        text.add_text('private', 'author secret')
        text.add(b'gAMA', struct.pack('>I', 45455))
        data = io.BytesIO()
        image.save(data, format='PNG', pnginfo=text)
        self.validate(data.getvalue())
        with Image.open(self.root / 'output') as output:
            self.assertEqual(output.getpixel((0, 0)), (20, 30, 40, 90))
            self.assertNotIn('private', output.info)
            self.assertEqual(output.info['gamma'], 0.45455)

    def test_color_profile_conversion_and_rejection(self):
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile('sRGB')).tobytes()
        self.validate(fixture(icc_profile=profile))
        with Image.open(self.root / 'output') as output:
            self.assertEqual(output.getpixel((0, 0)), (255, 0, 0))
            self.assertNotIn('icc_profile', output.info)
            self.assertEqual(output.info['srgb'], 0)
        self.failure('color_profile', self.validate, fixture(icc_profile=b'invalid profile'))

    def test_sixteen_bit_grayscale_preserved_multichannel_rejected(self):
        def chunk(kind, data):
            return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
        for color, samples in [(0, b'\x12\x34'), (2, b'\x12\x34' * 3)]:
            data = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 16, color, 0, 0, 0)) +
                    chunk(b'IDAT', zlib.compress(b'\x00' + samples)) + chunk(b'IEND', b''))
            if color == 0:
                self.validate(data)
                with Image.open(self.root / 'output') as output:
                    self.assertEqual(output.getpixel((0, 0)), 0x1234)
            else:
                self.failure('unsupported_color_depth', self.validate, data)

    def test_palette_transparency(self):
        data = io.BytesIO()
        image = Image.new('P', (2, 2), 0)
        image.save(data, format='PNG', transparency=0)
        self.validate(data.getvalue())
        with Image.open(self.root / 'output') as output:
            self.assertEqual(output.convert('RGBA').getpixel((0, 0))[3], 0)

    def test_exif_orientation_is_applied_and_removed(self):
        exif = Image.Exif()
        exif[274], exif[315] = 6, 'private author'
        metadata = self.validate(fixture('JPEG', (40, 20), exif=exif))
        self.assertEqual((metadata['width'], metadata['height']), (20, 40))
        with Image.open(self.root / 'output') as output:
            self.assertFalse(output.getexif())

    def test_invalid_truncated_and_unsupported(self):
        for data in (b'', b'not an image', b'<svg xmlns="http://www.w3.org/2000/svg"/>',
                     fixture('GIF'), fixture('BMP'), fixture('PNG')[:-20], fixture('PNG')[:-1],
                     fixture('JPEG')[:-1], fixture('WEBP')[:-1], fixture('WEBP') + b'extra'):
            with self.subTest(prefix=data[:12]):
                self.failure('invalid_image', self.validate, data)

    def test_animated_formats(self):
        for fmt in ('PNG', 'WEBP'):
            data = io.BytesIO()
            Image.new('RGB', (3, 3), 'red').save(data, format=fmt, save_all=True,
                append_images=[Image.new('RGB', (3, 3), 'blue')], duration=100, loop=0)
            self.failure('animated', self.validate, data.getvalue())

    def test_dimension_pixel_and_decompression_bomb_limits(self):
        for size in ((8193, 1), (3000, 3000), (5000, 4000)):
            self.failure('dimensions', self.validate, fixture(size=size, mode='L'))

    def test_source_and_output_size_limits(self):
        self.failure('download_size', self.validate, b'x' * (v.MAX_BYTES + 1))
        # Small compressed JPEG expands into lossless PNG above this test-only cap.
        jpeg = io.BytesIO()
        Image.frombytes('RGB', (128, 128), random.Random(0).randbytes(128 * 128 * 3)).save(jpeg, 'JPEG', quality=40)
        with patch.object(v, 'MAX_BYTES', len(jpeg.getvalue())):
            self.failure('output_size', self.validate, jpeg.getvalue())
        stream = io.BytesIO()
        limited = v.LimitedOutput(stream)
        limited.write(b'x' * v.MAX_BYTES)
        self.failure('output_size', limited.write, b'x')
        self.assertEqual(len(stream.getvalue()), v.MAX_BYTES)


class SupervisorTests(PrivateFiles):
    def setUp(self):
        super().setUp()
        self.addCleanup(patch.stopall)
        patch.object(d.tempfile, 'gettempdir', return_value=str(self.root)).start()
        self.original_popen = subprocess.Popen
        self.children = []

    @contextmanager
    def worker(self, fetch_body, *, before_main="", ready=None):
        """Inject a synthetic fetch into a REAL subprocess; production has no test mode."""
        module_dir = str(Path(v.__file__).parent)
        script = (f'import sys\nsys.path.insert(0, sys.argv[2])\nsys.path.insert(0, {module_dir!r})\n'
                  'import image_worker, image_validation\noriginal_fetch = image_validation.fetch\n'
                  'def synthetic_fetch(url, destination):\n' +
                  ''.join('    ' + line + '\n' for line in fetch_body.splitlines()) +
                  'image_validation.fetch = synthetic_fetch\n' + before_main)
        if ready is not None:
            script += f'from pathlib import Path\nPath({str(ready)!r}).touch()\n'
        script += 'image_worker.main()\n'
        startup_seconds = 0

        def launch(args, **kwargs):
            nonlocal startup_seconds
            self.assertNotIn('private=value', ' '.join(args))
            self.assertFalse({'HTTPS_PROXY', 'STEPIK_CLIENT_SECRET', 'SECRET_KEY', 'PYTHONPATH'} & kwargs['env'].keys())
            started = monotonic()
            child = self.original_popen([*args[:4], '-c', script, *args[-2:]], **kwargs)
            self.children.append(child)
            if ready is not None:
                try:
                    while not ready.is_file():
                        self.assertIsNone(child.poll(), 'Synthetic worker exited before initialization')
                        self.assertLess(monotonic() - started, 10, 'Synthetic worker did not initialize')
                        sleep(0.01)
                except BaseException:
                    if child.poll() is None:
                        child.kill()
                    child.communicate()
                    raise
                # The worker is initialized and about to read its request.
                # Exclude startup from the test clock; communicate still uses
                # a real timeout and the supervisor still kills and reaps it.
                startup_seconds = monotonic() - started
            return child

        with ExitStack() as stack:
            stack.enter_context(patch.object(d.subprocess, 'Popen', side_effect=launch))
            if ready is not None:
                stack.enter_context(patch.object(d, 'monotonic', lambda: monotonic() - startup_seconds))
            yield

    def test_real_worker_success_ownership_and_no_database_or_public_writes(self):
        media = self.root / 'public-media'
        media.mkdir()
        pidfile = self.root / 'worker-pid'
        body = (f"from pathlib import Path\nimport os\nPath({str(pidfile)!r}).write_text(str(os.getpid()))\n"
                f'destination.write_bytes({fixture()!r})')
        with override_settings(MEDIA_ROOT=media), self.worker(body):
            with d.download_image(URL) as result:
                self.assertNotIn('error', result)
                self.assertEqual(int(pidfile.read_text()), self.children[-1].pid)
                pidfile.unlink()
                path = Path(result['path'])
                self.assertTrue(path.is_file())
                self.assertEqual(list(path.parent.iterdir()), [path])
                self.assertEqual(list(media.iterdir()), [])
                self.assertEqual(result['memory_limit_enforced'], sys.platform.startswith('linux'))
                with d.download_image(URL) as busy:
                    self.assertEqual(busy, {'error': 'busy'})
            self.assertFalse(path.parent.exists())
        self.assertEqual(list(self.root.iterdir()), [media])
        # SimpleTestCase rejects any accidental database query.

    def test_cleanup_on_caller_exception(self):
        with self.worker(f'destination.write_bytes({fixture()!r})'):
            with self.assertRaisesRegex(RuntimeError, 'caller'):
                with d.download_image(URL) as result:
                    path = Path(result['path'])
                    raise RuntimeError('caller')
        self.assertFalse(path.parent.exists())

    def test_production_entry_point_rejects_unsafe_url_without_network(self):
        # Exercise the unmodified script/isolated interpreter startup. Bypass the
        # parent's allowlist only to supply an input rejected before DNS in fetch.
        result = d._run_worker(self.root, 'http://not-allowed.invalid/private')
        self.assertEqual(result['error'], 'unsafe_url')
        self.assertIn('processing_seconds', result)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_invalid_image_worker_cleans_files_and_redacts_errors(self):
        for body, expected in [("destination.write_bytes(b'private invalid payload')", 'invalid_image'),
                               ("raise RuntimeError(url)", 'worker_failure')]:
            with self.worker(body), d.download_image(URL) as result:
                self.assertEqual(result['error'], expected)
                self.assertNotIn('private', json.dumps(result))
                self.assertFalse(any(p.is_file() for p in self.root.rglob('*')))
            self.assertEqual(list(self.root.iterdir()), [])

    def test_deadline_kills_dns_download_and_processing_workers(self):
        marker_dir = tempfile.TemporaryDirectory(dir=self.root.parent)
        self.addCleanup(marker_dir.cleanup)
        cases = [
            ('dns', 'original_fetch(url, destination)', 'image_validation.socket.getaddrinfo = stall\n'),
            ('download', "destination.write_bytes(b'partial')\nstall()", ''),
            ('processing', f'destination.write_bytes({fixture()!r})', 'image_validation.validate = stall\n'),
        ]
        for phase, body, hook in cases:
            with self.subTest(phase=phase):
                ready = Path(marker_dir.name) / f'{phase}-ready'
                stalled = Path(marker_dir.name) / f'{phase}-stalled'
                # Install hooks before main() binds its real functions, and
                # prove that each phase reached the injected stall.
                setup = ('def stall(*args, **kwargs):\n'
                         '    from pathlib import Path\n'
                         f'    Path({str(stalled)!r}).touch()\n'
                         '    __import__("time").sleep(10)\n'
                         '    __import__("os")._exit(0)\n' + hook)
                with self.worker(body, before_main=setup, ready=ready), patch.object(d, 'DEADLINE_SECONDS', 1):
                    with d.download_image(URL) as result:
                        self.assertEqual(result, {'error': 'deadline'})
                        self.assertTrue(stalled.is_file(), f'Worker did not reach the {phase} stall')
                        # Reading returncode cannot reap the process on the supervisor's behalf.
                        returncode = self.children[-1].returncode
                        self.assertIsNotNone(returncode, 'Supervisor did not reap the worker')
                        self.assertNotEqual(returncode, 0, 'Worker was allowed to finish the stall')
                        self.assertFalse(any(p.is_file() for p in self.root.rglob('*')))
                    self.assertEqual(list(self.root.iterdir()), [])

    def test_rejects_public_temporary_root_before_launch(self):
        with override_settings(MEDIA_ROOT=self.root), patch.object(d.subprocess, 'Popen') as launch:
            with d.download_image(URL) as result:
                self.assertEqual(result, {'error': 'unsafe_temporary_directory'})
            launch.assert_not_called()

    def test_launch_and_temporary_storage_failures_release_admission(self):
        with patch.object(d.subprocess, 'Popen', side_effect=OSError('sensitive')):
            with d.download_image(URL) as result:
                self.assertEqual(result, {'error': 'worker_failure'})
        with patch.object(d.tempfile, 'TemporaryDirectory', side_effect=OSError('sensitive')):
            with d.download_image(URL) as result:
                self.assertEqual(result, {'error': 'temporary_storage'})
        self.assertFalse(d._slot.locked())
        self.assertEqual(list(self.root.iterdir()), [])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux rlimits require a Linux interpreter')
    def test_real_linux_limits_and_memory_failure(self):
        body = ('import resource\n'
                'assert resource.getrlimit(resource.RLIMIT_AS) == (256 * 1024**2,) * 2\n'
                'assert resource.getrlimit(resource.RLIMIT_FSIZE) == (5 * 1024**2,) * 2\n'
                'assert resource.getrlimit(resource.RLIMIT_CPU) == (15, 15)\n'
                'assert resource.getrlimit(resource.RLIMIT_CORE) == (0, 0)\n'
                'bytearray(300 * 1024**2)')
        with self.worker(body), d.download_image(URL) as result:
            self.assertEqual(result['error'], 'resource_limit')
            self.assertTrue(result['memory_limit_enforced'])
