from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
import sys
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import unittest
from unittest.mock import Mock, patch

import wtdeck
import wtdeck_cleanup as cleanup


class CleanupIntegration(unittest.TestCase):
    def test_disposable_worktree(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ), patch.multiple(
                cleanup, ROOT=None, VOLUME_LOG=None, docker=None, in_use=None):
            isolate = patch.object(cleanup.storage, "DATA", Path(tmp) / "state")
            isolate.start()
            self.addCleanup(isolate.stop)
            inspect_tree = cleanup.inspect_tree
            base = Path(tmp).resolve()
            os.environ.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
                              PATH=str(base) + ":" + os.environ["PATH"])
            fake = base / "gh"
            fake.write_text('#!/bin/sh\nprintf "%s" "$FAKE_GH"\n')
            fake.chmod(0o700)
            repo = base / "repo"
            repo.mkdir()
            tree = base / "scratch-TEST"

            def run(*args, cwd=tree):
                return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()

            run("init", "-q", "-b", "main", cwd=repo)
            (repo / ".gitignore").write_text("ignored/\nnode_modules/\n__pycache__/\n*.pyc\n.ruff_cache/\n.pytest_cache/\nsettings.py\n.env\n*.log\n")
            (repo / "settings.py.default").write_text("original")
            run("add", ".gitignore", "settings.py.default", cwd=repo)
            run("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "base", cwd=repo)
            run("remote", "add", "origin", "git@github.com:example/demo.git", cwd=repo)
            run("worktree", "add", "-q", "-b", "issue/test", str(tree), cwd=repo)
            head = run("rev-parse", "HEAD")
            now = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=8)
            merged = dict(headRefName="issue/test", headRefOid=head, isCrossRepository=False, state="MERGED",
                          mergedAt=(now - timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%SZ"))

            def check(status, prs=[merged], when=now, path=tree):
                os.environ["FAKE_GH"] = json.dumps(prs)
                actual, why, tip = inspect_tree(path, when)
                assert (actual, tip) == (status, head), (status, actual, why)

            check("eligible")
            check("keep", path=repo)
            check("keep", when=now - timedelta(seconds=1))
            check("keep", [merged, merged])
            for key, value in (("state", "OPEN"), ("state", "CLOSED"), ("isCrossRepository", True),
                               ("headRefName", "other"), ("headRefOid", "1"*40)):
                check("keep", [dict(merged, **{key: value})])
            check("keep", [], now - timedelta(days=2))
            (tree / "ignored").mkdir()
            check("eligible")
            secret = tree / "ignored" / "secret"
            secret.touch()
            check("keep")
            check("remind", [])
            secret.unlink()
            scratch = tree / "new"
            scratch.touch()
            check("keep")
            run("add", "new")
            check("keep")
            run("restore", "--staged", "new")
            scratch.unlink()
            for flag in ("assume-unchanged", "skip-worktree"):
                run("update-index", "--" + flag, ".gitignore")
                check("keep")
                run("update-index", "--no-" + flag, ".gitignore")
            (tree / ".gitignore").write_text("changed")
            check("keep")
            run("restore", ".gitignore")
            run("worktree", "lock", str(tree), cwd=repo)
            check("keep")
            run("worktree", "unlock", str(tree), cwd=repo)
            run("config", "branch.issue/test.remote", "missing")
            run("config", "branch.issue/test.merge", "refs/heads/issue/test")
            check("keep")
            run("config", "branch.issue/test.remote", "origin")
            run("config", "branch.issue/test.merge", "refs/heads/other")
            check("keep")
            run("config", "branch.issue/test.merge", "refs/heads/issue/test")
            check("eligible")
            run("config", "core.sparseCheckout", "true")
            check("keep")
            run("config", "core.sparseCheckout", "false")
            run("switch", "-q", "--detach")
            check("keep")

            run("switch", "-q", "issue/test")
            # A new ignored file arriving during the activity probe must still protect the checkout.
            sandbox = base / ".worktrees"
            destination = sandbox / "demo" / tree.name
            destination.parent.mkdir(parents=True)
            run("worktree", "move", str(tree), str(destination), cwd=repo)
            check_tree = cleanup.check
            job = vars(cleanup)
            job["ROOT"] = sandbox
            job["VOLUME_LOG"] = base / "volumes.jsonl"
            cid, nid = "a"*64, "b"*64
            labels = {"com.docker.compose.project": "test", "com.docker.compose.service": "postgres",
                      "com.docker.compose.project.working_dir": str(destination),
                      "com.docker.compose.project.config_files": str(destination / "compose.yaml")}
            volume = {"Type": "volume", "Name": "anon", "Destination": "/db"}
            container = [cid, "/test-db", "exited", labels, [volume], {}, "test_default", False, "start"]
            network = [nid, "test_default", {"com.docker.compose.project": "test",
                       "com.docker.compose.network": "default"}, {}, "bridge", "local"]
            rows = {"container": [container], "network": [network]}
            removals = []

            def docker(kind, action, *args):
                if kind == "context":
                    return [job["DOCKER_SOCKET"]]
                if action == "ls":
                    return [row[0] for row in rows[kind]]
                if action == "inspect":
                    return [json.dumps(row) for row in rows[kind]]
                assert action == "rm" and args == (rows[kind][0][0],)
                assert job["VOLUME_LOG"].is_file()
                removals.append(kind)
                rows[kind].clear()
                return []

            job["docker"] = docker
            merged["mergedAt"] = "2020-01-01T00:00:00Z"
            os.environ["FAKE_GH"] = json.dumps([merged])
            def writer(path, **kwargs):
                (path / "ignored").mkdir(exist_ok=True)
                (path / "ignored" / "new").touch()
                return False
            job["in_use"] = writer
            assert check_tree(destination, True)[0] == "keep"
            (destination / "ignored" / "new").unlink()
            job["in_use"] = lambda path, **kwargs: False
            plan = cleanup.docker_plan
            for state in ("running", "restarting", "paused", "removing", "dead"):
                container[2] = state
                assert plan(destination) is None
            container[2] = "created"
            assert set(plan(destination).containers) == {cid}
            container[2] = "exited"
            other = ["c"*64, "/other", "exited", {"com.docker.compose.project": "test"}, [], {}, "test_default", False, "start"]
            rows["container"].append(other)
            assert plan(destination) is None
            other[3] = {}
            assert plan(destination).networks == set()
            other[2] = "running"
            for key, subpath in (("working_dir", "services"), ("config_files", "services/compose.yml")):
                other[3] = {"com.docker.compose.project." + key: str(destination / subpath)}
                assert check_tree(destination, True)[0] == "remind"
                assert destination.exists() and not removals
            other[3] = {}
            other[4] = [{"Type": "bind", "Source": ("" if cleanup.LINUX else "/host_mnt") + str(destination / "db")}]
            assert check_tree(destination, True)[0] == "remind"
            rows["container"].pop()
            network[3] = {"another": {}}
            assert plan(destination).networks == set()
            network[3] = {}
            assert check_tree(destination, False) == ("would-remove", "merged 72h+ and clean, containers=1, networks=1")
            assert not removals and not job["VOLUME_LOG"].exists()
            job["docker"] = lambda *args: ["tcp://untrusted"]
            try:
                check_tree(destination, True)
                raise AssertionError("redirected Docker endpoint allowed")
            except RuntimeError as exc:
                assert "endpoint" in str(exc)
            job["docker"] = docker
            rows["container"].clear()
            usage = iter([False, "active pane or open files"])
            job["in_use"] = lambda path, **kwargs: next(usage)
            assert check_tree(destination, True) == ("keep", "active pane or open files")
            job["in_use"] = lambda path, **kwargs: False
            rows["container"].append(container)
            assert destination.exists() and not removals
            for file in ("__pycache__/x.pyc", "x.pyc", ".ruff_cache/cache", ".pytest_cache/data",
                         "node_modules/project/index.js", "settings.py"):
                name = destination / file
                name.parent.mkdir(exist_ok=True, parents=True)
                name.write_text("original")
            self.assertEqual(check_tree(destination, False)[0], "would-remove")
            settings = destination / "settings.py"
            settings.write_text("custom")
            self.assertEqual(check_tree(destination, True)[0], "keep")
            settings.write_text("original")
            secret = destination / ".env"
            secret.touch()
            self.assertEqual(check_tree(destination, True)[0], "keep")
            secret.unlink()
            self.assertFalse(removals)
            self.assertTrue(destination.exists())
            with patch.object(sys, "argv", ["wtdeck", "cleanup"]), redirect_stdout(StringIO()) as out:
                self.assertEqual(wtdeck.main(), 0)
                self.assertIn("would-remove", out.getvalue())
                self.assertTrue(destination.exists())
                self.assertFalse(removals)
            with patch.object(sys, "argv", ["wtdeck", "cleanup", "--apply"]), redirect_stdout(StringIO()) as out:
                self.assertEqual(wtdeck.main(), 0)
                self.assertIn("removed", out.getvalue())
            assert removals == ["container", "network"]
            assert json.loads(job["VOLUME_LOG"].read_text())["mounts"] == [["/test-db", "/db", "anon"]]
            assert job["VOLUME_LOG"].stat().st_mode & 0o777 == 0o600
            assert not destination.exists() and run("rev-parse", "issue/test", cwd=repo) == head

            manual = base / "outside automatic root"
            run("worktree", "add", "-q", str(manual), "issue/test", cwd=repo)
            self.assertEqual(list(cleanup.decisions(apply=True)), [])
            selection = (str(manual), "issue/test", head)
            with self.assertRaises(ValueError):
                check_tree(manual, True, selection=selection)
            with self.assertRaises(ValueError):
                check_tree(repo, False, selection=(str(repo), "main", head))

            def approve(*args):
                return True
            mismatch = (str(manual), "another", head)
            self.assertEqual(check_tree(manual, True, selection=mismatch, confirm=approve)[0], "keep")

            def changed(*args):
                (manual / "new.pyc").touch()
                return True
            self.assertEqual(check_tree(manual, True, selection=selection, confirm=changed)[0], "keep")

            def changed_docker(*args):
                rows["container"].append([cid, "/db", "exited", dict(labels, **{
                    "com.docker.compose.project.working_dir": str(manual),
                    "com.docker.compose.project.config_files": str(manual / "compose.yaml")}), [], {}, "default", False, "start"])
                return True
            self.assertEqual(check_tree(manual, True, selection=selection, confirm=changed_docker)[0], "remind")
            rows["container"].clear()
            self.assertEqual(removals, ["container", "network"])
            (manual / "errmsg.log").write_text("local")
            self.assertEqual(check_tree(manual, False, selection=selection)[1], "ignored files need review")
            t = wtdeck.Tree(str(manual), "example/demo", "issue/test", head, "linked",
                            prs=[dict(merged, number=1)], cleanup="REVIEW", reason="ignored files need review")
            def start_review():
                task = wtdeck.Removal(t)
                task.thread.start()
                self.addCleanup(task.answer.set)
                self.assertTrue(task.update(1, timeout=10))
                self.assertEqual(task.state, "CONFIRM")
                self.assertIn("  'errmsg.log'", task.lines)
                self.assertFalse(task.key("y", t, 0))
                return task

            with patch.object(wtdeck, "discover", return_value=[t]):
                task = start_review()
                self.assertTrue(task.key("n", t, 2))
                task.thread.join(timeout=10)
                self.assertTrue(manual.exists())
                task = start_review()
                self.assertTrue(task.key("y", t, 1))
                task.begin()
                self.assertFalse(task.key("n", t, 3))
                task.thread.join(timeout=10)
                task.update(4)
                self.assertEqual(task.state, "REMOVED")
                self.assertFalse(task.key("n", t, 4))
            self.assertFalse(manual.exists())
            self.assertEqual(run("rev-parse", "issue/test", cwd=repo), head)


class ManualCandidates(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.repo = root / "repo"
        self.repo.mkdir()
        self.tree = root / "auto/demo/scratch-test"
        self.tree.parent.mkdir(parents=True)
        for mocked in (patch.dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1"),
                       patch.object(cleanup, "ROOT", root / "auto"),
                       patch.object(cleanup.storage, "DATA", root / "state"),
                       patch.object(cleanup, "BACKUPS", root / "backups"),
                       patch.object(cleanup, "in_use", return_value=False),
                       patch.object(cleanup, "docker_plan", return_value=cleanup.DockerPlan())):
            mocked.start()
            self.addCleanup(mocked.stop)
        self.git("init", "-q", "-b", "main")
        (self.repo / ".gitignore").write_text(".env\n.venv/\nnode_modules/\n")
        self.git("add", ".gitignore")
        self.git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "base")
        self.git("remote", "add", "origin", "git@github.com:example/demo.git")
        self.head = self.git("rev-parse", "HEAD")
        self.git("worktree", "add", "-q", "-b", "scratch-test", str(self.tree))
        self.selection = (str(self.tree), "scratch-test", self.head)
        self.pr = dict(number=7, state="MERGED", mergedAt="2020-01-01T00:00:00Z", isCrossRepository=False,
                       headRefOid=self.head, headRefName="scratch-test", url="https://github.com/example/demo/pull/7")

    def git(self, *args):
        return cleanup.git(self.repo, *args).decode().strip()

    def mock_pr_list(self, rows):
        run = subprocess.run

        def commands(args, **kwargs):
            if args[0] == "gh":
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps(rows).encode())
            return run(args, **kwargs)

        return patch.object(cleanup.subprocess, "run", side_effect=commands)

    def test_scratch_confirmation_rechecks_primary_ref(self):
        with self.mock_pr_list([]):
            self.git("update-ref", "refs/remotes/origin/main/old", self.head)
            self.assertEqual(cleanup.scratch_refs(self.tree, self.head), [])
            self.git("update-ref", "refs/remotes/origin/develop", self.head)
            self.assertEqual(cleanup.check(self.tree, True)[0], "keep")
            t = wtdeck.Tree(str(self.tree), "example/demo", "scratch-test", self.head, "linked",
                            prs=[], containers=[], panes=[])
            wtdeck.classify(t, wtdeck.preview(t))
            self.assertEqual(t.primary_refs, ["origin/develop"])
            self.assertEqual((t.cleanup, t.reason), ("REVIEW", "manual confirmation required"))

            def changed(*args):
                self.git("update-ref", "-d", "refs/remotes/origin/develop")
                return True

            self.assertEqual(cleanup.check(self.tree, True, selection=self.selection, confirm=changed)[0], "keep")
            self.assertTrue(self.tree.exists())
            self.git("update-ref", "refs/remotes/origin/develop", self.head)
            self.assertEqual(cleanup.check(self.tree, True, selection=self.selection,
                                           confirm=lambda *args: True)[0], "removed")
            self.assertEqual(self.git("rev-parse", "scratch-test"), self.head)

    def test_detached_commit_requires_proof_and_manual_confirmation(self):
        cleanup.git(self.tree, "switch", "-q", "--detach")
        selection = (str(self.tree), "", self.head)
        pr = dict(self.pr, headRefName="feature", headRefOid="f" * 40, containsCommit=True)
        self.assertEqual(cleanup.check(self.tree, True)[0], "keep")
        for rows in ([], [pr, pr], [dict(pr, containsCommit=False)], [dict(pr, isCrossRepository=True)],
                     [dict(pr, state="OPEN")], [dict(pr, mergedAt="2099-01-01T00:00:00Z")]):
            with patch.object(cleanup, "commit_prs", return_value=rows):
                confirm = Mock(return_value=True)
                cleanup.check(self.tree, True, selection=selection, confirm=confirm)
                confirm.assert_not_called()
        t = wtdeck.Tree(str(self.tree), "example/demo", "", self.head, "linked", containers=[], panes=[])
        with patch.object(cleanup, "commit_prs", return_value=[pr]):
            prs, errors = wtdeck.pull_requests([t])
            self.assertEqual(errors, [])
            wtdeck.match_prs(t, prs)
            wtdeck.classify(t, wtdeck.preview(t))
            self.assertEqual(t.reason, "manual confirmation required")
            self.assertEqual(wtdeck.pr_label(t), "#7 MERGED")
            self.assertFalse(t.prs[0]["matches"])
            self.assertEqual(cleanup.check(self.tree, True, selection=selection,
                                           confirm=lambda *args: True)[0], "removed")

    def test_dependency_configs_require_review_and_metadata_recheck(self):
        pkg = self.tree / ".venv/lib/python3.12/site-packages/demo"
        pkg.mkdir(parents=True)
        (pkg / "settings.py").touch()
        source = pkg / "example.py"
        source.touch()
        js = self.tree / "node_modules/package"
        js.mkdir(parents=True)
        (js / ".env").touch()
        self.assertEqual(wtdeck.files(self.tree), {"Dependency settings": 2, "Virtualenv packages": 1})
        self.assertEqual(cleanup.check(self.tree, False, prs=[self.pr])[1], "ignored files need review")
        secret = self.tree / ".env"
        secret.touch()
        self.assertEqual(cleanup.check(self.tree, False, prs=[self.pr])[1], "protected files: Local settings")
        secret.unlink()
        with self.mock_pr_list([self.pr]):
            def changed(path, ref, head, audit, plan):
                self.assertEqual(len(audit.review), 2)
                source.write_text("new work")
                return True
            self.assertEqual(cleanup.check(self.tree, True)[0], "keep")
            self.assertEqual(cleanup.check(self.tree, True, selection=self.selection, confirm=changed)[0], "keep")
            self.assertTrue(source.is_file())

    def force_remove(self, confirm):
        return cleanup.check(self.tree, True, selection=self.selection, confirm=confirm, force=True)

    def test_force_roundtrip(self):
        file = self.tree / "script.bin"
        file.write_bytes(b"staged\0version")
        cleanup.git(self.tree, "add", file.name)
        file.write_bytes(b"working\0version")
        (self.tree / "untracked a").write_text("keep")
        (self.tree / ".env").write_text("local")
        (self.tree / "link").symlink_to("untracked a")
        tree = wtdeck.Tree(str(self.tree), "example/demo", "scratch-test", self.head, "linked")
        with patch.object(wtdeck, "discover", return_value=[tree]):
            task = wtdeck.Removal(tree, force=True)
            self.addCleanup(task.answer.set)
            task.thread.start()
            self.assertTrue(task.update(1, timeout=10))
            self.assertEqual(task.state, "CONFIRM")
            self.assertIn("y Force remove", task.reason)
            self.assertTrue(any("script.bin" in line for line in task.lines))
            self.assertFalse(cleanup.BACKUPS.exists())
            self.assertFalse(task.key("y", tree, 0))
            self.assertTrue(task.key("y", tree, 1))
            task.begin()
            task.thread.join(timeout=12)
            task.update(3)
            self.assertEqual(task.state, "REMOVED", task.message())
        self.assertFalse(self.tree.exists())
        self.assertEqual(self.git("rev-parse", "scratch-test"), self.head)
        folder, = cleanup.BACKUPS.iterdir()
        self.assertIn(str(folder), task.reason)
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual((folder/"files/.env").read_text(), "local")
        self.assertEqual((folder/"files/untracked a").read_text(), "keep")
        self.assertTrue((folder/"files/link").is_symlink())
        self.git("worktree", "add", "-q", str(self.tree), "scratch-test")
        cleanup.git(self.tree, "apply", "--index", str(folder/"staged.patch"))
        cleanup.git(self.tree, "apply", str(folder/"unstaged.patch"))
        self.assertEqual(cleanup.git(self.tree, "show", ":script.bin"), b"staged\0version")
        self.assertEqual(file.read_bytes(), b"working\0version")

    def test_force_rejects_unsafe_or_unconfirmed_checkout(self):
        with self.assertRaises(ValueError):
            cleanup.check(self.tree, True, force=True)
        with self.assertRaises(ValueError):
            cleanup.check(self.tree, True, selection=self.selection, force=True)
        confirm = Mock(return_value=True)
        with patch.object(cleanup, "in_use", return_value="active pane or open files"):
            self.assertEqual(self.force_remove(confirm)[1], "active pane or open files")
        with patch.object(cleanup, "docker_plan", return_value=None):
            self.assertEqual(self.force_remove(confirm)[1], "active or ambiguous Docker resources")
        self.git("worktree", "lock", str(self.tree))
        self.assertIn("locked", self.force_remove(confirm)[1])
        self.git("worktree", "unlock", str(self.tree))
        cleanup.git(self.tree, "init", "-q", "nested")
        self.assertIn("nested", self.force_remove(confirm)[1])
        confirm.assert_not_called()
        self.assertTrue(self.tree.exists())

    def test_force_dirty_recheck_and_backup_failure(self):
        f = self.tree / "local"
        f.write_text("original")
        def change(*args):
            f.write_text("more work")
            return True
        self.assertEqual(self.force_remove(change)[0], "keep")
        self.assertFalse(cleanup.BACKUPS.exists())
        with patch.object(cleanup, "backup_changes", side_effect=OSError("disk full")), \
                patch.object(cleanup, "remove_docker") as remove:
            self.assertEqual(self.force_remove(lambda *args: True), ("keep", "backup failed (OSError)"))
            remove.assert_not_called()
        self.assertEqual(f.read_text(), "more work")

    def test_force_clean_branch_skips_pr_no_backup(self):
        self.git("config", "branch.scratch-test.remote", "other")
        self.assertEqual(self.force_remove(lambda *args: False), ("keep", "cancelled"))
        self.assertTrue(self.tree.exists())
        self.assertEqual(self.force_remove(lambda *args: True)[0], "removed")
        self.assertEqual(self.git("rev-parse", "scratch-test"), self.head)
        self.assertFalse(cleanup.BACKUPS.exists())

    def test_force_nested_repo_in_tracked_directory_is_not_disposable(self):
        inner = self.tree / "inner"
        inner.mkdir()
        (inner / "tracked").touch()
        cleanup.git(self.tree, "add", "inner/tracked")
        cleanup.git(inner, "init", "-q")
        confirm = Mock(return_value=True)
        self.assertEqual(self.force_remove(confirm), ("keep", "nested repository"))
        confirm.assert_not_called()
        self.assertTrue((inner / ".git").is_dir())

    def test_force_rechecks_after_backup_before_docker_removal(self):
        file = self.tree / "local.txt"
        file.write_text("before")
        def backup(*args):
            file.write_text("after")
            return "backup"
        with patch.object(cleanup, "docker_plan", return_value=cleanup.DockerPlan({"container": ("db", "exited", "start")})), \
                patch.object(cleanup, "remove_docker") as remove, patch.object(cleanup, "backup_changes", backup):
            self.assertEqual(self.force_remove(lambda *args: True)[0], "keep")
            remove.assert_not_called()
        self.assertEqual(file.read_text(), "after")

    def test_force_requires_a_non_primary_branch(self):
        confirm = Mock(return_value=True)
        cleanup.git(self.tree, "switch", "-q", "--detach")
        self.selection = (str(self.tree), "", self.head)
        self.assertEqual(self.force_remove(confirm), ("keep", "detached HEAD needs a branch"))
        cleanup.git(self.tree, "switch", "-qc", "master")
        self.selection = (str(self.tree), "master", self.head)
        self.assertEqual(self.force_remove(confirm), ("keep", "main branch"))
        confirm.assert_not_called()
        self.assertTrue(self.tree.exists())

    def test_force_stops_on_pane_drift_or_changes_during_exit(self):
        pane = cleanup.Pane("session:s", "window:w", "block:a", "s / w", 11, "zsh", str(self.tree), 11)
        active = [pane]
        def activity(path, *, panes):
            panes.extend(active)
        def confirm(*args, panes):
            self.assertEqual(panes, (pane,))
            active.clear()
            return True
        with patch.object(cleanup, "in_use", activity), patch.object(cleanup, "close_panes") as close:
            self.assertEqual(self.force_remove(confirm), ("keep", "Rex panes changed"))
            close.assert_not_called()

        active.append(pane)
        notes = self.tree / "notes"
        notes.write_text("original")
        def on_exit(path, panes):
            self.assertEqual(next(cleanup.BACKUPS.glob("*/files/notes")).read_text(), "original")
            notes.write_text("written on exit")
            active.clear()
        with patch.object(cleanup, "in_use", activity), patch.object(cleanup, "close_panes", on_exit), \
                patch.object(cleanup, "remove_docker") as remove:
            self.assertEqual(self.force_remove(lambda *a, **k: True)[0], "keep")
            remove.assert_not_called()
        self.assertEqual(notes.read_text(), "written on exit")


    def test_approved_queue_drains_on_exit_and_rechecks_files(self):
        second = self.tree.parent / "second"
        self.git("worktree", "add", "-qb", "second", str(second))
        rows = [wtdeck.Tree(str(p), "example/demo", p.name, self.head, "linked") for p in (self.tree, second)]
        queue = wtdeck.RemovalQueue()
        queue.limit = 1
        with patch.object(wtdeck, "discover", return_value=rows), redirect_stderr(StringIO()):
            try:
                for tree in rows:
                    queue.key("D", tree, 1)
                    job = queue.jobs[tree.path]
                    self.assertTrue(job.update(2, timeout=10))
                    self.assertEqual(job.state, "CONFIRM")
                for tree in rows:
                    self.assertTrue(queue.key("y", tree, 2))
                self.assertEqual(job.state, "QUEUED")
                (second / "new.txt").write_text("new work")
            finally:
                queue.finish()
        self.assertFalse(self.tree.exists())
        self.assertEqual(job.state, "BLOCKED")
        self.assertIn("changed", job.reason)
        self.assertEqual((second / "new.txt").read_text(), "new work")

    def test_revalidate_after_same_clone_git_lock_wait(self):
        common = (self.repo / ".git").resolve()
        waiting = threading.Event()
        mutex = threading.Lock()
        class BusyLock:
            def acquire(self, blocking=True):
                if blocking:
                    waiting.set()
                return mutex.acquire(blocking=blocking)
            def release(self):
                mutex.release()

        with patch.dict(cleanup._git_locks, {common: BusyLock()}), ThreadPoolExecutor(1) as pool:
            with mutex:
                pending = pool.submit(self.force_remove, lambda *a: True)
                self.assertTrue(waiting.wait(10))
                (self.tree / "work.txt").write_text("changed during wait")
            self.assertEqual(pending.result(timeout=10)[0], "keep")
        self.assertEqual((self.tree / "work.txt").read_text(), "changed during wait")


    def test_force_retry_with_different_pr_tip_and_running_container(self):
        tree = wtdeck.Tree(str(self.tree), "example/demo", "scratch-test", self.head, "linked")
        queue = wtdeck.RemovalQueue()
        cid, stopped = "b"*64, "c"*64
        plan = cleanup.DockerPlan({cid: ("web", "running", "start"), stopped: ("pg", "exited", "old")})
        commands = []

        def docker(*args):
            nonlocal plan
            commands.append(args)
            if args == ("container", "stop", cid):
                plan = plan.stopped()
            if args == ("container", "rm", cid, stopped):
                plan = cleanup.DockerPlan()

        with self.mock_pr_list([dict(self.pr, headRefOid="f"*40)]), \
                patch.object(wtdeck, "discover", return_value=[tree]), \
                patch.object(cleanup, "docker_plan", side_effect=lambda *a, **kw: plan), \
                patch.object(cleanup, "docker", docker):
            self.assertTrue(queue.key("d", tree, 1))
            job = queue.jobs[tree.path]
            self.assertTrue(job.update(2, timeout=10))
            self.assertEqual((job.state, job.reason), ("BLOCKED", "different PR tip"))
            for answer in ("n", "y"):
                self.assertTrue(queue.key("D", tree, 2))
                job = queue.jobs[tree.path]
                self.addCleanup(job.answer.set)
                self.assertTrue(job.update(3, timeout=10))
                self.assertEqual(job.state, "CONFIRM")
                self.assertIn("Stop 1", job.reason)
                self.assertTrue(any("STOP + REMOVE  web" in line for line in job.lines))
                self.assertFalse(commands)
                self.assertTrue(queue.key(answer, tree, 3))
                job.thread.join(10)
                queue.update(4)
            self.assertEqual(job.state, "REMOVED", job.reason)
            self.assertEqual(commands, [("container", "stop", cid), ("container", "rm", cid, stopped)])
            self.assertFalse(self.tree.exists())
            self.assertEqual(self.git("rev-parse", "scratch-test"), self.head)

    def test_stop_drift_failure_and_shutdown_writes_keep_worktree(self):
        plan = cleanup.DockerPlan({"id": ("web", "running", "start")})
        restart = cleanup.DockerPlan({"id": ("web", "running", "later")})
        with patch.object(cleanup, "docker_plan", side_effect=[plan, plan, restart]), \
                patch.object(cleanup, "docker") as docker:
            self.assertEqual(self.force_remove(lambda *args: True)[0], "remind")
            docker.assert_not_called()
        with patch.object(cleanup, "docker_plan", return_value=plan), \
                patch.object(cleanup, "docker", side_effect=OSError("stop failed")):
            self.assertEqual(self.force_remove(lambda *args: True), ("keep", "Docker stop failed"))
        def write(*args):
            (self.tree / "shutdown.log").write_text("last write")
        with patch.object(cleanup, "docker_plan", side_effect=[plan, plan, plan, plan.stopped()]), \
                patch.object(cleanup, "docker", side_effect=write) as docker:
            self.assertEqual(self.force_remove(lambda *args: True)[0], "keep")
            docker.assert_called_once_with("container", "stop", "id")
        self.assertEqual((self.tree / "shutdown.log").read_text(), "last write")


class ComposeOwnership(unittest.TestCase):
    def test_force_only_for_exclusive_local_project(self):
        root = Path("/example/worktree")
        cid = "a"*64
        prefix = "com.docker.compose."
        files = prefix + "project.config_files"
        labels = {prefix+"project": "test", prefix+"service": "web", prefix+"project.working_dir": str(root),
                  files: str(root / "compose.yml") + ",/private/tmp/network.yaml"}
        row = [cid, "/web", "running", labels, [], {}, "test_default", False, "start"]
        net = ["n", "test_default", {prefix+"project": "test", prefix+"network": "default"},
               {cid: {}}, "bridge", "local"]
        rows = {"container": [row], "network": [net]}

        with patch.object(cleanup, "docker", return_value=[cleanup.DOCKER_SOCKET]), \
                patch.object(cleanup, "inventory", side_effect=lambda k,*a: rows[k]):
            self.assertIsNone(cleanup.docker_plan(root))
            force = lambda: cleanup.docker_plan(root, force=True)
            plan = force()
            self.assertEqual(plan.running, {cid})
            self.assertEqual(plan.networks, {"n"})
            self.assertEqual(plan.overrides, {"/private/tmp/network.yaml"})
            net[3] = {"foreign": {}}
            self.assertFalse(force().networks)
            net[3] = {}
            row[2] = "exited"
            self.assertEqual(force(), plan.stopped())
            self.assertIsNone(cleanup.docker_plan(root))
            for state in ("paused", "restarting", "dead", "removing"):
                row[2] = state
                self.assertIsNone(force())
            row[2] = "running"
            row[7] = True
            self.assertIsNone(force())
            row[7] = False
            for bad in ("/private/tmp/compose.yaml", "/other/config.yml", str(root / "base.yml") + ",/other/x.yml"):
                with patch.dict(labels, {files: bad}):
                    self.assertIsNone(force())
            foreign = ["f", "/other", "running", {prefix+"project": "test"}, [], {}, "", False, "start"]
            rows["container"].append(foreign)
            self.assertIsNone(force())
            foreign[3] = {}
            foreign[4] = [dict(Type="bind", Source=str(root / "db"))]
            self.assertIsNone(force())


class TerminalActivity(unittest.TestCase):
    def setUp(self):
        self.path = Path("/example/worktree")
        self.row = dict(session="session:s", window="window:w", block="block:b", label="S / W",
                        pid=101, child=100, name="zsh", cwd=str(self.path), paths=[str(self.path)],
                        on_host=True, pwd=str(self.path))
        self.files = ({101: 100}, {101: "zsh"}, {101: str(self.path)})
        for fake in (patch.object(cleanup, "rex_activity", return_value=[self.row]),
                     patch.object(cleanup, "open_files", return_value=self.files),
                     patch.dict(os.environ, REX_BLOCK="block:caller")):
            fake.start()
            self.addCleanup(fake.stop)

    def test_preview_and_close_only_exact_verified_block(self):
        self.assertEqual(cleanup.in_use(self.path), "active pane or open files")
        panes = []
        self.assertIsNone(cleanup.in_use(self.path, panes=panes))
        self.assertEqual(len(panes), 1)
        with patch.object(cleanup.subprocess, "run") as run:
            self.assertIsNone(cleanup.close_panes(self.path, panes))
            self.assertEqual(run.call_args.args[0], ["rex", "--autostart=false", "block", "close",
                                                     "-s", "session:s", "-w", "window:w", "block:b"])
            self.row["window"] = "window:changed"
            self.assertEqual(cleanup.close_panes(self.path, panes), "Rex panes changed")
            self.assertEqual(run.call_count, 1)

    def test_own_remote_resume_and_other_jobs_never_closable(self):
        for change in (dict(block="block:caller"), dict(on_host=False), dict(cwd="/elsewhere"),
                       dict(pid=103), dict(child=None)):
            with patch.dict(self.row, change):
                panes = []
                self.assertTrue(cleanup.in_use(self.path, panes=panes))
                self.assertFalse(panes)
        self.files[0][110] = 101
        self.assertIn("PID 110", cleanup.in_use(self.path, panes=[]))
        del self.files[0][110]
        self.files[1][120] = "vim"
        self.assertIn("vim PID 120", cleanup.in_use(self.path, panes=[]))

    def test_parked_caller_ignores_stale_prompt_only(self):
        self.row.update(paths=["/elsewhere"], cwd="/elsewhere", pid=os.getppid(), child=os.getppid())
        with patch.dict(os.environ, WTDECK_ORIGIN=str(self.path)), \
                patch.object(cleanup, "open_files", return_value=({os.getpid(): os.getppid()}, {}, {})):
            panes = []
            self.assertIsNone(cleanup.in_use(self.path, panes=panes))
            self.assertFalse(panes)
            self.row["paths"].append(str(self.path))
            self.assertTrue(cleanup.in_use(self.path, panes=panes))


class OpenFiles(unittest.TestCase):
    def test_lsof_explains_unrelated_process_and_ignores_sibling(self):
        output = (b"p30\0R1\0cCode\0\nfcwd\0n/example/worktree-old\0\n"
                  b"p31\0R1\0cvim\0\nf1\0n/example/worktree/file\0\n")
        with patch.object(cleanup.subprocess, "run", return_value=Mock(stdout=output, stderr=b"")):
            self.assertEqual(cleanup.open_files(Path("/example/worktree")), ({30: 1, 31: 1}, {31: "vim"}, {}))

    def test_only_docker_vm_handles_on_confirmed_bind_are_exempt(self):
        tree = Path("/example/worktree")
        raw = Path.home() / "Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw"
        def holders(tail):
            output = ("p30\0ccom.apple.Virtualization.Virtua\0\nf6\0n" + str(raw) + "\0\n" + tail).encode()
            with patch.object(cleanup.subprocess, "run", return_value=Mock(stdout=output, stderr=b"")), \
                    patch.object(cleanup, "docker_desktop_process", return_value=True):
                return cleanup.open_files(tree, docker_binds={str(tree / "db")})[1]
        self.assertFalse(holders("f10\0n/example/worktree\0\nf11\0n/example/worktree/db/x\0"))
        self.assertIn(30, holders("fcwd\0n/example/worktree/db\0"))
        self.assertIn(30, holders("f12\0n/example/worktree/editor\0"))
        self.assertIn(32, holders("p32\0ccom.apple.Virtualization.Virtua\0\nf2\0n/example/worktree/db\0"))
