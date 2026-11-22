"""Small, in-memory loopback board for Codex hook events."""
import json
import os
from pathlib import Path
import sys
import threading
import time
from service_runtime import capture_runtime
RUNTIME = capture_runtime(Path(__file__).resolve().parents[1])
if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(1, str(Path(__file__).resolve().parents[1]))  # tatai/ sits beside scripts/ in a checkout and in a release
from confirmation_gate import should_block_tool
import feishu_bridge
from tatai import paths
from tatai.core.events import watch_board_events
from tatai.core.board import Board
from tatai.core.dispatch import watch_waiting_followups
from tatai.core.watchers import refresh_antigravity_metadata
from tatai.hosts.claude.metadata import refresh_claude_metadata
from tatai.hosts.codex.watch import refresh_display_metadata, watch_observed_status, watch_rollouts
from tatai.web.handler import Handler
import tatai.web.handler
RUNTIME['data_dir'] = str(paths.DATA_DIR.resolve())
tatai.web.handler.RUNTIME = RUNTIME


def main():
    paths.DATA_DIR.mkdir(mode=448, parents=True, exist_ok=True)
    with Board((paths.HOST, paths.PORT), Handler) as board:
        token_path = paths.DATA_DIR / 'token'
        descriptor = os.open(str(token_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 384)
        with os.fdopen(descriptor, 'w') as output:
            output.write(board.token)
        os.chmod(token_path, 384)
        threading.Thread(target=watch_rollouts, args=(board,), daemon=True).start()
        threading.Thread(target=refresh_display_metadata, args=(board,), daemon=True).start()
        threading.Thread(target=refresh_claude_metadata, args=(board,), daemon=True, name='board-claude-metadata').start()
        threading.Thread(target=refresh_antigravity_metadata, args=(board,), daemon=True, name='board-antigravity-metadata').start()
        threading.Thread(target=watch_observed_status, args=(board,), daemon=True, name='board-status-verification').start()
        threading.Thread(target=watch_waiting_followups, args=(board,), daemon=True, name='board-followup-retry').start()
        threading.Thread(target=watch_board_events, args=(board,), daemon=True, name='board-events').start()
        import trae_native_transport
        trae_native_transport.start_worker()

        def notify_completions():
            while True:
                try:
                    config = json.loads(feishu_bridge.CONFIG_PATH.read_text(encoding='utf-8'))
                    if config.get('profile') and config.get('chat_id'):
                        time.sleep(0.5)
                        feishu_bridge.Notifier(config).run()
                except Exception as exc:
                    with (paths.DATA_DIR / 'feishu-bridge.log').open('a') as output:
                        output.write(f'{time.time():.0f} notifier: {exc}\n')
                time.sleep(10)
        threading.Thread(target=notify_completions, daemon=True, name='feishu-notifier').start()

        def listen_card_replies():
            while True:
                try:
                    config = json.loads(feishu_bridge.CONFIG_PATH.read_text(encoding='utf-8'))
                    if config.get('profile') and config.get('chat_id') and config.get('card_replies', True) is not False:
                        feishu_bridge.CardReplies(config).run()
                except Exception as exc:
                    with (paths.DATA_DIR / 'feishu-bridge.log').open('a') as output:
                        output.write(f'{time.time():.0f} card replies: {exc}\n')
                time.sleep(30)
        threading.Thread(target=listen_card_replies, daemon=True, name='feishu-card-replies').start()
        board.serve_forever(poll_interval=0.2)
if __name__ == '__main__':
    main()
