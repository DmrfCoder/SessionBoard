"""Local authenticated entry point for Todo reconciliation."""

import json

_MAX_BODY_BYTES = 16 * 1024


class TodoSinkHandlers:
    def handle_todo_sink_reconcile(self):
        principal = self.current_principal()
        if not principal.authenticated:
            return self.send_json(401, {'error': 'authentication_required'})
        if principal.kind not in ('local_tool', 'browser') or not self.valid_write_origin():
            return self.send_json(403, {'error': 'forbidden'})

        try:
            lengths = self.headers.get_all('Content-Length', [])
            if (len(lengths) > 1 or self.headers.get('Transfer-Encoding')
                    or (lengths and (not lengths[0].isascii() or not lengths[0].isdigit()))):
                raise ValueError
            length = int(lengths[0]) if lengths else 0
            if not 0 <= length <= _MAX_BODY_BYTES:
                raise ValueError
            body = {}
            if length:
                content_type = self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
                if content_type != 'application/json':
                    raise ValueError
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError
                body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError
            days = body.get('days', 14)
            flush = body.get('flush', True)
            dry_run = body.get('dry_run', False)
            if type(days) is not int or not 1 <= days <= 90 or type(flush) is not bool or type(dry_run) is not bool:
                raise ValueError
        except (ValueError, OSError, RecursionError):
            return self.send_json(400, {'error': 'invalid_reconcile_request'})

        try:
            report = self.server.todo_sink_service().reconcile_recent_sessions(
                days=days, flush=flush, dry_run=dry_run,
            )
        except Exception:
            return self.send_json(503, {'error': 'reconcile_unavailable'})
        return self.send_json(200, {'ok': True, 'data': report})
