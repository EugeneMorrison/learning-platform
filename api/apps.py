import logging
import re

from django.apps import AppConfig


def redact_stepik_callback(record):
    # Both Django and Daphne runserver include the query in the request line.
    message = record.getMessage()
    clean = re.sub(r'(/api/stepik/oauth/callback/)\?[^\s"]*', r'\1', message)
    if clean != message:
        record.msg, record.args = clean, ()
    return True


class ApiConfig(AppConfig):
    name = 'api'

    def ready(self):
        for name in ('django.channels.server', 'django.server', 'django.request'):
            logging.getLogger(name).addFilter(redact_stepik_callback)
        from . import checks  # noqa: F401  (registers the system checks)
