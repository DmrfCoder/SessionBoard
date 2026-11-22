"""HTTP handler for TRAE's IDE bridge hooks."""



class TraeHandlers:
    """TRAE: the hook events its IDE bridge reports."""

    def handle_trae_hook(self):
        try:
            import trae_hook_dispatch
            (event, output) = trae_hook_dispatch.dispatch(self.read_plugin_json())
            if event['hook_event_name'] in {'UserPromptSubmit', 'Stop', 'PreToolUse'}:
                if event['hook_event_name'] != 'Stop' or not trae_hook_dispatch.blocked(output):
                    self.record_plugin_activity(event)
            self.send_json(200, {'output': output, 'session_id': event['session_id']})
        except PermissionError:
            self.send_error(403)
        except (ValueError, TypeError, KeyError) as exc:
            self.send_json(400, {'error': str(exc)[:500]})
        except Exception as exc:
            self.send_json(503, {'error': str(exc)[:500]})
