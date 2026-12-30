from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import wtdeck as w
import wtdeck_actions as actions
import wtdeck_cleanup as cleanup
import wtdeck_config as config
import wtdeck_state as storage
from wtdeck_inventory import git_activity, git_label, gitlab_requests


class Checkout(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "sample project"
        self.repo.mkdir()
        self.tree = self.base / "custom" / "sample" / "demo"
        for mock in (patch.dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1"),
                     patch.object(storage, "DATA", self.base / "data"),
                     patch.object(cleanup, "BACKUPS", self.base / "data/backups"),
                     patch.object(cleanup, "in_use", return_value=None),
                     patch.object(cleanup, "docker_plan", return_value=cleanup.DockerPlan())):
            mock.start()
            self.addCleanup(mock.stop)
        w.git(self.repo, "init", "-qb", "main")
        (self.repo / "tracked").write_text("base\n")
        (self.repo / ".gitignore").write_text(".env\n")
        w.git(self.repo, "add", ".")
        w.git(self.repo, "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-qm", "base")
        with redirect_stdout(StringIO()):
            actions.create(self.repo, "demo", "main", str(self.tree))
        self.head = w.git(self.tree, "rev-parse", "HEAD").strip()

    def force(self, approve=lambda *a: True):
        return cleanup.check(self.tree, True, selection=(str(self.tree), "demo", self.head),
                             confirm=approve, force=True)

    def test_pin_even_after_confirmation_prevents_removal(self):
        def pin(*args):
            storage.set_pin(self.tree, True)
            return True
        self.assertEqual(self.force(pin), ("keep", "pinned worktree"))
        self.assertEqual(self.force(), ("keep", "pinned worktree"))
        with storage.exclusive(self.tree), self.assertRaises(RuntimeError):
            storage.set_pin(self.tree, False)
        storage.set_pin(self.tree, False)
        self.assertFalse(storage.pinned(self.tree))
        self.assertTrue(self.tree.is_dir())
        self.assertFalse(storage.history())

    def test_auto_scope_does_not_follow_scan_roots(self):
        selected = config.parse({"scan": {"roots": [str(self.repo)]}, "cleanup": {"auto_roots": []}})
        with patch.object(cleanup, "settings", selected):
            self.assertEqual(list(cleanup.decisions()), [])
            with self.assertRaises(ValueError):
                cleanup.check(self.tree, True)
        selected = config.parse({"cleanup": {"auto_roots": [str(self.base / "custom")],
                                               "protected_branches": ["demo"]}})
        with patch.object(cleanup, "settings", selected):
            self.assertEqual(list(cleanup.decisions()), [(self.tree, "keep", "protected branch")])
            self.assertEqual(self.force(), ("keep", "protected branch"))

    def test_history_restore_preserves_index_and_untracked(self):
        (self.tree / "tracked").write_text("stage\n")
        w.git(self.tree, "add", "tracked")
        (self.tree / "tracked").write_text("working\n")
        (self.tree / "other").write_text("local")
        (self.tree / ".env").write_text("private")
        (self.tree / "link").symlink_to("other")
        self.assertEqual(self.force()[0], "removed")
        item, = storage.history()
        self.assertEqual(storage.restore(item, cleanup.git, cleanup.BACKUPS), self.tree)
        self.assertEqual(w.git(self.tree, "show", ":tracked"), "stage\n")
        self.assertEqual((self.tree / "tracked").read_text(), "working\n")
        self.assertEqual((self.tree / ".env").read_text(), "private")
        self.assertEqual((self.tree / "link").read_text(), "local")
        with self.assertRaises(ValueError):
            storage.restore(item, cleanup.git, cleanup.BACKUPS)

    def test_restore_rejects_moved_branch(self):
        self.assertEqual(self.force()[0], "removed")
        item, = storage.history()
        w.git(self.repo, "branch", "-D", "demo")
        with self.assertRaisesRegex(ValueError, "branch moved"):
            storage.restore(item, cleanup.git, cleanup.BACKUPS)
        self.assertFalse(self.tree.exists())

    def test_git_status_with_spaces_and_upstream(self):
        (self.tree / "new file").write_text("v")
        w.git(self.tree, "add", "new file")
        (self.tree / "tracked").write_text("modified")
        (self.tree / "untracked").touch()
        w.git(self.tree, "branch", "--set-upstream-to=main", "demo")
        data = git_activity(str(self.tree), w.git)
        self.assertEqual(git_label(data), "+1 ~1 ?1")
        self.assertEqual(data["ahead"], 0)
        self.assertGreater(data["timestamp"], 0)

    def test_review_checkout_from_local_remote(self):
        bare = self.base / "reviews.git"
        w.git(self.repo, "clone", "--bare", str(self.repo), str(bare))
        w.git(bare, "update-ref", "refs/pull/42/head", self.head)
        w.git(self.repo, "remote", "add", "origin", "https://github.com/example/repo.git")
        real = w.git
        def git(repo, *args):
            if args[0] in {"ls-remote", "fetch"}:
                args = [str(bare) if a == "origin" else a for a in args]
            return real(repo, *args)
        with patch.object(w, "git", git), redirect_stdout(StringIO()):
            path = actions.create(self.repo, None, number=42, destination=self.base / "review")
        self.assertEqual(real(path, "branch", "--show-current").strip(), "review/pr-42")
        self.assertEqual(real(self.repo, "branch", "--show-current").strip(), "main")

    def test_gitlab_does_not_use_github_authorization(self):
        w.git(self.repo, "remote", "add", "origin", "git@gitlab.com:group/sub/repo.git")
        options = config.Settings(roots=(self.repo,), auto_roots=())
        with patch.object(w, "settings", options), patch.dict(os.environ, WTDECK_ORIGIN=str(self.repo)):
            tree, = [t for t in w.discover([]) if t.kind == "linked"]
        self.assertTrue(tree.gitlab)
        self.assertEqual(tree.repo, "gitlab.com/group/sub/repo")
        self.assertEqual(w.pull_requests([tree]), ({}, []))
        self.assertEqual(cleanup.inspect_tree(self.tree, w.datetime.now())[1], "unsupported origin")

    def test_fresh_docker_ownership_required(self):
        c = {"id": "c" * 64, "conflicts": []}
        with patch.object(actions, "services", return_value=[c]), patch.object(cleanup, "docker") as docker:
            with self.assertRaisesRegex(ValueError, "ownership"):
                actions.service_action(self.tree, c, "stop")
            docker.assert_not_called()
            cleanup.docker_plan.return_value = cleanup.DockerPlan(containers={c["id"]: ("db", "running", "x")})
            actions.service_action(self.tree, c, "stop")
            docker.assert_called_once_with("container", "stop", c["id"])


class Dashboard(unittest.TestCase):
    def test_validation(self):
        for data in ({"cleanup": {"max_parallel": 0}}, {"cleanup": {"auto_roots": ["../unsafe"]}},
                     {"scan": {"max_depth": True}}, {"dashboard": {"show_disk_usage": "false"}},
                     {"bad": {}}, {"integrations": {"docker": "remote"}}):
            with self.assertRaises(ValueError):
                config.parse(data)

    def test_batch_freezes_completed_jobs_and_skips_blocked(self):
        queue = w.RemovalQueue()
        rows = [w.Tree(f"/tmp/{i}", "repo", f"b{i}", "abc", "linked") for i in range(3)]
        with patch.object(queue, "dispatch"):
            self.assertTrue(queue.request("D", rows, 1))
            jobs = list(queue.jobs.values())
            jobs[0].events.put(("CONFIRM", ["first"]))
            jobs[1].events.put(("BLOCKED", ("pinned worktree", [])))
            queue.update(2)
            self.assertFalse(queue.request("y", [rows[0]], 2))
            jobs[2].events.put(("CONFIRM", ["third"]))
            queue.update(3)
            self.assertIn("1 skipped", queue.batch.message())
            self.assertFalse(queue.request("y", [rows[0]], 2))
            self.assertFalse(queue.request("y", [rows[1]], 3))
            self.assertFalse(queue.request("y", [w.replace(rows[0], head="changed")], 3))
            self.assertTrue(queue.request("y", [rows[2]], 3))
            self.assertEqual([j.approved for j in jobs], [True, False, True])
            self.assertEqual(list(queue.pending), [jobs[0], jobs[2]])

    def test_marked_cancel_and_filters(self):
        queue = w.RemovalQueue()
        a = w.Tree("/first", "demo", "feat/a", "a", "linked", pinned=True)
        b = w.replace(a, path="/second", pinned=False, cleanup="READY")
        self.assertTrue(w.visible(a, "Pinned"))
        self.assertFalse(w.visible(b, "Pinned"))
        self.assertTrue(w.visible(b, "Ready"))
        with patch.object(queue, "dispatch"):
            self.assertTrue(queue.request("d", [a, b], 2))
            for job in queue.jobs.values():
                job.events.put(("CONFIRM", []))
            queue.update(3)
            self.assertTrue(queue.request("n", [b], 3))
            self.assertTrue(all(j.finished and not j.approved for j in queue.jobs.values()))

    def test_conflict_includes_unmatched_running_containers(self):
        tree = w.Tree("/repo", "demo", "branch", "head", "linked")
        ports = {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}]}
        labels = {"com.docker.compose.project.working_dir": "/repo"}
        items = [("a", "/mine", "exited", labels, [], {}, ports),
                 ("b", "/other", "running", {}, [], ports, {})]
        mapped, _ = w.match_containers([tree], items)
        self.assertEqual(mapped["/repo"][0]["conflicts"], ["8080/tcp · other"])

    def test_linux_endpoint_stays_local(self):
        with patch.dict(os.environ, DOCKER_HOST="ssh://remote"), patch.object(cleanup, "DOCKER_BIN", "/usr/bin/docker"), \
                patch.object(cleanup, "DOCKER_SOCKET", "unix:///var/run/docker.sock"), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="")) as run:
            cleanup.docker("container", "ls")
        self.assertEqual(run.call_args.args[0][1:3], ["--host", "unix:///var/run/docker.sock"])
        self.assertNotIn("DOCKER_HOST", run.call_args.kwargs["env"])

    def test_gitlab_merge_status(self):
        def api(*args):
            self.assertIn("org%2Fsub%2Frepo", args[-1])
            self.assertIn("feature%2Fx", args[-1])
            return json.dumps([dict(iid=10, source_branch="feature/x", state="opened",
                                    web_url="https://gitlab.com/org/sub/repo/-/merge_requests/10",
                                    merged_at=None, sha="abc", source_project_id=1, target_project_id=1)])
        self.assertEqual(gitlab_requests("org/sub/repo", "feature/x", api)[0]["state"], "OPEN")
