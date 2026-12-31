"""Unit tests for P0-1 context store, blackboard, handoff packs, telemetry migration, and MCP schemas."""
import ast
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from tatai.core.orchestration import context_store, control_mcp, policy
from tatai.core.orchestration.contracts import NodeStatus, RunRecord, StepReceipt, TaskNode
from tatai.core.orchestration.store import OrchestrationStore


class ContextAndBlackboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "state.db")
        self.artifacts_root = os.path.join(self.tmp.name, "artifacts")
        self.store = OrchestrationStore(self.db_path)
        self.store.create_run(RunRecord("run-a", "sess-a", coordinator_role="lead"))
        self.store.create_run(RunRecord("run-b", "sess-b", coordinator_role="lead"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_legacy_db_idempotent_migration_and_node_telemetry(self):
        legacy_db = os.path.join(self.tmp.name, "legacy.db")
        conn = sqlite3.connect(legacy_db)
        conn.executescript(
            """
            CREATE TABLE orch_runs (
                run_id TEXT PRIMARY KEY, root_session_id TEXT NOT NULL, status TEXT NOT NULL,
                delivery_state TEXT NOT NULL, coordinator_role TEXT NOT NULL,
                spec_json TEXT NOT NULL, meta_json TEXT NOT NULL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE orch_nodes (
                node_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES orch_runs(run_id),
                parent_node_id TEXT, deps_json TEXT NOT NULL, task_kind TEXT NOT NULL,
                side_effect_class TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                external_handle TEXT NOT NULL, role_id TEXT NOT NULL, scope_json TEXT NOT NULL,
                work_dir TEXT NOT NULL, base_tree_sha TEXT NOT NULL, status TEXT NOT NULL,
                review_tier TEXT NOT NULL, receipt_json TEXT NOT NULL, error TEXT NOT NULL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL);
            INSERT INTO orch_runs VALUES ('r1','s1','running','in_progress','lead','{}','{}',1.0,1.0);
            INSERT INTO orch_nodes VALUES (
                'n1','r1',NULL,'[]','code','local_isolated_write','','','dev','[]',
                '','','pending','fast_path_exempt','null','',1.0,1.0);
            """
        )
        conn.commit()
        conn.close()

        migrated = OrchestrationStore(legacy_db)
        try:
            node = migrated.get_node("n1")
            self.assertIsNotNone(node)
            self.assertEqual(node.session_mode, "auto")
            self.assertEqual(node.started_at, 0.0)
            self.assertEqual(node.finished_at, 0.0)
            self.assertEqual(node.duration_ms, 0)
            self.assertEqual(node.input_tokens, 0)
            self.assertEqual(node.cached_input_tokens, 0)
            self.assertEqual(node.output_tokens, 0)
            self.assertEqual(node.model, "")
            self.assertEqual(node.host, "")
            self.assertEqual(node.attempt, 1)
            self.assertEqual(node.rotation_reason, "")
            self.assertEqual(node.handoff_id, "")

            updated = migrated.update_node(
                "n1",
                session_mode="fresh",
                started_at=100.5,
                finished_at=105.75,
                duration_ms=5250,
                input_tokens=1200,
                cached_input_tokens=800,
                output_tokens=300,
                model="test-model",
                host="test-host",
                attempt=2,
                rotation_reason="new_turn_task_isolation",
                handoff_id="ho_1234",
            )
            self.assertEqual(updated.session_mode, "fresh")
            self.assertEqual(updated.duration_ms, 5250)
            self.assertEqual(updated.cached_input_tokens, 800)
            self.assertEqual(updated.handoff_id, "ho_1234")
        finally:
            migrated.close()

        # Re-opening must be 100% idempotent and preserve migrated data.
        reopened = OrchestrationStore(legacy_db)
        try:
            again = reopened.get_node("n1")
            self.assertEqual(again.duration_ms, 5250)
            self.assertEqual(again.rotation_reason, "new_turn_task_isolation")
            self.assertEqual(again.attempt, 2)
        finally:
            reopened.close()

    def test_task_node_session_mode_validation_and_roundtrip(self):
        for mode in ("auto", "fresh", "continue"):
            node = TaskNode("n-" + mode, session_mode=mode, duration_ms=42, attempt=3)
            restored = TaskNode.from_dict(json.loads(json.dumps(node.to_dict())))
            self.assertEqual(restored, node)
        with self.assertRaises(ValueError):
            TaskNode("bad", session_mode="invalid")

    def test_blackboard_overwrite_versioning_and_prompt_formatting(self):
        empty = context_store.get_blackboard(self.store, "sess-a")
        self.assertEqual(empty["version"], 0)
        self.assertEqual(context_store.format_blackboard_prompt(empty), "")

        v1 = context_store.update_blackboard(
            self.store,
            "sess-a",
            {"goals": ["Ship P0-1"], "constraints": ["No regex in kernel", "No regex in kernel"]},
            updated_by="lead",
        )
        self.assertEqual(v1["version"], 1)
        self.assertEqual(v1["goals"], ["Ship P0-1"])
        self.assertEqual(v1["constraints"], ["No regex in kernel"])
        self.assertEqual(v1["decisions"], [])

        v2 = context_store.update_blackboard(
            self.store,
            "sess-a",
            {"decisions": ["Use SQLite WAL"], "open_risks": ["Legacy DB migration"]},
            updated_by="lead",
        )
        self.assertEqual(v2["version"], 2)
        # Untouched keys remain intact; patched keys overwrite cleanly.
        self.assertEqual(v2["goals"], ["Ship P0-1"])
        self.assertEqual(v2["decisions"], ["Use SQLite WAL"])

        v3 = context_store.update_blackboard(self.store, "sess-a", {"open_risks": []}, updated_by="lead")
        self.assertEqual(v3["version"], 3)
        self.assertEqual(v3["open_risks"], [])

        prompt = context_store.format_blackboard_prompt(v3)
        self.assertIn("[共享白板 v3]", prompt)
        self.assertIn("Ship P0-1", prompt)
        self.assertIn("Use SQLite WAL", prompt)
        self.assertNotIn("未决风险", prompt)

        # Other session remains isolated.
        self.assertEqual(context_store.get_blackboard(self.store, "sess-b")["version"], 0)

        with self.assertRaises(ValueError):
            context_store.update_blackboard(self.store, "sess-a", {"unknown_key": ["x"]})
        with self.assertRaises(ValueError):
            context_store.update_blackboard(self.store, "sess-a", {"goals": [123]})

    def test_sync_spec_replaces_declared_contract_fields_and_is_idempotent(self):
        initial = context_store.update_blackboard(self.store, "sess-a", dict(
            decisions=["keep decision"], contracts=["general invariant"], constraints=["general constraint"]))
        first = context_store.sync_spec_to_blackboard(self.store, "sess-a", dict(
            essence="task", invariants=["first invariant"], file_boundaries=["src/old.py"], verify_commands=["run old"]))
        second_spec = dict(essence="task", invariants=["new invariant"],
                           file_boundaries=["src/new.py"], verify_commands=["run new"])
        second = context_store.sync_spec_to_blackboard(self.store, "sess-a", second_spec)
        self.assertEqual(second["contracts"], ["general invariant", "first invariant", "new invariant", "boundary: src/new.py"])
        self.assertEqual(second["constraints"], ["general constraint", "verify: run new"])
        self.assertEqual(second["decisions"], initial["decisions"])
        self.assertEqual(second["version"], first["version"] + 1)
        self.assertEqual(context_store.sync_spec_to_blackboard(self.store, "sess-a", second_spec), second)
        # Missing fields preserve the corresponding contract; explicit empties clear it.
        self.assertEqual(context_store.sync_spec_to_blackboard(self.store, "sess-a", {"essence": "task"}), second)
        partial = context_store.sync_spec_to_blackboard(self.store, "sess-a", {"file_boundaries": []})
        self.assertEqual(partial["contracts"], second["contracts"][:-1])
        self.assertEqual(partial["constraints"], second["constraints"])
        cleared = context_store.sync_spec_to_blackboard(self.store, "sess-a", {"verify_commands": []})
        self.assertEqual(cleared["constraints"], ["general constraint"])
        self.assertEqual(cleared["contracts"], partial["contracts"])

    def test_clear_blackboard_contract_preserves_context_and_noop_version(self):
        before = context_store.update_blackboard(self.store, "sess-a", dict(
            goals=["goal"], decisions=["decision"], excluded_paths=["excluded"], open_risks=["risk"],
            contracts=["boundary: src/old.py", "invariant"], constraints=["verify: run old", "constraint"]))
        after = context_store.clear_blackboard_contract(self.store, "sess-a", updated_by="finisher")
        self.assertEqual(after["version"], before["version"] + 1)
        self.assertEqual(after["updated_by"], "finisher")
        self.assertEqual(after["contracts"], ["invariant"])
        self.assertEqual(after["constraints"], ["constraint"])
        for key in ("goals", "decisions", "excluded_paths", "open_risks"):
            self.assertEqual(after[key], before[key])
        self.assertEqual(context_store.clear_blackboard_contract(self.store, "sess-a", updated_by="ignored"), after)
        self.assertEqual(context_store.clear_blackboard_contract(self.store, "empty")["version"], 0)
        from tatai.core.orchestration import runtime_bridge
        missing = Path(self.tmp.name) / "missing"
        self.assertIsNone(runtime_bridge.clear_blackboard_contract("sess-a", data_dir=missing))
        self.assertFalse(missing.exists())

    def test_policy_lifecycle_blackboard_zero_duplicate_injection(self):
        bb_text = "[共享白板 v2]\n- 目标: Ship P0-1"
        cold = policy.build_lifecycle_context(
            is_cold_session=True,
            blackboard_text=bb_text,
            blackboard_version=2,
            last_injected_blackboard_version=0,
        )
        self.assertTrue(cold["rules_injected"])
        self.assertTrue(cold["blackboard_injected"])
        self.assertEqual(cold["last_injected_blackboard_version"], 2)
        self.assertIn(bb_text, cold["incremental_context"])
        self.assertLessEqual(len(cold["static_rules"]), policy.COLD_RULES_CHAR_BUDGET)

        # Hot step with same blackboard version -> zero duplicate injection.
        hot_same = policy.build_lifecycle_context(
            is_cold_session=False,
            session_rotated=False,
            compaction_count=1,
            last_injected_compaction_count=1,
            blackboard_text=bb_text,
            blackboard_version=2,
            last_injected_blackboard_version=2,
            incremental_ledger="delta-1",
        )
        self.assertFalse(hot_same["rules_injected"])
        self.assertFalse(hot_same["blackboard_injected"])
        self.assertEqual(hot_same["static_rules"], "")
        self.assertEqual(hot_same["incremental_context"], "delta-1")
        self.assertEqual(hot_same["last_injected_blackboard_version"], 2)

        # Hot step with bumped blackboard version -> injects blackboard only, not static rules.
        bb_v3 = "[共享白板 v3]\n- 目标: Ship P0-1 + P0-2"
        hot_bumped = policy.build_lifecycle_context(
            is_cold_session=False,
            compaction_count=1,
            last_injected_compaction_count=1,
            blackboard_text=bb_v3,
            blackboard_version=3,
            last_injected_blackboard_version=2,
            incremental_ledger="delta-2",
        )
        self.assertFalse(hot_bumped["rules_injected"])
        self.assertTrue(hot_bumped["blackboard_injected"])
        self.assertEqual(hot_bumped["static_rules"], "")
        self.assertIn(bb_v3, hot_bumped["incremental_context"])
        self.assertEqual(hot_bumped["last_injected_blackboard_version"], 3)

        # Session rotation / compaction re-injects even when version is unchanged.
        rotated = policy.build_lifecycle_context(
            session_rotated=True,
            blackboard_text=bb_v3,
            blackboard_version=3,
            last_injected_blackboard_version=3,
        )
        self.assertTrue(rotated["blackboard_injected"])
        self.assertIn(bb_v3, rotated["incremental_context"])

        for invalid in (-1, True, "2"):
            with self.assertRaises(ValueError):
                policy.build_lifecycle_context(blackboard_version=invalid)

    def test_lossless_handoff_pack_and_cross_session_isolation(self):
        long_reply = "LINE-" + ("x" * 12000) + "-END"
        long_spec = "SPEC-" + ("y" * 5000) + "-TAIL"
        index = context_store.write_handoff_pack(
            self.store,
            "sess-a",
            artifacts_root=self.artifacts_root,
            run_id="run-a",
            from_role="investigator",
            to_role="architect",
            brief="Root cause found in session rotation logic",
            raw_reply=long_reply,
            spec_text=long_spec,
            changed_files=["tatai/core/orchestration/store.py"],
            verified_facts=["reuse_within_turn skipped turn_start_seq"],
            excluded_paths=["tatai/hosts/"],
            open_questions=["Keep legacy fallback?"],
            from_worker_session_id="worker-123",
            ledger_seq=42,
        )
        self.assertTrue(index["handoff_id"].startswith("ho_"))
        self.assertTrue(os.path.isfile(index["artifact_path"]))
        self.assertEqual(os.stat(index["artifact_path"]).st_mode & 0o777, 0o600)
        self.assertEqual(index["changed_files"], ["tatai/core/orchestration/store.py"])

        # Same-session readback is 100% lossless.
        pack = context_store.read_handoff_pack(self.store, "sess-a", index["handoff_id"])
        self.assertEqual(pack["raw_reply"], long_reply)
        self.assertEqual(pack["spec_text"], long_spec)
        self.assertEqual(pack["verified_facts"], ["reuse_within_turn skipped turn_start_seq"])
        self.assertEqual(pack["ledger_seq"], 42)

        # Unified read_context supports handoff, handoff_list, blackboard, and node_receipt.
        ctx_ho = context_store.read_context(self.store, "sess-a", kind="handoff", handoff_id=index["handoff_id"])
        self.assertEqual(ctx_ho["handoff"]["raw_reply"], long_reply)

        ctx_list = context_store.read_context(self.store, "sess-a", kind="handoff_list", run_id="run-a")
        self.assertEqual(len(ctx_list["handoffs"]), 1)
        self.assertEqual(ctx_list["handoffs"][0]["handoff_id"], index["handoff_id"])
        self.assertEqual(context_store.read_context(self.store, "sess-b", kind="handoff_list")["handoffs"], [])

        # Node receipt lookup and session isolation.
        self.store.add_nodes("run-a", [TaskNode("node-a", role_id="dev", status=NodeStatus.COMPLETED,
                                                receipt=StepReceipt(node_id="node-a", summary="all green"))])
        ctx_node = context_store.read_context(self.store, "sess-a", kind="node_receipt", node_id="node-a")
        self.assertEqual(ctx_node["receipt"]["summary"], "all green")
        ctx_run = context_store.read_context(self.store, "sess-a", kind="node_receipt", run_id="run-a")
        self.assertEqual(len(ctx_run["nodes"]), 1)

        # Cross-session access MUST fail with PermissionError.
        with self.assertRaises(PermissionError):
            context_store.read_handoff_pack(self.store, "sess-b", index["handoff_id"])
        with self.assertRaises(PermissionError):
            context_store.read_context(self.store, "sess-b", kind="handoff", handoff_id=index["handoff_id"])
        with self.assertRaises(PermissionError):
            context_store.read_context(self.store, "sess-b", kind="node_receipt", node_id="node-a")
        with self.assertRaises(PermissionError):
            context_store.read_context(self.store, "sess-b", kind="node_receipt", run_id="run-a")

    def test_mcp_new_tools_permissions_and_session_mode(self):
        # Non-team session stays fail-closed.
        for is_coord in (True, False):
            self.assertEqual(control_mcp.tools_for_context(is_team_session=False, is_coordinator=is_coord), [])
            for tool_name in ("tower_read_context", "tower_update_blackboard"):
                ok, payload = control_mcp.validate_tool_call(
                    tool_name, {"kind": "blackboard"}, is_team_session=False, is_coordinator=is_coord
                )
                self.assertFalse(ok)
                self.assertEqual(payload["error"], "permission_denied")

        coord_names = {t["name"] for t in control_mcp.tools_for_context(is_team_session=True, is_coordinator=True)}
        worker_names = {t["name"] for t in control_mcp.tools_for_context(is_team_session=True, is_coordinator=False)}
        self.assertIn("tower_read_context", coord_names)
        self.assertIn("tower_update_blackboard", coord_names)
        self.assertNotIn("tower_submit_result", coord_names)
        self.assertEqual(worker_names, {"tower_submit_result", "tower_read_context"})

        # Worker can read context, cannot update blackboard.
        self.assertTrue(control_mcp.validate_tool_call(
            "tower_read_context", {"kind": "blackboard"}, is_team_session=True, is_coordinator=False
        )[0])
        ok, payload = control_mcp.validate_tool_call(
            "tower_update_blackboard", {"goals": ["hack"]}, is_team_session=True, is_coordinator=False
        )
        self.assertFalse(ok)
        self.assertEqual(payload["error"], "permission_denied")

        # Schema validation for tower_read_context and tower_update_blackboard.
        self.assertTrue(control_mcp.validate_tool_call(
            "tower_read_context", {"kind": "handoff", "handoff_id": "ho_1"},
            is_team_session=True, is_coordinator=True
        )[0])
        self.assertFalse(control_mcp.validate_tool_call(
            "tower_read_context", {"kind": "handoff"}, is_team_session=True, is_coordinator=True
        )[0])
        self.assertFalse(control_mcp.validate_tool_call(
            "tower_read_context", {"kind": "node_receipt"}, is_team_session=True, is_coordinator=True
        )[0])
        self.assertTrue(control_mcp.validate_tool_call(
            "tower_read_context", {"kind": "node_receipt", "node_id": "n1"},
            is_team_session=True, is_coordinator=False
        )[0])
        self.assertTrue(control_mcp.validate_tool_call(
            "tower_update_blackboard", {"goals": ["g1"], "decisions": ["d1"]},
            is_team_session=True, is_coordinator=True
        )[0])
        self.assertFalse(control_mcp.validate_tool_call(
            "tower_update_blackboard", {}, is_team_session=True, is_coordinator=True
        )[0])
        self.assertFalse(control_mcp.validate_tool_call(
            "tower_update_blackboard", {"bogus": ["x"]}, is_team_session=True, is_coordinator=True
        )[0])

        # session_mode validation on tower_dispatch_tasks.
        for mode in ("auto", "fresh", "continue"):
            ok, _ = control_mcp.validate_tool_call(
                "tower_dispatch_tasks",
                {"tasks": [{"task_kind": "code", "side_effect_class": "local_isolated_write",
                            "brief": "implement", "session_mode": mode}]},
                is_team_session=True, is_coordinator=True,
            )
            self.assertTrue(ok)
        ok, _ = control_mcp.validate_tool_call(
            "tower_dispatch_tasks",
            {"tasks": [{"task_kind": "code", "side_effect_class": "local_isolated_write",
                        "brief": "implement", "session_mode": "bogus"}]},
            is_team_session=True, is_coordinator=True,
        )
        self.assertFalse(ok)

    def test_publish_spec_syncs_blackboard_and_read_context_spec(self):
        from tatai.core.orchestration import runtime_bridge

        spec_args = {
            "essence": "Allow family members to edit shared bills and view per-member recap",
            "invariants": ["Unchanged fields must not trigger classification confirmation"],
            "root_cause_or_exception": "New feature contract",
            "file_boundaries": ["server/family_bill_edit.py", "ios/FamilyBillEditView.swift"],
            "verify_commands": ["pytest server/tests/test_family_bill_edit.py"],
        }
        data_dir = Path(self.tmp.name)
        rb_store_path = data_dir / "orchestration.sqlite3"
        rb_store = OrchestrationStore(str(rb_store_path))
        try:
            context_store.update_blackboard(
                rb_store, "sess-spec", {"decisions": ["Keep delete owner-only"]}, updated_by="coord"
            )
            rb_store.create_run(RunRecord("sess-spec:r1", "sess-spec", coordinator_role="coord"))
            rb_store.add_nodes("sess-spec:r1", [TaskNode("n1", role_id="reviewer", task_kind="review")])
            coord_tok = rb_store.issue_step_token("sess-spec:r1", "sess-spec", "", "coord", True)
            worker_tok = rb_store.issue_step_token("sess-spec:r1", "sess-spec", "n1", "reviewer", False)
        finally:
            rb_store.close()

        pub = runtime_bridge.invoke_control(coord_tok, "tower_publish_spec", spec_args, data_dir=data_dir)
        self.assertTrue(pub["ok"], pub)

        bb_ctx = runtime_bridge.get_blackboard_context("sess-spec", data_dir=data_dir)
        bb = bb_ctx["blackboard"]
        self.assertIn("Keep delete owner-only", bb["decisions"])
        self.assertIn(spec_args["essence"], bb["goals"])
        self.assertIn(spec_args["invariants"][0], bb["contracts"])
        self.assertIn("boundary: server/family_bill_edit.py", bb["contracts"])
        self.assertIn("verify: pytest server/tests/test_family_bill_edit.py", bb["constraints"])

        # Worker/reviewer can read verbatim published spec via tower_read_context(kind="spec").
        read_res = runtime_bridge.invoke_control(worker_tok, "tower_read_context", {"kind": "spec"}, data_dir=data_dir)
        self.assertTrue(read_res["ok"], read_res)
        self.assertEqual(read_res["kind"], "spec")
        self.assertEqual(read_res["run_id"], "sess-spec:r1")
        self.assertEqual(read_res["spec"], spec_args)

        # Cross-session spec read with explicit run_id fails with PermissionError.
        rb_store = OrchestrationStore(str(rb_store_path))
        try:
            with self.assertRaises(PermissionError):
                context_store.read_context(rb_store, "other-sess", kind="spec", run_id="sess-spec:r1")
        finally:
            rb_store.close()

    def test_context_store_architecture_red_lines(self):
        path = Path(__file__).resolve().parents[1] / "tatai/core/orchestration/context_store.py"
        source = path.read_text(encoding="utf-8")
        self.assertLessEqual(len(source.splitlines()), 650)
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.assertLessEqual(node.end_lineno - node.lineno + 1, 120, node.name)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name, "re")
                    self.assertFalse(alias.name.startswith("tatai.hosts"))
                    self.assertNotIn("team_orchestrator", alias.name)
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                self.assertNotEqual(mod, "re")
                self.assertFalse(mod.startswith("tatai.hosts"))
                self.assertNotIn("team_orchestrator", mod)
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                self.assertNotIn("<tower-", node.value)
                self.assertNotIn(node.value.lower(), ("codex", "claude", "antigravity", "3-1", "2-2", "2-1", "1-2"))


if __name__ == "__main__":
    unittest.main()
