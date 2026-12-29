"""Start the board HTTP server, its background watchers and the Feishu bridge threads.

scripts/server.py is the thin entry point that captures RUNTIME before importing tatai and calls
serve()."""
from contextlib import ExitStack
import faulthandler
import json
import logging
import os
import signal
import sys
import threading
import time

import feishu_bridge

from tatai import paths, storage
from tatai.core import runtime_updater
from tatai.core.log_maintenance import LogMaintenance
from tatai.core.board import Board
from tatai.core.dispatch import watch_waiting_followups
from tatai.core.events import watch_board_events
from tatai.core.watchers import refresh_antigravity_metadata
from tatai.hosts.claude.metadata import refresh_claude_metadata
from tatai.hosts.codex.watch import refresh_display_metadata, watch_observed_status, watch_rollouts
from tatai.web import routes as web_routes
from tatai.web.auth import write_private_text
from tatai.web.handler import Handler


def _ensure_spotlight_excluded(data_dir):
    """Best-effort create `.metadata_never_index` so macOS Spotlight skips Tower runtime DB/WAL churn."""
    marker = data_dir / '.metadata_never_index'
    try:
        if marker.is_symlink() or marker.exists():
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
        fd = os.open(str(marker), flags, 0o600)
        os.close(fd)
    except OSError:
        pass


def serve():
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format='%(asctime)s %(levelname)s [%(name)s] %(message)s',
            datefmt='%Y-%m-%d %H:%M:%S',
        )
        logging.getLogger('websockets').setLevel(logging.WARNING)
    if hasattr(signal, 'SIGUSR1'):
        try:
            faulthandler.register(signal.SIGUSR1, file=sys.stderr, all_threads=True)
        except (OSError, RuntimeError, ValueError):
            pass
    paths.DATA_DIR.mkdir(mode=448, parents=True, exist_ok=True)
    _ensure_spotlight_excluded(paths.DATA_DIR)
    runtime_updater.clear_pending_switch_if_active(
        paths.DATA_DIR,
        current_root=(web_routes.RUNTIME or {}).get('root') if isinstance(web_routes.RUNTIME, dict) else None,
    )
    storage.ensure_healthy_db(paths.DATA_DIR)
    with ExitStack() as signal_cleanup, Board((paths.HOST, paths.PORT), Handler) as board:
        board.start_async_persistence()
        board.start_hook_post_executor()
        write_private_text(paths.DATA_DIR / 'token', board.token)
        write_private_text(paths.DATA_DIR / 'connector-token', board.connector_token)
        board.start_relay()
        board.start_feishu()
        threading.Thread(target=watch_rollouts, args=(board,), daemon=True).start()
        threading.Thread(target=refresh_display_metadata, args=(board,), daemon=True).start()
        threading.Thread(target=refresh_claude_metadata, args=(board,), daemon=True, name='board-claude-metadata').start()
        threading.Thread(target=refresh_antigravity_metadata, args=(board,), daemon=True, name='board-antigravity-metadata').start()
        threading.Thread(target=watch_observed_status, args=(board,), daemon=True, name='board-status-verification').start()
        threading.Thread(target=watch_waiting_followups, args=(board,), daemon=True, name='board-followup-retry').start()
        threading.Thread(target=watch_board_events, args=(board,), daemon=True, name='board-events').start()
        quota_prewarm = threading.Timer(2, board.quota_usage.prewarm)
        quota_prewarm.daemon = True
        quota_prewarm.start()
        import trae_native_transport
        trae_native_transport.start_worker()

        legacy_lock = threading.Lock()
        legacy_instances = {'notifier': None, 'replies': None}

        def stop_legacy_feishu():
            with legacy_lock:
                notifier = legacy_instances.get('notifier')
                replies = legacy_instances.get('replies')
            if notifier is not None:
                notifier.stop = True
            if replies is not None:
                replies.stop = True
                proc = getattr(replies, 'process', None)
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                    except OSError:
                        pass

        board.register_legacy_feishu_stopper(stop_legacy_feishu)

        def notify_completions():
            while True:
                try:
                    if board.feishu_direct_enabled():
                        time.sleep(60)
                        continue
                    config = json.loads(feishu_bridge.CONFIG_PATH.read_text(encoding='utf-8'))
                    if config.get('profile') and config.get('chat_id'):
                        time.sleep(0.5)
                        if board.feishu_direct_enabled():
                            continue
                        notifier = feishu_bridge.Notifier(config)
                        with legacy_lock:
                            legacy_instances['notifier'] = notifier
                        try:
                            notifier.run()
                        finally:
                            with legacy_lock:
                                if legacy_instances.get('notifier') is notifier:
                                    legacy_instances['notifier'] = None
                except FileNotFoundError:
                    pass
                except Exception as exc:
                    with (paths.DATA_DIR / 'feishu-bridge.log').open('a') as output:
                        output.write(f'{time.time():.0f} notifier: {exc}\n')
                time.sleep(10)
        threading.Thread(target=notify_completions, daemon=True, name='feishu-notifier').start()

        def listen_card_replies():
            while True:
                try:
                    if board.feishu_direct_enabled():
                        time.sleep(60)
                        continue
                    config = json.loads(feishu_bridge.CONFIG_PATH.read_text(encoding='utf-8'))
                    if config.get('profile') and config.get('chat_id') and config.get('card_replies', True) is not False:
                        if board.feishu_direct_enabled():
                            continue
                        replies = feishu_bridge.CardReplies(config)
                        with legacy_lock:
                            legacy_instances['replies'] = replies
                        try:
                            replies.run()
                        finally:
                            with legacy_lock:
                                if legacy_instances.get('replies') is replies:
                                    legacy_instances['replies'] = None
                except FileNotFoundError:
                    pass
                except Exception as exc:
                    with (paths.DATA_DIR / 'feishu-bridge.log').open('a') as output:
                        output.write(f'{time.time():.0f} card replies: {exc}\n')
                time.sleep(30)
        threading.Thread(target=listen_card_replies, daemon=True, name='feishu-card-replies').start()
        board.approvals.start_sweeper()
        updater = runtime_updater.board_runtime_updater(board)
        updater.start_background_loop()
        log_maintenance = LogMaintenance(paths.DATA_DIR)
        log_maintenance.start()
        shutdown_requested = threading.Event()

        def request_shutdown(signum, frame):
            if not shutdown_requested.is_set():
                shutdown_requested.set()
                try:
                    from tatai.core import team_orchestrator
                    team_orchestrator.begin_service_shutdown()
                except Exception:
                    pass
                # HTTPServer.shutdown must not run on the serve_forever thread.
                threading.Thread(target=board.shutdown, daemon=True, name='board-sigterm-shutdown').start()

        if threading.current_thread() is threading.main_thread():
            previous_sigterm = signal.signal(signal.SIGTERM, request_shutdown)
            # Restore only after Board.__exit__ has flushed persistence and closed WAL.
            signal_cleanup.callback(signal.signal, signal.SIGTERM, previous_sigterm)
        try:
            board.start_scheduler()
            board.start_capability_sync()
            board.start_todo_sink()
            board.serve_forever(poll_interval=0.5)
        finally:
            try:
                from tatai.core import team_orchestrator
                team_orchestrator.begin_service_shutdown()
            except Exception:
                pass
            board.stop_todo_sink()
            log_maintenance.stop()
            try:
                try:
                    board.stop_capability_sync()
                finally:
                    board.stop_scheduler()
            finally:
                try:
                    updater.stop_background_loop()
                finally:
                    try:
                        board.approvals.close()
                    finally:
                        try:
                            board.stop_feishu()
                        finally:
                            board.stop_relay()
