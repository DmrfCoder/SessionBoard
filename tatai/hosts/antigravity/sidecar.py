"""The job queue the Antigravity desktop sidecar (session-board-antigravity/app_bridge) long-polls."""
import secrets
import threading
import time

from antigravity_app_sidecar import is_unsupported_send_model_error

SIDECAR_POLL_WAIT = 12.0
SIDECAR_CONNECTED_TTL = 30.0


class AntigravitySidecarQueue:
    """Thread-safe long-poll job queue and heartbeat tracker for Antigravity Sidecar."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.active_polls = 0
        self.last_poll_at = 0.0
        self.has_agentapi = False
        self.last_worker = None
        self._supports_send_model = False
        self._hub_port = None
        self._unsupported_send_model_workers = set()
        self._unsupported_send_model_order = []
        self.jobs = {}
        self.pending_order = []
        self.done_events = {}
        self.results = {}
        self.launch_requests = {}

    def _is_connected_locked(self, now):
        return self.active_polls > 0 or (self.last_poll_at > 0 and (now - self.last_poll_at) < SIDECAR_CONNECTED_TTL)

    def is_connected(self, now=None):
        ts = time.time() if now is None else float(now)
        with self.lock:
            return self._is_connected_locked(ts)

    def supports_send_model(self, now=None):
        ts = time.time() if now is None else float(now)
        with self.lock:
            return bool(self._is_connected_locked(ts) and self.has_agentapi and self._supports_send_model)

    def sidecar_hub_port(self, now=None):
        ts = time.time() if now is None else float(now)
        with self.lock:
            return self._hub_port if self._is_connected_locked(ts) else None

    def _mark_send_model_unsupported_locked(self, worker_id):
        self._supports_send_model = False
        if worker_id is not None and worker_id not in self._unsupported_send_model_workers:
            self._unsupported_send_model_workers.add(worker_id)
            self._unsupported_send_model_order.append(worker_id)
            if len(self._unsupported_send_model_order) > 64:
                self._unsupported_send_model_workers.discard(self._unsupported_send_model_order.pop(0))

    def mark_send_model_unsupported(self, worker_id=None):
        with self.lock:
            if worker_id is None:
                worker_id = (self.last_worker or {}).get('worker_id')
            self._mark_send_model_unsupported_locked(worker_id)

    def _claim_next_locked(self, worker_id):
        while self.pending_order:
            job_id = self.pending_order.pop(0)
            job = self.jobs.get(job_id)
            if job is None or job.get('claimed_at') is not None:
                continue
            job['claimed_at'] = time.time()
            job['worker_id'] = worker_id
            claimed = {
                'job_id': job['job_id'],
                'kind': job['kind'],
                'native_session_id': job.get('native_session_id'),
                'prompt': job.get('prompt') or '',
            }
            if job.get('model'):
                claimed['model'] = job['model']
            if job.get('launch_id'):
                claimed['launch_id'] = job['launch_id']
            if job.get('exclude_ids'):
                claimed['exclude_ids'] = list(job['exclude_ids'])
            return claimed
        return None

    def poll(self, *, worker_id=None, pid=None, has_agentapi=True, supports_send_model=False, hub_port=None, wait_seconds=SIDECAR_POLL_WAIT, on_connect=None):
        with self.cond:
            now = time.time()
            was_connected = self._is_connected_locked(now)
            self.active_polls += 1
            self.last_poll_at = now
            self.has_agentapi = bool(has_agentapi)
            self._supports_send_model = bool(supports_send_model) and worker_id not in self._unsupported_send_model_workers
            self._hub_port = hub_port if type(hub_port) is int and 1 <= hub_port <= 65535 else None
            self.last_worker = {'worker_id': worker_id, 'pid': pid, 'has_agentapi': bool(has_agentapi)}
        if not was_connected and on_connect:
            on_connect()
        try:
            deadline = time.monotonic() + max(0.0, float(wait_seconds))
            with self.cond:
                while True:
                    job = self._claim_next_locked(worker_id)
                    if job is not None:
                        return job
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    self.cond.wait(timeout=remaining)
        finally:
            with self.cond:
                self.active_polls = max(0, self.active_polls - 1)
                self.last_poll_at = time.time()

    def enqueue(self, kind, *, job_id=None, session_id=None, native_session_id=None, prompt='',
                model=None, title=None, request_id=None, launch_id=None, launch_req_id=None, exclude_ids=None, now=None):
        jid = job_id or ('sc_' + secrets.token_hex(8))
        ts = time.time() if now is None else float(now)
        job = {
            'job_id': jid,
            'kind': kind,
            'session_id': session_id,
            'native_session_id': native_session_id,
            'prompt': prompt,
            'model': model,
            **({'title': title} if isinstance(title, str) and title.strip() else {}),
            'request_id': request_id,
            'launch_id': launch_id,
            'launch_req_id': launch_req_id,
            'exclude_ids': list(exclude_ids) if exclude_ids else [],
            'created_at': ts,
            'claimed_at': None,
            'completed_at': None,
            'worker_id': None,
        }
        with self.cond:
            self.jobs[jid] = job
            self.pending_order.append(jid)
            self.done_events[jid] = threading.Event()
            self.cond.notify()
        return dict(job)

    def complete(self, job_id, result, *, notify=True):
        with self.cond:
            job = self.jobs.pop(job_id, None)
            if job_id in self.pending_order:
                self.pending_order = [item for item in self.pending_order if item != job_id]
            if job is None:
                return None
            if (job['kind'] == 'send_message' and job.get('model') and not result.get('ok')
                    and (result.get('unsupported_send_model') or is_unsupported_send_model_error(
                        result.get('stdout'), result.get('stderr')))):
                self._mark_send_model_unsupported_locked(job.get('worker_id'))
                result['unsupported_send_model'] = True
            job['completed_at'] = time.time()
            self.results[job_id] = dict(result)
            if notify:
                event = self.done_events.get(job_id)
                if event is not None:
                    event.set()
            if len(self.results) > 200:
                for old_id in list(self.results.keys())[:-100]:
                    self.results.pop(old_id, None)
                    self.done_events.pop(old_id, None)
            return dict(job)

    def notify_done(self, job_id):
        with self.cond:
            event = self.done_events.get(job_id)
            if event is not None:
                event.set()

    def cancel_unclaimed(self, job_id):
        if not job_id:
            return False
        with self.cond:
            job = self.jobs.get(job_id)
            if job is None or job.get('claimed_at') is not None:
                return False
            self.jobs.pop(job_id, None)
            self.pending_order = [item for item in self.pending_order if item != job_id]
            self.done_events.pop(job_id, None)
            return True

    def is_job_claimed_or_done(self, job_id):
        if not job_id:
            return True
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return True
            return job.get('claimed_at') is not None

    def wait_result(self, job_id, timeout):
        with self.lock:
            event = self.done_events.get(job_id)
        if event is None:
            with self.lock:
                res = self.results.get(job_id)
                return (res is not None, res, True)
        done = event.wait(timeout=max(0.0, float(timeout)))
        with self.lock:
            res = self.results.get(job_id)
            job = self.jobs.get(job_id)
            claimed = (res is not None) or (job is None) or (job.get('claimed_at') is not None)
        return (done and res is not None, res, claimed)

    def expire_unclaimed_send_jobs(self, max_age, now=None):
        ts = time.time() if now is None else float(now)
        expired = []
        with self.cond:
            kept = []
            for jid in self.pending_order:
                job = self.jobs.get(jid)
                if job is None:
                    continue
                if job.get('kind') == 'send_message' and job.get('claimed_at') is None and (ts - job['created_at']) >= max_age:
                    self.jobs.pop(jid, None)
                    self.done_events.pop(jid, None)
                    expired.append(dict(job))
                else:
                    kept.append(jid)
            self.pending_order = kept
        return expired

    def register_launch_request(self, launch_req_id, launch_id):
        if not launch_req_id or not launch_id:
            return
        with self.lock:
            self.launch_requests[launch_req_id] = (launch_id, time.time())
            if len(self.launch_requests) > 200:
                cutoff = time.time() - 3600
                self.launch_requests = {k: v for k, v in self.launch_requests.items() if v[1] >= cutoff}

    def lookup_launch_request(self, launch_req_id):
        if not launch_req_id:
            return None
        with self.lock:
            entry = self.launch_requests.get(launch_req_id)
            return entry[0] if entry else None

    def remove_launch_request(self, launch_req_id):
        if not launch_req_id:
            return
        with self.lock:
            self.launch_requests.pop(launch_req_id, None)
