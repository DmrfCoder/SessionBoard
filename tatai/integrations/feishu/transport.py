"""HTTP transport for the open platform API: the standard library, replaceable in tests."""

from dataclasses import dataclass
import http.client
import socket
import urllib.error
import urllib.request

from .errors import FeishuTransportError

USER_AGENT = 'Tatai-Feishu/1.0'
MAX_BODY = 4 * 1024 * 1024


@dataclass
class HttpResponse:
    status: int
    headers: dict  # lower-case names
    body: bytes


class UrllibTransport:
    """``request()`` returns any HTTP answer (2xx or not) and raises only when there is none."""

    def __init__(self, opener=None):
        # No proxy handler surprises: the system proxy settings apply exactly as for urllib.
        self._opener = opener or urllib.request.build_opener()

    def request(self, method, url, headers, body, timeout):
        request = urllib.request.Request(url, data=body, method=method,
                                         headers={'User-Agent': USER_AGENT, **(headers or {})})
        try:
            with self._opener.open(request, timeout=timeout) as response:
                return HttpResponse(response.status, _lower(response.headers), response.read(MAX_BODY))
        except urllib.error.HTTPError as error:
            try:
                data = error.read(MAX_BODY)
            except Exception:
                data = b''
            return HttpResponse(error.code, _lower(error.headers), data)
        except (urllib.error.URLError, http.client.HTTPException, socket.timeout, OSError, ValueError) as error:
            # Only the exception type: URLs carry no secrets here, but keep messages uniform.
            reason = getattr(error, 'reason', None)
            raise FeishuTransportError('网络请求失败：%s' % type(reason or error).__name__) from None


def _lower(headers):
    if headers is None:
        return {}
    return {str(k).lower(): str(v) for k, v in headers.items()}
