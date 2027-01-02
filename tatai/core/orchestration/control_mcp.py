"""Host-neutral, fail-closed orchestration MCP control plane (stdlib only)."""
import copy
import json
import os
import posixpath


def _string(enum=None):
    schema = {'type': 'string', 'minLength': 1}
    if enum:
        schema['enum'] = enum.split('|')
    return schema


def _array(items=None, minimum=0):
    return {'type': 'array', 'items': items or _string(), 'minItems': minimum}


def _object(properties, required):
    return {'type': 'object', 'properties': properties,
            'required': required.split(), 'additionalProperties': False}


TASK_SCHEMA = _object({
    'task_kind': _string('research|plan|code|ops|review'),
    'side_effect_class': _string('read_only_idempotent|local_isolated_write|external_side_effect'),
    'brief': _string(), 'id': _string(), 'depends_on': _array(),
    'scope_paths': _array(), 'verify_commands': _array(), 'verify_mode': _string(), 'risk_level': _string(),
    'idempotency_key': _string(), 'target_role': _string(),
    'session_mode': _string('auto|fresh|continue'),
    'effort': _string('low|medium|high'), 'effort_reason': _string(),
    'level': _string(), 'fallback_cli': {'type': 'boolean'},
    'escalate': {
        'type': 'boolean',
        'description': 'Upward escalation to the senior coordinator to take over planning and coordination. Mutually exclusive with handoff_steward.',
    },
    'handoff_steward': {
        'type': 'boolean',
        'description': 'Downward execution steward handoff to a lower/peer writable role after locking file_boundaries via tower_publish_spec. Mutually exclusive with escalate; never use for upward escalation or plan/research/review tasks.',
    },
    'confirm_design': {'type': 'boolean'}, 'escalation_reason': _string(),
}, 'task_kind side_effect_class brief')


def _tool(name, description, schema):
    return {'name': name, 'description': description, 'inputSchema': schema}


VERIFICATION_SCHEMA = _object({'command': _string(), 'exit_code': {'type': 'integer'},
                              'passed_count': {'type': 'integer', 'minimum': 0},
                              'failed_count': {'type': 'integer', 'minimum': 0}}, '')


ORCHESTRATION_TOOLS = [
    _tool('tower_dispatch_tasks', 'Submit a task DAG; returns a handle without waiting for workers.',
          _object({'tasks': _array(TASK_SCHEMA, 1)}, 'tasks')),
    _tool('tower_submit_result', 'Submit a structured worker result.', _object({
        'status': _string('ok|failed|blocked|waiting'), 'summary': _string(),
        'verification': VERIFICATION_SCHEMA,
        'verifications': _array(VERIFICATION_SCHEMA, 1),
        'evidence_refs': _array(), 'progress': _string(),
        'return_to_coordinator': {'type': 'boolean'},
        'verdict': dict(_string('PASS|REVISE'), description='Review tasks only; required for successful review completion.'),
    }, 'status summary')),
    _tool('tower_wait_or_confirm', 'Register a watch, probe or design confirmation without waiting.',
          _object({'kind': _string('async_watch|probe|design_confirm'), 'summary': _string(),
                   'watch_id': _string(), 'probe_command': _string(), 'options': _array(),
                   'interval': {'type': 'integer', 'minimum': 5},
                   'timeout': {'type': 'integer', 'minimum': 10},
                   'cmd_timeout': {'type': 'integer', 'minimum': 5},
                   'expect': _string('exit0|nonempty|change'),
                   'baseline': {'type': 'string'}, 'label': _string()},
                  'kind summary')),
    _tool('tower_cancel_or_replan', 'Cancel or replan selected nodes.',
          _object({'node_ids': _array(minimum=1), 'reason': _string()}, 'node_ids reason')),
    _tool('tower_publish_spec', 'Publish the structured implementation contract.', _object({
        'essence': _string(), 'invariants': _array(), 'root_cause_or_exception': _string(),
        'file_boundaries': _array(), 'verify_commands': _array(),
        'return_to_coordinator': {'type': 'boolean'}, 'remaining_waves': _array(),
    }, 'essence invariants root_cause_or_exception file_boundaries verify_commands')),
    _tool('tower_read_context', 'Read session-scoped blackboard, published spec, handoff pack, or node receipt on demand.',
          _object({
              'kind': _string('handoff|blackboard|node_receipt|handoff_list|spec'),
              'handoff_id': _string(), 'node_id': _string(), 'run_id': _string(),
              'limit': {'type': 'integer', 'minimum': 1},
          }, 'kind')),
    _tool('tower_update_blackboard', 'Update selected keys of the session-scoped structured blackboard.',
          _object({
              'goals': _array(), 'constraints': _array(), 'contracts': _array(),
              'excluded_paths': _array(), 'open_risks': _array(), 'decisions': _array(),
          }, '')),
]

_WORKER_ONLY_TOOLS = frozenset({'tower_submit_result'})
_SHARED_TOOLS = frozenset({'tower_read_context'})


def tools_for_context(*, is_team_session, is_coordinator, allow_submit_result=False):
    if not is_team_session:
        return []
    if is_coordinator:
        selected = [tool for tool in ORCHESTRATION_TOOLS
                    if (tool['name'] not in _WORKER_ONLY_TOOLS or allow_submit_result)
                    and not (allow_submit_result and tool['name'] == 'tower_publish_spec')]
    else:
        selected = [tool for tool in ORCHESTRATION_TOOLS
                    if tool['name'] in _WORKER_ONLY_TOOLS or tool['name'] in _SHARED_TOOLS]
    return copy.deepcopy(selected)


def _validate(schema, value, path, errors):
    kind = schema['type']
    valid = {'object': isinstance(value, dict), 'array': isinstance(value, list),
             'string': isinstance(value, str), 'boolean': isinstance(value, bool),
             'integer': isinstance(value, int) and not isinstance(value, bool)}[kind]
    if not valid:
        errors.append({'path': path, 'message': 'Expected ' + kind})
        return
    if 'enum' in schema and value not in schema['enum']:
        errors.append({'path': path, 'message': 'Allowed values: ' + ', '.join(schema['enum'])})
    if kind == 'string' and len(value.strip()) < schema.get('minLength', 0):
        errors.append({'path': path, 'message': 'Must be non-empty'})
    if kind == 'integer' and value < schema.get('minimum', value):
        errors.append({'path': path, 'message': 'Below minimum'})
    if kind == 'array':
        if len(value) < schema.get('minItems', 0):
            errors.append({'path': path, 'message': 'Array must contain required items'})
        for index, item in enumerate(value):
            _validate(schema['items'], item, '%s[%s]' % (path, index), errors)
    if kind == 'object':
        properties = schema['properties']
        for key in schema['required']:
            if key not in value:
                errors.append({'path': path + '.' + key, 'message': 'Required property'})
        for key, item in value.items():
            if key not in properties:
                errors.append({'path': path + '.' + str(key), 'message': 'Unknown property'})
            else:
                _validate(properties[key], item, path + '.' + key, errors)


def _dispatch_errors(tasks):
    errors, scopes, ids = [], [], set()
    parallel = sum(task['task_kind'] == 'code' for task in tasks) >= 2
    for index, task in enumerate(tasks):
        prefix = 'arguments.tasks[%s]' % index
        tkind, seff = task['task_kind'], task['side_effect_class']
        if task.get('escalate') is True and task.get('handoff_steward') is True:
            errors.append({'path': prefix + '.handoff_steward',
                           'message': 'escalate (upward) and handoff_steward (downward) are mutually exclusive'})
        if task.get('escalate') is True and (len(tasks) != 1 or task.get('depends_on')):
            errors.append({'path': prefix + '.escalate',
                           'message': 'Escalation requires a single task without dependencies'})
        if task.get('handoff_steward') is True:
            if len(tasks) != 1 or task.get('depends_on'):
                errors.append({'path': prefix + '.handoff_steward',
                               'message': 'Steward handoff requires a single task without dependencies'})
            if tkind in ('research', 'review', 'plan') or seff == 'read_only_idempotent':
                errors.append({'path': prefix + '.handoff_steward',
                               'message': 'Steward handoff requires a writable execution task (code/ops), not a read-only or plan task; use escalate=true for upward escalation'})
        if tkind in ('research', 'review') and seff != 'read_only_idempotent':
            errors.append({'path': prefix + '.side_effect_class',
                           'message': 'Read-only %s tasks must use read_only_idempotent' % tkind})
        elif tkind == 'plan' and seff == 'external_side_effect':
            errors.append({'path': prefix + '.side_effect_class',
                           'message': 'Plan tasks cannot declare external_side_effect'})
        if seff == 'external_side_effect' and not task.get('idempotency_key'):
            errors.append({'path': prefix + '.idempotency_key', 'message': 'External effects require an idempotency key'})
        if task.get('id') in ids:
            errors.append({'path': prefix + '.id', 'message': 'Duplicate task ID'})
        if task.get('id'):
            ids.add(task['id'])
        if not parallel or task['task_kind'] != 'code':
            continue
        if not task.get('scope_paths'):
            errors.append({'path': prefix + '.scope_paths', 'message': 'Parallel code tasks require explicit scopes'})
        current = []
        for raw in task.get('scope_paths', []):
            path = posixpath.normpath(raw.replace('\\', '/'))
            if path in ('.', '..') or path.startswith(('/', '../')) or ':' in path or any(c in path for c in '*?[]'):
                errors.append({'path': prefix + '.scope_paths', 'message': 'Scope must be a confined relative path'})
                continue
            for previous, owner in scopes:
                if path == previous or path.startswith(previous + '/') or previous.startswith(path + '/'):
                    errors.append({'path': prefix + '.scope_paths',
                                   'message': 'Scope overlaps task %s: %s' % (owner, previous)})
            current.append((path, index))
        scopes.extend(current)
    return errors


def validate_tool_call(name, arguments, *, is_team_session, is_coordinator, task_kind='', allow_submit_result=False):
    allowed = {tool['name']: tool for tool in tools_for_context(
        is_team_session=is_team_session, is_coordinator=is_coordinator, allow_submit_result=allow_submit_result)}
    if not isinstance(name, str) or name not in allowed:
        return False, {'ok': False, 'error': 'permission_denied', 'validation_errors': [
            {'path': 'name', 'message': 'Tool not available in this authenticated role'}]}
    errors = []
    _validate(allowed[name]['inputSchema'], arguments, 'arguments', errors)
    if not errors and name == 'tower_dispatch_tasks':
        errors.extend(_dispatch_errors(arguments['tasks']))
    elif not errors and name == 'tower_submit_result' and task_kind:
        if task_kind == 'review' and arguments['status'] == 'ok' and 'verdict' not in arguments:
            errors.append({'path': 'arguments.verdict',
                           'message': 'Review completion requires verdict (PASS or REVISE)'})
        elif task_kind != 'review' and 'verdict' in arguments:
            errors.append({'path': 'arguments.verdict',
                           'message': 'Only review tasks may submit a verdict'})
    elif not errors and name == 'tower_wait_or_confirm':
        required = {'probe': 'probe_command', 'async_watch': 'watch_id'}.get(arguments['kind'])
        if required and not str(arguments.get(required) or '').strip():
            errors.append({'path': 'arguments.' + required, 'message': 'Required for this wait kind'})
    elif not errors and name == 'tower_read_context':
        kind = arguments['kind']
        if kind == 'handoff' and not arguments.get('handoff_id'):
            errors.append({'path': 'arguments.handoff_id', 'message': 'Handoff lookup requires handoff_id'})
        elif kind == 'node_receipt' and not (arguments.get('node_id') or arguments.get('run_id')):
            errors.append({'path': 'arguments.node_id', 'message': 'Node receipt lookup requires node_id or run_id'})
    elif not errors and name == 'tower_update_blackboard':
        if not arguments:
            errors.append({'path': 'arguments', 'message': 'At least one blackboard key is required'})
    if errors:
        return False, {'ok': False, 'error': 'validation_failed', 'validation_errors': errors}
    return True, {'ok': True}


class OrchestrationMCPServer:
    """Transport invoker accepts (tool_name, arguments); HTTP backend owns token authority.

    Optional tools_provider must query that authority and may only narrow local exposure.
    No worker execution or polling is performed in this stdio process.
    """
    def __init__(self, transport_invoker, *, step_token=None, is_team_session=None,
                 is_coordinator=False, tools_provider=None, allow_submit_result=False):
        self.transport_invoker = transport_invoker
        self.step_token = (os.environ.get('TOWER_TEAM_STEP_TOKEN', '')
                           if step_token is None else step_token)
        self.is_team_session = bool(self.step_token) and is_team_session is not False
        self.is_coordinator = bool(is_coordinator)
        self.allow_submit_result = bool(allow_submit_result)
        self.tools_provider = tools_provider

    def _tools(self):
        local = tools_for_context(is_team_session=self.is_team_session,
                                  is_coordinator=self.is_coordinator, allow_submit_result=self.allow_submit_result)
        if not local or self.tools_provider is None:
            return local
        remote = self.tools_provider()
        if isinstance(remote, dict):
            remote = remote.get('tools', [])
        names = {item['name'] for item in remote if isinstance(item, dict) and 'name' in item}
        return [tool for tool in local if tool['name'] in names]

    @staticmethod
    def _error(request_id, code, message):
        return {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': message}}

    def handle(self, request):
        if not isinstance(request, dict) or request.get('jsonrpc') != '2.0' or not isinstance(request.get('method'), str):
            return self._error(None, -32600, 'Invalid JSON-RPC request')
        request_id, method = request.get('id'), request['method']
        if 'id' not in request:
            return None
        params = request.get('params', {})
        if not isinstance(params, dict):
            return self._error(request_id, -32602, 'Params must be an object')
        if method == 'initialize':
            result = {'protocolVersion': params.get('protocolVersion', '2024-11-05'),
                      'capabilities': {'tools': {'listChanged': False}},
                      'serverInfo': {'name': 'tower-orchestration', 'version': '1.0.0'}}
        elif method == 'ping':
            result = {}
        elif method in ('tools/list', 'tools/call'):
            try:
                available = self._tools()
                if method == 'tools/list':
                    result = {'tools': available}
                else:
                    name, arguments = params.get('name'), params.get('arguments', {})
                    valid, payload = validate_tool_call(name, arguments,
                        is_team_session=self.is_team_session, is_coordinator=self.is_coordinator, allow_submit_result=self.allow_submit_result)
                    if valid and name not in {tool['name'] for tool in available}:
                        valid, payload = False, {'ok': False, 'error': 'permission_denied'}
                    if valid:
                        payload = self.transport_invoker(name, arguments)
                    result = {'content': [{'type': 'text', 'text': json.dumps(payload, ensure_ascii=False)}],
                              'isError': not valid or (isinstance(payload, dict) and payload.get('ok') is False)}
            except Exception:
                # Never expose credentials or backend exception strings on the model channel.
                if method == 'tools/list':
                    return self._error(request_id, -32001, 'transport_unavailable')
                else:
                    result = {'content': [{'type': 'text', 'text': '{"ok":false,"error":"transport_unavailable"}'}],
                              'isError': True}
        else:
            return self._error(request_id, -32601, 'Method not found')
        return {'jsonrpc': '2.0', 'id': request_id, 'result': result}

    def serve(self, input_stream=None, output_stream=None):
        import sys
        source = input_stream or sys.stdin.buffer
        sink = output_stream or sys.stdout.buffer
        while True:
            line = source.readline()
            if not line:
                return
            if not line.strip():
                continue
            framed = line.lower().startswith(b'content-length:')
            try:
                if framed:
                    length = int(line.split(b':', 1)[1].strip())
                    if not 0 < length <= 4 * 1024 * 1024:
                        raise ValueError('Invalid frame length')
                    while True:
                        header = source.readline()
                        if not header:
                            raise ValueError('Truncated headers')
                        if not header.strip():
                            break
                    body = source.read(length)
                    if len(body) != length:
                        raise ValueError('Truncated body')
                else:
                    body = line
                response = self.handle(json.loads(body))
            except (ValueError, UnicodeError):
                response = self._error(None, -32700, 'Parse error')
            if response is not None:
                encoded = json.dumps(response, ensure_ascii=False).encode('utf-8')
                sink.write((b'Content-Length: %d\r\n\r\n' % len(encoded) + encoded)
                           if framed else encoded + b'\n')
                sink.flush()
