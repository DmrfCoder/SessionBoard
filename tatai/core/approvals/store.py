"""The ticket store: open, look up, decide, expire, withdraw, recover after a restart, notify.

Thread model: one lock guards all ticket state; every state change happens
under it and only from ``pending``, so racing decisions resolve to exactly one
winner. Host answers (the runner's ``on_decide`` callback), persistence and
subscriber notifications run after the lock is released, so a slow subscriber
or host pipe never blocks another decision.

Persistence (see docs/design/approvals.md): one JSON document at the path the
caller gives, rewritten atomically (temporary file + rename, mode 0600) after
every change. Only metadata is written; ``detail`` (diffs, raw input),
``host_ref`` and ``remember`` stay in memory. Finished tickets are kept for
``retention_seconds`` (default 30 days) and at most ``max_records`` (default
500, newest first); pending tickets are always kept.
"""
from dataclasses import dataclass, field
import errno
import json
import math
import os
from pathlib import Path
import secrets
import stat
import threading
import time

from tatai.core.approvals import model, policy as policy_mod, rules as rules_mod

DEFAULT_TTL = 60 * 60
DEFAULT_RETENTION = 30 * 24 * 3600
DEFAULT_MAX_RECORDS = 500
FORMAT_VERSION = 1

EVENT_CREATED = 'approval.created'
EVENT_UPDATED = 'approval.updated'

# decide() result codes
OK = 'decided'
NOT_FOUND = 'not_found'
ALREADY_DECIDED = 'already_decided'
EXPIRED_CODE = 'expired'
CLOSED = 'closed'
INVALID = 'invalid_decision'
NOT_OFFERED = 'not_offered'
FORBIDDEN = 'forbidden'
MESSAGE_REQUIRED = 'message_required'
SESSION_MISMATCH = 'session_mismatch'
BINDING_MISMATCH = 'binding_mismatch'

CAUSE_USER = 'user'
CAUSE_EXPIRED = 'expired'


@dataclass(frozen=True)
class Resolution:
    """What a runner's `on_decide` receives: the decision to send back to the host."""
    ticket_id: str
    decision: str
    message: str
    cause: str
    decided_by: dict
    ticket: dict = field(repr=False)


@dataclass(frozen=True)
class DecideResult:
    ok: bool
    code: str
    ticket: dict = None
    delivered: bool = False


def _final_code(state):
    if state in (model.APPROVED, model.DENIED, model.DECIDED):
        return ALREADY_DECIDED
    if state == model.EXPIRED:
        return EXPIRED_CODE
    return CLOSED


class ApprovalStore:
    def __init__(self, path=None, *, clock=time.time, default_ttl=DEFAULT_TTL, ttl_by_endpoint=None,
                 policy=None, retention_seconds=DEFAULT_RETENTION, max_records=DEFAULT_MAX_RECORDS,
                 session_rules=None, recover=True):
        """`path`: where metadata is saved (None: memory only). `policy(ticket_dict, decided_by)`
        returns the decisions that source may take (see policy.make_store_policy); None allows all.
        The policy runs under the store lock and must not call back into the store."""
        self.path = Path(path) if path else None
        self.clock = clock
        self.default_ttl = float(default_ttl)
        self.ttl_by_endpoint = dict(ttl_by_endpoint or {})
        self.policy = policy
        self.retention_seconds = float(retention_seconds)
        self.max_records = int(max_records)
        self.rules = session_rules or rules_mod.SessionRules()
        self.load_error = None
        self.persist_error = None
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._io_lock = threading.Lock()
        self._notify_lock = threading.RLock()
        self._tickets = {}
        self._callbacks = {}
        self._subscribers = []
        self._seq = 0
        self._sweeper = None
        self._closing = threading.Event()
        self._load()
        if recover:
            self.recover_after_restart()

    # -- configuration --------------------------------------------------
    def ttl_for(self, endpoint):
        ttl = self.ttl_by_endpoint.get(endpoint, self.default_ttl)
        return float(ttl) if ttl and float(ttl) > 0 else self.default_ttl

    # -- subscribers ----------------------------------------------------
    def subscribe(self, callback):
        """`callback(event)` with event = {type, seq, ticket}; returns an unsubscribe function."""
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe():
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)
        return unsubscribe

    def _emit(self, events):
        if not events:
            return
        with self._lock:
            subscribers = list(self._subscribers)
        with self._notify_lock:
            for event in events:
                for callback in subscribers:
                    try:
                        callback(dict(event))
                    except Exception:
                        pass

    def _event(self, kind, ticket):
        self._seq += 1
        return {'type': kind, 'seq': self._seq, 'ticket': ticket.to_dict()}

    # -- open -----------------------------------------------------------
    def open(self, *, session_id, endpoint, channel, kind, options=None, on_decide=None, turn_id=None, tool='',
             title='', summary='', detail=None, risk=None, host_ref=None, remember=None, resumable=False,
             ttl=None, metadata=None):
        """Open a ticket and register the runner's answer callback. Returns the ticket snapshot.

        `on_decide(resolution)` is called exactly once if the ticket is approved,
        denied or expires; never when it is cancelled or superseded (the host is
        gone or already withdrew the request).
        """
        if kind == model.KIND_BUSINESS or channel == model.CHANNEL_BUSINESS:
            raise ValueError('business tickets must use open_business')
        if not session_id:
            raise ValueError('session_id')
        external = model.is_business_ticket({'kind': kind, 'channel': channel})
        options = model.clean_business_options(options) if external else model.clean_options(options)
        if not options:
            raise ValueError('a ticket needs at least one decision')
        now = self.clock()
        ttl = float(ttl) if ttl else self.ttl_for(endpoint)
        ticket = model.Ticket(
            session_id=session_id, turn_id=turn_id, endpoint=endpoint, channel=channel, kind=kind, tool=tool,
            title=title, summary=summary, detail=detail, risk=risk, options=options, host_ref=host_ref,
            remember=remember, resumable=resumable, created_at=now, expires_at=now + ttl, metadata=metadata,
        )
        with self._lock:
            self._tickets[ticket.id] = ticket
            if on_decide is not None:
                self._callbacks[ticket.id] = on_decide
            event = self._event(EVENT_CREATED, ticket)
            snapshot = ticket.to_dict()
            self._changed.notify_all()
        self._persist()
        self._emit([event])
        return snapshot

    def open_business(self, *, session_id, title, summary='', options=None, metadata=None,
                      expires_sec=model.DEFAULT_BUSINESS_EXPIRES_SEC, turn_id=None, endpoint='unknown'):
        """Create a persistent business action, without a host callback or session rules."""
        if not isinstance(session_id, str) or not model.clean_line(session_id, model.LIMITS['id']).strip():
            raise ValueError('session_id')
        title = model.clean_line(title, model.LIMITS['title']).strip()
        if not title:
            raise ValueError('title')
        if (isinstance(expires_sec, bool) or not isinstance(expires_sec, (int, float)) or
                not 0 < expires_sec <= model.MAX_BUSINESS_EXPIRES_SEC):
            raise ValueError('expires_sec')
        metadata = model.validate_business_metadata(metadata)
        now = self.clock()
        ticket = model.Ticket(
            session_id=session_id, turn_id=turn_id, endpoint=endpoint,
            channel=model.CHANNEL_BUSINESS, kind=model.KIND_BUSINESS, title=title, summary=summary,
            options=options, metadata=metadata, resumable=True, created_at=now, expires_at=now + expires_sec,
        )
        with self._lock:
            self._tickets[ticket.id] = ticket
            event = self._event(EVENT_CREATED, ticket)
            snapshot = ticket.to_dict()
            self._changed.notify_all()
        self._persist()
        self._emit([event])
        return snapshot

    def reattach(self, ticket_id, on_decide):
        """Give a pending ticket (e.g. one recovered as resumable) a new answer callback."""
        with self._lock:
            ticket = self._tickets.get(ticket_id)
            if ticket is None or not ticket.pending or ticket.is_business:
                return False
            self._callbacks[ticket_id] = on_decide
            return True

    # -- queries --------------------------------------------------------
    def get(self, ticket_id, *, include_host_ref=False):
        self.sweep()
        with self._lock:
            ticket = self._tickets.get(ticket_id)
            return ticket.to_dict(include_host_ref=include_host_ref) if ticket else None

    def list(self, *, session_id=None, state=None, turn_id=None):
        """Snapshots, newest first. `state` is one state or an iterable of states."""
        self.sweep()
        states = {state} if isinstance(state, str) else (set(state) if state else None)
        with self._lock:
            items = [t for t in self._tickets.values()
                     if (session_id is None or t.session_id == session_id)
                     and (turn_id is None or t.turn_id == turn_id)
                     and (states is None or t.state in states)]
            items.sort(key=lambda t: (t.created_at, t.id), reverse=True)
            return [t.to_dict() for t in items]

    def pending(self, session_id=None):
        return self.list(session_id=session_id, state=model.PENDING)

    def pending_host(self, session_id=None):
        return [t for t in self.pending(session_id) if not model.is_business_ticket(t)]

    def pending_count(self, session_id=None):
        return len(self.pending(session_id=session_id))

    def options_for(self, ticket_id, decided_by):
        """The buttons a card should show for this source (the ticket's options, filtered by policy)."""
        with self._lock:
            ticket = self._tickets.get(ticket_id)
            if ticket is None or not ticket.pending:
                return []
            return self._allowed(ticket, decided_by)

    def _allowed(self, ticket, decided_by):
        options = model.option_ids(ticket.options)
        if ticket.is_business:
            via = (decided_by or {}).get('via') or model.VIA_LOCAL
            if via not in (model.VIA_LOCAL, model.VIA_REMOTE, model.VIA_SYSTEM):
                return []
        if self.policy is None:
            return options
        try:
            allowed = self.policy(ticket.to_dict(), decided_by or {})
        except Exception:
            allowed = [] if ticket.is_business else [d for d in options if d in model.DENY_DECISIONS]
        allowed = set(model.option_ids(allowed))
        return [d for d in options if d in allowed]

    def wait(self, ticket_id, timeout=None):
        """Block until the ticket leaves `pending` (or `timeout`); returns its snapshot."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._lock:
            while True:
                ticket = self._tickets.get(ticket_id)
                if ticket is None or not ticket.pending:
                    return ticket.to_dict() if ticket else None
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return ticket.to_dict()
                self._changed.wait(timeout=0.5 if remaining is None else min(0.5, remaining))

    # -- automatic approvals --------------------------------------------
    def auto_resolve(self, request, *, tier=None, workspace_roots=(), board_auto_edit=False):
        """Whether `request` (ticket-shaped dict: session_id, endpoint, kind, tool, detail) may be
        approved without a ticket. Returns {'cause': 'session_rule', 'rule': ...},
        {'cause': 'auto_edit'} or None (open a ticket)."""
        if model.is_business_ticket(request):
            return None
        if not isinstance(request, dict) or not request.get('session_id'):
            return None
        rule = self.rules.match(request['session_id'], request)
        if rule is not None:
            return {'cause': 'session_rule', 'rule': rule}
        if board_auto_edit and tier == policy_mod.AUTO_EDIT and rules_mod.auto_edit_allows(request, workspace_roots):
            return {'cause': 'auto_edit'}
        return None

    # -- decisions ------------------------------------------------------
    def decide(self, ticket_id, decision, *, decided_by=None, message=None,
               expected_session_id=None, expected_metadata=None):
        """Apply a user's decision. Exactly one of several concurrent calls wins (`decided`);
        the others get `already_decided` (or `expired` / `closed`) and the winner's snapshot."""
        now = self.clock()
        expired = None
        with self._lock:
            ticket = self._tickets.get(ticket_id)
            if ticket is None:
                return DecideResult(False, NOT_FOUND)
            if expected_session_id is not None and expected_session_id != ticket.session_id:
                return DecideResult(False, SESSION_MISMATCH, ticket.to_dict())
            if ticket.is_business:
                try:
                    model.validate_business_binding(ticket.metadata, expected_metadata=expected_metadata)
                except ValueError:
                    return DecideResult(False, BINDING_MISMATCH, ticket.to_dict())
            if not ticket.pending:
                return DecideResult(False, _final_code(ticket.state), ticket.to_dict())
            if ticket.expires_at is not None and now >= ticket.expires_at:
                expired = self._expire_locked(ticket, now)
            elif decision in model.DECISIONS if ticket.is_business else decision not in model.DECISIONS:
                return DecideResult(False, INVALID, ticket.to_dict())
            elif decision not in model.option_ids(ticket.options):
                return DecideResult(False, NOT_OFFERED, ticket.to_dict())
            elif decision not in self._allowed(ticket, decided_by):
                return DecideResult(False, FORBIDDEN, ticket.to_dict())
            else:
                if ticket.is_business and ticket.endpoint == model.ENDPOINT_EXTERNAL and not any(isinstance((decided_by or {}).get(k), str) and (decided_by or {})[k].strip() for k in ('principal', 'device_id')):
                    return DecideResult(False, FORBIDDEN, ticket.to_dict())
                text = model.clean_text(message, model.LIMITS['message']).strip() if message else ''
                if decision == model.DENY_WITH_MESSAGE and not text:
                    return DecideResult(False, MESSAGE_REQUIRED, ticket.to_dict())
                allow = model.BUSINESS_ALLOW_DECISIONS if ticket.is_business else model.ALLOW_DECISIONS
                ticket.state = (model.APPROVED if decision == model.APPROVE else model.DENIED if decision == model.REJECT
                                else model.DECIDED) if ticket.is_business else (model.APPROVED if decision in allow else model.DENIED)
                ticket.decision = decision
                ticket.message = text if decision == model.DENY_WITH_MESSAGE else ''
                ticket.decided_by = model.clean_decided_by(decided_by, now)
                ticket.updated_at = now
                if not ticket.is_business and decision == model.ALLOW_SESSION and ticket.remember:
                    self.rules.add(ticket.session_id, ticket.remember, endpoint=ticket.endpoint)
                callback = self._callbacks.pop(ticket.id, None)
                resolution = Resolution(
                    ticket.id, decision,
                    ticket.message or (model.DEFAULT_DENY_MESSAGE if decision in model.DENY_DECISIONS else ''),
                    CAUSE_USER, dict(ticket.decided_by), ticket.to_dict(include_host_ref=True),
                )
                self._changed.notify_all()
        if expired is not None:
            self._deliver(*expired)
            with self._lock:
                event = self._event(EVENT_UPDATED, self._tickets[ticket_id])
                snapshot = self._tickets[ticket_id].to_dict()
            self._persist()
            self._emit([event])
            return DecideResult(False, EXPIRED_CODE, snapshot)
        delivered = self._deliver(ticket_id, callback, resolution)
        with self._lock:
            event = self._event(EVENT_UPDATED, self._tickets[ticket_id])
            snapshot = self._tickets[ticket_id].to_dict()
        self._persist()
        self._emit([event])
        return DecideResult(True, OK, snapshot, delivered)

    def sync_business_decision(self, ticket_id, decision, *, decided_by, expected_session_id,
                               expected_metadata, reason=""):
        """Synchronize an external terminal decision for a business ticket with strict binding checks.

        Only business tickets are allowed. Requires an exact match on expected_session_id and
        all REQUIRED_BUSINESS_METADATA_KEYS in expected_metadata. Preserves atomic
        first-writer-wins semantics across concurrent local/remote/external decisions.
        """
        now = self.clock()
        expired = None
        with self._lock:
            ticket = self._tickets.get(ticket_id)
            if ticket is None:
                return DecideResult(False, NOT_FOUND)
            if not ticket.is_business:
                return DecideResult(False, FORBIDDEN, ticket.to_dict())
            if not isinstance(expected_session_id, str) or expected_session_id != ticket.session_id:
                return DecideResult(False, SESSION_MISMATCH, ticket.to_dict())
            if (not isinstance(expected_metadata, dict)
                    or any(k not in expected_metadata for k in model.REQUIRED_BUSINESS_METADATA_KEYS)):
                return DecideResult(False, BINDING_MISMATCH, ticket.to_dict())
            try:
                model.validate_business_binding(ticket.metadata, expected_metadata=expected_metadata)
            except ValueError:
                return DecideResult(False, BINDING_MISMATCH, ticket.to_dict())
            if not ticket.pending:
                return DecideResult(False, _final_code(ticket.state), ticket.to_dict())
            if ticket.expires_at is not None and now >= ticket.expires_at:
                expired = self._expire_locked(ticket, now)
            elif decision not in (model.APPROVE, model.REJECT, "cancel"):
                return DecideResult(False, INVALID, ticket.to_dict())
            elif not isinstance(decided_by, dict) or decided_by.get("via") not in model.VIAS:
                return DecideResult(False, INVALID, ticket.to_dict())
            else:
                raw_at = decided_by.get("at")
                if raw_at is not None and (isinstance(raw_at, bool) or not isinstance(raw_at, (int, float))
                                           or not math.isfinite(raw_at) or raw_at <= 0):
                    return DecideResult(False, INVALID, ticket.to_dict())
                cleaned_by = model.clean_decided_by(decided_by, now)
                if decision == model.APPROVE:
                    ticket.state = model.APPROVED
                    ticket.decision = model.APPROVE
                elif decision == model.REJECT:
                    ticket.state = model.DENIED
                    ticket.decision = model.REJECT
                else:
                    ticket.state = model.CANCELLED
                    ticket.decision = None
                ticket.state_reason = model.clean_line(reason, model.LIMITS["reason"]) if reason else ""
                ticket.message = ""
                ticket.decided_by = cleaned_by
                ticket.updated_at = now
                ticket.delivery = "recorded"
                self._callbacks.pop(ticket.id, None)
                event = self._event(EVENT_UPDATED, ticket)
                snapshot = ticket.to_dict()
                self._changed.notify_all()
        if expired is not None:
            self._deliver(*expired)
            with self._lock:
                event = self._event(EVENT_UPDATED, self._tickets[ticket_id])
                snapshot = self._tickets[ticket_id].to_dict()
            self._persist()
            self._emit([event])
            return DecideResult(False, EXPIRED_CODE, snapshot)
        self._persist()
        self._emit([event])
        return DecideResult(True, OK, snapshot, True)

    def _deliver(self, ticket_id, callback, resolution):
        if callback is None:
            with self._lock:
                business = self._tickets.get(ticket_id) and self._tickets[ticket_id].is_business
            status, ok = ('recorded', True) if business else ('none', False)
        else:
            try:
                callback(resolution)
                status, ok = 'sent', True
            except Exception as exc:
                status, ok = 'failed: ' + model.clean_line(str(exc) or type(exc).__name__, 200), False
        with self._lock:
            ticket = self._tickets.get(ticket_id)
            if ticket is not None:
                ticket.delivery = status
        return ok

    # -- expiry ---------------------------------------------------------
    def _expire_locked(self, ticket, now):
        ticket.state = model.EXPIRED
        ticket.state_reason = model.REASON_EXPIRED
        decision = model.DENY if model.DENY in ticket.options else (
            model.DENY_AND_STOP if model.DENY_AND_STOP in ticket.options else model.DENY)
        if ticket.is_business:
            decision = model.REJECT
        ticket.decision = decision
        ticket.message = model.REASON_EXPIRED
        ticket.decided_by = {'via': model.VIA_SYSTEM, 'device_id': None, 'at': now, 'principal': 'system'}
        ticket.updated_at = now
        callback = self._callbacks.pop(ticket.id, None)
        self._changed.notify_all()
        return (ticket.id, callback, Resolution(ticket.id, decision, model.REASON_EXPIRED, CAUSE_EXPIRED,
                                                dict(ticket.decided_by), ticket.to_dict(include_host_ref=True)))

    def sweep(self, now=None):
        """Expire every pending ticket past `expires_at`, answering its host with a deny."""
        now = self.clock() if now is None else now
        with self._lock:
            due = [t for t in self._tickets.values()
                   if t.pending and t.expires_at is not None and now >= t.expires_at]
            work = [self._expire_locked(t, now) for t in due]
        if not work:
            return []
        for item in work:
            self._deliver(*item)
        with self._lock:
            events = [self._event(EVENT_UPDATED, self._tickets[i]) for i, _, _ in work if i in self._tickets]
        self._persist()
        self._emit(events)
        return [i for i, _, _ in work]

    def start_sweeper(self, interval=5.0):
        if self._sweeper is not None:
            return self._sweeper

        def loop():
            while not self._closing.wait(interval):
                try:
                    self.sweep()
                except Exception:
                    pass
        self._sweeper = threading.Thread(target=loop, daemon=True, name='approval-sweeper')
        self._sweeper.start()
        return self._sweeper

    def close(self):
        self._closing.set()

    # -- withdrawal and cancellation ------------------------------------
    def _close(self, ticket_ids, state, reason):
        now = self.clock()
        events = []
        with self._lock:
            for ticket_id in ticket_ids:
                ticket = self._tickets.get(ticket_id)
                if ticket is None or not ticket.pending:
                    continue
                ticket.state = state
                ticket.state_reason = model.clean_line(reason, model.LIMITS['reason'])
                ticket.updated_at = now
                ticket.delivery = 'none'
                self._callbacks.pop(ticket_id, None)
                events.append(self._event(EVENT_UPDATED, ticket))
            if events:
                self._changed.notify_all()
        if events:
            self._persist()
            self._emit(events)
        return [e['ticket']['id'] for e in events]

    def supersede(self, ticket_id, reason=model.REASON_WITHDRAWN):
        """The host withdrew the request before the board answered. True if the ticket was pending."""
        return bool(self._close([ticket_id], model.SUPERSEDED, reason))

    def cancel(self, ticket_id, reason):
        """The board gave up on the ticket without answering (e.g. the host process died)."""
        return bool(self._close([ticket_id], model.CANCELLED, reason))

    def close_turn(self, session_id, turn_id=None, *, state=model.SUPERSEDED, reason=model.REASON_TURN_ENDED):
        """Close every pending ticket of a session (optionally one turn) without answering."""
        if state not in (model.SUPERSEDED, model.CANCELLED):
            raise ValueError('state')
        with self._lock:
            ids = [t.id for t in self._tickets.values()
                   if t.pending and not t.is_business and t.session_id == session_id and (turn_id is None or t.turn_id == turn_id)]
        return self._close(ids, state, reason)

    # -- restart recovery -----------------------------------------------
    def recover_after_restart(self):
        """Pending tickets loaded from disk belong to a previous board process: their hosts are gone.
        Non-resumable ones become `cancelled` ("看板重启，请重新发起"); resumable ones stay pending
        without a callback until `reattach`. Returns the cancelled ids."""
        with self._lock:
            ids = [t.id for t in self._tickets.values() if t.pending and t.id not in self._callbacks
                   and getattr(t, '_loaded', False) and not t.resumable]
        return self._close(ids, model.CANCELLED, model.REASON_RESTART)

    # -- persistence ----------------------------------------------------
    def _load(self):
        if self.path is None:
            return
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
        try:
            fd = os.open(str(self.path), flags)
        except FileNotFoundError:
            return
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                self.load_error = 'refusing symlinked approvals store'
                return
            self.load_error = str(exc)[:300]
            return
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                self.load_error = 'refusing unsafe approvals store file'
                return
            if info.st_size > 16 * 1024 * 1024:
                raise ValueError('approvals store too large')
            with os.fdopen(fd, 'r', encoding='utf-8') as handle:
                fd = -1
                data = json.load(handle)
            records = data.get('tickets') if isinstance(data, dict) else None
            if not isinstance(records, list):
                raise ValueError('no ticket list')
        except (OSError, ValueError) as exc:
            if fd >= 0:
                os.close(fd)
                fd = -1
            self.load_error = str(exc)[:300]
            try:
                linfo = os.lstat(str(self.path))
                if stat.S_ISREG(linfo.st_mode) and not stat.S_ISLNK(linfo.st_mode):
                    self.path.replace(self.path.with_name(self.path.name + '.corrupt-%d' % int(time.time())))
            except OSError:
                pass
            return
        finally:
            if fd >= 0:
                os.close(fd)
        for record in records:
            ticket = self._ticket_from_meta(record)
            if ticket is not None:
                self._tickets[ticket.id] = ticket

    @staticmethod
    def _ticket_from_meta(record):
        if not isinstance(record, dict) or not isinstance(record.get('id'), str) or not record.get('session_id'):
            return None
        try:
            ticket = model.Ticket(
                session_id=record['session_id'], turn_id=record.get('turn_id'), endpoint=record.get('endpoint'),
                channel=record.get('channel'), kind=record.get('kind'), tool=record.get('tool'),
                title=record.get('title'), summary=record.get('summary'), risk=record.get('risk'),
                options=record.get('options') or (), resumable=record.get('resumable'),
                created_at=float(record.get('created_at') or 0), ticket_id=model.clean_line(record['id'], 128),
                expires_at=record.get('expires_at'), metadata=record.get('metadata'),
            )
        except (TypeError, ValueError):
            return None
        ticket.state = record.get('state') if record.get('state') in model.STATES else model.CANCELLED
        ticket.state_reason = model.clean_line(record.get('state_reason'), model.LIMITS['reason'])
        decisions = model.option_ids(ticket.options) if ticket.is_business else model.DECISIONS
        ticket.decision = record.get('decision') if record.get('decision') in decisions else None
        ticket.message = model.clean_text(record.get('message'), model.LIMITS['message'])
        ticket.decided_by = record.get('decided_by') if isinstance(record.get('decided_by'), dict) else None
        ticket.updated_at = float(record.get('updated_at') or ticket.created_at)
        ticket.delivery = record.get('delivery') if isinstance(record.get('delivery'), str) else None
        ticket._loaded = True
        return ticket

    def _prune_locked(self, now):
        finished = sorted((t for t in self._tickets.values() if not t.pending),
                          key=lambda t: (t.updated_at, t.id), reverse=True)
        for index, ticket in enumerate(finished):
            if index >= self.max_records or now - ticket.updated_at > self.retention_seconds:
                del self._tickets[ticket.id]

    def _persist(self):
        with self._io_lock:
            with self._lock:
                self._prune_locked(self.clock())
                if self.path is None:
                    return
                records = [t.meta() for t in sorted(self._tickets.values(), key=lambda t: (t.created_at, t.id))]
            payload = json.dumps({'version': FORMAT_VERSION, 'saved_at': self.clock(), 'tickets': records},
                                 ensure_ascii=False, indent=1)
            try:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                try:
                    existing = os.lstat(str(self.path))
                    if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode) or existing.st_uid != os.getuid():
                        raise PermissionError('refusing unsafe approvals store target')
                except FileNotFoundError:
                    pass
                tmp = self.path.with_name('.%s.%d.%s.tmp' % (self.path.name, os.getpid(), secrets.token_hex(6)))
                flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, 'O_NOFOLLOW', 0)
                    | getattr(os, 'O_CLOEXEC', 0)
                )
                fd = os.open(str(tmp), flags, 0o600)
                try:
                    os.fchmod(fd, 0o600)
                    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                        fd = -1
                        handle.write(payload)
                        handle.flush()
                        os.fsync(handle.fileno())
                except BaseException:
                    if fd >= 0:
                        os.close(fd)
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
                    raise
                os.replace(str(tmp), str(self.path))
                self.persist_error = None
            except OSError as exc:
                self.persist_error = str(exc)[:300]
