"""Persistent registry of paired devices: ``<data_dir>/relay/devices.json``, mode 0600, written atomically.

Format (version 1)::

    {"format": 1,
     "devices": [{"device_id": "<base64url, 32 bytes>", "public_key": "<base64url, 65 bytes>",
                  "name": "张三的 iPhone", "paired_at": 1763800000.0, "last_seen": 1763800300.0 | null}]}

Times are wall-clock seconds since the epoch, stamped by this registry. (The AgentConnector passes its own
monotonic ``now`` in the records it adds and on lookups; those values are not persisted.)

Why JSON rather than SQLite: at most a handful of records (5 by default), one writer (the connector), and
whole-file atomic replacement is simpler and easier to audit than a database; the file is also readable by hand.

Write policy: pairing, rename and revocation are written immediately. ``last_seen`` changes on every session
and request, so it is kept in memory and written at most once per ``last_seen_interval`` (and by ``flush()`` on
shutdown). A write failure never breaks the connector: the change stays in memory, ``last_error`` records it,
and the next write retries.

A file in an unknown format version, or one that does not parse, is refused (StorageError) and never overwritten,
so a newer version's data or a damaged file is not destroyed by an older connector. Each record's ``device_id``
must equal the hash of its public key; the registry is integrity-critical (a record here is a trusted device),
which is why it gets the same owner-only checks as the identity key.

Thread safety: every method takes the registry's lock, so the HTTP threads may list and rename while the
connector thread looks devices up.
"""

import json
import os
import threading
import time

from .agent import DeviceRecord
from .constants import ID_SIZE, PUBLIC_KEY_SIZE
from .ids import device_id_for
from .storage import StorageError, ensure_private_directory, read_private_file, relay_directory, write_private_file
from .wire import b64url_decode, b64url_encode, encode_name

DEVICES_FILE = 'devices.json'
FORMAT_VERSION = 1
LAST_SEEN_INTERVAL = 300.0


def _copy(record):
    return DeviceRecord(record.device_id, record.public_key, record.name, record.paired_at, record.last_seen)


class PersistentDeviceRegistry:
    """Implements the four methods AgentConnector uses (get, add, remove, count) plus list, rename, touch, flush."""

    def __init__(self, data_dir, clock=time.time, last_seen_interval=LAST_SEEN_INTERVAL, uid=None):
        self.directory = relay_directory(data_dir)
        self.path = os.path.join(self.directory, DEVICES_FILE)
        self._clock = clock
        self._interval = last_seen_interval
        self._uid = uid
        self._lock = threading.RLock()
        self._devices = {}
        self._dirty = False
        self._last_write = None
        self.last_error = None
        self.writes = 0

    # ----- loading --------------------------------------------------------------------------------------------

    def load(self):
        """Read the file (absent = no devices). Raises StorageError for an unsafe, unknown or malformed file."""
        ensure_private_directory(self.directory, self._uid)
        data = read_private_file(self.path, self._uid)
        devices = {}
        if data is not None:
            try:
                document = json.loads(data.decode('utf-8'))
            except (UnicodeDecodeError, ValueError):
                raise StorageError('已配对设备列表已损坏，无法读取', self.path) from None
            if not isinstance(document, dict) or not isinstance(document.get('format'), int):
                raise StorageError('已配对设备列表格式无法识别', self.path)
            if document['format'] != FORMAT_VERSION:
                raise StorageError('已配对设备列表来自不兼容的版本（格式 %d），请升级' % document['format'], self.path)
            entries = document.get('devices')
            if not isinstance(entries, list):
                raise StorageError('已配对设备列表格式无法识别', self.path)
            for entry in entries:
                record = self._parse(entry)
                if record.device_id in devices:
                    raise StorageError('已配对设备列表含重复记录', self.path)
                devices[record.device_id] = record
        with self._lock:
            self._devices = devices
            self._dirty = False
        return self

    def _parse(self, entry):
        try:
            device_id = b64url_decode(entry['device_id'], ID_SIZE)
            public_key = b64url_decode(entry['public_key'], PUBLIC_KEY_SIZE)
            name = entry['name']
            encode_name(name)
            paired_at = float(entry['paired_at'])
            last_seen = entry.get('last_seen')
            last_seen = None if last_seen is None else float(last_seen)
        except (KeyError, TypeError, ValueError):
            raise StorageError('已配对设备列表含无效记录', self.path) from None
        if public_key[0] != 4 or device_id_for(public_key) != device_id:
            raise StorageError('已配对设备列表含无效记录', self.path)
        return DeviceRecord(device_id, public_key, name, paired_at, last_seen)

    # ----- the AgentConnector interface -----------------------------------------------------------------------

    def get(self, device_id):
        """A copy: the connector writes its monotonic clock into ``last_seen`` of what it gets; that stays local."""
        with self._lock:
            record = self._devices.get(bytes(device_id))
            return _copy(record) if record else None

    def add(self, record):
        now = self._clock()
        with self._lock:
            self._devices[bytes(record.device_id)] = DeviceRecord(bytes(record.device_id), bytes(record.public_key),
                                                                  record.name, now, now)
            self._persist()

    def remove(self, device_id):
        with self._lock:
            removed = self._devices.pop(bytes(device_id), None) is not None
            if removed:
                self._persist()
            return removed

    def count(self):
        with self._lock:
            return len(self._devices)

    # ----- application calls ----------------------------------------------------------------------------------

    def list(self):
        """Copies, oldest pairing first."""
        with self._lock:
            return sorted((_copy(r) for r in self._devices.values()), key=lambda r: (r.paired_at, r.device_id))

    def rename(self, device_id, name):
        """Returns False for an unknown device; raises ValueError for an invalid name (1-96 UTF-8 bytes)."""
        encode_name(name)
        with self._lock:
            record = self._devices.get(bytes(device_id))
            if record is None:
                return False
            record.name = name
            self._persist()
            return True

    def clear(self):
        """Forget every device (used when the identity is reset)."""
        with self._lock:
            self._devices = {}
            self._persist()

    def touch(self, device_id):
        """Note activity. Written to disk at most once per ``last_seen_interval``; ``flush()`` writes the rest."""
        now = self._clock()
        with self._lock:
            record = self._devices.get(bytes(device_id))
            if record is None:
                return
            record.last_seen = now
            self._dirty = True
            if self._last_write is None or now - self._last_write >= self._interval:
                self._persist()

    def flush(self):
        with self._lock:
            if self._dirty:
                self._persist()

    # ----- writing --------------------------------------------------------------------------------------------

    def _persist(self):
        document = {'format': FORMAT_VERSION, 'devices': [
            {'device_id': b64url_encode(r.device_id), 'public_key': b64url_encode(r.public_key), 'name': r.name,
             'paired_at': r.paired_at, 'last_seen': r.last_seen}
            for r in sorted(self._devices.values(), key=lambda r: (r.paired_at, r.device_id))]}
        data = (json.dumps(document, ensure_ascii=False, indent=1) + '\n').encode('utf-8')
        try:
            ensure_private_directory(self.directory, self._uid)
            write_private_file(self.path, data)
        except StorageError as exc:
            self._dirty = True
            self.last_error = str(exc)
            return False
        self._dirty = False
        self._last_write = self._clock()
        self.last_error = None
        self.writes += 1
        return True

    def __repr__(self):
        return 'PersistentDeviceRegistry(%r, devices=%d)' % (self.path, len(self._devices))
