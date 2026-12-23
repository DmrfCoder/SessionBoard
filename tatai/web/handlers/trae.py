"""HTTP handler for TRAE's IDE bridge hooks."""

from tatai.core import hook_bridge


class TraeHandlers:
    """TRAE: the hook events its IDE bridge reports."""

    def handle_trae_hook(self):
        try:
            import trae_hook_dispatch
            raw = self.read_plugin_json()
            if raw.get('hook_event_name') == 'Stop':
                policy = {}

                def stop_policy(event):
                    policy.update(hook_bridge.request_policy(self.server, event))
                    return bool(policy.get('block'))

                event, output = trae_hook_dispatch.dispatch(raw, stop_policy=stop_policy)
            else:
                event, output = trae_hook_dispatch.dispatch(raw)
                if event['hook_event_name'] == 'UserPromptSubmit':
                    output = trae_hook_dispatch.append_prompt_context(self.server, event, output)
                policy = hook_bridge.request_policy(self.server, event)
            output = hook_bridge.merge_output(event, output, policy)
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
