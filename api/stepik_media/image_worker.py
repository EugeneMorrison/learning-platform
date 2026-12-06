"""Private subprocess entry point; no Django, credentials, or public storage."""
import json
import os
from pathlib import Path
import sys
import time


def main():
    started = time.monotonic()
    limited = sys.platform.startswith('linux')
    if limited:
        import resource
        import signal
        resource.setrlimit(resource.RLIMIT_AS, (256 * 1024**2,) * 2)
        resource.setrlimit(resource.RLIMIT_FSIZE, (5 * 1024**2,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (15, 15))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        signal.alarm(15)
        os.umask(0o077)
    # -I/-S exclude ambient/user site configuration. Paths come from the parent,
    # never the URL: use this application's installed dependencies and worker code.
    sys.path.insert(0, sys.argv[2])
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from image_validation import Failure, fetch, validate
    job = Path(sys.argv[1])
    downloaded_bytes = None
    try:
        payload = json.loads(sys.stdin.buffer.read(16385))
        source = job / 'source'
        if 'byte_budget' in payload:
            fetch(payload['url'], source, byte_budget=payload['byte_budget'])
        else:
            fetch(payload['url'], source)
        downloaded_bytes = source.stat().st_size
        result = validate(source, job / 'image.png')
    except Failure as exc:
        if downloaded_bytes is None:
            downloaded_bytes = exc.downloaded_bytes
        result = {'error': exc.category}
    except MemoryError:
        result = {'error': 'resource_limit'}
    except Exception:
        # Exception messages may contain URL queries or remote payloads.
        result = {'error': 'worker_failure'}
    result['memory_limit_enforced'] = limited
    if downloaded_bytes is not None:
        result['downloaded_bytes'] = downloaded_bytes
    result['processing_seconds'] = round(time.monotonic() - started, 4)
    if limited:
        result['peak_rss_bytes'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    else:
        result['peak_rss_bytes'] = None
    sys.stdout.write(json.dumps(result))


if __name__ == '__main__':
    main()
