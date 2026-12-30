#!/usr/bin/env python3
"""Worktree dashboard and guarded cleanup."""
import argparse
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from dataclasses import dataclass, asdict, replace
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import threading
from queue import Queue, Empty

import wtdeck_cleanup as cleanup
import wtdeck_state as storage
from wtdeck_config import settings
from wtdeck_inventory import age, git_activity, git_label, gitlab_requests, port_conflicts

HOME = Path.home()
ROOT = cleanup.ROOT
CLEANER = HOME / ".local/bin/wtdeck"
LOG = HOME / "Library/Logs/wtdeck-cleanup.log"
JOB = "local.wtdeck-cleanup"
ERRORS = (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, RuntimeError)


def run(*args):
    proc = subprocess.run(args, check=True, capture_output=True, timeout=30,
                          env={**os.environ, "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0"})
    return os.fsdecode(proc.stdout)


def git(path, *args):
    return run("git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", path, *args)


@dataclass
class Tree:
    path: str
    repo: str
    branch: str
    head: str
    kind: str
    locked: bool = False
    prs: list = None
    containers: list = None
    panes: list = None
    files: dict = None
    cleanup: str = "…"
    reason: str = "Checking cleanup preview"
    size_bytes: int = None
    primary_refs: list = None
    activity: dict = None
    pinned: bool = False

    @property
    def gitlab(self):
        return self.repo.startswith("gitlab.com/")

    @property
    def mode(self):
        return "AUTO" if self.managed else "MANUAL"

    @property
    def managed(self):
        return self.kind == "linked" and Path(self.path).parent.parent in settings.automatic(ROOT)

    @property
    def running(self):
        return sum(c["state"] == "running" for c in self.containers or [])

    @property
    def active(self):
        return bool(self.running or self.panes)

    @property
    def merged(self):
        return any(p["state"] == "MERGED" for p in self.prs or [])


def registrations(data, repo):
    for index, record in enumerate(data.rstrip("\0").split("\0\0")):
        attrs = {}
        for line in record.split("\0"):
            key, _, value = line.partition(" ")
            attrs[key] = value
        path = attrs["worktree"]
        kind = "primary" if not index else "linked"
        if "prunable" in attrs or (index and not (Path(path) / ".git").is_file()):
            kind = "stale"
        yield Tree(path, repo, attrs.get("branch", "").removeprefix("refs/heads/"),
                   attrs.get("HEAD", ""), kind, "locked" in attrs)


def seeds(root, depth):
    if (root / ".git").exists():
        yield root
    elif depth:
        for entry in root.iterdir():
            if entry.name in {".git", "node_modules", ".venv", "venv", "vendor", "__pycache__"}:
                continue
            if not entry.is_symlink() and entry.is_dir():
                yield from seeds(entry, depth - 1)


def discover(warnings):
    repos = set()
    trees = []
    roots = ([(HOME / "Develop", settings.max_depth), (HOME / ".codex/worktrees", 2)]
             if settings.roots is None else [(p, settings.max_depth) for p in settings.roots])
    roots.extend((p, 2) for p in settings.automatic(ROOT) if (p, 2) not in roots)
    origin = Path(os.environ.get("WTDECK_ORIGIN", os.environ.get("WTDECK_CWD", os.getcwd()))).resolve()
    for parent in (origin, *origin.parents):
        if (parent / ".git").exists():
            roots.insert(0, (parent, 0))
            break
    for root, depth in roots:
        if not root.exists():
            continue
        try:
            for path in seeds(root, depth):
                try:
                    common = path / ".git"
                    if not common.is_dir():
                        common = Path(git(path, "rev-parse", "--path-format=absolute",
                                          "--git-common-dir").strip())
                    common = common.resolve()
                    if common in repos:
                        continue
                    data = git(path, "worktree", "list", "--porcelain", "-z")
                    repo = common.parent.name
                    if data.count("\0\0") > 1 and "origin" in git(path, "remote").splitlines():
                        origin = git(path, "remote", "get-url", "origin").strip()
                        match = re.fullmatch(r"(?:git@github\.com:|(?:https://|ssh://git@)github\.com/)"
                                             r"([\w.-]+/[\w.-]+?)(?:\.git)?/?", origin, re.I)
                        if match:
                            repo = match[1].lower()
                        else:
                            lab = re.fullmatch(r"(?:git@gitlab\.com:|(?:https://|ssh://git@)gitlab\.com/)"
                                               r"([\w.-]+(?:/[\w.-]+)+?)(?:\.git)?/?", origin, re.I)
                            if lab:
                                repo = "gitlab.com/" + lab[1].removesuffix(".git")
                    rows = list(registrations(data, repo))
                    for tree in rows:
                        if tree.kind == "linked":
                            tree.pinned = storage.pinned(tree.path)
                    trees.extend(rows)
                    repos.add(common)
                except ERRORS as exc:
                    warnings.append(f"Git {path.name}: {type(exc).__name__}")
        except OSError as exc:
            warnings.append(f"Git {root.name}: {type(exc).__name__}")
    return sorted(trees, key=lambda t: (t.repo, t.path))


def pull_requests(trees):
    groups = defaultdict(set)
    for t in trees:
        if t.kind == "linked" and t.branch and "/" in t.repo and not t.gitlab:
            groups[t.repo].add(t.branch)
    result = {}
    warnings = []
    for repo, branches in groups.items():
        owner, name = repo.split("/")
        names = sorted(branches)
        for offset in range(0, len(names), 40):
            batch = names[offset:offset+40]
            fields = " ".join(
                f'b{i}:pullRequests(first:2,headRefName:{json.dumps(branch)},'
                'orderBy:{field:CREATED_AT,direction:DESC}){nodes{number state mergedAt '
                'headRefName headRefOid isCrossRepository url}}' for i, branch in enumerate(batch))
            query = 'query {repository(owner:%s,name:%s){%s}}' % (
                json.dumps(owner), json.dumps(name), fields)
            try:
                obj = json.loads(run("gh", "api", "--hostname", "github.com", "graphql",
                                     "-f", "query=" + query))["data"]["repository"]
                for i, branch in enumerate(batch):
                    result[repo, branch] = obj[f"b{i}"]["nodes"]
            except ERRORS as exc:
                warnings.append(f"GitHub {repo}: {type(exc).__name__}")
    for t in trees:
        if t.kind == "linked" and not t.branch and "/" in t.repo and not t.gitlab:
            try:
                result[t.repo, None, t.head] = cleanup.commit_prs(t.repo, t.head)
            except ERRORS as exc:
                warnings.append(f"GitHub {t.repo} @{t.head[:9]}: {type(exc).__name__}")
    return result, warnings


def files(path, head="HEAD"):
    audit = cleanup.FileAudit()
    cleanup.audit_files(path, head, audit)
    return dict(audit.counts)


def docker(trees):
    info = cleanup.inventory("container", "Name State.Status Config.Labels Mounts NetworkSettings.Ports "
                             "HostConfig.PortBindings", "-a")
    return match_containers(trees, info)


def match_containers(trees, info):
    paths = {cleanup.host_path(t.path): t.path for t in trees if t.kind != "stale"}
    mapped, other = defaultdict(list), []
    for cid, name, state, labels, mounts, ports, *configured in info:
        meta = {key.removeprefix("com.docker.compose."): value
                for key, value in (labels or {}).items() if key.startswith("com.docker.compose.")}
        cwd = meta.get("project.working_dir", "")
        sources = [cwd, *meta.get("project.config_files", "").split(",")]
        sources.extend(m["Source"] for m in mounts if m["Type"] == "bind")
        locations = {cleanup.host_path(p) for p in sources if p.startswith("/")}
        matches = {path for root, path in paths.items() if any(p.is_relative_to(root) for p in locations)}
        published = {f"{b['HostPort']}→{port}" for port, bindings in (ports or {}).items()
                     for b in bindings or [] if state == "running"}
        bindings = ports if state == "running" else (configured[0] if configured else {})
        endpoints = [(b.get("HostIp", ""), b["HostPort"], target.split("/")[-1])
                     for target, addresses in (bindings or {}).items() for b in addresses or []
                     if b.get("HostPort") not in (None, "", "0")]
        container = dict(id=cid, name=name.lstrip("/"), bindings=endpoints,
                         project=meta.get("project"), service=meta.get("service") or name.lstrip("/"),
                         state=state, ports=sorted(published), directory=cwd,
                         volumes=sorted(m["Name"] for m in mounts if m["Type"] == "volume"))
        if len(matches) == 1:
            mapped[matches.pop()].append(container)
        else:
            container["reason"] = "ambiguous" if matches else "unmatched"
            other.append(container)
    port_conflicts([c for group in mapped.values() for c in group] + other)
    return mapped, other


def rex(trees):
    roots = {Path(t.path).resolve(): t.path for t in trees if t.kind != "stale"}
    result = defaultdict(set)
    for pane in cleanup.rex_activity():
        if not pane["on_host"]:
            continue
        for path in (*pane["paths"], pane["pwd"]):
            if not Path(path).is_absolute():
                continue
            directory = Path(path).resolve()
            for parent in (directory, *directory.parents):
                if parent in roots:
                    result[roots[parent]].add(f"{pane['label']} · {pane['block'][-8:]}")
                    break
    return {k: sorted(v) for k, v in result.items()}


def match_prs(t, prs):
    found = prs.get((t.repo, t.branch) if t.branch else (t.repo, None, t.head))
    if found is not None:
        t.prs = [dict(p, matches=p["headRefOid"] == t.head and p["headRefName"] == t.branch
                      and p["isCrossRepository"] is False) for p in found]


def preview(t):
    if t.pinned:
        return "keep", "pinned worktree"
    if t.branch in settings.protected_branches or t.branch in ("main", "master"):
        return "keep", "protected branch"
    if t.gitlab:
        return "keep", "GitLab MR status is informational · Shift+D for manual cleanup"
    if t.managed and not t.merged:
        t.files = files(t.path, t.head)
    if "/" not in t.repo:
        return "keep", "unsupported origin"
    if t.prs is None:
        return "skipped", "GitHub unavailable"
    if not t.prs:
        if not t.branch.startswith("scratch-"):
            return "keep", "no PR"
        t.primary_refs = cleanup.scratch_refs(t.path, t.head)
        if not t.primary_refs:
            return "keep", "scratch HEAD not in a primary branch"
    elif len(t.prs) != 1:
        return "keep", "ambiguous PRs"
    elif t.branch and not t.prs[0]["matches"]:
        return "keep", "different PR tip"
    elif not t.merged:
        return "keep", "PR not merged"
    t.files = {}
    return cleanup.check(Path(t.path), False, selection=(t.path, t.branch, t.head), prs=t.prs, report=t.files)


def classify(t, decision):
    state, reason = decision or ("skipped", "No preview result")
    t.reason = reason
    if reason in ("pinned worktree", "protected branch"):
        t.cleanup = "BLOCKED"
    elif t.gitlab:
        t.cleanup = "REVIEW" if t.prs is not None else "UNKNOWN"
    elif state == "skipped":
        t.cleanup = "UNKNOWN"
    elif reason in {"unsupported origin", "primary or detached"}:
        t.cleanup = "REVIEW"
    elif t.prs is None or (state == "would-remove" and t.files is None):
        t.cleanup = "UNKNOWN"
        t.reason = "Incomplete scan · " + reason
    elif not t.primary_refs and (len(t.prs) != 1 or (t.branch and not t.prs[0]["matches"]) or reason in {
            "different PR tip", "ambiguous PRs", "different PR source", "different tracking tip",
            "commit not verified in merged PR"}):
        t.cleanup = "REVIEW"
        if t.branch and len(t.prs) == 1 and not t.prs[0]["matches"]:
            t.reason = "HEAD or PR source differs · " + reason
    elif reason == f"merged under {settings.merged_after_hours}h ago":
        t.cleanup = "WAIT"
    elif reason == "PR not merged" and t.prs[0]["state"] == "OPEN":
        t.cleanup = "OPEN"
    elif t.active or reason == "active pane or open files" or reason.startswith("open files:"):
        t.cleanup = "ACTIVE"
        if t.active:
            t.reason = "Rex pane or running container · " + reason
    elif t.containers is None or t.panes is None:
        t.cleanup, t.reason = "UNKNOWN", "Incomplete activity scan · " + reason
    elif reason in {"ignored files need review", "manual confirmation required"}:
        t.cleanup = "REVIEW"
    elif state == "would-remove":
        stamp = t.prs[0]["mergedAt"] if t.branch and t.prs else None
        merged_at = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if stamp else None
        if (not t.merged or set(t.files) - cleanup.REBUILDABLE or t.locked or not merged_at
                or datetime.now(merged_at.tzinfo) - merged_at < timedelta(hours=settings.merged_after_hours)):
            t.cleanup, t.reason = "REVIEW", "Preview differs from current inventory"
        else:
            t.cleanup = "READY"
    else:
        t.cleanup = "BLOCKED"


def scheduler():
    result = dict(status="UNKNOWN", last_run=None, exit_code=None, runs=None,
                  last_removed=None, errors=[], cleaner=CLEANER.is_file())
    try:
        job = run("launchctl", "print", f"gui/{os.getuid()}/{JOB}")
        for key, label in [("exit_code", "last exit code"), ("runs", "runs")]:
            match = re.search(rf"^\s*{label} = (\d+)", job, re.M)
            if match:
                result[key] = int(match[1])
        if re.search(r"^\s*state = running$", job, re.M):
            result["status"] = "RUNNING"
    except ERRORS:
        if not (HOME / "Library/LaunchAgents" / (JOB + ".plist")).exists():
            result["status"] = "OFF"
            return result
        result["errors"].append("LaunchAgent unavailable")
    try:
        for line in LOG.read_text().splitlines():
            if line.endswith(" apply"):
                result["last_run"] = datetime.fromisoformat(line.split()[0]).isoformat()
            elif line.startswith("removed "):
                result["last_removed"] = f"{result['last_run']} {line}"
            elif line.startswith("skipped "):
                result["errors"].append(f"{result['last_run']} {line}")
        result["errors"] = result["errors"][-5:]
    except FileNotFoundError:
        if result["runs"] != 0:
            result["errors"].append("Log unavailable")
    except ERRORS:
        result["errors"].append("Log unavailable or invalid")
    if result["status"] != "RUNNING":
        if not result["cleaner"] or result["exit_code"]:
            result["status"] = "FAILED"
        elif result["runs"] == 0 and not result["last_run"]:
            result["status"] = "PENDING"
        elif result["last_run"] and result["exit_code"] == 0:
            last = datetime.fromisoformat(result["last_run"])
            result["status"] = "STALE" if datetime.now(last.tzinfo) - last > timedelta(hours=25) else "OK"
    return result


CACHE = Path(os.environ.get("XDG_CACHE_HOME") or HOME / ".cache") / "wtdeck"
SIZE_TTL = 30 * 60
SNAPSHOT_TTL = 24 * 3600


def read_cache(name):
    try:
        data = json.loads((CACHE / name).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cache(name, data, warnings):
    try:
        CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=CACHE, delete=False) as f:
            json.dump(data, f)
        os.replace(f.name, CACHE / name)
    except OSError as exc:
        message = f"Cache {name}: {type(exc).__name__}"
        if message not in warnings:
            warnings.append(message)


def size_stamp(tree):
    root = Path(tree.path).stat()
    return [tree.repo, tree.branch, tree.head, root.st_dev, root.st_ino, root.st_mtime_ns]


def cached_size(entry, stamp, now):
    if not isinstance(entry, dict) or entry.get("stamp") != stamp:
        return None
    checked, size = entry.get("checked"), entry.get("bytes")
    if (type(checked) in (int, float) and 0 <= now - checked < SIZE_TTL
            and type(size) is int and size >= 0):
        return size
    return None


def disk_bytes(path):
    output = subprocess.run(["du", "-sk", path], capture_output=True, check=True, timeout=120).stdout
    return int(output.split(None, 1)[0]) * 1024


def size_label(value):
    if value is None:
        return "?"
    for unit in ("B", "K", "M", "G", "T"):
        if value < 1024 or unit == "T":
            return (f"{value:.1f}" if value < 10 and unit != "B" else f"{value:.0f}") + unit
        value /= 1024


def scan(show_local=None, *, sizes=True, refresh=False):
    warnings = []
    sizes = sizes and settings.show_disk_usage
    health = {}
    def collect(name, job):
        try:
            value = job.result()
        except ERRORS as exc:
            health[name] = "UNKNOWN"
            warnings.append(f"{name}: {type(exc).__name__}")
            return None
        health[name] = "OK"
        return value

    with ThreadPoolExecutor(max_workers=8) as pool, ThreadPoolExecutor(max_workers=4) as disk:
        schedule = pool.submit(scheduler)
        trees = discover(warnings)
        health["Git"] = "PARTIAL" if warnings else "OK"
        linked = [t for t in trees if t.kind == "linked"]
        usage = {}
        stamps = {}
        entries = {}
        if sizes:
            health["Disk"] = "OK"
            cached = {} if refresh else read_cache("sizes-v1.json")
            for t in linked:
                try:
                    stamp = stamps[t.path] = size_stamp(t)
                except OSError as exc:
                    health["Disk"] = "PARTIAL"
                    warnings.append(f"Disk {Path(t.path).name}: {type(exc).__name__}")
                    continue
                t.size_bytes = cached_size(cached.get(t.path), stamp, time.time())
                if t.size_bytes is None:
                    usage[disk.submit(disk_bytes, t.path)] = t
                else:
                    entries[t.path] = cached[t.path]
        lab = {}
        health["GitLab"] = "OFF"
        if settings.gitlab != "off" and shutil.which("glab"):
            lab = {pool.submit(gitlab_requests, t.repo.removeprefix("gitlab.com/"), t.branch, run): t
                   for t in linked if t.gitlab and t.branch}
        pr_job = pool.submit(pull_requests, linked) if settings.github != "off" and shutil.which("gh") else None
        docker_job = pool.submit(docker, trees) if settings.docker != "off" and shutil.which("docker") else None
        rex_job = pool.submit(rex, trees) if settings.rex != "off" and shutil.which("rex") else None
        activity = {pool.submit(git_activity, t.path, git): t for t in linked
                    if (Path(t.path) / ".git").is_file()}
        result = dict(schedule=schedule.result(), health=health, warnings=warnings,
                      unmatched_containers=None, loading=True)
        if sizes:
            result["size_cache_hits"] = len(entries)
        health["Docker"] = "OFF"
        inventory = collect("Docker", docker_job) if docker_job else None
        health["Rex"] = "OFF"
        panes = collect("Rex", rex_job) if rex_job else {}
        if inventory is not None:
            result["unmatched_containers"] = inventory[1]
        for t in trees:
            if inventory is not None:
                t.containers = inventory[0].get(t.path, [])
            if panes is not None:
                t.panes = panes.get(t.path, [])
        if show_local:
            if health["Git"] != "OK":
                for t in linked:
                    t.cleanup, t.reason = "UNKNOWN", "Incomplete Git inventory"
            show_local(trees, result)
        health["GitHub"] = "OFF"
        prs, errors = (collect("GitHub", pr_job) or ({}, [])) if pr_job else ({}, [])
        warnings.extend(errors)
        if errors:
            health["GitHub"] = "PARTIAL"
        for job, tree in lab.items():
            try:
                prs[tree.repo, tree.branch] = job.result()
            except ERRORS as exc:
                health["GitLab"] = "PARTIAL"
                warnings.append(f"GitLab {tree.repo}: {type(exc).__name__}")
        if lab and health["GitLab"] == "OFF":
            health["GitLab"] = "OK"
        health["Cleanup"] = "OK"

        # Render only completed results. Preview mutates its copy while doing I/O.
        checks = {}

        def submit(t):
            row = replace(t)
            checks[pool.submit(preview, row)] = (t, row)

        measuring = Counter(t.path for t in (*usage.values(), *activity.values()))

        def measured(t):
            measuring[t.path] -= 1
            if measuring[t.path] == 0:
                submit(t)

        for t in linked:
            match_prs(t, prs)
            # Wait for local Git and du probes so lsof cannot mistake them for user activity.
            if t.path not in measuring:
                submit(t)

        def progress():
            if show_local:
                result["note"] = f"Checking cleanup · {len(usage)} sizes pending"
                show_local(trees, result)

        progress()
        last = time.monotonic()
        changed = False
        while usage or checks or activity:
            done, _ = wait([*usage, *activity, *checks], return_when=FIRST_COMPLETED)
            for job in done:
                if job in activity:
                    tree = activity.pop(job)
                    try:
                        tree.activity = job.result()
                    except ERRORS as exc:
                        warnings.append(f"Git status {Path(tree.path).name}: {type(exc).__name__}")
                    measured(tree)
                    continue
                if job in usage:
                    t = usage.pop(job)
                    try:
                        t.size_bytes = job.result()
                        if size_stamp(t) == stamps[t.path]:
                            entries[t.path] = dict(stamp=stamps[t.path], bytes=t.size_bytes, checked=time.time())
                            changed = True
                    except ERRORS as exc:
                        health["Disk"] = "PARTIAL"
                        warnings.append(f"Disk {Path(t.path).name}: {type(exc).__name__}")
                    measured(t)
                    continue
                t, row = checks.pop(job)
                try:
                    decision = job.result()
                except ERRORS as exc:
                    warnings.append(f"Cleanup {Path(t.path).name}: {type(exc).__name__}")
                    decision = ("skipped", "Check failed: " + type(exc).__name__)
                if decision[0] == "skipped":
                    health["Cleanup"] = "UNKNOWN"
                t.files, t.primary_refs = row.files, row.primary_refs
                classify(t, decision)
                if health["Git"] != "OK" and t.cleanup == "READY":
                    t.cleanup, t.reason = "UNKNOWN", "Incomplete Git inventory"
            if time.monotonic() - last >= 1 or not (usage or activity or checks):
                if changed:
                    save_cache("sizes-v1.json", entries, warnings)
                    changed = False
                if usage or activity or checks:
                    progress()
                last = time.monotonic()
        result.pop("note", None)
        result["loading"] = False
        return trees, result


def summary(trees, report):
    linked = [t for t in trees if t.kind == "linked"]
    health = report["health"]
    known = any(health.get(k) in ("OK", "PARTIAL") for k in ("GitHub", "GitLab"))
    return dict(
        linked=len(linked), primary=sum(t.kind == "primary" for t in trees),
        stale=sum(t.kind == "stale" for t in trees), managed=sum(t.managed for t in linked),
        ready=sum(t.cleanup == "READY" for t in linked),
        auto_ready=sum(t.cleanup == "READY" and t.managed for t in linked),
        manual_ready=sum(t.cleanup == "READY" and not t.managed for t in linked),
        docker_active=sum(bool(t.running) for t in linked) if health["Docker"] == "OK" else None,
        rex_active=sum(bool(t.panes) for t in linked) if health["Rex"] == "OK" else None,
        merged=sum(t.merged for t in linked) if known else None,
        matched=sum(t.merged and len(t.prs) == 1 and t.prs[0]["matches"] for t in linked) if known else None,
    )


def clean(value):
    return "".join(c if c.isprintable() else " " for c in str(value))


def short(path):
    return path.replace(str(HOME) + "/", "~/", 1)


def clip(text, length):
    return text if len(text) <= length else text[:length-1] + "…"


def pr_label(t):
    if not t.branch and not t.prs:
        return "detached" if t.prs is not None else "detached ?"
    if t.primary_refs:
        return "in " + t.primary_refs[0].removeprefix("origin/")
    if t.prs is None:
        return "?" if "/" in t.repo else "—"
    if not t.prs:
        return "no PR"
    if len(t.prs) > 1:
        return "multiple PRs"
    p = t.prs[0]
    if not t.branch and p.get("containsCommit") and p["isCrossRepository"] is False:
        return f"#{p['number']} {p['state']}"
    return ("!" if t.gitlab else "#") + f"{p['number']} {p['state']}" + ("" if p["matches"] else " ≠")


def blocked_hint(reason):
    if reason.startswith("open files:"):
        return "Save work and leave the directory or close the listed process, then retry."
    if reason.startswith("Rex activity:"):
        return "Cannot verify exclusive use by that pane. Check its foreground program and resume records."
    if reason.startswith("backup failed"):
        return "Backup failed. Check disk space and permissions. Checkout and Docker resources were kept."
    if reason.startswith("no PR"):
        return f"No matching PR. Normal cleanup requires a PR merged for {settings.merged_after_hours}h. Shift+D for manual removal."
    if reason.startswith("protected files:"):
        if "Nested repository" in reason:
            return "Move the nested repository out of this checkout first."
        return "Local files would be lost. Press d for filenames or Shift+D for backup and removal."
    return {
        "PR not merged": "The PR is open or closed without merging. Wait for a merge or use Shift+D.",
        "different upstream": "The upstream points to a different remote or branch. Check git branch -vv.",
        "different tracking tip": "Local HEAD differs from the remote-tracking branch. Check git branch -vv.",
        f"merged under {settings.merged_after_hours}h ago": f"Wait until {settings.merged_after_hours}h after the merge or use Shift+D.",
        "ambiguous PRs": "Multiple PRs matched. Review them before using Shift+D.",
        "different PR tip": "Local HEAD differs from the PR head. Shift+D removes the checkout and keeps the local branch.",
        "different PR source": "The PR is from another repository or branch. Check its source before using Shift+D.",
        "scratch HEAD not in a primary branch": "HEAD is absent from local origin/main, master or develop. Fetch and retry.",
        "unsupported origin": "Normal cleanup needs a supported GitHub origin. Check git remote -v.",
        "commit not verified in merged PR": "Cannot verify this detached commit. Create a branch to keep it first.",
        "Incomplete inventory or checkout changed": "Run wtdeck doctor, then refresh with Ctrl-R and select the checkout again.",
        "active pane or open files": "Save your work and leave this directory. Shift+D can preview closing other Rex panes.",
        "shell in checkout": "Reload wtdeck.zsh or run wtdeck from outside this worktree.",
        "starting directory": "Use Shift+D to remove the starting checkout and return to ~.",
        "Rex panes changed": "The approved pane list or foreground process changed. Preview again.",
        "Rex close failed": "Check Rex and refresh. Some panes may have closed. The checkout was kept.",
        "active or ambiguous Docker resources": "Shift+D can stop dedicated Compose containers. Check shared projects, mounts and config paths.",
        "Docker stop failed": "The worktree was kept. Some containers may have stopped. Check docker ps -a.",
        "activity changed during Docker scan": "Docker resources changed. Refresh and preview again.",
        "locked or operation in progress": "Finish the Git operation or unlock the worktree before retrying.",
        "nested repository": "Move the nested repository out of the checkout first.",
        "pinned worktree": "Use P to unpin this worktree before cleanup.",
        "protected branch": "This branch is protected. Check cleanup.protected_branches.",
        "main branch": "main and master are protected even in force mode.",
        "detached HEAD needs a branch": "Create a branch to preserve this commit before force removal.",
        "selected checkout changed": "The branch, directory or HEAD changed. Refresh and select it again.",
        "special index entries": "Check for submodules, conflicts, skip-worktree or assume-unchanged entries.",
        "sparse checkout": "Sparse checkout is not supported for cleanup.",
    }.get(reason, "Resolve the reported condition, refresh with Ctrl-R and retry.")


def detail(t, *, explain=True):
    yield f"{t.repo}  /  {t.branch or 'detached'}     {t.head[:10]}"
    yield short(t.path)
    if t.activity:
        stamp = datetime.fromtimestamp(t.activity["timestamp"]).strftime("%Y-%m-%d %H:%M")
        yield f"Git        {git_label(t.activity)} · {stamp} ({t.activity['source']})"
    if settings.show_disk_usage:
        yield f"Disk       {size_label(t.size_bytes)}"
    if t.pinned:
        yield "Pinned     Protected from cleanup"
    if t.primary_refs:
        yield "Scratch    HEAD in " + ", ".join(t.primary_refs)
    yield f"Cleanup    {t.mode} · {t.cleanup} · {t.reason}"
    if explain and (t.cleanup == "BLOCKED" or t.reason == "no PR"):
        yield f"Why        {blocked_hint(t.reason)}"
    for pr in t.prs or []:
        when = ""
        if pr["mergedAt"]:
            merged = datetime.fromisoformat(pr["mergedAt"].replace("Z", "+00:00")).astimezone()
            when = merged.strftime(" %Y-%m-%d %H:%M")
        match = "HEAD matches" if pr["matches"] else "HEAD or source differs"
        if not t.branch:
            match = ("contains detached commit" if pr.get("containsCommit") and not pr["isCrossRepository"]
                     else "commit or source not verified")
        label = "MR" if t.gitlab else "PR"
        yield f"{label}         {pr['url']} · {pr['state']}{when} · {match}"
    if t.files:
        yield "Files      " + " · ".join(f"{n} {k}" for k, n in t.files.items())
    if t.panes is None or t.panes:
        yield "Rex        " + ("Unknown" if t.panes is None else ", ".join(t.panes))
    if t.containers is None:
        yield "Docker     Unknown"
    elif not t.containers:
        yield "Docker     No containers"
    else:
        for project in sorted({c["project"] or "(standalone)" for c in t.containers}):
            group = [c for c in t.containers if (c["project"] or "(standalone)") == project]
            yield f"Docker     {project} · {sum(c['state']=='running' for c in group)}/{len(group)} running"
            for c in sorted(group, key=lambda c: (c["state"] != "running", c["service"])):
                yield f"  {c['service']:<18} {c['state']:<10} {', '.join(c['ports'])}"
                for conflict in c.get("conflicts", []):
                    yield f"    Port conflict · {conflict}"
            volumes = sorted({v for c in group for v in c["volumes"]})
            if volumes:
                yield f"Volumes    {len(volumes)} · " + ", ".join(
                    v[:12] if re.fullmatch("[a-f0-9]{64}", v) else v for v in volumes)


def header(trees, report):
    counts = summary(trees, report)
    n = {k: v if v is not None else "?" for k, v in counts.items()}
    s = report["schedule"]
    when = s["last_run"][5:16].replace("T", " ") if s["last_run"] else "?"
    ready = "checking…" if report["loading"] else f"Ready {n['auto_ready']} auto · {n['manual_ready']} manual"
    rex_count = "" if report["health"]["Rex"] == "OFF" else f"   {n['rex_active']} Rex"
    yield (f"WTDeck   {n['linked']} linked   {n['docker_active']} Docker{rex_count}   "
           f"{n['merged']} merged ({n['matched']} exact)   {ready}")
    if s["status"] == "PENDING":
        when = "awaiting first run"
    note = report.get("note", "Checking PRs, cleanup and disk…") if report["loading"] else (
        f"{len(report['warnings'])} warnings · wtdeck doctor" if report["warnings"] else
        f"{n['primary']} primary · {n['stale']} stale")
    if not report["loading"] and report.get("size_cache_hits"):
        note += f" · {report['size_cache_hits']} sizes cached"
    if report.get("message"):
        yield clean(report["message"])
    else:
        yield note if s["status"] == "OFF" else f"Schedule  {s['status']} · {when}    {note}"


def largest(trees):
    return sorted(trees, key=lambda t: (t.size_bytes is None, -(t.size_bytes or 0)))


def ordered(trees):
    def order(t):
        sort_key = ()
        if settings.default_sort == "last_active":
            sort_key = (-((t.activity or {}).get("timestamp", 0)),)
        elif settings.default_sort == "size":
            sort_key = (t.size_bytes is None, -(t.size_bytes or 0))
        return (not t.pinned, *sort_key, not t.active, not t.managed, not t.merged, t.repo, t.branch, t.path)
    return sorted(trees, key=order)


def table(trees, width, color=False):
    show_rex = settings.rex != "off" and bool(shutil.which("rex"))
    repo_width = 14 if width >= 95 else 9
    show_git = width >= 102
    git_width = 14 if width >= 120 else 9
    branch_width = max(10, min(58, width - repo_width - 60 - (git_width + 9 if show_git else 0)
                               + (0 if settings.show_disk_usage else 8) + (0 if show_rex else 5)))
    def row(repo, branch, pr, size, docker, rex, mode, cleanup, status="GIT", last="LAST"):
        git_col = f"{clip(status, git_width):<{git_width}}  {last:>5}  " if show_git else ""
        size_col = f"{size:>6}  " if settings.show_disk_usage else ""
        rex_col = f"{rex:>3}  " if show_rex else ""
        return (f"{clip(repo,repo_width):<{repo_width}}  {clip(branch,branch_width):<{branch_width}}  "
                f"{pr:<16}  {git_col}{size_col}{docker:>6}  {rex_col}{mode:<6}  {cleanup}")
    yield row("REPO", "BRANCH", "PULL REQUEST", "SIZE", "DOCKER", "REX", "MODE", "CLEANUP")
    for t in trees:
        docker = "?" if t.containers is None else f"{t.running}/{len(t.containers)}" if t.containers else "—"
        rex = "?" if t.panes is None else str(len(t.panes)) if t.panes else "—"
        branch = t.branch or "@" + t.head[:9]
        line = row(("★ " if t.pinned else "") + clean(t.repo.split("/")[-1]), clean(branch), pr_label(t), size_label(t.size_bytes),
                   docker, rex, t.mode, t.cleanup, git_label(t.activity), age(t.activity))
        if color:
            shade = {"READY": 78, "WAIT": 221, "BLOCKED": 215, "UNKNOWN": 203, "REVIEW": 213,
                     "OPEN": 81, "ACTIVE": 114, "FAILED": 203, "QUEUED": 221,
                     "CHECKING": 110, "CONFIRM": 229, "REMOVING": 215}.get(t.cleanup, 250)
            line = line[:-len(t.cleanup)] + f"\033[38;5;{shade}m{t.cleanup}\033[0m"
        yield line


def select(trees, args):
    rows = ordered(t for t in trees if t.kind == "linked" and
                  (not args.active or t.active) and (not args.merged or t.merged) and
                  (not args.cleanup or t.managed))
    if getattr(args, "sort", None) == "last_active":
        return sorted(rows, key=lambda t: -(t.activity or {}).get("timestamp", 0))
    return largest(rows) if getattr(args, "sort", None) == "size" else rows


def doctor(trees, report):
    s = report["schedule"]
    print(*header(trees, report), sep="\n")
    print("  ".join(f"{k} {v}" for k, v in report["health"].items()))
    exit_code = s["exit_code"] if s["exit_code"] is not None else "—"
    print(f"{JOB}   runs {s['runs']}   exit {exit_code}")
    print("Last run      ", s["last_run"] or "None recorded")
    print("Last removal  ", clean(s["last_removed"] or "None recorded"))
    print("Log           ", short(str(LOG)))
    for error in s["errors"]:
        print("  !", clean(error))
    for t in trees:
        if t.kind == "stale":
            print("Stale         ", clean(short(t.path)))
        elif t.kind == "primary" and t.containers:
            print(f"Primary        {clean(short(t.path))}  {t.running}/{len(t.containers)} running")
    for c in report["unmatched_containers"] or []:
        print(clean(f"{c['reason']:<14} {c['project'] or '—'}/{c['service']} "
                    f"{c['state']}  {short(c['directory'])}"))
    return int(s["status"] not in {"OK", "RUNNING", "PENDING", "OFF"} or bool(report["warnings"]))


FILTERS = ("All", "Merged", "Active", "Ready", "Blocked", "Pinned")


def visible(tree, mode):
    return (mode == "All" or (mode == "Merged" and tree.merged)
            or (mode == "Active" and tree.active) or (mode == "Pinned" and tree.pinned)
            or tree.cleanup == mode.upper())


def render(trees, report, directory, width, ids, version, jobs, mode="All", group=None):
    rows = ordered(t for t in trees if t.kind == "linked" and
                   (visible(t, mode) or t.path in jobs and not jobs[t.path].finished))
    lines = table(rows, width, color=True)
    headings = ["0\t0\t" + line for line in (*header(trees, report), next(lines))]
    if mode != "All":
        headings[0] = headings[0].replace("WTDeck ", f"WTDeck · {mode} ({len(rows)}) ", 1)
    output = {}
    for tree, line in zip(rows, lines):
        i = ids.setdefault(tree.path, len(ids) + 1)
        key = f"{i}_{version}"
        job = jobs.get(tree.path)
        selected = job and job.matches(tree) and not (tree.pinned and job.finished)
        info = list(detail(tree, explain=not selected))
        if selected and group and job in group.members:
            info = [*group.details(), "", *info]
        elif selected:
            heading = f"Why        {blocked_hint(job.reason)}" if job.state == "BLOCKED" else job.message()
            info = [heading, *job.lines, "", *info]
        (directory / key).write_text("\n".join(map(clean, info)) + "\n")
        (directory / (key + ".json")).write_text(json.dumps(asdict(tree)))
        output[tree.path] = f"{i}\t{key}\t{line}"

    for view, order in (("normal", rows), ("big", largest(rows))):
        (directory / f"{view}{version}").write_text(
            "\n".join(headings + [output[t.path] for t in order]) + "\n")
    # Publish both views and their selection payloads together.
    (directory / "pending").write_text(f"{version}\n")
    (directory / "pending").replace(directory / "current")


def snapshot(trees, report):
    return dict(saved=time.time(), config=repr(settings), trees=[asdict(t) for t in trees if t.kind == "linked"],
                report=dict(health=report["health"], schedule={k: report["schedule"][k]
                            for k in ("status", "last_run")}, warnings=[]))


def cached_rows():
    data = read_cache("dashboard-v1.json")
    if not data:
        return None
    try:
        if data.get("config") != repr(settings) or not 0 <= time.time() - data["saved"] < SNAPSHOT_TTL:
            return None
        trees = [Tree(**row) for row in data["trees"]]
        trees = [t for t in trees if t.kind == "linked" and (Path(t.path) / ".git").is_file()]
        if not trees:
            return None
        when = datetime.fromtimestamp(data["saved"]).strftime("%H:%M:%S")
        report = dict(data["report"], loading=True, note=f"Cached {when} · refreshing…")
        list(header(trees, report))
        for tree in trees:
            list(detail(tree))
        return trees, report
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
        return None


def stream():
    directory = Path.cwd()
    os.environ.setdefault("WTDECK_ORIGIN", os.environ["WTDECK_CWD"])
    warm = os.environ["WTDECK_WARM"] == "1"

    def publish(trees, report):
        if warm and "GitHub" not in report["health"]:
            return
        if not report["loading"] or (not warm and "GitHub" in report["health"]):
            save_cache("dashboard-v1.json", snapshot(trees, report), report["warnings"])
        data = dict(trees=[asdict(t) for t in trees], report=report)
        (directory / "writing").write_text(json.dumps(data))
        (directory / "writing").replace(directory / "live")

    trees, report = scan(publish, refresh=os.environ["WTDECK_REFRESH"] == "1")
    publish(trees, report)


# Use fzf's private Unix socket only when a new snapshot is ready.
def reload_view(directory):
    action = b"reload-sync(sh view)"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(2)
        sock.connect(str(directory / "ui.sock"))
        sock.sendall(b"POST / HTTP/1.0\r\nHost: localhost\r\nContent-Length: "
                     + str(len(action)).encode() + b"\r\n\r\n" + action)
        with sock.makefile("rb") as response:
            status = response.readline().split()
        if len(status) < 2 or not status[1].startswith(b"2"):
            raise RuntimeError("fzf could not reload the dashboard")


VIEW = """
if test -f current; then
    read version < current
    if test -f bysize; then cat "big$version"; else cat "normal$version"; fi
fi
"""


def starting_checkout(path):
    origin = os.environ.get("WTDECK_ORIGIN")
    return bool(origin) and Path(origin).resolve().is_relative_to(path)


def removal_details(path, ref, head, audit, plan, panes=()):
    containers, networks, volumes = plan.containers, plan.networks, plan.volumes
    yield f"Remove {path} · {ref.removeprefix('refs/heads/')} @ {head[:10]}"
    yield audit.basis
    if panes:
        yield f"Close {len(panes)} Rex pane(s) · unsaved work may be lost. Last pane closes its window."
        for pane in panes:
            yield f"  {pane.label} · {pane.block[-8:]} · {pane.name} PID {pane.pid}"
    if audit.force and starting_checkout(path):
        yield "Keep this pane · shell stays in ~ after removing the starting directory."
    if audit.force and (audit.changes or audit.review):
        yield f"Local files will be removed after backup under {cleanup.BACKUPS}"
    yield "Files   " + (", ".join(f"{n} {k}" for k, n in audit.counts.items()) or "clean")
    yield f"Docker  Stop {len(plan.running)} · remove {len(containers)} containers · {len(networks)} networks"
    for cid, (name, state, _) in sorted(containers.items()):
        action = "STOP + REMOVE" if state == "running" else "REMOVE"
        yield f"  {action}  {name} · {cid[:12]} · {state}"
    if plan.running:
        yield "Services may stay stopped if later checks block cleanup."
    for config in sorted(plan.overrides):
        yield f"Keep external override  {config}"
    if networks:
        yield "Networks  " + ", ".join(item[:12] for item in sorted(networks))
    yield f"Keep    branches, images and all volumes ({len(volumes)} mounts)"
    if audit.packages:
        yield "Includes ignored .venv site-packages (grouped above)."
    if audit.force and (audit.changes or audit.review):
        yield "Rebuildable caches and dependency trees are excluded from backup."
        for name, status in sorted(audit.changes.items()):
            yield f"  {status} {name!r}"
    ignored = audit.review.keys() - audit.changes.keys()
    if ignored:
        yield ("Other files to back up:" if audit.force else "These ignored files will also be deleted (Tab to expand):")
        yield from ("  " + repr(name) for name in sorted(ignored))


class Removal:
    """One pending confirmation, pinned to the selected checkout and view."""
    def __init__(self, tree, force=False):
        self.force = force
        self.target = (tree.path, tree.branch, tree.head)
        self.label = tree.branch or "@" + tree.head[:9]
        self.size = tree.size_bytes
        self.state, self.reason = "PENDING", "Waiting for preview · no removal approved"
        self.lines = []
        self.events = Queue()
        self.answer = threading.Event()
        self.approved = False
        self.pane_count = self.stop_count = 0
        self.prompt_version = None
        self.thread = threading.Thread(target=self.run, daemon=True)

    def matches(self, tree):
        return self.target == (tree.path, tree.branch, tree.head)

    @property
    def finished(self):
        return self.state in {"CANCELLED", "FAILED", "REMOVED", "BLOCKED"}

    def message(self):
        return f"{self.state} · {clip(self.label, 38)} · {self.reason}"

    def confirm(self, path, ref, head, audit, plan, panes=()):
        self.pane_count = len(panes)
        self.stop_count = len(plan.running)
        lines = list(removal_details(path, ref, head, audit, plan, panes))
        if self.size is not None:
            lines.insert(2, f"Disk    {size_label(self.size)} at scan time")
        self.events.put(("CONFIRM", lines))
        self.answer.wait()
        return self.approved

    def run(self):
        path = Path(self.target[0])
        try:
            # Never authorize removal from a cached preview or a stale selection.
            warnings = []
            trees = discover(warnings)
            row = next((t for t in trees if t.kind == "linked" and self.matches(t)), None)
            if warnings or row is None:
                result = "keep", "Incomplete inventory or checkout changed"
            elif Path.cwd().is_relative_to(path):
                result = "keep", "shell in checkout"
            elif not self.force and starting_checkout(path):
                result = "keep", "starting directory"
            elif self.answer.is_set():
                result = "keep", "cancelled"
            else:
                result = cleanup.check(path, True, selection=self.target, confirm=self.confirm, force=self.force)
            state, reason = result
            if state == "removed":
                self.events.put(("REMOVED", reason if self.force else str(path)))
            elif reason == "cancelled":
                self.events.put(("CANCELLED", "No changes made"))
            else:
                lines = []
                if reason == "no PR" or reason.startswith("protected files:"):
                    audit = cleanup.FileAudit(detailed=True)
                    cleanup.audit_files(path, self.target[2], audit)
                    if reason == "no PR":
                        reason += " · " + (", ".join(f"{n} {k}" for k, n in audit.counts.items()) or "clean")
                    for name, status in sorted(audit.changes.items()):
                        label = {"??": "Untracked", "!!": "Local settings", "A ": "Staged addition"}.get(status, status)
                        lines.append(f"{label}  {name!r}")
                if reason == "active pane or open files" or reason.startswith("Rex activity:"):
                    _, hits, directories = cleanup.open_files(path)
                    lines.extend(f"  {name} PID {pid} · {directories.get(pid, 'open file')}"
                                 for pid, name in sorted(hits.items()))
                if reason == "active or ambiguous Docker resources":
                    for c in docker(trees)[0].get(str(path), []):
                        lines.append(f"  {c['name']} · {c['state']} · {c['directory']}")
                self.events.put(("BLOCKED", (reason, lines)))
        except Exception as exc:
            # A failed worker must publish a terminal result so the next job can run.
            if isinstance(exc, FileNotFoundError):
                reason = f"Missing {exc.filename}"
            elif isinstance(exc, subprocess.SubprocessError) and getattr(exc, "cmd", None):
                reason = f"{exc.cmd[0]} failed"
            else:
                reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            self.events.put(("FAILED", f"{reason} · recheck worktree and Docker"))

    def update(self, version, timeout=0):
        try:
            self.state, value = self.events.get(timeout=timeout)
        except Empty:
            return False
        if self.state == "CONFIRM":
            self.lines = value
            self.prompt_version = version
            self.reason = "y Remove · n Cancel"
            if self.force:
                actions = []
                if self.stop_count:
                    actions.append(f"Stop {self.stop_count} container(s)")
                if self.pane_count:
                    actions.append(f"Close {self.pane_count} Rex pane(s)")
                actions.append("Force remove")
                self.reason = "y " + " + ".join(actions) + " · n Cancel"
        elif self.state == "BLOCKED":
            self.reason, self.lines = value
        else:
            self.reason = value
            self.lines = []
        return True

    def key(self, key, tree, version):
        if self.state != "CONFIRM" or not self.matches(tree) or version < self.prompt_version:
            return False
        if key == "n":
            self.state, self.reason = "CANCELLED", "No changes made"
            self.lines = []
            self.answer.set()
        elif key == "y":
            self.approved = True
            self.state, self.reason = "QUEUED", "Confirmed · waiting for a removal slot"
        else:
            return False
        return True

    def begin(self):
        self.state = "REMOVING"
        self.reason = "Rechecking and backing up local changes…" if self.force else "Rechecking before removal…"
        self.answer.set()


class Batch:
    """A single approval refers to a frozen set of completed previews."""
    def __init__(self, members):
        self.members = tuple(members)
        self.version = None

    def ready(self, version):
        if self.version is None and all(j.finished or j.state == "CONFIRM" for j in self.members):
            self.version = version
            return True
        return False

    def message(self):
        force = "FORCE" if self.members[0].force else "CLEAN"
        if self.version is None:
            return f"{force} · checking {len(self.members)} selected · no approval yet"
        pending = [j for j in self.members if j.state == "CONFIRM"]
        known = sum(j.size or 0 for j in pending)
        size = size_label(known) + ("+" if any(j.size is None for j in pending) else "")
        return (f"{force} · y Remove {len(pending)} · n Cancel · {len(self.members)-len(pending)} skipped"
                f" · {size} estimated · stop {sum(j.stop_count for j in pending)}"
                f" · close {sum(j.pane_count for j in pending)} panes")

    def details(self):
        yield self.message()
        for job in self.members:
            yield ""
            if job.state == "CONFIRM":
                yield from job.lines
            else:
                yield f"{job.state} · {job.target[0]} · {job.reason}"


class RemovalQueue:
    """Only the UI thread dispatches jobs and updates their visible state."""
    limit = settings.max_parallel

    def __init__(self):
        self.jobs = {}
        self.previews = deque()
        self.pending = deque()
        self.last = None
        self.batch = None

    def request(self, key, rows, version):
        if not rows or len({t.path for t in rows}) != len(rows):
            return False
        if key in ("d", "D"):
            if self.batch or any(t.path in self.jobs and
                                 (not self.jobs[t.path].finished or self.jobs[t.path].state == "REMOVED")
                                 for t in rows):
                return False
            for tree in rows:
                self.key(key, tree, version)
            if len(rows) > 1:
                self.batch = Batch([self.jobs[t.path] for t in rows])
            return True
        if not self.batch:
            return self.key(key, rows[0], version)
        batch = self.batch
        if (batch.version is None or version < batch.version or not any(
                j.matches(rows[0]) and (key == "n" or j.state == "CONFIRM") for j in batch.members)
                or any(self.jobs.get(j.target[0]) is not j for j in batch.members)):
            return False
        for job in batch.members:
            if job.state == "CONFIRM":
                path, branch, head = job.target
                self.key(key, Tree(path, "", branch, head, "linked"), version)
        self.batch = None
        return True

    def key(self, key, tree, version):
        job = self.jobs.get(tree.path)
        if key in ("d", "D"):
            if job and (not job.finished or job.state == "REMOVED"):
                return False
            job = Removal(tree, force=key == "D")
            self.jobs[tree.path] = job
            self.previews.append(job)
            self.dispatch()
        elif job and job.key(key, tree, version):
            if job.approved:
                self.pending.append(job)
                self.dispatch()
        else:
            return False
        self.last = job
        return True

    def dispatch(self):
        # A slow preview or a pending prompt must not occupy a removal slot.
        checking = sum(job.state == "CHECKING" for job in self.jobs.values())
        while self.previews and checking < self.limit:
            job = self.previews.popleft()
            job.state = "CHECKING"
            job.reason = "Force preview · checking files, activity and Docker…" if job.force else "Checking cleanup preview…"
            job.thread.start()
            checking += 1
        running = sum(job.state == "REMOVING" for job in self.jobs.values())
        while self.pending and running < self.limit:
            self.pending.popleft().begin()
            running += 1

    def update(self, version):
        changed = False
        for job in self.jobs.values():
            if not job.finished and job.update(version):
                self.last = job
                changed = True
        if self.batch and self.batch.ready(version):
            changed = True
            if all(j.finished for j in self.batch.members):
                self.batch = None
        if changed:
            self.dispatch()
        return changed

    def rows(self, trees):
        for tree in trees:
            job = self.jobs.get(tree.path)
            if job and job.state == "REMOVED":
                continue
            if job and job.matches(tree) and job.state != "CANCELLED" and not (tree.pinned and job.finished):
                tree = replace(tree, cleanup=job.state, reason=job.reason)
            yield tree

    def message(self):
        counts = Counter(job.state for job in self.jobs.values() if not job.finished)
        parts = []
        if counts:
            parts.append(f"{counts['REMOVING']} removing · {len(self.pending)} queued")
            if counts["CHECKING"]:
                parts.append(f"{counts['CHECKING']} checking")
            if self.previews:
                parts.append(f"{len(self.previews)} awaiting preview")
            if counts["CONFIRM"]:
                parts.append(f"{counts['CONFIRM']} to confirm")
        if self.batch:
            parts.insert(0, self.batch.message())
        elif self.last:
            parts.append(self.last.message())
        return "   ".join(parts)

    def finish(self):
        # An unconfirmed worker must never resume with permission to remove.
        self.previews.clear()
        for job in self.jobs.values():
            if not job.approved:
                job.answer.set()
        while True:
            running = [job for job in self.jobs.values() if job.state == "REMOVING"]
            if not running:
                return
            # Keep filling free slots even if the oldest removal is slow.
            running[0].thread.join(timeout=0.08)
            for job in running:
                if job.thread.is_alive():
                    continue
                if not job.update(0):
                    job.state, job.reason = "FAILED", "Removal ended without a result"
                print(clean(job.message()), file=sys.stderr)
                self.dispatch()


def interact(ui, scanner, directory, width, cached):
    ids = {}
    version = 0
    removals = RemovalQueue()
    mode = "All"
    notice = ""
    trees, report = cached or ([], None)
    changed = bool(cached)
    failed = False
    try:
        with (directory / "actions").open() as actions:
            while ui.poll() is None:
                live = directory / "live"
                if live.exists():
                    live.replace(directory / "reading")
                    data = json.loads((directory / "reading").read_text())
                    trees = [Tree(**t) for t in data["trees"]]
                    report = data["report"]
                    changed = True
                if not failed and scanner.poll() not in (None, 0):
                    failed = changed = True
                    if report is None:
                        raise RuntimeError("WTDeck scan failed. Run wtdeck doctor.")
                for line in actions:
                    notice = ""
                    if line == "f\n":
                        mode = FILTERS[(FILTERS.index(mode) + 1) % len(FILTERS)]
                        changed = True
                        continue
                    if not re.fullmatch(r"[dynDP](?: \d+_\d+)+\n", line):
                        continue
                    key, *tokens = line.split()
                    selected = [Tree(**json.loads((directory / (token + ".json")).read_text())) for token in tokens]
                    if key == "P":
                        row = selected[0]
                        try:
                            path = Path(row.path)
                            cleanup.registered(path)
                            if storage.pinned(path) != row.pinned:
                                raise ValueError("Pin changed · refresh first")
                            storage.set_pin(path, not row.pinned)
                            notice = "Unpinned · d to recheck" if row.pinned else "Pinned · protected from cleanup"
                        except ERRORS as exc:
                            notice = f"Pin failed · {exc}"
                    elif not removals.request(key, selected, int(tokens[0].split("_")[1])):
                        notice = "Select a row with a completed preview or finish the current batch"
                    changed = True
                if removals.update(version + 1):
                    changed = True
                if changed and report is not None and (directory / "ui.sock").exists():
                    version += 1
                    info = report.copy()
                    for row in trees:
                        if row.kind == "linked":
                            row.pinned = storage.pinned(row.path)
                            if row.pinned:
                                row.cleanup, row.reason = "BLOCKED", "pinned worktree"
                            elif row.reason == "pinned worktree":
                                row.cleanup, row.reason = "REVIEW", "Unpinned · d to recheck"
                    message = notice or removals.message()
                    if failed:
                        message = ("Scan failed · run wtdeck doctor   " + message).rstrip()
                    if message:
                        info["message"] = message
                    render(list(removals.rows(trees)), info, directory, width, ids, version, removals.jobs, mode, removals.batch)
                    try:
                        reload_view(directory)
                    except (OSError, RuntimeError):
                        if ui.poll() is None:
                            raise
                    changed = False
                time.sleep(0.08)
    finally:
        removals.finish()


def dashboard(print_dir=False, refresh=False):
    if not shutil.which("fzf"):
        sys.exit("WTDeck requires fzf for interactive use. Try 'wtdeck list'.")
    with tempfile.TemporaryDirectory(prefix="wtdeck-") as folder:
        (Path(folder) / "view").write_text(VIEW)
        worker = [sys.executable, "-I", "-c",
                  "import os,runpy,sys; sys.path.insert(0,os.path.dirname(sys.argv[1])); "
                  "runpy.run_path(sys.argv[1])['stream']()", str(Path(__file__).resolve())]
        enter_action = "cd" if print_dir else "Print cd"
        keys = "j,k,q,s,d,D,y,n,P,f,a,space,p,g,o,c,l,v,m,h,u,N,b,?,/"
        tools = ["--bind=" + key + ":execute(sh tool " + ("help" if key == "?" else key)
                 + ("" if key in "Nhbu?" else " {2}") + ")+transform(sh rescan-if-needed)"
                 for key in "pgoclvmhuNb?"]
        cmd = ["fzf", "--ansi", "--multi", "--bind=enter:deselect-all+accept", "--layout=reverse", "--no-sort", "--delimiter=\t",
               "--with-nth=3..", "--accept-nth=2", "--track", "--id-nth=1", "--header-lines=3", "--header-first", "--border=rounded",
               "--border-label= WTDeck ", "--prompt= Search › ", "--info=inline-right",
               "--color=border:60,header:110,prompt:80,pointer:80,hl:222,hl+:222",
               "--header=Scanning worktrees…", "--bind=result:change-header()",
               "--preview=cat {2}", "--preview-window=down,38%,wrap,border-top",
               "--bind=tab:change-preview-window(down,80%,wrap,border-top|down,38%,wrap,border-top)",
               "--listen=ui.sock",
               "--bind=load:transform:if test -f jump; then unlink jump; echo first; fi",
               "--bind=s:transform:if test -f bysize; then unlink bysize; label=WTDeck; "
               'else touch bysize jump; label="WTDeck · Size ↓"; fi; '
               'printf "change-border-label( %s )+reload-sync(sh view)" "$label"',
               "--bind=ctrl-r:print(refresh)+accept-or-print-query",
               "--no-input", "--bind=j:down,k:up,q:abort,ctrl-j:down,ctrl-k:up",
               "--bind=space:toggle,a:toggle-all,f:deselect-all+execute-silent(echo f >> actions)",
               *(f"--bind={key}:execute-silent(echo {key} {{+2}} >> actions)+deselect-all" for key in "dD"),
               *(f"--bind={key}:execute-silent(echo {key} {{2}} >> actions)" for key in "ynP"),
               *tools,
               f"--bind=/:deselect-all+show-input+unbind({keys})",
               '--bind=esc:transform:if [ "$FZF_INPUT_STATE" = enabled ]; then '
               f'echo "hide-input+rebind({keys})"; else echo abort; fi',
               f"--footer= j/k Move  / Search  f Filter  Space Mark  Enter {enter_action}  Tab Details  s Size  d Clean  D Force  ? Help  q Quit "]
        directory = Path(folder)
        (directory / "actions").touch()
        tool = [sys.executable, "-I", "-c",
                "import sys;sys.path.insert(0,sys.argv[1]);import wtdeck_actions;wtdeck_actions.show()",
                str(Path(__file__).resolve().parent)]
        (directory / "tool").write_text('exec ' + shlex.join(tool) + ' "$@" </dev/tty >/dev/tty 2>&1\n')
        (directory / "rescan-if-needed").write_text(
            'if test -f rescan; then unlink rescan; echo "print(refresh)+accept-or-print-query"; fi\n')
        cached = None if refresh else cached_rows()
        width = os.get_terminal_size(sys.stderr.fileno()).columns - 7
        env = {**os.environ, "FZF_DEFAULT_OPTS": "", "FZF_DEFAULT_OPTS_FILE": "", "SHELL": "/bin/sh",
               "WTDECK_CWD": os.getcwd(), "WTDECK_WARM": "1" if cached else "0",
               "WTDECK_REFRESH": "1" if refresh else "0", "FZF_DEFAULT_COMMAND": "sh view"}
        env.pop("FZF_API_KEY", None)
        with subprocess.Popen(worker, cwd=folder, env=env, start_new_session=True,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL) as scanner:
            try:
                with subprocess.Popen(cmd, cwd=folder, env=env, text=True, stdout=subprocess.PIPE) as ui:
                    try:
                        interact(ui, scanner, directory, width, cached)
                    finally:
                        if ui.poll() is None:
                            ui.terminate()
                    output = ui.stdout.read()
            finally:
                if scanner.poll() is None:
                    try:
                        os.killpg(scanner.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
        if ui.returncode not in (0, 1, 130):
            sys.exit("fzf failed. Use 'wtdeck list' for text output.")
        if ui.returncode or not output:
            return False
        fields = output.splitlines()
        if fields[0] == "refresh":
            return "refresh"
        key = fields[-1]
        if not re.fullmatch(r"\d+_\d+", key):
            return True
        tree = Tree(**json.loads((Path(folder) / (key + ".json")).read_text()))
        if cached and tree.path in {t.path for t in cached[0]}:
            try:
                _, _, _, ref = cleanup.registered(Path(tree.path))
                if (ref != ("refs/heads/" + tree.branch if tree.branch else "HEAD")
                        or git(tree.path, "rev-parse", "HEAD").strip() != tree.head):
                    return "refresh"
            except ERRORS:
                return "refresh"
        if not Path(tree.path).is_dir() or not Path(tree.path).is_absolute():
            sys.exit("Worktree directory unavailable. Refresh WTDeck.")
        if print_dir:
            if "\n" in tree.path:
                sys.exit("Cannot pass a multiline path to the shell.")
            try:
                visits = storage.DATA / "visits"
                visits.mkdir(mode=0o700, parents=True, exist_ok=True)
                (visits / storage.key(tree.path)).touch(mode=0o600)
            except OSError:
                print("Could not save visit time", file=sys.stderr)
            print(tree.path)
        else:
            print("Directory unchanged. Run the command below to switch.", file=sys.stderr)
            integration = Path(__file__).resolve().with_suffix(".zsh")
            if integration.is_file():
                print("To enable Enter to cd in zsh, run: source " + shlex.quote(str(integration)),
                      file=sys.stderr)
            print("cd -- " + shlex.quote(tree.path))
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--print-dir", action="store_true", help="print selected path for shell integration")
    from wtdeck_actions import add_commands, cli, describe
    commands = parser.add_subparsers(dest="command")
    add_commands(commands)
    listing = commands.add_parser("list", help="print a worktree snapshot")
    listing.add_argument("--active", action="store_true", help="running containers or a Rex pane")
    listing.add_argument("--merged", action="store_true", help="branch or commit has a merged PR")
    listing.add_argument("--cleanup", action="store_true", help="all checkouts in cleanup scope")
    listing.add_argument("--refresh", action="store_true", help="remeasure all directory sizes")
    listing.add_argument("--sort", choices=["size", "last_active"], help="sort largest or most recently active first")
    listing.add_argument("--json", action="store_true", help="machine-readable snapshot")
    commands.add_parser("doctor", help="inspect sources, LaunchAgent, stale and unmapped resources")
    cleaning = commands.add_parser("cleanup", allow_abbrev=False,
                                    help="preview eligible AUTO checkouts, or apply explicitly")
    cleaning.add_argument("--apply", action="store_true",
                          help="remove eligible worktrees and their stopped Compose resources, keep branches and volumes")
    args = parser.parse_args()
    if args.print_dir and (args.command or not sys.stdin.isatty()):
        parser.error("--print-dir requires the interactive dashboard")
    if args.command not in (None, "cleanup", "list", "doctor"):
        try:
            cli(args)
        except ERRORS as exc:
            parser.error(clean(describe(exc)))
        return 0
    if args.command == "cleanup":
        return cleanup.run(apply=args.apply)
    if not args.command and sys.stdin.isatty() and (sys.stdout.isatty() or args.print_dir):
        refresh = False
        while True:
            action = dashboard(args.print_dir, refresh)
            if not action:
                break
            refresh = action == "refresh"
        return 0
    if not args.command:
        args = parser.parse_args(["list"])
    trees, report = scan(sizes=args.command == "list", refresh=args.command == "list" and args.refresh)
    if args.command == "list" and args.json:
        data = dict(report, summary=summary(trees, report),
                    worktrees=[dict(asdict(t), active=t.active, running=t.running,
                                    merged=t.merged, managed=t.managed, mode=t.mode) for t in select(trees, args)],
                    primary=[asdict(t) for t in trees if t.kind == "primary"],
                    stale=[t.path for t in trees if t.kind == "stale"])
        print(json.dumps(data, ensure_ascii=True))
        return 0
    for warning in report["warnings"]:
        print("!", clean(warning), file=sys.stderr)
    if args.command == "doctor":
        return doctor(trees, report)
    rows = select(trees, args)
    print(*header(trees, report), sep="\n")
    print(*table(rows, shutil.get_terminal_size((118, 24)).columns, sys.stdout.isatty()), sep="\n")
    if args.cleanup:
        for t in rows:
            extra = " · ".join(f"{n} {k}" for k, n in (t.files or {}).items())
            print(clean(f"{Path(t.path).name}  {t.reason}" + (f" · {extra}" if extra else "")))
    return 0


if __name__ == "__main__":
    sys.modules["wtdeck"] = sys.modules[__name__]
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
