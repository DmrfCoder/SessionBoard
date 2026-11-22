"""Relay protocol errors. Messages are fixed strings: they never carry key material or peer data."""

from .constants import ERROR_NAMES


class RelayProtocolError(Exception):
    """A protocol violation or failed verification; ``code`` is an ErrorCode value."""

    def __init__(self, code, detail=''):
        self.code = code
        self.detail = detail
        name = ERROR_NAMES.get(code, 'error_%d' % code)
        super().__init__(name + (': ' + detail if detail else ''))


class CryptoUnavailable(RuntimeError):
    """The optional ``cryptography`` dependency is missing, so relay features are off."""

    def __init__(self):
        super().__init__('中继功能需要 Python 依赖 cryptography，当前未安装；其他功能不受影响')
