import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tatai.core.capability_sync import projector


class CapabilitySyncProjectorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.backups = self.base / "dedup-backups"
        self.hosts = {host: self.base / host / "skills" for host in ("codex", "agents", "claude")}
        self.ledger = {}
        self.source = self.skill(self.base / "repos" / "company" / "skills" / "example")

    def skill(self, path, content="original"):
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text(content)
        return path

    def project(self, sources=None, **options):
        return projector.project_skills(
            {"example": self.source} if sources is None else sources,
            host_roots=self.hosts, managed_links=self.ledger, backup_root=self.backups,
            **options,
        )

    def dedup(self, sources=None, **options):
        return projector.consolidate_duplicates(
            canonical_skills={"example": self.source} if sources is None else sources,
            host_roots=self.hosts, managed_links=self.ledger, backup_root=self.backups,
            **options,
        )

    def uninstall(self, **options):
        return projector.uninstall_managed_projections(managed_links=self.ledger, **options)

    def test_project_update_reconcile_remote_deletion_and_leave_user_skill(self):
        personal = self.skill(self.base / "repos" / "personal" / "skills" / "example")
        user_skill = self.skill(self.hosts["codex"] / "other")
        report = self.project()
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(report["projected"]), 3)
        for root in self.hosts.values():
            self.assertEqual((root / "example").readlink(), self.source)
        self.assertEqual(self.project()["projected"], [])

        report = self.project({"example": personal})
        self.assertEqual(report["errors"], [])
        for root in self.hosts.values():
            self.assertEqual((root / "example").readlink(), personal)

        report = self.project({})
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(report["removed"]), 3)
        self.assertFalse(self.ledger)
        self.assertEqual((user_skill / "SKILL.md").read_text(), "original")

    def test_physical_duplicate_is_fully_backed_up_and_restored(self):
        existing = self.skill(self.hosts["codex"] / "example")
        (existing / "__pycache__").mkdir()
        (existing / "__pycache__" / "keep.pyc").write_bytes(b"cache")
        run = self.project()
        self.assertEqual(run["errors"], [])
        self.assertEqual(run["cleaned_count"], 1)
        self.assertEqual(run["released_bytes"], len(b"originalcache"))
        self.assertEqual(existing.readlink(), self.source)
        backup = Path(run["backup_path"]) / "codex" / "example"
        self.assertEqual((backup / "__pycache__" / "keep.pyc").read_bytes(), b"cache")

        report = self.uninstall(restore_backup_dir=Path(run["backup_path"]))
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["restored"], [str(existing)])
        self.assertEqual(len(report["removed"]), 2)
        self.assertFalse(self.ledger)
        self.assertFalse(existing.is_symlink())
        self.assertEqual((existing / "__pycache__" / "keep.pyc").read_bytes(), b"cache")

    def test_divergent_copies_are_reported_and_require_explicit_replacement(self):
        local = self.skill(self.hosts["codex"] / "example", "local edits")
        report = self.dedup(adopt_divergent_to_canonical=False)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["cleaned_count"], 0)
        conflict, = report["divergent_conflicts"]
        self.assertEqual(conflict["reason"], "different_content")
        self.assertFalse(conflict["displaced"])
        self.assertEqual((Path(conflict["backup_path"]) / "SKILL.md").read_text(), "local edits")
        self.assertFalse(local.is_symlink())
        repeated = self.project(force_replace_duplicates=False)
        self.assertEqual(repeated["divergent_conflicts"], [conflict])
        self.assertIsNone(repeated["backup_path"])
        report = self.dedup()
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["divergent_conflicts"][0]["displaced"])
        self.assertEqual(local.readlink(), self.source)
        self.assertEqual((Path(report["backup_path"]) / "codex" / "example" / "SKILL.md").read_text(),
                         "local edits")

    def test_upstream_identical_duplicates_use_anchor_and_divergence_uses_newest_entity(self):
        for root in self.hosts.values():
            self.skill(root / "bytedcli")
        older = self.skill(self.hosts["codex"] / "lark", "one")
        newest = self.skill(self.hosts["agents"] / "lark", "two")
        outside = self.skill(self.base / "outside-lark", "three")
        os.utime(older / "SKILL.md", ns=(1, 1))
        os.utime(newest / "SKILL.md", ns=(2, 2))
        os.utime(outside / "SKILL.md", ns=(3, 3))
        alias = self.hosts["claude"] / "lark"
        alias.symlink_to(outside)
        report = self.dedup()
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["cleaned_count"], 4)
        self.assertEqual(len(report["divergent_conflicts"]), 2)
        self.assertEqual(older.readlink(), newest)
        self.assertEqual(alias.readlink(), newest)
        conflicts = {row["host"]: row for row in report["divergent_conflicts"]}
        self.assertTrue(all(row["displaced"] and row["active_source"] == str(newest)
                            for row in conflicts.values()))
        self.assertEqual((Path(conflicts["codex"]["backup_path"]) / "SKILL.md").read_text(), "one")
        self.assertEqual(Path(conflicts["claude"]["backup_path"]).readlink(), outside)
        self.assertEqual((Path(conflicts["claude"]["referent_backup"]) / "SKILL.md").read_text(), "three")
        anchor = self.hosts["agents"] / "bytedcli"
        self.assertFalse(anchor.is_symlink())
        for host in ("codex", "claude"):
            self.assertEqual((self.hosts[host] / "bytedcli").readlink(), anchor)
            self.assertFalse((Path(report["backup_path"]) / host / "bytedcli").is_symlink())
        self.assertEqual(self.project({})["removed"], [])
        self.assertEqual(len(self.uninstall()["removed"]), 4)
        self.assertTrue(anchor.is_dir())

    def test_antigravity_projects_canonical_and_upstream_pass_excludes_canonical(self):
        self.hosts["antigravity"] = self.base / ".gemini/config/skills"
        existing = self.skill(self.hosts["antigravity"] / "example")
        report = self.project()
        self.assertEqual(existing.readlink(), self.source)
        self.assertEqual((Path(report["backup_path"]) / "antigravity/example/SKILL.md").read_text(), "original")

        existing.unlink()
        self.skill(existing, "local changes")
        self.skill(self.hosts["antigravity"] / "upstream")
        anchor = self.skill(self.hosts["agents"] / "upstream")
        report = self.dedup(include_canonical=False)
        self.assertEqual(report["divergent_conflicts"], [])
        self.assertEqual((existing / "SKILL.md").read_text(), "local changes")
        self.assertEqual((self.hosts["antigravity"] / "upstream").readlink(), anchor)
        self.assertEqual((Path(report["backup_path"]) / "antigravity/upstream/SKILL.md").read_text(),
                         "original")

    def test_retention_prunes_older_runs_and_ignores_unrelated_directories(self):
        self.backups.mkdir()
        unrelated = self.backups / "keep"
        unrelated.mkdir()
        local = self.hosts["codex"] / "example"
        runs = []
        for number in range(3):
            self.skill(local)
            (local / ".DS_Store").write_text(str(number))
            report = self.dedup(backup_retention=2, adopt_divergent_to_canonical=True)
            self.assertEqual(report["errors"], [])
            runs.append(Path(report["backup_path"]))
            self.assertEqual(self.uninstall()["errors"], [])
        self.assertEqual(set(self.backups.iterdir()), {unrelated, *runs[1:]})

    def test_uninstall_and_remote_delete_leave_user_replacements(self):
        self.project()
        replaced = self.hosts["codex"] / "example"
        user_link = replaced.with_name("user-link")
        user_link.symlink_to(self.source)
        user_link.replace(replaced)
        changed = self.hosts["agents"] / "example"
        changed.unlink()
        self.skill(changed, "user changed")
        self.assertEqual(len(self.project({})["removed"]), 1)
        self.assertEqual(replaced.readlink(), self.source)
        self.assertEqual((changed / "SKILL.md").read_text(), "user changed")
        self.assertEqual(self.uninstall()["removed"], [])

    def test_external_link_target_stays_intact_and_restore_preserves_link_text(self):
        outside = self.skill(self.base / "outside", "unique")
        self.hosts["codex"].mkdir(parents=True)
        local = self.hosts["codex"] / "example"
        original_link = os.path.relpath(outside, local.parent)
        local.symlink_to(original_link)
        report = self.project(force_replace_duplicates=False)
        self.assertEqual(report["errors"], [])
        self.assertEqual(os.readlink(local), original_link)
        self.assertEqual(report["divergent_conflicts"][0]["reason"], "different_content")

        (outside / "SKILL.md").write_text("original")
        report = self.project()
        self.assertEqual(report["errors"], [])
        self.assertEqual(os.readlink(local), str(self.source))
        restore = self.uninstall(restore_backup_dir=report["backup_path"])
        self.assertEqual(restore["errors"], [])
        self.assertEqual(os.readlink(local), original_link)
        self.assertEqual((outside / "SKILL.md").read_text(), "original")

    def test_unknown_link_to_non_skill_directory_is_backed_up_and_replaced(self):
        self.hosts["codex"].mkdir(parents=True)
        local = self.hosts["codex"] / "example"
        local.symlink_to(self.base)
        report = self.project()
        self.assertEqual(report["cleaned_count"], 1)
        self.assertEqual(report["divergent_conflicts"][0]["reason"], "unsafe_or_unreadable_content")
        self.assertEqual(local.readlink(), self.source)
        self.assertEqual(Path(report["divergent_conflicts"][0]["backup_path"]).readlink(), self.base)

    def test_placeholder_file_is_backed_up_and_can_be_restored_on_uninstall(self):
        local = self.hosts["codex"] / "example"
        local.parent.mkdir(parents=True)
        local.write_bytes(b"placeholder")
        report = self.project()
        conflict, = report["divergent_conflicts"]
        self.assertTrue(conflict["displaced"])
        self.assertEqual(local.readlink(), self.source)
        self.assertEqual(Path(conflict["backup_path"]).read_bytes(), b"placeholder")
        self.assertEqual(self.uninstall(restore_backup_dir=report["backup_path"])["restored"], [str(local)])
        self.assertEqual(local.read_bytes(), b"placeholder")

    def test_internal_link_preserved_and_external_nested_link_rejected(self):
        self.source.joinpath("reference").symlink_to("SKILL.md")
        copy = self.skill(self.hosts["codex"] / "example")
        copy.joinpath("reference").symlink_to("SKILL.md")
        report = self.project()
        self.assertEqual(report["errors"], [])
        self.assertEqual(copy.readlink(), self.source)
        self.assertEqual((Path(report["backup_path"]) / "codex/example/reference").readlink(),
                         Path("SKILL.md"))
        self.source.joinpath("escape").symlink_to(self.base)
        report = self.project()
        self.assertEqual(len(report["errors"]), 1)
        self.assertEqual(report["projected"], [])

    def test_shared_host_root_is_projected_once_and_external_root_is_rejected(self):
        shared = self.hosts["agents"]
        shared.mkdir(parents=True)
        alias = self.hosts["codex"]
        alias.parent.mkdir()
        alias.symlink_to(os.path.relpath(shared, alias.parent))
        report = self.project()
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(report["projected"]), 2)
        self.assertTrue((alias / "example").is_symlink())
        self.assertEqual(self.dedup()["errors"], [])

        outside = self.base / "outside"
        outside.mkdir()
        alias.unlink()
        alias.symlink_to(outside)
        report = self.project()
        self.assertEqual(len(report["errors"]), 1)
        self.assertEqual(list(outside.iterdir()), [])

    def test_symlinked_host_ancestor_is_rejected_on_projection_and_uninstall(self):
        self.project()
        parent = self.hosts["codex"].parent
        moved = parent.with_name("moved")
        parent.rename(moved)
        parent.symlink_to(moved)
        report = self.uninstall()
        self.assertEqual(len(report["errors"]), 1)
        self.assertEqual(len(report["removed"]), 2)
        self.assertTrue((moved / "skills/example").is_symlink())
        report = self.project()
        self.assertEqual(len(report["errors"]), 1)
        self.assertEqual(len(report["projected"]), 2)

    def test_failed_atomic_rename_leaves_original_and_backup(self):
        local = self.skill(self.hosts["codex"] / "example")
        with patch.object(projector, "_rename", side_effect=OSError("injected")):
            report = self.project()
        self.assertEqual(len(report["errors"]), 1)
        self.assertEqual(report["cleaned_count"], 0)
        self.assertFalse(local.is_symlink())
        self.assertEqual((local / "SKILL.md").read_text(), "original")
        self.assertEqual((Path(report["backup_path"]) / "codex/example/SKILL.md").read_text(),
                         "original")
        self.assertEqual(list(local.parent.iterdir()), [local])


if __name__ == "__main__":
    unittest.main()
