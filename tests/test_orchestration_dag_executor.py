"""Tests for event-driven DAG executor, transitive failure pruning, and incremental CoW integration."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))

from tatai.core.orchestration.contracts import (
    DeliveryState,
    NodeStatus,
    ReviewPolicyTier,
    RunRecord,
    RunStatus,
    SideEffectClass,
    StepReceipt,
    TaskKind,
    TaskNode,
)
from tatai.core.orchestration.cow_worktree import (
    BaselineSnapshot,
    SliceResult,
    capture_anonymous_baseline,
    capture_slice_result,
    cleanup_slices,
    integrate_single_slice,
    spawn_isolated_slice,
)
from tatai.core.orchestration.dag_executor import DagExecutionResult, execute_dag
from tatai.core.orchestration import runtime_bridge
from tatai.core.orchestration.state_machine import (
    can_auto_merge_or_deploy,
    propagate_upstream_failures,
)
from tatai.core.orchestration.store import OrchestrationStore


class _GitFixtureMixin:
    def _init_repo(self, base_dir: Path) -> Path:
        repo = base_dir / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        self._git(repo, "init", "-q")
        self._git(repo, "config", "user.name", "Test")
        self._git(repo, "config", "user.email", "test@localhost")
        (repo / "shared.txt").write_text("base\n")
        (repo / "keep.txt").write_text("keep\n")
        self._git(repo, "add", "-A")
        self._git(repo, "commit", "-qm", "initial")
        return repo

    def _git(self, cwd: Path, *args: str) -> str:
        env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
        out = subprocess.check_output(["git", *args], cwd=cwd, env=env)
        return out.decode("utf-8", "replace")


class DagExecutorTests(unittest.TestCase, _GitFixtureMixin):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tower-dag-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = OrchestrationStore(self.root / "orch.sqlite3")
        self.addCleanup(self.store.close)

    def _new_run(self, run_id: str = "run-1") -> None:
        self.store.create_run(RunRecord(run_id, "root-1", coordinator_role="lead"))

    def test_blocked_write_prunes_dependents_and_merges_independent_sibling(self):
        repo = self._init_repo(self.root)
        self._new_run('blocked-dag')
        self.store.add_nodes('blocked-dag', [
            TaskNode('blocked', scope=['bad.txt'], side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE),
            TaskNode('sibling', scope=['good.txt'], side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE),
            TaskNode('child', deps=['blocked']),
            TaskNode('grandchild', deps=['child']),
        ])
        executed = []
        def runner(node, cwd=''):
            executed.append(node.node_id)
            if node.node_id == 'blocked':
                Path(cwd, 'bad.txt').write_text('discard')
                # A premature inner completion must be corrected by the outer result.
                self.store.update_node(node.node_id, status=NodeStatus.COMPLETED,
                                       receipt=StepReceipt(node.node_id, outputs={'evidence': 'keep'}))
                return {'status': 'blocked', 'summary': 'missing prerequisite'}
            Path(cwd, 'good.txt').write_text('deliver')
            return {'status': 'ok'}
        result = execute_dag(self.store, 'blocked-dag', runner, workspace_cwd=str(repo))
        self.assertEqual(result.blocked_node_ids, ['blocked'])
        self.assertEqual(result.failed_node_ids, [])
        self.assertEqual(result.completed_node_ids, ['sibling'])
        self.assertEqual(set(result.canceled_node_ids), {'child', 'grandchild'})
        self.assertEqual(set(executed), {'blocked', 'sibling'})
        self.assertFalse((repo / 'bad.txt').exists())
        self.assertEqual((repo / 'good.txt').read_text(), 'deliver')
        node = self.store.get_node('blocked')
        self.assertEqual((node.status, node.receipt.status), (NodeStatus.BLOCKED, NodeStatus.BLOCKED))
        self.assertEqual(node.error, '')
        self.assertEqual(node.receipt.outputs, {'evidence': 'keep'})

    def test_structured_dag_returns_blocked_separately_and_not_ok(self):
        result = runtime_bridge.execute_structured_dag(
            'structured-blocked', [TaskNode('b'), TaskNode('child', deps=['b']), TaskNode('sibling')],
            lambda node: {'status': 'blocked' if node.node_id == 'b' else 'ok'},
            data_dir=self.root, enable_cow_parallel_write=False)
        self.assertFalse(result['ok'])
        self.assertEqual(result['blocked_node_ids'], ['b'])
        self.assertEqual(result['failed_node_ids'], [])
        self.assertEqual(result['canceled_node_ids'], ['child'])
        self.assertEqual(result['completed_node_ids'], ['sibling'])

    def test_new_wave_settles_old_orphans_before_cow_and_keeps_terminal_nodes(self):
        self._new_run("waves")
        self.store.add_nodes("waves", [
            TaskNode("old", side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE),
            TaskNode("old-child", deps=["old"]),
            TaskNode("done", status=NodeStatus.COMPLETED,
                     receipt=StepReceipt("done", status=NodeStatus.COMPLETED, summary="preserved")),
            TaskNode("running", status=NodeStatus.RUNNING),
            TaskNode("new", deps=["done"]), TaskNode("new-child", deps=["new"]),
        ])
        executed = []

        def runner(node, cwd=""):
            executed.append(node.node_id)
            return {"status": {"new": "completed", "new-child": "completed"}[node.node_id]}

        from tatai.core.orchestration import dag_executor
        original_setup = dag_executor._setup_cow_context

        def setup(*args):
            self.assertEqual(self.store.get_node("old").status, NodeStatus.CANCELED)
            return original_setup(*args)

        with patch.object(dag_executor, "_setup_cow_context", side_effect=setup):
            result = execute_dag(self.store, "waves", runner, target_node_ids=iter(["new", "new-child"]))
        self.assertEqual(executed, ["new", "new-child"])
        self.assertEqual(result.failed_node_ids, [])
        self.assertEqual(result.canceled_node_ids, [])
        for nid in ("old", "old-child"):
            node = self.store.get_node(nid)
            self.assertEqual(node.status, NodeStatus.CANCELED)
            self.assertEqual(node.error, "superseded_by_new_wave")
            self.assertEqual(node.receipt.summary, "superseded_by_new_wave")
            self.assertEqual(node.receipt.status, NodeStatus.CANCELED)
        events = [e for e in self.store.list_events("waves") if e.event_kind == "node_canceled"]
        self.assertEqual({e.node_id for e in events}, {"old", "old-child"})
        self.assertTrue(all(e.payload == {"reason": "superseded_by_new_wave"} for e in events))
        self.assertEqual(self.store.get_node("running").status, NodeStatus.RUNNING)
        self.assertEqual(self.store.get_node("done").receipt.summary, "preserved")

    def test_target_wave_preserves_transitive_pending_dependencies_without_launching_them(self):
        self._new_run("deps")
        self.store.add_nodes("deps", [TaskNode("ancestor"), TaskNode("parent", deps=["ancestor"]),
                                     TaskNode("target", deps=["parent"]), TaskNode("orphan")])
        runner = unittest.mock.Mock()
        result = execute_dag(self.store, "deps", runner, target_node_ids=["target"])
        runner.assert_not_called()
        for nid in ("ancestor", "parent", "target"):
            self.assertEqual(self.store.get_node(nid).status, NodeStatus.PENDING)
        self.assertEqual(self.store.get_node("orphan").status, NodeStatus.CANCELED)
        self.assertEqual(result.canceled_node_ids, [])

    def test_cancel_event_only_cancels_target_not_pending_ancestors(self):
        self._new_run("wave-cancel")
        self.store.add_nodes("wave-cancel", [TaskNode("parent"), TaskNode("target", deps=["parent"])])
        cancel = threading.Event()
        cancel.set()
        result = execute_dag(self.store, "wave-cancel", lambda n: self.fail("must not launch"),
                             target_node_ids=["target"], cancel_event=cancel)
        self.assertEqual(result.canceled_node_ids, ["target"])
        self.assertEqual(self.store.get_node("parent").status, NodeStatus.PENDING)

    def test_structured_bridge_passes_wave_ids_and_preserves_completed_nodes(self):
        self._new_run("structured")
        self.store.add_nodes("structured", [TaskNode("old"), TaskNode("old-child", deps=["old"]),
                                            TaskNode("done", status=NodeStatus.COMPLETED)])
        called = []

        def runner(node):
            called.append(node.node_id)
            return {"status": {"new": "completed", "join": "completed"}[node.node_id]}

        with patch.object(runtime_bridge, "_db_path", return_value=self.root / "orch.sqlite3"):
            result = runtime_bridge.execute_structured_dag(
                "structured", iter([TaskNode("new", deps=["done"]), {"node_id": "join", "deps": ["new"]}]),
                runner, data_dir=self.root)
        self.assertTrue(result["ok"])
        self.assertEqual(called, ["new", "join"])
        self.assertEqual(result["canceled_node_ids"], [])
        self.assertEqual(self.store.get_node("old-child").error, "superseded_by_new_wave")
        self.assertEqual(self.store.get_node("done").status, NodeStatus.COMPLETED)

    def test_none_target_preserves_legacy_all_node_execution(self):
        self._new_run("legacy-wave")
        self.store.add_nodes("legacy-wave", [TaskNode("old"), TaskNode("new")])
        result = execute_dag(self.store, "legacy-wave", lambda n: {"status": "completed"}, target_node_ids=None)
        self.assertEqual(set(result.completed_node_ids), {"old", "new"})
        self.assertEqual(self.store.list_events("legacy-wave"), [])

    def test_cow_setup_ignores_protected_writer_outside_target(self):
        self._new_run("cow-filter")
        self.store.add_nodes("cow-filter", [
            TaskNode("parent", side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE),
            TaskNode("target", deps=["parent"], side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE)])
        with patch("tatai.core.orchestration.dag_executor.cow_worktree.plan_write_execution") as plan:
            execute_dag(self.store, "cow-filter", lambda n: self.fail("must not launch"),
                        workspace_cwd=str(self.root), target_node_ids=["target"])
        plan.assert_not_called()
        self.assertEqual(self.store.get_node("parent").status, NodeStatus.PENDING)

    def test_merge_conflict_only_cancels_target_descendants(self):
        repo = self._init_repo(self.root)
        self._new_run("merge-filter")
        self.store.add_nodes("merge-filter", [
            TaskNode("A", side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE),
            TaskNode("B", side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE),
            TaskNode("protected", deps=["A"]), TaskNode("join", deps=["protected", "B"])])

        def runner(node, cwd=""):
            (Path(cwd) / "shared.txt").write_text(node.node_id)
            return {"status": "completed"}

        result = execute_dag(self.store, "merge-filter", runner, workspace_cwd=str(repo),
                             target_node_ids=["A", "B", "join"])
        self.assertEqual(result.conflicts, ["shared.txt"])
        self.assertEqual(result.canceled_node_ids, ["join"])
        self.assertEqual(self.store.get_node("protected").status, NodeStatus.PENDING)

    def test_streaming_non_blocking_fast_branch_completes_before_slow_branch(self):
        self._new_run("stream")
        self.store.add_nodes("stream", [
            TaskNode("A", task_kind=TaskKind.CODE),
            TaskNode("T_A", deps=["A"], task_kind=TaskKind.REVIEW),
            TaskNode("B", task_kind=TaskKind.CODE),
        ])

        def runner(node: TaskNode, cwd: str = ""):
            if node.node_id == "A":
                time.sleep(0.05)
                return {"status": "completed", "summary": "A done"}
            if node.node_id == "T_A":
                time.sleep(0.02)
                return {"status": "completed", "summary": "T_A done"}
            if node.node_id == "B":
                time.sleep(0.45)
                return {"status": "completed", "summary": "B done"}
            return {"status": "completed"}

        result = execute_dag(self.store, "stream", runner, max_workers=3)
        self.assertIsInstance(result, DagExecutionResult)
        self.assertEqual(result.run_status, RunStatus.COMPLETED)
        self.assertEqual(set(result.completed_node_ids), {"A", "T_A", "B"})
        by_id = {entry["node_id"]: entry for entry in result.timeline}
        self.assertLess(by_id["T_A"]["finished_at"], by_id["B"]["finished_at"])

    def test_cow_parallel_write_early_slice_verify_merge_and_zero_residual(self):
        repo = self._init_repo(self.root)
        slices_root = self.root / "slices"
        self._new_run("cow-ok")
        self.store.add_nodes("cow-ok", [
            TaskNode("A", task_kind=TaskKind.CODE, side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE),
            TaskNode("B", task_kind=TaskKind.CODE, side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE),
            TaskNode("T_A", deps=["A"], task_kind=TaskKind.REVIEW,
                     side_effect_class=SideEffectClass.READ_ONLY_IDEMPOTENT),
            TaskNode("join", deps=["T_A", "B"], task_kind=TaskKind.INTEGRATE,
                     side_effect_class=SideEffectClass.READ_ONLY_IDEMPOTENT),
        ])
        observed = {}
        early_verified = threading.Event()

        def runner(node: TaskNode, cwd: str = ""):
            work = Path(cwd)
            if node.node_id == "A":
                time.sleep(0.05)
                (work / "a.txt").write_text("from A\n")
                return {"status": "completed", "summary": "A wrote"}
            if node.node_id == "B":
                if not early_verified.wait(timeout=10):
                    raise AssertionError("early verification did not stream")
                (work / "b.txt").write_text("from B\n")
                return {"status": "completed", "summary": "B wrote"}
            if node.node_id == "T_A":
                observed["T_A_cwd"] = str(work.resolve())
                observed["T_A_saw_a"] = (work / "a.txt").read_text() if (work / "a.txt").exists() else ""
                observed["main_has_b_during_T_A"] = (repo / "b.txt").exists()
                early_verified.set()
                return {"status": "completed", "summary": "T_A verified"}
            if node.node_id == "join":
                observed["join_cwd"] = str(work.resolve())
                observed["join_a"] = (work / "a.txt").read_text() if (work / "a.txt").exists() else ""
                observed["join_b"] = (work / "b.txt").read_text() if (work / "b.txt").exists() else ""
                return {"status": "completed", "summary": "joined"}
            return {"status": "completed"}

        result = execute_dag(
            self.store,
            "cow-ok",
            runner,
            workspace_cwd=str(repo),
            enable_cow_parallel_write=True,
            max_workers=4,
            slices_root=str(slices_root),
        )
        self.assertEqual(result.run_status, RunStatus.COMPLETED)
        self.assertEqual(result.conflicts, [])
        self.assertEqual(sorted(result.merged_files), ["a.txt", "b.txt"])
        self.assertEqual(result.slice_changed_files.get("A"), ["a.txt"])
        self.assertEqual(result.slice_changed_files.get("B"), ["b.txt"])
        self.assertNotEqual(observed["T_A_cwd"], str(repo.resolve()))
        self.assertEqual(observed["T_A_saw_a"], "from A\n")
        self.assertFalse(observed["main_has_b_during_T_A"])
        self.assertEqual(observed["join_cwd"], str(repo.resolve()))
        self.assertEqual(observed["join_a"], "from A\n")
        self.assertEqual(observed["join_b"], "from B\n")
        self.assertEqual((repo / "a.txt").read_text(), "from A\n")
        self.assertEqual((repo / "b.txt").read_text(), "from B\n")
        by_id = {entry["node_id"]: entry for entry in result.timeline}
        self.assertLess(by_id["T_A"]["finished_at"], by_id["B"]["finished_at"])
        self.assertFalse(slices_root.exists() and any(slices_root.iterdir()))
        worktrees = [line for line in self._git(repo, "worktree", "list", "--porcelain").splitlines()
                     if line.startswith("worktree ")]
        self.assertEqual(len(worktrees), 1)

    def test_cow_same_file_conflict_reports_conflicts_without_polluting_workspace(self):
        repo = self._init_repo(self.root)
        slices_root = self.root / "conflict-slices"
        self._new_run("cow-conflict")
        self.store.add_nodes("cow-conflict", [
            TaskNode("A", task_kind=TaskKind.CODE, side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE),
            TaskNode("B", task_kind=TaskKind.CODE, side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE),
            TaskNode("join", deps=["A", "B"], task_kind=TaskKind.INTEGRATE,
                     side_effect_class=SideEffectClass.READ_ONLY_IDEMPOTENT),
        ])

        def runner(node: TaskNode, cwd: str = ""):
            work = Path(cwd)
            if node.node_id == "A":
                (work / "shared.txt").write_text("branch A\n")
            elif node.node_id == "B":
                (work / "shared.txt").write_text("branch B\n")
            return {"status": "completed", "summary": node.node_id}

        result = execute_dag(
            self.store,
            "cow-conflict",
            runner,
            workspace_cwd=str(repo),
            enable_cow_parallel_write=True,
            max_workers=2,
            slices_root=str(slices_root),
        )
        self.assertIsNotNone(result.integration)
        self.assertFalse(result.integration.ok)
        self.assertEqual(result.conflicts, ["shared.txt"])
        self.assertTrue(result.conflicting_slice_id)
        self.assertEqual(result.merged_files, [])
        self.assertIn("join", result.canceled_node_ids)
        self.assertEqual(self.store.get_node("join").status, NodeStatus.CANCELED)
        self.assertEqual((repo / "shared.txt").read_text(), "base\n")
        self.assertFalse(slices_root.exists() and any(slices_root.iterdir()))

    def test_transitive_failure_pruning_three_layer_chain_and_independent_branch(self):
        self._new_run("prune-3")
        # Intentionally insert C before B to ensure transitive closure regardless of node order.
        self.store.add_nodes("prune-3", [
            TaskNode("A", task_kind=TaskKind.CODE),
            TaskNode("B", deps=["A"], task_kind=TaskKind.CODE),
            TaskNode("C", deps=["B"], task_kind=TaskKind.REVIEW),
            TaskNode("D", task_kind=TaskKind.RESEARCH),
            TaskNode("D2", deps=["D"], task_kind=TaskKind.REVIEW),
        ])
        executed = []

        def runner(node: TaskNode, cwd: str = ""):
            executed.append(node.node_id)
            if node.node_id == "A":
                return {"status": "failed", "summary": "boom"}
            if node.node_id == "D":
                time.sleep(0.05)
            return {"status": "completed", "summary": node.node_id + " ok"}

        result = execute_dag(self.store, "prune-3", runner, max_workers=3)
        self.assertEqual(result.run_status, RunStatus.FAILED)
        self.assertEqual(result.failed_node_ids, ["A"])
        self.assertEqual(set(result.canceled_node_ids), {"B", "C"})
        self.assertEqual(set(result.completed_node_ids), {"D", "D2"})
        self.assertNotIn("B", executed)
        self.assertNotIn("C", executed)
        node_b = self.store.get_node("B")
        node_c = self.store.get_node("C")
        self.assertEqual(node_b.status, NodeStatus.CANCELED)
        self.assertEqual(node_c.status, NodeStatus.CANCELED)
        self.assertEqual(node_b.error, "upstream_failed:A")
        self.assertEqual(node_c.error, "upstream_failed:B")
        self.assertIsNotNone(node_b.receipt)
        self.assertEqual(node_b.receipt.summary, "upstream_failed:A")
        cancel_events = [e for e in self.store.list_events("prune-3") if e.event_kind == "node_canceled"]
        self.assertEqual({e.node_id for e in cancel_events}, {"B", "C"})

    def test_propagate_upstream_failures_reverse_order_direct(self):
        self._new_run("prune-direct")
        self.store.add_nodes("prune-direct", [
            TaskNode("A", status=NodeStatus.FAILED),
            TaskNode("B", deps=["A"]),
            TaskNode("C", deps=["B"]),
            TaskNode("X"),
        ])
        # Reverse order check via direct state_machine call.
        canceled = propagate_upstream_failures(self.store, "prune-direct")
        self.assertEqual(set(canceled), {"B", "C"})
        self.assertEqual(self.store.get_node("X").status, NodeStatus.PENDING)

    def test_outer_failure_or_cancel_overrides_optimistic_receipt_and_cancels_child(self):
        for status in (NodeStatus.FAILED, NodeStatus.CANCELED):
            run = 'fail-closed-' + status.value
            self._new_run(run)
            parent, child = run + '-parent', run + '-child'
            self.store.add_nodes(run, [TaskNode(parent), TaskNode(child, deps=[parent])])
            calls = []
            def runner(node, cwd=None):
                calls.append(node.node_id)
                self.store.update_node(node.node_id, status=NodeStatus.COMPLETED,
                    receipt=StepReceipt(node.node_id, status=NodeStatus.COMPLETED,
                        verdict='CLEAN', summary='inner', outputs={'shared': 'inner'}))
                return {'status': status.value, 'error': 'outer failure',
                        'outputs': {'shared': 'outer', 'result': {'evidence': 'kept'}}}
            execute_dag(self.store, run, runner)
            settled = self.store.get_node(parent)
            self.assertEqual(settled.status, status)
            self.assertEqual(settled.receipt.status, status)
            self.assertEqual(settled.error, 'outer failure')
            self.assertEqual(settled.receipt.verdict, 'CLEAN')
            self.assertEqual(settled.receipt.summary, 'inner')
            self.assertEqual(settled.receipt.outputs, {'shared': 'inner', 'result': {'evidence': 'kept'}})
            self.assertEqual(self.store.get_node(child).status, NodeStatus.CANCELED)
            self.assertEqual(calls, [parent])

    def test_outer_success_cannot_override_inner_failure_or_cancel(self):
        for status in (NodeStatus.FAILED, NodeStatus.CANCELED):
            run = 'inner-closed-' + status.value
            self._new_run(run)
            self.store.add_nodes(run, [TaskNode(run)])
            def runner(node, cwd=None):
                self.store.update_node(node.node_id, status=status,
                    receipt=StepReceipt(node.node_id, status=status, summary='inner failure'))
                return {'status': 'completed', 'outputs': {'result': 'outer evidence'}}
            execute_dag(self.store, run, runner)
            settled = self.store.get_node(run)
            self.assertEqual(settled.status, status)
            self.assertEqual(settled.receipt.status, status)
            self.assertEqual(settled.receipt.outputs, {'result': 'outer evidence'})

    def test_preserves_existing_review_receipt_verdict_clean(self):
        self._new_run("preserve-verdict")
        self.store.add_nodes("preserve-verdict", [
            TaskNode("code-1", task_kind=TaskKind.CODE, review_tier=ReviewPolicyTier.SYNC_BLOCKING),
            TaskNode("rev-1", deps=["code-1"], task_kind=TaskKind.REVIEW,
                     review_tier=ReviewPolicyTier.SYNC_BLOCKING),
        ])

        def runner(node: TaskNode, cwd: str = ""):
            if node.node_id == "code-1":
                return {"status": "completed", "summary": "implemented"}
            # Simulate inner controlled_step / MCP submit_result writing CLEAN receipt & input_tokens.
            self.store.update_node(
                "rev-1",
                status=NodeStatus.COMPLETED,
                receipt=StepReceipt(
                    node_id="rev-1",
                    status=NodeStatus.COMPLETED,
                    summary="independent review passed",
                    verdict="CLEAN",
                ),
                input_tokens=320,
            )
            # Outer wrapper returns summary without verdict plus missing telemetry.
            return {
                "status": "completed",
                "summary": "outer wrapper summary",
                "outputs": {"result": "post-verify evidence"},
                "telemetry": {
                    "output_tokens": 90,
                    "cached_input_tokens": 40,
                    "duration_ms": 18,
                    "model": "reviewer-m",
                    "host": "reviewer-h",
                },
            }

        result = execute_dag(self.store, "preserve-verdict", runner, max_workers=2)
        rev = self.store.get_node("rev-1")
        self.assertEqual(rev.status, NodeStatus.COMPLETED)
        self.assertIsNotNone(rev.receipt)
        self.assertEqual(rev.receipt.verdict, "CLEAN")
        self.assertEqual(rev.receipt.summary, "independent review passed")
        self.assertEqual(rev.receipt.outputs, {"result": "post-verify evidence"})
        self.assertEqual(rev.input_tokens, 320)
        self.assertEqual(rev.output_tokens, 90)
        self.assertEqual(rev.cached_input_tokens, 40)
        self.assertEqual(rev.duration_ms, 18)
        self.assertEqual(rev.model, "reviewer-m")
        self.assertEqual(result.delivery_state, DeliveryState.VERIFIED_DELIVERABLE)
        self.assertEqual(can_auto_merge_or_deploy(self.store.get_run("preserve-verdict")), (True, "ok"))

    def test_cancel_event_drains_inflight_and_cleans_slices(self):
        repo = self._init_repo(self.root)
        slices_root = self.root / "cancel-slices"
        self._new_run("cancel-run")
        self.store.add_nodes("cancel-run", [
            TaskNode("W1", task_kind=TaskKind.CODE, side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE),
            TaskNode("W2", deps=["W1"], task_kind=TaskKind.CODE,
                     side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE),
            TaskNode("W3", deps=["W2"], task_kind=TaskKind.REVIEW),
        ])
        cancel = threading.Event()
        w1_finished = threading.Event()

        def runner(node: TaskNode, cwd: str = ""):
            if node.node_id == "W1":
                cancel.set()
                time.sleep(0.08)
                (Path(cwd) / "w1.txt").write_text("partial\n")
                w1_finished.set()
                return {"status": "completed", "summary": "W1 settled"}
            return {"status": "completed"}

        result = execute_dag(
            self.store,
            "cancel-run",
            runner,
            workspace_cwd=str(repo),
            enable_cow_parallel_write=True,
            max_workers=2,
            cancel_event=cancel,
            slices_root=str(slices_root),
        )
        self.assertTrue(w1_finished.is_set())
        self.assertEqual(result.completed_node_ids, ["W1"])
        self.assertEqual(set(result.canceled_node_ids), {"W2", "W3"})
        self.assertEqual(self.store.get_node("W1").status, NodeStatus.COMPLETED)
        self.assertEqual(self.store.get_node("W2").status, NodeStatus.CANCELED)
        self.assertEqual(self.store.get_node("W3").status, NodeStatus.CANCELED)
        self.assertEqual((repo / "w1.txt").read_text(), "partial\n")
        self.assertFalse(slices_root.exists() and any(slices_root.iterdir()))

    def _writer(self, node_id, deps=()):
        return TaskNode(node_id, deps=list(deps), task_kind=TaskKind.CODE,
                        side_effect_class=SideEffectClass.LOCAL_ISOLATED_WRITE)

    def test_sequential_writers_read_actual_disk_and_reuse_same_path(self):
        repo = self._init_repo(self.root)
        self._new_run("sequential")
        self.store.add_nodes("sequential", [self._writer("W1"), self._writer("W2", ["W1"]),
                                           self._writer("W3", ["W2"])])
        seen = []

        def runner(node, cwd):
            self.assertEqual(Path(cwd), repo)
            seen.append((node.node_id, (Path(cwd) / "shared.txt").read_text()))
            (Path(cwd) / "shared.txt").write_text(node.node_id)
            return {"status": "completed", "input_tokens": 7}

        with patch("tatai.core.orchestration.dag_executor.cow_worktree.spawn_isolated_slice") as spawn:
            result = execute_dag(self.store, "sequential", runner, workspace_cwd=str(repo))
        spawn.assert_not_called()
        self.assertEqual(seen, [("W1", "base\n"), ("W2", "W1"), ("W3", "W2")])
        self.assertEqual(result.completed_node_ids, ["W1", "W2", "W3"])
        self.assertEqual(sum(n.input_tokens for n in self.store.list_nodes("sequential")), 21)
        self.assertEqual((repo / "shared.txt").read_text(), "W3")

    def test_parallel_layers_fanin_through_read_nodes_and_fresh_baselines(self):
        repo = self._init_repo(self.root)
        self._new_run("layers")
        self.store.add_nodes("layers", [
            self._writer("A"), self._writer("B"), TaskNode("RA", deps=["A"]),
            TaskNode("RB", deps=["B"]), self._writer("C", ["RA", "RB"]),
            self._writer("D", ["RA", "RB"]), self._writer("E", ["C", "D"])])
        barriers = {0: threading.Barrier(2), 1: threading.Barrier(2)}
        seen = {}
        slices_root = self.root / "layers-slices"

        def runner(node, cwd):
            work = Path(cwd)
            seen[node.node_id] = cwd
            if node.node_id in ("A", "B"):
                barriers[0].wait(timeout=5)
                (work / (node.node_id + ".txt")).write_text(node.node_id)
            elif node.node_id in ("C", "D"):
                barriers[1].wait(timeout=5)
                self.assertEqual((work / "A.txt").read_text(), "A")
                self.assertEqual((work / "B.txt").read_text(), "B")
                (work / ("A.txt" if node.node_id == "C" else "B.txt")).write_text(node.node_id)
            elif node.node_id == "E":
                self.assertEqual(work, repo)
                self.assertEqual((work / "A.txt").read_text(), "C")
                self.assertEqual((work / "B.txt").read_text(), "D")
            return {"status": "completed"}

        result = execute_dag(self.store, "layers", runner, workspace_cwd=str(repo),
                             slices_root=str(slices_root), max_workers=4)
        self.assertEqual(result.failed_node_ids, [])
        self.assertEqual(set(result.completed_node_ids), {"A", "B", "RA", "RB", "C", "D", "E"})
        self.assertEqual(result.merged_files, ["A.txt", "B.txt"])
        self.assertEqual(result.slice_changed_files, {"A": ["A.txt"], "B": ["B.txt"],
                                                     "C": ["A.txt"], "D": ["B.txt"]})
        self.assertNotEqual(seen["A"], seen["B"])
        self.assertNotEqual(seen["C"], seen["D"])
        self.assertNotEqual(seen["A"], seen["C"])
        self.assertEqual(self.store.get_node("C").base_tree_sha,
                         self.store.get_node("D").base_tree_sha)
        self.assertNotEqual(self.store.get_node("A").base_tree_sha,
                            self.store.get_node("C").base_tree_sha)
        self.assertFalse(slices_root.exists() and any(slices_root.iterdir()))
        self.assertEqual(self._git(repo, "worktree", "list", "--porcelain").count("worktree "), 1)

    def test_failed_writer_prunes_write_descendants_before_snapshot(self):
        repo = self._init_repo(self.root)
        self._new_run("layer-fail")
        self.store.add_nodes("layer-fail", [self._writer("A"), self._writer("B"),
                                           TaskNode("R", deps=["A"]), self._writer("C", ["R", "B"])])
        called = []

        def runner(node, cwd):
            called.append(node.node_id)
            (Path(cwd) / (node.node_id + ".txt")).write_text(node.node_id)
            return {"status": "failed" if node.node_id == "A" else "completed"}

        result = execute_dag(self.store, "layer-fail", runner, workspace_cwd=str(repo))
        self.assertEqual(set(called), {"A", "B"})
        self.assertEqual(result.failed_node_ids, ["A"])
        self.assertEqual(set(result.canceled_node_ids), {"R", "C"})
        self.assertFalse((repo / "A.txt").exists())
        self.assertEqual((repo / "B.txt").read_text(), "B")
        self.assertEqual(self.store.get_node("C").work_dir, "")

    def test_later_layer_conflict_preserves_prior_merge_and_cancels_next_writer(self):
        repo = self._init_repo(self.root)
        self._new_run("later-conflict")
        self.store.add_nodes("later-conflict", [self._writer("A"), self._writer("B"),
            self._writer("C", ["A", "B"]), self._writer("D", ["A", "B"]),
            TaskNode("R", deps=["C", "D"]), self._writer("E", ["R"])])
        called = []

        def runner(node, cwd):
            called.append(node.node_id)
            path = node.node_id + ".txt" if node.node_id in ("A", "B") else "shared.txt"
            (Path(cwd) / path).write_text(node.node_id)
            return {"status": "completed"}

        result = execute_dag(self.store, "later-conflict", runner, workspace_cwd=str(repo))
        self.assertEqual(set(called), {"A", "B", "C", "D"})
        self.assertEqual(result.conflicts, ["shared.txt"])
        self.assertEqual(set(result.canceled_node_ids), {"R", "E"})
        self.assertEqual(result.merged_files, ["A.txt", "B.txt"])
        self.assertEqual((repo / "shared.txt").read_text(), "base\n")
        self.assertEqual((repo / "A.txt").read_text(), "A")
        self.assertEqual(self._git(repo, "worktree", "list", "--porcelain").count("worktree "), 1)

    def test_failed_branch_does_not_block_successful_next_layer(self):
        repo = self._init_repo(self.root)
        self._new_run("independent")
        self.store.add_nodes("independent", [self._writer("A"), self._writer("B"),
            self._writer("bad", ["A"]), self._writer("C", ["B"])])
        called = []

        def runner(node, cwd):
            called.append(node.node_id)
            if node.node_id == "C":
                self.assertEqual(Path(cwd), repo)
                self.assertEqual((Path(cwd) / "B.txt").read_text(), "B")
            (Path(cwd) / (node.node_id + ".txt")).write_text(node.node_id)
            return {"status": "failed" if node.node_id == "A" else "completed", "input_tokens": 4}

        result = execute_dag(self.store, "independent", runner, workspace_cwd=str(repo))
        self.assertEqual(set(called), {"A", "B", "C"})
        self.assertEqual(result.canceled_node_ids, ["bad"])
        retry = execute_dag(self.store, "independent", lambda n: self.fail("terminal node rerun"),
                            workspace_cwd=str(repo))
        self.assertEqual(retry.completed_node_ids, [])
        self.assertEqual(sum(n.input_tokens for n in self.store.list_nodes("independent")), 12)

    def test_non_git_parallel_writers_are_serial_without_changing_dependencies(self):
        repo = self.root / "plain"
        repo.mkdir()
        self._new_run("serial-fallback")
        self.store.add_nodes("serial-fallback", [self._writer("A"), self._writer("B"),
                                                self._writer("C", ["A", "B"])])
        active = 0
        lock = threading.Lock()

        def runner(node, cwd):
            nonlocal active
            with lock:
                active += 1
                self.assertEqual(active, 1)
            time.sleep(0.01)
            (Path(cwd) / (node.node_id + ".txt")).write_text(node.node_id)
            with lock:
                active -= 1
            return {"status": "completed"}

        result = execute_dag(self.store, "serial-fallback", runner, workspace_cwd=str(repo))
        self.assertEqual(result.failed_node_ids, [])
        self.assertEqual(set(result.completed_node_ids), {"A", "B", "C"})

    def test_partial_slice_creation_failure_cleans_all_registered_worktrees(self):
        repo = self._init_repo(self.root)
        self._new_run("setup-fail")
        self.store.add_nodes("setup-fail", [self._writer("A"), self._writer("B")])
        original = spawn_isolated_slice
        calls = 0

        def spawn(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("fixture spawn failed")
            return original(*args, **kwargs)

        with patch("tatai.core.orchestration.dag_executor.cow_worktree.spawn_isolated_slice", side_effect=spawn):
            with self.assertRaisesRegex(RuntimeError, "fixture spawn failed"):
                execute_dag(self.store, "setup-fail", lambda n: None, workspace_cwd=str(repo))
        self.assertEqual(self._git(repo, "worktree", "list", "--porcelain").count("worktree "), 1)

    def test_worker_fn_alias_and_step_receipt_return(self):
        self._new_run("alias-run")
        self.store.add_nodes("alias-run", [
            TaskNode("n1"),
            TaskNode("n2", deps=["n1"]),
        ])

        def _worker(node: TaskNode, _work_dir: str) -> StepReceipt:
            return StepReceipt(node_id=node.node_id, status=NodeStatus.COMPLETED, summary="ok:" + node.node_id)

        result = execute_dag(self.store, "alias-run", worker_fn=_worker)
        self.assertEqual(result.run_status, RunStatus.COMPLETED)
        self.assertEqual(result.completed_node_ids, ["n1", "n2"])
        self.assertEqual(result.results["n2"].summary, "ok:n2")

    def test_integrate_single_slice_incremental_conflict_empty_and_nongit(self):
        repo = self._init_repo(self.root)
        slices_root = self.root / "inc-slices"
        baseline = capture_anonymous_baseline(str(repo))
        s1 = spawn_isolated_slice(baseline, slices_root=str(slices_root), slice_id="s1")
        s2 = spawn_isolated_slice(baseline, slices_root=str(slices_root), slice_id="s2")
        s3 = spawn_isolated_slice(baseline, slices_root=str(slices_root), slice_id="s3")
        s_empty = spawn_isolated_slice(baseline, slices_root=str(slices_root), slice_id="s-empty")
        self.addCleanup(cleanup_slices, baseline, [s1, s2, s3, s_empty])

        (Path(s1.slice_dir) / "shared.txt").write_text("from s1\n")
        (Path(s1.slice_dir) / "only1.txt").write_text("1\n")
        (Path(s2.slice_dir) / "only2.txt").write_text("2\n")
        (Path(s3.slice_dir) / "shared.txt").write_text("from s3\n")

        r1 = capture_slice_result(s1)
        r2 = capture_slice_result(s2)
        r3 = capture_slice_result(s3)
        r_empty = capture_slice_result(s_empty)

        out_empty = integrate_single_slice(baseline, r_empty)
        self.assertTrue(out_empty.ok)
        self.assertEqual(out_empty.merged_files, [])

        out1 = integrate_single_slice(baseline, r1)
        self.assertTrue(out1.ok)
        self.assertEqual(sorted(out1.merged_files), ["only1.txt", "shared.txt"])
        self.assertEqual((repo / "shared.txt").read_text(), "from s1\n")

        out2 = integrate_single_slice(baseline, r2)
        self.assertTrue(out2.ok)
        self.assertEqual(out2.merged_files, ["only2.txt"])
        self.assertEqual((repo / "only2.txt").read_text(), "2\n")
        self.assertEqual((repo / "only1.txt").read_text(), "1\n")

        out3 = integrate_single_slice(baseline, r3)
        self.assertFalse(out3.ok)
        self.assertEqual(out3.conflicts, ["shared.txt"])
        self.assertEqual(out3.conflicting_slice_id, "s3")
        self.assertEqual((repo / "shared.txt").read_text(), "from s1\n")

        non_git = self.root / "plain"
        non_git.mkdir()
        fake_baseline = BaselineSnapshot(str(non_git), "", "", "", "")
        out_ng = integrate_single_slice(fake_baseline, SliceResult("ng", "", "", []))
        self.assertTrue(out_ng.ok)
        self.assertEqual(out_ng.merged_files, [])


if __name__ == "__main__":
    unittest.main()
