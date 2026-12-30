import argparse
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import wtdeck as w


def checkout():
    t = w.Tree(str(w.ROOT / "demo/scratch"), "org/demo", "fix/a", "abcd", "linked")
    old = datetime.now(timezone.utc) - timedelta(hours=73)
    t.prs = [dict(number=10, url="https://github.com/org/demo/pull/10", state="MERGED",
                  mergedAt=old.isoformat(), matches=True)]
    t.containers, t.panes, t.files = [], [], {}
    return t


class Inventory(unittest.TestCase):
    def test_git_and_ignored(self):
        with tempfile.TemporaryDirectory() as home:
            base = Path(home).resolve()
            repo = base / "Develop/repo"
            linked = base / ".worktrees/repo/with space"
            repo.mkdir(parents=True)
            w.git(repo, "init", "-q")
            (repo / ".gitignore").write_text("*.pyc\nsettings.py\n")
            w.git(repo, "add", ".gitignore")
            w.git(repo, "-c", "user.email=test@example.com", "-c", "user.name=Tester",
                  "-c", "commit.gpgSign=false", "-c", "core.hooksPath=/dev/null",
                  "commit", "-qm", "fixture")
            w.git(repo, "worktree", "add", "--detach", str(linked))
            for name in ("cache.pyc", "settings.py", "notes"):
                (linked / name).touch()
            (linked / ".gitignore").write_text("*.pyc\nsettings.py\n.env\n")
            with patch.dict(os.environ, WTDECK_ORIGIN=str(repo)), \
                    patch.object(w, "HOME", base), patch.object(w, "ROOT", base / ".worktrees"):
                errors = []
                trees = w.discover(errors)
                self.assertEqual(errors, [])
                self.assertCountEqual([t.kind for t in trees], ["primary", "linked"])
                tree = next(t for t in trees if t.managed)
                self.assertFalse(tree.branch)
                self.assertEqual(w.files(tree.path), {
                    "Python cache": 1, "Local settings": 1, "Untracked": 1, "Tracked changes": 1})
                w.classify(tree, ("keep", "primary or detached"))
                self.assertEqual(tree.cleanup, "REVIEW")

    def test_stale(self):
        data = "worktree /parent\0HEAD aa\0\0worktree /gone\0prunable missing\0\0"
        self.assertEqual([t.kind for t in w.registrations(data, "r")], ["primary", "stale"])

    def test_docker(self):
        t = checkout()
        other = w.Tree(t.path + "-2", "org/demo", "fix/b", "dcba", "linked")
        labels = {"com.docker.compose.project": "demo",
                  "com.docker.compose.project.working_dir": t.path}
        ports = {"8000/tcp": [{"HostPort": "8010"}, {"HostPort": "8010"}]}
        bind = {"Type": "bind", "Source": ("" if w.cleanup.LINUX else "/host_mnt") + other.path + "/src"}
        items = [
            ("a", "/web", "running", labels, [{"Type": "volume", "Name": "pg"}], ports),
            ("b", "/pg", "exited", {"com.docker.compose.project": "demo2",
             "com.docker.compose.project.config_files": t.path + "/sub/docker.yml"}, [], ports),
            ("c", "/shared", "running", labels, [bind], {}),
            ("d", "/standalone", "running", None, [bind], {}),
            ("e", "/unknown", "created", {}, [], {}),
        ]
        mapped, extra = w.match_containers([t, other], items)
        self.assertEqual([c["project"] for c in mapped[t.path]], ["demo", "demo2"])
        self.assertEqual(mapped[t.path][0]["volumes"], ["pg"])
        self.assertEqual(mapped[t.path][0]["ports"], ["8010→8000/tcp"])
        self.assertEqual(mapped[t.path][1]["ports"], [])
        self.assertEqual(mapped[other.path][0]["service"], "standalone")
        self.assertEqual([c["reason"] for c in extra], ["ambiguous", "unmatched"])

    def test_filters(self):
        a, b, c = checkout(), checkout(), checkout()
        b.path, b.prs, b.panes = "/other", [], ["session"]
        c.kind = "primary"
        trees = [a, b, c]
        for flag, want in [("active", [b]), ("merged", [a]), ("cleanup", [a])]:
            args = argparse.Namespace(active=False, merged=False, cleanup=False)
            setattr(args, flag, True)
            self.assertEqual(w.select(trees, args), want)

    def test_no_control_sequences(self):
        self.assertEqual(w.clean("path\n\t\033[2J"), "path   [2J")


class Cleanup(unittest.TestCase):
    def test_only_preview(self):
        tree = checkout()
        with patch.object(w.cleanup, "check", return_value=("would-remove", "clean")) as check:
            self.assertEqual(w.preview(tree), ("would-remove", "clean"))
            self.assertFalse(check.call_args.args[1])
            self.assertEqual(check.call_args.kwargs["selection"], (tree.path, tree.branch, tree.head))

    def test_pending_manual_no_pr_explains_block(self):
        t = checkout()
        task = w.Removal(t)
        def audit(path, head, result):
            result.counts["Untracked"] = 1
            result.changes["local.txt"] = "??"
        with patch.object(w, "discover", return_value=[t]), patch.object(w.cleanup, "audit_files", side_effect=audit), \
                patch.object(w.cleanup, "check", return_value=("keep", "no PR")) as check:
            task.run()
        task.update(1)
        self.assertEqual(task.state, "BLOCKED")
        self.assertIn("no PR · 1 Untracked", task.message())
        self.assertIn("local.txt", task.lines[0])
        self.assertIn("Shift+D", w.blocked_hint(task.reason))
        self.assertNotIn("prs", check.call_args.kwargs)
        self.assertEqual(check.call_args.kwargs["selection"], (t.path, t.branch, t.head))

    def test_stale_row_cannot_confirm_another_worktree(self):
        t = checkout()
        other = w.replace(t, path="/different")
        task = w.Removal(t)
        task.events.put(("CONFIRM", ["Remove this checkout?"]))
        task.update(4)
        self.assertFalse(task.key("y", other, 4))
        self.assertFalse(task.key("y", t, 3))
        self.assertFalse(task.key("y", w.replace(t, head="new"), 4))
        self.assertFalse(task.answer.is_set())
        self.assertTrue(task.key("y", t, 4))
        self.assertTrue(task.approved)
        self.assertEqual(task.state, "QUEUED")
        self.assertFalse(task.answer.is_set())
        task.begin()
        self.assertFalse(task.key("n", t, 5))
        self.assertEqual(task.state, "REMOVING")

    def test_cached_ready_does_not_bypass_changed_checkout(self):
        t = checkout()
        t.cleanup = "READY"
        for current in ([], [w.replace(t, head="different")]):
            task = w.Removal(t)
            with patch.object(w, "discover", return_value=current), patch.object(w.cleanup, "check") as check:
                task.run()
            check.assert_not_called()
            task.update(2)
            self.assertEqual(task.state, "BLOCKED")

    def test_mode_and_status_are_independent(self):
        t = checkout()
        t.path = "/other/checkout"
        t.files = {"Python cache": 8, "node_modules": 42}
        w.classify(t, ("would-remove", "clean"))
        self.assertEqual((t.mode, t.cleanup), ("MANUAL", "READY"))
        t.panes = ["active"]
        w.classify(t, ("keep", "active pane or open files"))
        self.assertEqual(t.cleanup, "ACTIVE")
        t.panes = []
        t.files = {"Logs": 1}
        w.classify(t, ("keep", "ignored files need review"))
        self.assertEqual(t.cleanup, "REVIEW")

    def test_rex_not_installed(self):
        with patch.object(w.cleanup.shutil, "which", return_value=None), \
                patch.object(w.cleanup.subprocess, "run") as proc:
            proc.return_value.stdout = b"n/tmp/test/file\0"
            proc.return_value.stderr = b""
            self.assertTrue(w.cleanup.in_use(Path("/tmp/test")))
            self.assertEqual(proc.call_count, 1)
            self.assertIn("lsof", proc.call_args.args[0][0])

    def test_cli_requires_explicit_apply(self):
        with patch.object(w.cleanup, "run", return_value=0) as run:
            with patch.object(sys, "argv", ["wtdeck", "cleanup"]):
                self.assertEqual(w.main(), 0)
                run.assert_called_once_with(apply=False)
            with patch.object(sys, "argv", ["wtdeck", "cleanup", "--app"]), redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit):
                    w.main()
                self.assertEqual(run.call_count, 1)
            with patch.object(sys, "argv", ["wtdeck", "cleanup", "--apply"]):
                self.assertEqual(w.main(), 0)
                run.assert_called_with(apply=True)

    def test_failed_query_does_not_remove(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            tree = root / "demo/scratch"
            tree.mkdir(parents=True)
            (tree / ".git").touch()
            out = StringIO()
            with patch.object(w.cleanup, "ROOT", root), redirect_stdout(out), \
                    patch.object(w.cleanup, "check", side_effect=OSError("private content")):
                self.assertEqual(w.cleanup.run(apply=True), 1)
            self.assertIn("skipped", out.getvalue())
            self.assertNotIn("private content", out.getvalue())
            self.assertTrue(tree.exists())

    def test_pending_first_launch(self):
        with tempfile.TemporaryDirectory() as d, patch.object(w, "CLEANER", Path(__file__)), \
                patch.object(w, "LOG", Path(d) / "new.log"), patch.object(w, "run", return_value="runs = 0"):
            result = w.scheduler()
            self.assertEqual(result["status"], "PENDING")
            self.assertIsNone(result["last_run"])
            self.assertFalse(result["errors"])

    def test_blockers(self):
        for state, reason, expected in [
            ("keep", "merged under 72h ago", "WAIT"),
            ("keep", "untracked or ignored files", "BLOCKED"),
            ("keep", "different PR tip", "REVIEW"),
            ("remind", "active or ambiguous Docker resources", "BLOCKED"),
            ("skipped", "timeout", "UNKNOWN"),
            ("would-remove", "clean", "READY"),
        ]:
            t = checkout()
            w.classify(t, (state, reason))
            self.assertEqual(t.cleanup, expected)

    def test_never_ready_if_sources_disagree(self):
        variants = [dict(files={"Local settings": 1}), dict(panes=["terminal"]),
                    dict(locked=True), dict(containers=[dict(state="running")]),
                    dict(prs=[]), dict(containers=None), dict(panes=None), dict(files=None),
                    dict(prs=None), dict(prs=checkout().prs * 2)]
        for values in variants:
            t = checkout()
            vars(t).update(values)
            w.classify(t, ("would-remove", "clean"))
            self.assertNotEqual(t.cleanup, "READY", values)
        for changes in [dict(matches=False), dict(state="CLOSED"),
                        dict(mergedAt=datetime.now(timezone.utc).isoformat())]:
            t = checkout()
            t.prs[0].update(changes)
            w.classify(t, ("would-remove", "clean"))
            self.assertEqual(t.cleanup, "REVIEW")

    def test_unavailable_sources_keep_inventory(self):
        t = checkout()
        t.prs, t.containers, t.panes = None, None, None
        with patch.object(w, "discover", return_value=[t]), \
                patch.object(w, "scheduler", return_value={}), \
                patch.object(w, "files", return_value={}), \
                patch.object(w.shutil, "which", return_value="/tools/rex"), \
                patch.object(w, "preview", return_value=("would-remove", "clean")), \
                patch.object(w, "pull_requests", side_effect=OSError), \
                patch.object(w, "disk_bytes", side_effect=OSError), \
                patch.object(w, "docker", side_effect=OSError), \
                patch.object(w, "rex", side_effect=OSError):
            rows, report = w.scan()
        self.assertEqual(rows, [t])
        self.assertEqual(t.cleanup, "UNKNOWN")
        self.assertEqual(len(report["warnings"]), 4)
        self.assertEqual(report["health"]["Disk"], "PARTIAL")
        self.assertIsNone(w.summary(rows, report)["docker_active"])

    def test_launch_agent(self):
        now = datetime.now().astimezone()
        with tempfile.TemporaryDirectory() as root:
            log = Path(root) / "job.log"
            with patch.object(w, "LOG", log), patch.object(w, "CLEANER", log), \
                    patch.object(w, "run", return_value="runs = 2\nlast exit code = 0\n"):
                log.write_text(f"{now.isoformat()} apply\nremoved 'repo/a' - clean\n")
                self.assertEqual(w.scheduler()["status"], "OK")
                self.assertIn("repo/a", w.scheduler()["last_removed"])
                log.write_text(f"{(now - timedelta(days=2)).isoformat()} apply\n")
                self.assertEqual(w.scheduler()["status"], "STALE")


class DashboardEvidence(unittest.TestCase):
    def test_size_sort_and_format(self):
        a, b, c = checkout(), checkout(), checkout()
        a.size_bytes, b.size_bytes = 1024, 4 * 1024**3
        self.assertEqual(w.size_label(b.size_bytes), "4.0G")
        self.assertEqual(w.size_label(None), "?")
        args = argparse.Namespace(active=False, merged=False, cleanup=False, sort="size")
        self.assertEqual(w.select([a, c, b], args), [b, a, c])
        self.assertIn("4.0G", list(w.table([b], 110))[1])
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "data").write_bytes(b"x" * 8192)
            self.assertGreater(w.disk_bytes(folder), 0)

    def test_commit_lookup_checks_pr_membership(self):
        import json
        from subprocess import CompletedProcess
        pr = dict(number=7, html_url="https://github.com/org/demo/pull/7", merged_at="2020-01-01T00:00:00Z",
                  head=dict(sha="another", ref="merged", repo=dict(full_name="org/demo")))
        for commits, want in [([dict(sha="abc")], True), ([], False)]:
            replies = [CompletedProcess([], 0, stdout=json.dumps(obj)) for obj in ([pr], commits)]
            with patch.object(w.cleanup.subprocess, "run", side_effect=replies) as api:
                row, = w.cleanup.commit_prs("org/demo", "abc")
                self.assertEqual(row["containsCommit"], want)
                self.assertIn("/commits/abc/pulls?", api.call_args_list[0].args[0][-1])
                self.assertIn("/pulls/7/commits?", api.call_args_list[1].args[0][-1])


class CacheTests(unittest.TestCase):
    def test_hits_changes_expiry_and_force(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(w, "CACHE", Path(tmp) / "cache"), \
                patch.object(w, "scheduler", return_value={}), patch.object(w.shutil, "which", return_value=None), \
                patch.object(w, "preview", return_value=("keep", "unsupported origin")), \
                patch.object(w, "disk_bytes", return_value=1024) as du:
            paths = [Path(tmp) / name for name in ("one", "two")]
            for path in paths:
                path.mkdir()
            def run(head="a", refresh=False):
                trees = [w.Tree(str(p), "demo", "test", head if i == 0 else "b", "linked")
                         for i, p in enumerate(paths)]
                with patch.object(w, "discover", return_value=trees):
                    return w.scan(refresh=refresh)[1]["size_cache_hits"]
            self.assertEqual(run(), 0)
            self.assertEqual(run(), 2)
            self.assertEqual(du.call_count, 2)
            self.assertEqual(run("c"), 1)
            self.assertEqual(run("c", refresh=True), 0)
            stamp = w.size_stamp(w.Tree(str(paths[0]), "demo", "test", "c", "linked"))
            entry = dict(checked=1, stamp=stamp, bytes=1024)
            self.assertIsNone(w.cached_size(entry, stamp, 1 + w.SIZE_TTL))
            self.assertIsNone(w.cached_size(entry, stamp + [1], 1))
            self.assertEqual(w.cached_size(entry, stamp, 10), 1024)

    def test_snapshot_filters_removed_rows_and_ignores_corruption(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(w, "CACHE", Path(tmp)):
            t = checkout()
            t.path = tmp
            t.prs = []
            marker = Path(tmp) / ".git"
            marker.touch()
            report = dict(schedule=dict(status="OFF", last_run=None),
                          health=dict(Docker="OK", Rex="OK", GitHub="OK"))
            data = w.snapshot([t, w.replace(t, path=tmp + "/removed")], report)
            w.save_cache("dashboard-v1.json", data, [])
            rows, cached = w.cached_rows()
            self.assertEqual([t.path for t in rows], [tmp])
            self.assertIn("Cached", cached["note"])
            marker.unlink()
            self.assertIsNone(w.cached_rows())
            (Path(tmp) / "dashboard-v1.json").write_text("{")
            self.assertIsNone(w.cached_rows())

    def test_progress_includes_pr_before_disk_finishes(self):
        import threading
        t = checkout()
        t.path = str(Path.cwd())
        t.prs = None
        ready = threading.Event()
        def measure(path):
            if not ready.wait(3):
                raise AssertionError("PR display was blocked by du")
            return 123
        def show(trees, report):
            if trees[0].prs == [] and trees[0].size_bytes is None:
                ready.set()
        with tempfile.TemporaryDirectory() as tmp, patch.object(w, "CACHE", Path(tmp)), \
                patch.object(w, "discover", return_value=[t]), patch.object(w, "scheduler", return_value={}), \
                patch.object(w.shutil, "which", side_effect=lambda name: name if name == "gh" else None), \
                patch.object(w, "pull_requests", return_value=({(t.repo, t.branch): []}, [])), \
                patch.object(w, "disk_bytes", side_effect=measure):
            rows, report = w.scan(show)
        self.assertEqual(rows[0].size_bytes, 123)
        self.assertFalse(report["loading"])


class ParallelRemovals(unittest.TestCase):
    def test_confirm_order_duplicates_failure_and_exit(self):
        rows = [w.replace(checkout(), path=f"/worktree/{i}", branch=f"topic-{i}") for i in range(7)]
        queue = w.RemovalQueue()
        gates = [threading.Event() for _ in rows]
        started = [threading.Event() for _ in rows]

        def check(path, apply, *, selection, confirm, force):
            i = int(path.name)
            if not confirm(path, selection[1], selection[2], w.cleanup.FileAudit(force=force), w.cleanup.DockerPlan()):
                return "keep", "cancelled"
            started[i].set()
            if not gates[i].wait(10):
                raise RuntimeError("test timeout")
            if i == 1:
                raise OSError("unavailable")
            return "removed", "done"

        def wait_for(predicate):
            deadline = time.monotonic() + 5
            while not predicate():
                self.assertLess(time.monotonic(), deadline)
                queue.update(2)
                time.sleep(0.005)

        with patch.object(w, "discover", return_value=rows), patch.object(w.cleanup, "check", check):
            try:
                for i, row in enumerate(rows):
                    self.assertTrue(queue.key("D" if i % 2 else "d", row, 1))
                self.assertEqual(sum(j.state == "CHECKING" for j in queue.jobs.values()), 3)
                wait_for(lambda: all(j.state == "CONFIRM" for j in queue.jobs.values()))
                self.assertFalse(queue.key("y", rows[1], 1))
                self.assertTrue(queue.key("n", rows[5], 2))
                for i in (0, 1, 2, 4, 3):
                    self.assertTrue(queue.key("y", rows[i], 2))
                    self.assertFalse(queue.key("D", rows[i], 2))
                    self.assertFalse(queue.key("y", rows[i], 2))
                self.assertIn("3 removing · 2 queued", queue.message())
                for event in started[:3]:
                    self.assertTrue(event.wait(2))
                self.assertFalse(any(event.is_set() for event in started[3:]))
                self.assertEqual([t.cleanup for t in queue.rows(rows[:5])], ["REMOVING"] * 3 + ["QUEUED"] * 2)
                gates[1].set()
                wait_for(lambda: started[4].is_set())
                self.assertEqual(queue.jobs[rows[1].path].state, "FAILED")
                self.assertFalse(started[3].is_set())
                gates[0].set()
                wait_for(lambda: started[3].is_set())
                self.assertNotIn(rows[0].path, [t.path for t in queue.rows(rows)])
                self.assertFalse(queue.key("D", rows[0], 2))
            finally:
                for gate in gates:
                    gate.set()
                with redirect_stderr(StringIO()):
                    queue.finish()
            self.assertFalse(started[5].is_set() or started[6].is_set())
            self.assertTrue(queue.jobs[rows[6].path].answer.is_set())
            self.assertEqual(sum(j.state == "REMOVED" for j in queue.jobs.values()), 4)
