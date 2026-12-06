"""One supervised image at a time; successful output exists only inside the context."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import tempfile
from threading import Lock
from time import monotonic

from .image_validation import Failure, normalized_url

DEADLINE_SECONDS = 15
_slot = Lock()


def _run_worker(job, url, *, deadline=None, byte_budget=None, lock_fd=None):
    worker = Path(__file__).with_name('image_worker.py')
    # No application secrets, proxy variables, PYTHONPATH, or TLS overrides.
    env = {key: os.environ[key] for key in ('SystemRoot', 'WINDIR', 'PATH', 'LANG') if key in os.environ}
    env.update(TMP=str(job), TEMP=str(job), TMPDIR=str(job))
    worker_deadline = monotonic() + DEADLINE_SECONDS
    if deadline is not None:
        worker_deadline = min(worker_deadline, deadline)
    child = None
    try:
        if monotonic() >= worker_deadline:
            return {'error': 'deadline'}
        payload = {'url': url}
        if byte_budget is not None:
            payload['byte_budget'] = byte_budget
        options = {'pass_fds': (lock_fd,)} if lock_fd is not None and os.name == 'posix' else {}
        # Windows venv python.exe is a launcher. Supervise the actual interpreter
        # so kill()/memory measurements refer to the worker, not its waiting parent.
        executable = sys._base_executable if os.name == 'nt' else sys.executable
        child = subprocess.Popen(
            [executable, '-I', '-B', '-S', str(worker), str(job), sysconfig.get_path('purelib')],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=job, env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0, **options)
        remaining = worker_deadline - monotonic()
        if remaining <= 0:
            return {'error': 'deadline'}
        output, _ = child.communicate(
            json.dumps(payload).encode(), timeout=remaining)
        if monotonic() > worker_deadline:
            return {'error': 'deadline'}
        if child.returncode != 0 or len(output) > 4096:
            return {'error': 'worker_failure'}
        result = json.loads(output)
        if not isinstance(result, dict):
            return {'error': 'worker_failure'}
        if 'error' not in result:
            path = job / 'image.png'
            if not path.is_file() or path.stat().st_size != result['bytes']:
                return {'error': 'worker_failure'}
            result['path'] = str(path)
        return result
    except subprocess.TimeoutExpired:
        return {'error': 'deadline'}
    except (OSError, ValueError, KeyError, TypeError):
        return {'error': 'worker_failure'}
    finally:
        if child is not None:
            if child.poll() is None:
                child.kill()
            child.communicate()


@contextmanager
def download_image(url, *, deadline=None, byte_budget=None, lock_fd=None):
    """Yield metadata + private `path`, or {error: category}. Never log URLs.

    The context owns and deletes ALL files on exit, including caller exceptions.
    Linux workers enforce RLIMIT_AS. The optional outer deadline and byte budget
    can only tighten the worker's own limits. Admission here is per process.
    """
    try:
        url = normalized_url(url)
    except Failure as exc:
        yield {'error': exc.category}
        return
    if not _slot.acquire(blocking=False):
        yield {'error': 'busy'}
        return
    try:
        root = Path(tempfile.gettempdir()).resolve()
        public = [Path(__file__).resolve().parents[2]]
        from django.conf import settings
        if settings.configured:
            public += [Path(p).resolve() for p in (settings.MEDIA_ROOT, settings.STATIC_ROOT, *settings.STATICFILES_DIRS) if p]
        if any(root.is_relative_to(path) for path in public):
            yield {'error': 'unsafe_temporary_directory'}
            return
        try:
            temporary = tempfile.TemporaryDirectory(prefix='uchebus-stepik-image-', dir=root)
        except OSError:
            yield {'error': 'temporary_storage'}
            return
        with temporary as directory:
            job = Path(directory)
            result = _run_worker(job, url, deadline=deadline, byte_budget=byte_budget, lock_fd=lock_fd)
            (job / 'source').unlink(missing_ok=True)
            if result.get('error'):
                (job / 'image.png').unlink(missing_ok=True)
            yield result
    finally:
        _slot.release()
