"""Queue an original-session technical probe, or read its actual Hook evidence."""
import argparse
import json
from pathlib import Path
import secrets

import session_hosts
import trae_native_transport


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--session-id', required=True)
    parser.add_argument('action', choices=['health','queue','status'])
    parser.add_argument('--request-id')
    parser.add_argument('--replace-request-id',help='Replace only an unsent technical probe in this conversation')
    parser.add_argument('--report-dir',type=Path)
    args = parser.parse_args()
    if args.replace_request_id and args.action != 'queue':
        parser.error('--replace-request-id 仅用于 queue')
    if session_hosts.owner(args.session_id)['provider'] != 'trae':
        raise ValueError('验收目标必须是已登记的 TRAE 原会话')
    if args.action == 'health':
        value = trae_native_transport.health()
    elif args.action == 'queue':
        request_id = 'trae-probe-'+secrets.token_hex(8)
        expected = 'TRAE_NATIVE_PROBE_OK_'+secrets.token_hex(8)
        prompt = ('这是用户已授权的原会话消息投递通道技术验收，继续当前通道实现的验收。'
                  '不推进业务需求，也不改业务文档。请实际调用本轮 Hook 提供的'
                  '“工作流状态”只读命令，参数必须是 --session-id '+args.session_id+' status。'
                  '使用本轮 Hook 中的运行时路径；安装或重载前的旧路径不能替代当前入口。'
                  '该命令成功后，仅以指定验收字符串作为最终回复，以便校验 Hook；'
                  '如果命令失败，请说明失败原因，不要回复验收字符串。\n验收字符串：'+expected)
        report_dir = args.report_dir.resolve() if args.report_dir else None
        workspace = Path(session_hosts.owner(args.session_id)['cwd']).resolve()
        if report_dir and workspace not in report_dir.parents:
            raise ValueError('技术验收产物必须位于目标工作区')
        value = session_hosts.enqueue_probe(args.session_id, request_id, prompt, expected,
                                            str(report_dir) if report_dir else None,
                                            replace_request_id=args.replace_request_id)
        value = {'request_id':request_id, 'state':value['state'], 'wait_for_current_turn_stop':True}
    else:
        row = session_hosts.request(args.request_id)
        probe = session_hosts.is_probe(args.request_id)
        if not row or not probe or row['session_id'] != args.session_id:
            raise ValueError('验收请求与目标原会话不一致')
        value = {'request_id':row['request_id'], 'state':row['state'], 'turn_id':row['turn_id'],
                 'native_error':row['native_error'],
                 'hook_evidence':probe}
        target = session_hosts.owner(args.session_id)
        try:
            value['relay'] = trae_native_transport.rpc(target['cwd'],
                {'method':'receipt','requestId':row['request_id'],'nativeSessionId':target['native_session_id'],
                 'nonce':row['native_nonce'],'prompt':session_hosts.native_prompt(row)})
        except Exception as exc:
            value['relay_error'] = str(exc)
    print(json.dumps(value, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
