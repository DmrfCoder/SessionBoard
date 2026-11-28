"""Persistent store for single-session share links: ``<data_dir>/relay/shares.json`` (mode 0600, atomic).

Each share link is bound to exactly one ``session_id`` with a 128-bit secret carried only in the
URL fragment (``#v=1&a=...&s=...``), optional salted PBKDF2-SHA256 passcode verification, expiry,
permission mode (``view`` | ``chat``), and guest tool safety policy (``readonly`` |
``owner_approval`` | ``trusted``).

Passcodes are NEVER stored in plaintext and share secrets are NEVER logged.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

from .constants import (ErrorCode, HKDF_SALT, MAX_PIN_FAILURES, MAX_SHARE_PASSCODE_BYTES, PIN_LOCKOUT_SECONDS,
                        SHARE_ID_LABEL, SHARE_ID_SIZE, SHARE_SECRET_SIZE)
from .storage import StorageError, ensure_private_directory, read_private_file, relay_directory, write_private_file
from .wire import b64url_decode, b64url_encode

SHARES_FILE = 'shares.json'
FORMAT_VERSION = 1
LINK_VERSION = 1

SHARE_MODES = ('view', 'chat')
SHARE_TOOL_POLICIES = ('readonly', 'owner_approval', 'trusted')
SHARE_EXPIRY_PRESETS = {
    '1h': 3600,
    '24h': 24 * 3600,
    '7d': 7 * 24 * 3600,
    '30d': 30 * 24 * 3600,
    'never': None,
}
MAX_ACTIVE_SHARES = 200
MAX_LABEL_CHARS = 60
PBKDF2_ITERATIONS = 100_000
LAST_USED_FLUSH_INTERVAL = 60.0

UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
SHARE_ID_STR_RE = re.compile(r'^[A-Za-z0-9_-]{22}$')


def share_id_for_secret(secret):
    """RFC 5869 HKDF-SHA256(secret, salt='tatai-relay-v1', info='tatai-relay-v1 share-id', L=16).

    Stdlib-only implementation matching ``schedule.share_id_for`` bit-for-bit so ShareStore and
    AuthManager have zero optional crypto dependency.
    """
    raw = bytes(secret)
    if len(raw) != SHARE_SECRET_SIZE:
        raise ValueError('invalid share secret size')
    prk = hmac.new(HKDF_SALT, raw, hashlib.sha256).digest()
    okm = hmac.new(prk, SHARE_ID_LABEL + b'\x01', hashlib.sha256).digest()
    return okm[:SHARE_ID_SIZE]


def format_share_fragment(agent_id, secret):
    return 'v=%d&a=%s&s=%s' % (LINK_VERSION, b64url_encode(agent_id), b64url_encode(secret))


def _hash_passcode(passcode, salt_hex):
    return hashlib.pbkdf2_hmac(
        'sha256',
        passcode.encode('utf-8'),
        bytes.fromhex(salt_hex),
        PBKDF2_ITERATIONS,
    ).hex()


def validate_passcode(passcode):
    if passcode is None or passcode == '':
        return ''
    if not isinstance(passcode, str):
        raise ValueError('访问口令必须是字符串')
    cleaned = passcode.strip()
    if not cleaned:
        return ''
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in cleaned):
        raise ValueError('访问口令不能包含控制字符')
    if len(cleaned.encode('utf-8')) > MAX_SHARE_PASSCODE_BYTES:
        raise ValueError('访问口令过长（最多 64 字节）')
    return cleaned


def validate_label(label):
    if label is None or label == '':
        return ''
    if not isinstance(label, str):
        raise ValueError('分享备注必须是字符串')
    cleaned = ' '.join(label.split())
    if any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F for ch in cleaned):
        raise ValueError('分享备注不能包含控制字符')
    return cleaned[:MAX_LABEL_CHARS]


def validate_guest_name(name):
    if not isinstance(name, str):
        return '访客'
    cleaned = ''.join(ch for ch in name if not (ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F)).strip()
    cleaned = ' '.join(cleaned.split())
    if not cleaned:
        return '访客'
    return cleaned[:32]


def decode_share_id(value):
    if isinstance(value, (bytes, bytearray)):
        if len(value) != SHARE_ID_SIZE:
            raise ValueError('invalid share id')
        return bytes(value)
    if not isinstance(value, str) or not SHARE_ID_STR_RE.fullmatch(value):
        raise ValueError('invalid share id')
    return b64url_decode(value, SHARE_ID_SIZE)


class ShareScope:
    """Attached to an authenticated guest connection inside AgentConnector and RemoteRequest."""

    __slots__ = ('share_id', 'share_id_str', 'session_id', 'mode', 'tool_policy', 'guest_name', 'expires_at')

    def __init__(self, share_id, session_id, mode, tool_policy, guest_name, expires_at=None):
        self.share_id = bytes(share_id)
        self.share_id_str = b64url_encode(self.share_id)
        self.session_id = str(session_id)
        self.mode = str(mode)
        self.tool_policy = str(tool_policy)
        self.guest_name = validate_guest_name(guest_name)
        self.expires_at = None if expires_at is None else float(expires_at)

    def __repr__(self):
        return 'ShareScope(share_id=%s, mode=%s, tool_policy=%s)' % (
            self.share_id_str[:8], self.mode, self.tool_policy
        )


class ShareRecord:
    """One share link record stored on the owner's computer."""

    __slots__ = (
        'share_id', 'secret', 'session_id', 'mode', 'tool_policy', 'label',
        'passcode_salt', 'passcode_hash', 'created_at', 'expires_at',
        'revoked_at', 'last_used_at', 'access_count',
    )

    def __init__(
        self,
        *,
        share_id,
        secret,
        session_id,
        mode,
        tool_policy,
        label='',
        passcode_salt=None,
        passcode_hash=None,
        created_at=0.0,
        expires_at=None,
        revoked_at=None,
        last_used_at=None,
        access_count=0,
    ):
        self.share_id = bytes(share_id)
        self.secret = bytes(secret)
        self.session_id = str(session_id)
        self.mode = str(mode)
        self.tool_policy = str(tool_policy)
        self.label = str(label or '')
        self.passcode_salt = passcode_salt
        self.passcode_hash = passcode_hash
        self.created_at = float(created_at)
        self.expires_at = None if expires_at is None else float(expires_at)
        self.revoked_at = None if revoked_at is None else float(revoked_at)
        self.last_used_at = None if last_used_at is None else float(last_used_at)
        self.access_count = int(access_count or 0)

    @property
    def share_id_str(self):
        return b64url_encode(self.share_id)

    @property
    def has_passcode(self):
        return bool(self.passcode_salt and self.passcode_hash)

    @property
    def is_revoked(self):
        return self.revoked_at is not None

    def is_expired(self, now=None):
        if self.expires_at is None:
            return False
        ts = time.time() if now is None else float(now)
        return ts >= self.expires_at

    def is_active(self, now=None):
        return not self.is_revoked and not self.is_expired(now)

    def url(self, pair_origin, agent_id):
        if not pair_origin or not agent_id:
            return None
        return pair_origin.rstrip('/') + '/share#' + format_share_fragment(agent_id, self.secret)

    def public_dict(self, *, pair_origin=None, agent_id=None, now=None, online_guests=0, session_title=None):
        ts = time.time() if now is None else float(now)
        active = self.is_active(ts)
        status = 'revoked' if self.is_revoked else ('expired' if self.is_expired(ts) else 'active')
        item = {
            'share_id': self.share_id_str,
            'session_id': self.session_id,
            'mode': self.mode,
            'tool_policy': self.tool_policy,
            'label': self.label,
            'has_passcode': self.has_passcode,
            'created_at': self.created_at,
            'expires_at': self.expires_at,
            'revoked_at': self.revoked_at,
            'last_used_at': self.last_used_at,
            'access_count': self.access_count,
            'online_guests': int(online_guests or 0),
            'status': status,
            'active': active,
        }
        if session_title is not None:
            item['session_title'] = session_title
        if active and pair_origin and agent_id:
            item['url'] = self.url(pair_origin, agent_id)
        return item

    def __repr__(self):
        return 'ShareRecord(id=%s, mode=%s, tool_policy=%s, revoked=%r)' % (
            self.share_id_str[:8], self.mode, self.tool_policy, self.is_revoked
        )


def _copy_record(rec):
    return ShareRecord(
        share_id=rec.share_id,
        secret=rec.secret,
        session_id=rec.session_id,
        mode=rec.mode,
        tool_policy=rec.tool_policy,
        label=rec.label,
        passcode_salt=rec.passcode_salt,
        passcode_hash=rec.passcode_hash,
        created_at=rec.created_at,
        expires_at=rec.expires_at,
        revoked_at=rec.revoked_at,
        last_used_at=rec.last_used_at,
        access_count=rec.access_count,
    )


class ShareStore:
    """Thread-safe owner-only store of single-session share records."""

    def __init__(self, data_dir, clock=time.time, uid=None):
        self.directory = relay_directory(data_dir)
        self.path = os.path.join(self.directory, SHARES_FILE)
        self._clock = clock
        self._uid = uid
        self._lock = threading.RLock()
        self._shares = {}          # share_id (bytes) -> ShareRecord
        self._failures = {}        # share_id (bytes) -> int (in-memory only)
        self._locked_until = {}    # share_id (bytes) -> float wall-clock
        self._dirty = False
        self._last_write = None
        self.last_error = None

    def load(self):
        if not os.path.exists(self.directory):
            with self._lock:
                self._shares = {}
                self._dirty = False
            return self
        ensure_private_directory(self.directory, self._uid)
        data = read_private_file(self.path, self._uid)
        shares = {}
        if data is not None:
            try:
                doc = json.loads(data.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                raise StorageError('会话分享列表已损坏，无法读取', self.path) from None
            if not isinstance(doc, dict) or not isinstance(doc.get('format'), int):
                raise StorageError('会话分享列表格式无法识别', self.path)
            if doc['format'] != FORMAT_VERSION:
                raise StorageError('会话分享列表来自不兼容的版本（格式 %d）' % doc['format'], self.path)
            entries = doc.get('shares')
            if not isinstance(entries, list):
                raise StorageError('会话分享列表格式无法识别', self.path)
            for entry in entries:
                rec = self._parse(entry)
                if rec is not None:
                    shares[rec.share_id] = rec
        with self._lock:
            self._shares = shares
            self._dirty = False
        return self

    def _parse(self, entry):
        if not isinstance(entry, dict):
            raise StorageError('会话分享列表含无效记录', self.path)
        try:
            share_id = b64url_decode(entry['share_id'], SHARE_ID_SIZE)
            secret = b64url_decode(entry['secret'], SHARE_SECRET_SIZE)
            session_id = str(entry['session_id']).lower()
            mode = str(entry['mode'])
            tool_policy = str(entry['tool_policy'])
            label = str(entry.get('label') or '')
            passcode_salt = entry.get('passcode_salt')
            passcode_hash = entry.get('passcode_hash')
            created_at = float(entry['created_at'])
            expires_at = None if entry.get('expires_at') is None else float(entry['expires_at'])
            revoked_at = None if entry.get('revoked_at') is None else float(entry['revoked_at'])
            last_used_at = None if entry.get('last_used_at') is None else float(entry['last_used_at'])
            access_count = int(entry.get('access_count') or 0)
        except (KeyError, TypeError, ValueError):
            raise StorageError('会话分享列表含无效记录', self.path) from None
        if not UUID_RE.fullmatch(session_id) or mode not in SHARE_MODES or tool_policy not in SHARE_TOOL_POLICIES:
            raise StorageError('会话分享列表含无效记录', self.path)
        if share_id_for_secret(secret) != share_id:
            raise StorageError('会话分享列表含无效记录', self.path)
        return ShareRecord(
            share_id=share_id,
            secret=secret,
            session_id=session_id,
            mode=mode,
            tool_policy=tool_policy,
            label=label,
            passcode_salt=passcode_salt,
            passcode_hash=passcode_hash,
            created_at=created_at,
            expires_at=expires_at,
            revoked_at=revoked_at,
            last_used_at=last_used_at,
            access_count=access_count,
        )

    def create(self, session_id, *, mode='chat', tool_policy='readonly', expires_in=86400, passcode='', label=''):
        sid = str(session_id or '').lower()
        if not UUID_RE.fullmatch(sid):
            raise ValueError('无效的会话 ID')
        if mode not in SHARE_MODES:
            raise ValueError('分享模式仅支持 view（仅查看）或 chat（可对话）')
        effective_policy = 'readonly' if mode == 'view' else str(tool_policy or 'readonly')
        if effective_policy not in SHARE_TOOL_POLICIES:
            raise ValueError('工具安全策略仅支持 readonly、owner_approval 或 trusted')
        clean_passcode = validate_passcode(passcode)
        clean_label = validate_label(label)
        now = float(self._clock())
        if expires_in is None:
            expires_at = None
        elif isinstance(expires_in, str) and expires_in in SHARE_EXPIRY_PRESETS:
            ttl = SHARE_EXPIRY_PRESETS[expires_in]
            expires_at = None if ttl is None else (now + ttl)
        elif isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool) and 60 <= float(expires_in) <= 365 * 86400:
            expires_at = now + float(expires_in)
        else:
            raise ValueError('有效期设置无效')

        secret = secrets.token_bytes(SHARE_SECRET_SIZE)
        share_id = share_id_for_secret(secret)
        salt_hex = secrets.token_hex(16) if clean_passcode else None
        hash_hex = _hash_passcode(clean_passcode, salt_hex) if clean_passcode else None
        record = ShareRecord(
            share_id=share_id,
            secret=secret,
            session_id=sid,
            mode=mode,
            tool_policy=effective_policy,
            label=clean_label,
            passcode_salt=salt_hex,
            passcode_hash=hash_hex,
            created_at=now,
            expires_at=expires_at,
        )
        with self._lock:
            active_count = sum(1 for r in self._shares.values() if r.is_active(now))
            if active_count >= MAX_ACTIVE_SHARES:
                raise ValueError('活跃分享链接数量已达上限，请先撤销不再使用的分享')
            # Keep store tidy: drop revoked/expired records older than 30 days.
            cutoff = now - 30 * 86400
            for old_id, old_rec in list(self._shares.items()):
                if not old_rec.is_active(now) and old_rec.created_at < cutoff:
                    self._shares.pop(old_id, None)
                    self._failures.pop(old_id, None)
                    self._locked_until.pop(old_id, None)
            self._shares[share_id] = record
            self._persist()
            return _copy_record(record)

    def get(self, share_id):
        key = decode_share_id(share_id)
        with self._lock:
            rec = self._shares.get(key)
            return _copy_record(rec) if rec is not None else None

    def get_by_id_str(self, share_id_str):
        try:
            key = decode_share_id(share_id_str)
        except ValueError:
            return None
        with self._lock:
            rec = self._shares.get(key)
            return _copy_record(rec) if rec is not None else None

    def get_active(self, share_id, now=None):
        """Return ``(record, error_code)`` checking existence, revocation, expiry, and passcode lockout."""
        try:
            key = decode_share_id(share_id)
        except ValueError:
            return (None, ErrorCode.SHARE_INVALID)
        ts = float(self._clock()) if now is None else float(now)
        with self._lock:
            rec = self._shares.get(key)
            if rec is None or rec.is_revoked:
                return (None, ErrorCode.SHARE_INVALID)
            if rec.is_expired(ts):
                return (None, ErrorCode.SHARE_EXPIRED)
            if ts < self._locked_until.get(key, 0.0):
                return (None, ErrorCode.PIN_LOCKED)
            return (_copy_record(rec), None)

    def get_active_by_id_str(self, share_id_str, now=None):
        try:
            key = decode_share_id(share_id_str)
        except ValueError:
            return None
        ts = float(self._clock()) if now is None else float(now)
        with self._lock:
            rec = self._shares.get(key)
            if rec is None or not rec.is_active(ts):
                return None
            return _copy_record(rec)

    def verify_passcode(self, share_id, passcode, now=None):
        """Verify passcode for ``share_id`` with per-share rate-limiting. Returns ``(ok, locked)``."""
        key = decode_share_id(share_id)
        ts = float(self._clock()) if now is None else float(now)
        with self._lock:
            rec = self._shares.get(key)
            if rec is None or not rec.is_active(ts):
                return (False, False)
            if not rec.has_passcode:
                return (True, False)
            if ts < self._locked_until.get(key, 0.0):
                return (False, True)
            salt_hex = rec.passcode_salt
            expected_hash = rec.passcode_hash

        # Run PBKDF2 outside the lock so concurrent requests never stall.
        provided = passcode if isinstance(passcode, str) else ''
        computed = _hash_passcode(provided, salt_hex)
        matched = hmac.compare_digest(computed, expected_hash)

        with self._lock:
            if matched:
                self._failures.pop(key, None)
                self._locked_until.pop(key, None)
                return (True, False)
            count = self._failures.get(key, 0) + 1
            if count >= MAX_PIN_FAILURES:
                self._failures[key] = 0
                self._locked_until[key] = ts + PIN_LOCKOUT_SECONDS
                return (False, True)
            self._failures[key] = count
            return (False, False)

    def touch(self, share_id, *, count_access=False):
        try:
            key = decode_share_id(share_id)
        except ValueError:
            return
        now = float(self._clock())
        with self._lock:
            rec = self._shares.get(key)
            if rec is None:
                return
            rec.last_used_at = now
            if count_access:
                rec.access_count += 1
            self._dirty = True
            if count_access or self._last_write is None or now - self._last_write >= LAST_USED_FLUSH_INTERVAL:
                self._persist()

    def revoke(self, share_id):
        key = decode_share_id(share_id)
        now = float(self._clock())
        with self._lock:
            rec = self._shares.get(key)
            if rec is None or rec.is_revoked:
                return False
            rec.revoked_at = now
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)
            self._persist()
            return True

    def revoke_by_id_str(self, share_id_str):
        try:
            key = decode_share_id(share_id_str)
        except ValueError:
            return False
        return self.revoke(key)

    def clear(self):
        with self._lock:
            self._shares = {}
            self._failures = {}
            self._locked_until = {}
            self._persist()

    def list(self, *, session_id=None, include_inactive=False, now=None):
        ts = float(self._clock()) if now is None else float(now)
        sid = str(session_id).lower() if session_id else None
        with self._lock:
            rows = []
            for rec in self._shares.values():
                if sid is not None and rec.session_id != sid:
                    continue
                if not include_inactive and not rec.is_active(ts):
                    continue
                rows.append(_copy_record(rec))
        rows.sort(key=lambda r: (r.created_at, r.share_id), reverse=True)
        return rows

    def count_active(self, now=None):
        ts = float(self._clock()) if now is None else float(now)
        with self._lock:
            return sum(1 for r in self._shares.values() if r.is_active(ts))

    def flush(self):
        with self._lock:
            if self._dirty:
                self._persist()

    def _persist(self):
        doc = {
            'format': FORMAT_VERSION,
            'shares': [
                {
                    'share_id': b64url_encode(r.share_id),
                    'secret': b64url_encode(r.secret),
                    'session_id': r.session_id,
                    'mode': r.mode,
                    'tool_policy': r.tool_policy,
                    'label': r.label,
                    'passcode_salt': r.passcode_salt,
                    'passcode_hash': r.passcode_hash,
                    'created_at': r.created_at,
                    'expires_at': r.expires_at,
                    'revoked_at': r.revoked_at,
                    'last_used_at': r.last_used_at,
                    'access_count': r.access_count,
                }
                for r in sorted(self._shares.values(), key=lambda r: (r.created_at, r.share_id))
            ],
        }
        raw = (json.dumps(doc, ensure_ascii=False, indent=1) + '\n').encode('utf-8')
        try:
            ensure_private_directory(self.directory, self._uid)
            write_private_file(self.path, raw)
        except StorageError as exc:
            self._dirty = True
            self.last_error = str(exc)
            return False
        self._dirty = False
        self._last_write = float(self._clock())
        self.last_error = None
        return True
