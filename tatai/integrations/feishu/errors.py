"""Feishu channel errors.

Messages are built from fixed text plus the platform's ``code`` / ``msg`` / ``log_id``; they are
passed through :func:`scrub` so an App Secret or access token can never end up in a log line or a
traceback, even if the platform or a transport echoes one back.
"""

import re

# Long-ish credential-looking runs: tenant tokens (t-...), JWTs (eyJ...), bearer headers.
_TOKENISH = re.compile(r'(?i)(bearer\s+)[^\s"\']+|\bt-[A-Za-z0-9_\-]{16,}|\beyJ[A-Za-z0-9_\-.]{20,}')
_SECRETS = set()  # values registered by FeishuConfig / the token cache, scrubbed everywhere


def register_secret(value):
    """Remember ``value`` so :func:`scrub` removes it. Short values are ignored (too ambiguous)."""
    if isinstance(value, str) and len(value) >= 8:
        _SECRETS.add(value)


def scrub(text, limit=300):
    text = str(text)
    for secret in list(_SECRETS):
        if secret in text:
            text = text.replace(secret, '***')
    text = _TOKENISH.sub(lambda m: (m.group(1) or '') + '***', text)
    return text if len(text) <= limit else text[:limit] + '…'


class FeishuError(Exception):
    """Base class. ``code`` is the platform's error code when there is one (0 otherwise)."""

    retryable = False

    def __init__(self, message, code=0, http_status=None, log_id=None):
        self.code = code
        self.http_status = http_status
        self.log_id = log_id
        parts = [scrub(message)]
        if code:
            parts.append('code=%s' % code)
        if http_status is not None:
            parts.append('http=%s' % http_status)
        if log_id:
            parts.append('log_id=%s' % scrub(log_id, 80))
        super().__init__(' '.join(parts))


class FeishuConfigError(FeishuError, ValueError):
    """The configuration is incomplete or malformed. ``field`` names the offending setting."""

    def __init__(self, field, message):
        self.field = field
        super().__init__(message)


class FeishuUnavailable(FeishuError):
    """An optional piece is missing (the ``websockets`` package for the long connection)."""

    def __init__(self, message='飞书卡片按钮需要 Python 依赖 websockets，当前未安装；发送通知不受影响'):
        super().__init__(message)


class FeishuTransportError(FeishuError):
    """The request did not get a usable HTTP answer (DNS, TCP, TLS, timeout, garbage body)."""

    retryable = True


class FeishuApiError(FeishuError):
    """The platform answered with a non-zero code or an HTTP error status."""

    def __init__(self, message, code=0, http_status=None, log_id=None, retryable=False):
        super().__init__(message, code, http_status, log_id)
        self.retryable = retryable


class FeishuAuthError(FeishuApiError):
    """Credentials were rejected (wrong App ID / Secret, app disabled or not installed)."""


class FeishuRateLimited(FeishuApiError):
    """The platform asked us to slow down. ``retry_after`` is its suggested wait in seconds."""

    def __init__(self, message, code=0, http_status=None, log_id=None, retry_after=None):
        super().__init__(message, code, http_status, log_id, retryable=True)
        self.retry_after = retry_after


class FeishuConnectionError(FeishuError):
    """The long connection could not be (re)established. ``fatal`` errors stop reconnecting."""

    def __init__(self, message, code=0, fatal=False):
        super().__init__(message, code)
        self.fatal = fatal
        self.retryable = not fatal


class FrameError(FeishuError):
    """A long-connection frame could not be decoded."""
