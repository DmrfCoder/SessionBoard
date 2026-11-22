#!/usr/bin/env python3
"""飞书直连通道的手动验证脚本：用你自己的企业自建应用跑一遍真实链路。测试不会运行它。

它按顺序做这些事：
  1. 用 App ID / App Secret 获取 tenant_access_token。
  2. 建立长连接（需要 websockets，请用 .venv/bin/python 运行）。
  3. 给指定接收者发一张测试审批卡片（假票据，点任何按钮都不会在本机批准或执行任何东西）。
  4. 等待这张卡片上的一次按钮点击：打印收到的内容，用回调响应弹出提示并把卡片原地改成「已处理」形态，然后退出。
  5. 加 --update-api 时，之后再通过「更新已发送的消息卡片」接口改一次卡片（验证 PATCH）。

只发这一张卡片，不写任何文件。凭据只从环境变量读取，不会打印。

运行前（见 docs/design/feishu-channel.md「用户配置步骤」）：
  - 应用已开启机器人能力，开通 im:message:send_as_bot（或 im:message）权限，并已发布版本，
    可用范围包含接收者；接收者是群时，机器人已在群里。
  - 「事件与回调 > 回调配置」的订阅方式选「使用长连接接收回调」，并添加了 card.action.trigger。
    开发者后台只有在有客户端连着的时候才能保存长连接方式：先用 --no-card 运行本脚本，
    在它等待期间去后台保存，再正常运行一次。

用法：
  export TATAI_FEISHU_APP_ID=cli_xxx
  export TATAI_FEISHU_APP_SECRET=...            # 不要写在命令行参数里
  export TATAI_FEISHU_RECEIVE_ID_TYPE=open_id   # open_id | union_id | user_id | email | chat_id
  export TATAI_FEISHU_RECEIVE_ID=ou_xxx
  export TATAI_FEISHU_DOMAIN=feishu             # 可选：feishu（默认）或 lark
  .venv/bin/python tools/feishu_manual_check.py [--wait 300] [--update-api] [--no-card]

  --no-card  只连接并等待，不发卡片（在后台保存长连接方式时用）
"""

import argparse
import logging
import os
from pathlib import Path
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tatai.integrations import ActionReply, Notice  # noqa: E402
from tatai.integrations.feishu import (FeishuChannel, FeishuConfig, FeishuError, Recipient, Secret,  # noqa: E402
                                       websockets_available)


def config_from_env():
    missing = [name for name in ('TATAI_FEISHU_APP_ID', 'TATAI_FEISHU_APP_SECRET', 'TATAI_FEISHU_RECEIVE_ID_TYPE',
                                 'TATAI_FEISHU_RECEIVE_ID') if not os.environ.get(name)]
    if missing:
        raise SystemExit('缺少环境变量：' + '、'.join(missing))
    config = FeishuConfig(app_id=os.environ['TATAI_FEISHU_APP_ID'].strip(),
                          app_secret=Secret(os.environ['TATAI_FEISHU_APP_SECRET'].strip()),
                          recipient=Recipient(os.environ['TATAI_FEISHU_RECEIVE_ID_TYPE'].strip(),
                                              os.environ['TATAI_FEISHU_RECEIVE_ID'].strip()),
                          domain=os.environ.get('TATAI_FEISHU_DOMAIN', 'feishu').strip() or 'feishu')
    return config.validate()


def test_ticket(state='pending', decision=None):
    ticket = {'id': 'manual_check_%d' % int(time.time()), 'endpoint': 'claude_cli', 'kind': 'command',
              'tool': 'Bash', 'title': 'echo tatai-manual-check',
              'summary': '这是塔台飞书通道的手动验证卡片，点任意按钮不会在本机执行任何操作。',
              'detail': {'command': 'echo tatai-manual-check', 'cwd': '/tmp'},
              'options': ['allow_once', 'allow_session', 'deny', 'deny_and_stop'],
              'expires_at': time.time() + 3600, 'state': state}
    if decision:
        ticket['decision'] = decision
        ticket['decided_by'] = {'via': 'feishu', 'at': time.time()}
    return ticket


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--wait', type=int, default=300, help='seconds to wait for a click')
    parser.add_argument('--update-api', action='store_true', help='also update the card via the PATCH API')
    parser.add_argument('--no-card', action='store_true', help='connect and wait without sending a card')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

    config = config_from_env()
    print('配置：', config.public_dict())
    if not websockets_available():
        raise SystemExit('需要 websockets：请用 .venv/bin/python 运行（make venv）')
    channel = FeishuChannel(config)

    print('1) 获取 tenant_access_token …')
    channel.api.tenant_token()
    print('   成功，%.0f 秒后刷新' % channel.api.token_expires_in())

    clicked = threading.Event()
    seen = {}
    ticket = test_ticket()

    def on_action(action):
        print('4) 收到点击：kind=%s ref=%s choice=%s operator=%s chat=%s message=%s event=%s'
              % (action.kind, action.ref_id, action.choice, action.operator, action.conversation,
                 action.delivery and action.delivery.message_id, action.event_id))
        seen['action'] = action
        clicked.set()
        if action.kind != 'approval' or action.ref_id != ticket['id']:
            return ActionReply('这张卡片不是本次验证发出的', 'warning')
        decision = action.choice
        done = test_ticket('approved' if decision.startswith('allow') else 'denied', decision)
        done['id'] = ticket['id']
        return ActionReply('塔台已收到：%s' % decision, 'success', Notice('approval', {'ticket': done}))

    print('2) 建立长连接 …')
    channel.listen(on_action)
    deadline = time.time() + 30
    while channel.longconn.state not in ('connected', 'failed') and time.time() < deadline:
        time.sleep(0.2)
    print('   状态：', channel.longconn.status())
    if channel.longconn.state != 'connected':
        channel.close()
        raise SystemExit('长连接没有建立')

    delivery = None
    if not args.no_card:
        print('3) 发送测试审批卡片 …')
        delivery = channel.deliver(Notice('approval', {'ticket': ticket}), idempotency_key=ticket['id'])
        print('   message_id =', delivery.message_id)
    print('   等待按钮点击（最多 %d 秒）…' % args.wait)
    if not clicked.wait(args.wait):
        print('超时：没有收到点击。检查回调配置是否为长连接、是否添加了 card.action.trigger、应用是否已发布。')
        channel.close()
        return 1
    time.sleep(1)  # let the callback answer go out before anything else touches the card
    if args.update_api and delivery is not None:
        print('5) 通过更新接口再改一次卡片 …')
        final = test_ticket('cancelled')
        final['id'] = ticket['id']
        channel.update(delivery, Notice('approval', {'ticket': final}))
        print('   已更新')
    channel.close()
    print('完成。')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except FeishuError as error:
        print('失败：', error)
        sys.exit(2)
