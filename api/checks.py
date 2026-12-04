"""System checks (shown by runserver, migrate and `manage.py check`)."""

from urllib.parse import urlsplit

from django.conf import settings
from django.core.checks import Error, Warning, register

from backend.email_config import smtp_port_problem


@register()
def smtp_port_check(app_configs, **kwargs):
    """EMAIL_PORT must fit EMAIL_USE_TLS / EMAIL_USE_SSL (only when SMTP is used)."""
    if not settings.EMAIL_HOST:
        return []
    problem = smtp_port_problem(settings.EMAIL_PORT, settings.EMAIL_USE_TLS, settings.EMAIL_USE_SSL)
    if not problem:
        return []
    return [Warning(problem, hint='465: EMAIL_USE_SSL=True, EMAIL_USE_TLS=False. '
                                  '587: EMAIL_USE_TLS=True, EMAIL_USE_SSL=False.',
                    id='api.W001')]


@register('stepik', deploy=True)
def stepik_deployment_check(app_configs, **kwargs):
    if not settings.STEPIK_CLIENT_ID and not settings.STEPIK_CLIENT_SECRET:
        return [Warning('Stepik link import is disabled. Configure both OAuth credentials.', id='api.W002')]
    if not (settings.STEPIK_CLIENT_ID.strip() and settings.STEPIK_CLIENT_SECRET.strip()):
        return [Error('Stepik OAuth requires both client credentials.', id='api.E001')]
    try:
        uri = urlsplit(settings.STEPIK_REDIRECT_URI)
        if (uri.scheme == 'https' and uri.netloc in settings.ALLOWED_HOSTS
                and f'https://{uri.netloc}' in settings.CSRF_TRUSTED_ORIGINS
                and settings.STEPIK_REDIRECT_URI == f'https://{uri.netloc}/api/stepik/oauth/callback/'):
            return []
    except ValueError:
        pass
    return [Error('Set the HTTPS Stepik callback on the public editor host, ending in /api/stepik/oauth/callback/.',
                  id='api.E002')]
