"""Control the existing App owner; never take over its app-server writer."""
from app_questions import AppIPC, QuestionError


class StaleTurnError(RuntimeError):
    pass


def interrupt_app_turn(session_id, turn_id, client_factory=AppIPC):
    if not isinstance(turn_id, str) or not turn_id.strip():
        raise StaleTurnError('页面缺少运行轮次，请刷新后重试')
    with client_factory() as client:
        # The App atomically validates expectedTurnId itself. Do not download a
        # potentially huge full-history snapshot just to perform a scoped stop.
        client.discover_owner(session_id)
        try:
            reply = client.request('thread-follower-interrupt-turn', {
                'conversationId': session_id, 'mode': 'user-stop', 'expectedTurnId': turn_id,
            }, version=4)
        except (QuestionError, OSError, ValueError) as exc:
            # A timeout may follow a successful interrupt. Do not issue another
            # request or fall back to an unscoped stop that could hit a new turn.
            raise QuestionError('中断回执未确认，请刷新查看任务状态；' + str(exc)[:250]) from exc
        result = reply.get('result') or {}
        if result.get('ok') is not True:
            raise QuestionError('Codex App 未确认中断，请刷新查看任务状态')
        if result.get('interruptedTurnId') != turn_id:
            raise StaleTurnError('目标轮次已变化或已结束，App 未中断其他轮次；请刷新看板')
        return {'ok': True, 'status': 'interrupted', 'turn_id': turn_id, 'notice': '本轮任务已中断'}
