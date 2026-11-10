"""Queue to a known TRAE conversation; never start an independent executor."""
import secrets
import session_hosts

_CALLBACKS = {}


class TraeNativeBridge:
    def __init__(self, task_id, prompt, on_change, rollout_path=None, log_path=None,
                 model=None, effort=None, allow_fallback=False, request_id=None):
        if model or effort:
            raise ValueError('TRAE 执行沿用原对话模型和思考深度，请在 TRAE 中调整')
        self.task_id, self.prompt, self.on_change = task_id, prompt, on_change
        self.request_id = request_id or secrets.token_urlsafe(18)

    def run(self):
        session_hosts.enqueue(self.task_id,self.request_id,self.prompt)
        _CALLBACKS[self.request_id] = (self.task_id,self.on_change)
        self.on_change(self.task_id,status='waiting_session',
                       notice='已登记原会话请求；原生通道就绪且目标空闲后自动投递，离线时等待原会话 Hook。')

    start = run


def notify(request, status):
    callback = _CALLBACKS.get(request['request_id'])
    if callback:
        sid, change = callback
        change(sid,status=status,turn_id=request['turn_id'])
        if status == 'completed':
            _CALLBACKS.pop(request['request_id'],None)
