"""Guarded cleanup shared by the dashboard, CLI and LaunchAgent."""
from collections import Counter
from dataclasses import dataclass, field, replace
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from contextlib import nullcontext
import wtdeck_state as storage
from wtdeck_config import settings
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit


def git(path, *args):
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
        cwd=path, capture_output=True, check=True, timeout=60,
    )
    if result.stderr:  # Git can return success after skipping unreadable directories.
        raise RuntimeError("git warning")
    return result.stdout


def commit_prs(repo, head):
    # GitHub can associate a commit with a PR without listing it as a PR commit.
    def query(endpoint, page=1):
        return json.loads(subprocess.run(
            ["gh", "api", "--hostname", "github.com", f"repos/{repo}/{endpoint}?per_page=100&page={page}"],
            capture_output=True, check=True, timeout=30,
        ).stdout)

    rows = query(f"commits/{head}/pulls")
    if not isinstance(rows, list) or len(rows) >= 100:
        raise ValueError("incomplete commit lookup")
    result = []
    for pr in rows:
        source = pr["head"]["repo"]
        merged = pr["merged_at"]
        contains = pr["head"]["sha"] == head
        if merged and not contains and len(rows) == 1:
            # The PR commits endpoint returns at most 250 entries.
            for page in range(1, 4):
                commits = query(f"pulls/{pr['number']}/commits", page)
                contains = any(commit["sha"] == head for commit in commits)
                if contains or len(commits) < 100:
                    break
        result.append(dict(number=pr["number"], url=pr["html_url"], mergedAt=merged,
                           state="MERGED" if merged else pr["state"].upper(),
                           headRefName=pr["head"]["ref"], headRefOid=pr["head"]["sha"],
                           isCrossRepository=not source or source["full_name"].lower() != repo.lower(),
                           containsCommit=contains))
    return result


def scratch_refs(path, head):
    names = ("main", "master", "develop")
    refs = git(path, "--no-replace-objects", "for-each-ref", "--contains", head,
               "--format=%(refname)", *("refs/remotes/origin/" + name for name in names))
    found = set(refs.decode().splitlines())
    return [f"origin/{name}" for name in names if f"refs/remotes/origin/{name}" in found]


def inspect_tree(path: Path, now: datetime, *, audit=None, prs=None, manual=False) -> tuple[str, str, str]:
    head = git(path, "rev-parse", "--verify", "HEAD").decode().strip()
    admin, common, ref = git(
        path, "rev-parse", "--absolute-git-dir", "--path-format=absolute",
        "--git-common-dir", "--symbolic-full-name", "HEAD",
    ).decode().splitlines()
    detached = ref == "HEAD"
    if admin == common or not (ref.startswith("refs/heads/") or (manual and detached)):
        return "keep", "primary or detached", head
    branch = ref.removeprefix("refs/heads/")
    if branch in settings.protected_branches:
        return "keep", "protected branch", head
    if branch in ("main", "master"):
        return "keep", "main branch", head

    if audit is not None and audit.force:
        if detached:
            return "keep", "detached HEAD needs a branch", head
        audit.basis = "FORCE · skips PR, merge age and upstream checks"
        return local_status(path, Path(admin), ref, head, audit)

    if settings.github == "off":
        return "keep", "GitHub disabled", head
    url = git(path, "remote", "get-url", "origin").decode().rstrip("\n")
    origin = re.fullmatch(
        r"(?:git@github\.com:|(?:https://|ssh://git@)github\.com/)"
        r"([\w.-]+/[\w.-]+?)(?:\.git)?/?", url, re.ASCII | re.IGNORECASE,
    )
    if not origin:
        return "keep", "unsupported origin", head
    if detached and prs is None:
        prs = commit_prs(origin[1], head)
    if prs is None:
        prs = json.loads(subprocess.run(
            ["gh", "pr", "list", "--repo", "github.com/" + origin[1], "--head", branch,
             "--state", "all", "--limit", "2", "--json",
             "number,headRefName,headRefOid,isCrossRepository,state,mergedAt"],
            capture_output=True, check=True, timeout=30,
        ).stdout)
    if not isinstance(prs, list):
        raise ValueError("invalid PR list")
    if not prs:
        if manual and branch.startswith("scratch-"):
            refs = scratch_refs(path, head)
            if not refs:
                return "keep", "scratch HEAD not in a primary branch", head
            if audit is not None:
                audit.primary_refs = tuple(refs)
                audit.basis = "Scratch HEAD in " + ", ".join(refs)
            return local_status(path, Path(admin), ref, head, audit)
        if (path.name.startswith("scratch-") and now.timestamp() - getattr(path.stat(), "st_birthtime", path.stat().st_mtime) >= 7 * 86400):
            return "remind", "scratch 7d+ without PR", head
        return "keep", "no PR", head
    if len(prs) != 1:
        return "keep", "ambiguous PRs", head
    pr = prs[0]
    if pr["isCrossRepository"] is not False or (not detached and pr["headRefName"] != branch):
        return "keep", "different PR source", head
    if pr["state"] != "MERGED":
        return "keep", "PR not merged", head
    if detached and pr.get("containsCommit") is not True:
        return "keep", "commit not verified in merged PR", head
    if not detached and pr["headRefOid"] != head:
        return "keep", "different PR tip", head
    merged = datetime.strptime(pr["mergedAt"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    if now - merged < timedelta(hours=settings.merged_after_hours):
        return "keep", f"merged under {settings.merged_after_hours}h ago", head

    if audit is not None:
        match = "contains detached commit" if detached else "HEAD matches"
        audit.basis = f"PR #{pr.get('number', '?')} merged {settings.merged_after_hours}h+ · {match}"
    return local_status(path, Path(admin), ref, head, audit)


REBUILDABLE = {"Python cache", "Tool cache", "node_modules", "Default settings"}
PROTECTED = {"Tracked changes", "Untracked", "Local settings", "Nested repository"}


@dataclass
class FileAudit:
    detailed: bool = False
    force: bool = False
    changes: dict = field(default_factory=dict)
    staged: bytes = b""
    unstaged: bytes = b""
    basis: str = ""
    primary_refs: tuple = ()
    counts: Counter = field(default_factory=Counter)
    ignored: bytes = b""
    review: dict = field(default_factory=dict)
    packages: dict = field(default_factory=dict)


def file_kind(path, name, head):
    if name.endswith(b"/") or b"/.git/" in b"/" + name:
        return "Nested repository"
    parts = name.split(b"/")
    leaf = parts[-1]
    # A package's example .env is not the project's .env. Keep these manual-only.
    installed = b".venv" in parts and re.search(
        rb"(?:^|/)\.venv/(?:lib/python[0-9.]+|Lib)/site-packages/", name)
    if (installed or b"node_modules" in parts[:-2]) and (
            leaf.startswith(b".env") or leaf in (b"settings.py", b"local_settings.py")):
        return "Dependency settings"
    if installed:
        return "Virtualenv packages"
    if leaf.startswith(b".env") or leaf == b"local_settings.py":
        return "Local settings"
    if leaf == b"settings.py":
        settings = path / os.fsdecode(name)
        default = os.fsdecode(name) + ".default"
        if (not settings.is_symlink() and settings.is_file()
                and git(path, "--literal-pathspecs", "ls-tree", head, "--", default).startswith(b"100")
                and git(path, "cat-file", "blob", f"{head}:{default}") == settings.read_bytes()):
            return "Default settings"
        return "Local settings"
    if leaf.startswith(b"celerybeat-schedule"):
        return "Celery data"
    if leaf.endswith(b".log"):
        return "Logs"
    if b"node_modules" in parts[:-1]:
        return "node_modules"
    if b"__pycache__" in parts[:-1] or leaf.endswith(b".pyc"):
        return "Python cache"
    if b".ruff_cache" in parts[:-1] or b".pytest_cache" in parts[:-1]:
        return "Tool cache"
    return "Other ignored"


def audit_files(path, head, audit, *, snapshot=False):
    path = Path(path)
    counts = audit.counts
    tracked = git(path, "status", "--porcelain", "-uno", "-z", "--ignore-submodules=none", "--no-renames")
    if tracked:
        counts["Tracked changes"] = tracked.count(b"\0")
    untracked = git(path, "ls-files", "--others", "--exclude-standard", "-z")
    if untracked:
        counts["Untracked"] = untracked.count(b"\0")
    if audit.detailed:
        for record in tracked.split(b"\0"):
            if record:
                audit.changes[os.fsdecode(record[3:])] = record[:2].decode()
        for name in untracked.split(b"\0"):
            if name:
                audit.changes[os.fsdecode(name)] = "??"
                if name.endswith(b"/") or b"/.git/" in b"/" + name:
                    counts["Nested repository"] += 1
    if audit.force and tracked:
        diff = ("diff", "--binary", "--full-index", "--no-renames", "--no-ext-diff",
                "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", "--no-color")
        audit.staged = git(path, *diff, "--cached", head, "--")
        audit.unstaged = git(path, *diff, "--")
    ignored = git(path, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    if snapshot:
        audit.ignored = ignored
    for name in ignored.split(b"\0"):
        if not name:
            continue
        kind = file_kind(path, name, head)
        counts[kind] += 1
        if audit.detailed and kind == "Local settings":
            audit.changes[os.fsdecode(name)] = "!!"
        if audit.detailed and kind not in REBUILDABLE and kind not in PROTECTED:
            entry = os.fsdecode(name)
            info = (path / entry).lstat()
            snapshot_files = audit.packages if kind == "Virtualenv packages" else audit.review
            snapshot_files[entry] = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    if audit.force:
        for name, status in audit.changes.items():
            if name.endswith("/"):
                continue
            try:
                info = (path / name).lstat()
            except FileNotFoundError:
                if status not in ("??", "!!"):
                    continue
                raise
            if stat.S_ISDIR(info.st_mode):
                continue  # A tracked file was replaced by a directory of separately listed files.
            audit.review[name] = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


BACKUPS = Path.home() / ".local/share/wtdeck/backups"


def backup_changes(path, head, ref, audit):
    if BACKUPS.resolve().is_relative_to(path):
        raise ValueError("backup directory is inside worktree")
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix=datetime.now().strftime("%Y%m%d-%H%M%S-"), dir=BACKUPS))
    # Store both index and working tree versions. Do not mutate the checkout or stash.
    common = os.fsdecode(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").rstrip(b"\n"))
    # Git patches already reconstruct tracked files, including staged additions.
    extras = [name for name in audit.review if audit.changes.get(name) in (None, "??", "!!")]
    (folder / "checkout.json").write_text(json.dumps(dict(
        path=str(path), ref=ref, head=head, common=common, extras=extras,
        patches=[name for name, patch in (("staged.patch", audit.staged), ("unstaged.patch", audit.unstaged))
                 if patch])))
    for name, content in (("staged.patch", audit.staged), ("unstaged.patch", audit.unstaged)):
        if content:
            (folder / name).write_bytes(content)
    for name in audit.review:
        source = path / name
        if (source.parent.resolve() != source.parent or not source.is_relative_to(path)
                or ".." in Path(name).parts or Path(name).is_absolute()):
            raise ValueError("unsafe backup path")
        destination = folder / "files" / name
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copy2(source, destination, follow_symlinks=False)
    return folder


def nested_repo(path):
    # Git can hide a nested .git inside an already tracked directory.
    def unreadable(error):
        raise error

    for directory, dirs, files in os.walk(path, onerror=unreadable):
        if directory != str(path) and (".git" in dirs or ".git" in files):
            return True
    return False


def local_status(path, admin, ref, head, audit=None):
    audit = audit if audit is not None else FileAudit()
    branch = ref.removeprefix("refs/heads/")
    markers = ("locked", "index.lock", "HEAD.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD",
               "REVERT_HEAD", "BISECT_START", "rebase-apply", "rebase-merge", "sequencer")
    if any((admin / name).exists() for name in markers):
        return "keep", "locked or operation in progress", head
    if ref != "HEAD" and not audit.force:
        remote = git(path, "config", "--default=", "--get", f"branch.{branch}.remote")
        merge = git(path, "config", "--default=", "--get", f"branch.{branch}.merge")
        if (remote, merge) not in ((b"\n", b"\n"), (b"origin\n", f"{ref}\n".encode())):
            return "keep", "different upstream", head
        tracking = git(path, "for-each-ref", "--format=%(objectname)", "refs/remotes/origin/" + branch)
        if tracking and tracking != f"{head}\n".encode():
            return "keep", "different tracking tip", head
    if git(path, "config", "--bool", "--default=false", "--get", "core.sparseCheckout") != b"false\n":
        return "keep", "sparse checkout", head
    entries = git(path, "ls-files", "-v", "--stage", "-z").split(b"\0")
    if any(entry and not entry.startswith((b"H 100", b"H 120")) for entry in entries):
        return "keep", "special index entries", head
    if audit.force and nested_repo(path):
        return "keep", "nested repository", head
    audit_files(path, head, audit, snapshot=True)
    if audit.force:
        if "Nested repository" in audit.counts:
            return "keep", "nested repository", head
        return "eligible", "manual force", head
    protected = PROTECTED.intersection(audit.counts)
    if protected:
        return "keep", "protected files: " + ", ".join(sorted(protected)), head
    if set(audit.counts) - REBUILDABLE:
        return "keep", "ignored files need review", head
    return "eligible", f"merged {settings.merged_after_hours}h+ and clean", head


ROOT = Path.home() / ".worktrees"
# Resume records protect agents whose process is currently running from $HOME.
REX_ACTIVITY = r"""
local out = {}
local server = assert(rex.call("server.status"))
for _, s in ipairs(assert(rex.call("session.list")).sessions or {}) do
  local sid = s.session_id
  local view = assert(rex.call("session.attach", {session_id=sid})).view
  local titles = {}
  for _, w in ipairs(view.windows or {}) do titles[w.window_id] = w.label end
  for _, b in ipairs(assert(rex.call("session.list_blocks", {session_id=sid})).blocks or {}) do
    if b.flavor:match("^com%.superlogical%.terminal%.") then
      local function read(method)
        return assert(rex.block.call("com.superlogical.terminal", method, {session_id=sid, block_id=b.block_id}))
      end
      local p = read("process")
      local fg, child = p.foreground or {}, p.child or {}
      local paths = {}
      local function add(path)
        if path and path ~= "" then paths[#paths+1] = path end
      end
      add(fg.cwd)
      add(child.cwd)
      for _, a in ipairs(p.ancestors or {}) do add(a.cwd) end
      for _, r in ipairs(read("program_resume_records").records or {}) do add(r.cwd) end
      out[#out+1] = {session=sid, window=b.window_id, block=b.block_id,
        label=s.label .. " / " .. (titles[b.window_id] or b.window_id or "?"),
        on_host=b.host_id == server.host_id, pid=fg.pid, name=fg.name, child=child.pid,
        cwd=fg.cwd, pwd=read("pwd").pwd, paths=paths}
    end
  end
end
print(rex.json.encode(out))
"""


def rex_path(value):
    return unquote(urlsplit(value).path) if value.startswith("file://") else value


def rex_activity():
    def rex(*args):
        return json.loads(subprocess.check_output(
            ["rex", "--autostart=false", *args], timeout=25, stderr=subprocess.PIPE))

    if settings.rex == "off":
        return []
    sessions = rex("ls", "--json")["sessions"] if shutil.which("rex") else []
    if not sessions:
        return []
    for session in sessions:
        sid = session["session_id"]
        blocks = rex("block", "ls", "-s", sid, "--json")["blocks"]
        if blocks:
            rows = rex("do", "-s", sid, "-b", blocks[0]["block_id"], "-e", REX_ACTIVITY)
            if not rows or not any(r["paths"] or r.get("pwd") for r in rows):
                raise RuntimeError("no Rex activity data")
            for row in rows:
                row["paths"] = [rex_path(d) for d in row["paths"]]
                row["pwd"] = rex_path(row.get("pwd") or "")
            return rows
    raise RuntimeError("no accessible Rex pane")


@dataclass(frozen=True)
class Pane:
    session: str
    window: str
    block: str
    label: str
    pid: int
    name: str
    cwd: str
    child: int


def open_files(path, *, docker_binds=()):
    result = subprocess.run(
        [shutil.which("lsof") or "/usr/sbin/lsof", "-nP", "-a", "-u", str(os.getuid()), "-F0pcRfn"],
        capture_output=True, check=True, timeout=30,
    )
    if result.stderr or not result.stdout:
        raise RuntimeError("incomplete process list")
    prefix = str(path).casefold()
    parents, hits, directories = {}, {}, {}
    docker_vms, outside_binds = set(), set()
    vm_dir = str(Path.home() / "Library/Containers/com.docker.docker/Data/vms") + "/"
    pid, name, fd = 0, "unknown", ""
    for item in os.fsdecode(result.stdout).split("\0"):
        item = item.lstrip("\n")
        if item.startswith("p"):
            pid, name, fd = int(item[1:]), "unknown", ""
        elif item.startswith("R"):
            parents[pid] = int(item[1:])
        elif item.startswith("c"):
            name = item[1:]
        elif item.startswith("f"):
            fd = item[1:]
        elif item.startswith("n/"):
            filename = item[1:].casefold()
            if docker_binds and item[1:].startswith(vm_dir) and item.endswith("/data/Docker.raw"):
                docker_vms.add(pid)
            if filename == prefix or filename.startswith(prefix + "/"):
                hits[pid] = name
                if fd == "cwd":
                    directories[pid] = item[1:]
                # Desktop also opens each mount's parent directories.
                if docker_binds and not any(item[1:] == root or item[1:].startswith(root + "/")
                                            or root.startswith(item[1:] + "/") for root in docker_binds):
                    outside_binds.add(pid)
    # VirtioFS can cache handles even after container removal. Never exempt
    # other VMs, cwd holders or files outside the confirmed bind mounts.
    if docker_binds:
        for pid in hits.keys() - outside_binds - directories.keys():
            if (pid in docker_vms or hits[pid] == "com.docker.backend") and docker_desktop_process(pid, hits[pid]):
                del hits[pid]
    return parents, hits, directories


def docker_desktop_process(pid, name):
    executables = {
        "com.docker.backend": "/Applications/Docker.app/Contents/MacOS/com.docker.backend",
        "com.apple.Virtualization.Virtua": (
            "/System/Library/Frameworks/Virtualization.framework/Versions/A/XPCServices/"
            "com.apple.Virtualization.VirtualMachine.xpc/Contents/MacOS/com.apple.Virtualization.VirtualMachine"),
    }
    if name not in executables:
        return False
    result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "comm="],
                            capture_output=True, text=True, timeout=5)
    return result.returncode == 0 and result.stdout.strip() == executables[name]


def in_use(path, *, panes=None, docker_binds=()):
    """Collect closable terminals only for an explicit interactive force preview."""
    def inside(value):
        return value and Path(value).is_absolute() and Path(value).resolve().is_relative_to(path)

    matched = []
    with _rex_lock:
        rows = rex_activity()
    for row in rows:
        live = any(inside(d) for d in row["paths"])
        if live or inside(row.get("pwd")):
            if panes is None:
                return "active pane or open files"
            matched.append((row, live))
    parents, hits, directories = open_files(path, docker_binds=docker_binds)
    caller = set()
    pid = os.getpid()
    while pid and pid not in caller:
        caller.add(pid)
        pid = parents.get(pid)
    for row, live in matched:
        pid, child = row.get("pid"), row.get("child")
        own = pid in caller or child in caller
        # Rex's last shell prompt can still point at the parked shell's old cwd.
        if own and not live and inside(os.environ.get("WTDECK_ORIGIN")):
            continue
        if (own or row["block"] == os.environ.get("REX_BLOCK") or not row["on_host"]
                or not row.get("window") or not child or not inside(row.get("cwd"))
                or pid not in directories or Path(directories[pid]).resolve() != Path(row["cwd"]).resolve()):
            return "Rex activity: " + row["label"] + " · " + row["block"][-8:]
        # The foreground job must belong to this local terminal. Don't absorb
        # independent background jobs just because they share its directory.
        lineage = {pid}
        current = pid
        while current != child:
            current = parents.get(current)
            if not current or current in lineage:
                return "Rex activity: cannot verify terminal process"
            lineage.add(current)
        for proc, parent in parents.items():
            if parent in lineage and proc not in lineage:
                return f"Rex activity: {row['label']} · {row['block'][-8:]} · {hits.get(proc, 'job')} PID {proc}"
        panes.append(Pane(row["session"], row["window"], row["block"], row["label"],
                          pid, row.get("name") or hits[pid], row["cwd"], child))
        for member in lineage:
            hits.pop(member, None)
    if hits:
        return "open files: " + ", ".join(f"{name} PID {pid}" for pid, name in sorted(hits.items()))
    if panes is not None:
        panes.sort(key=lambda pane: pane.block)
    return None


def close_panes(path, panes, **activity_options):
    for index, pane in enumerate(panes):
        current = []
        if reason := in_use(path, panes=current, **activity_options):
            return reason
        if current != panes[index:]:
            return "Rex panes changed"
        # Closing the last block also closes its window. Never target an entire
        # window, which may have gained unrelated panes since confirmation.
        try:
            with _rex_lock:
                subprocess.run(["rex", "--autostart=false", "block", "close", "-s", pane.session,
                                "-w", pane.window, pane.block], check=True, capture_output=True, timeout=25)
        except (OSError, subprocess.SubprocessError):
            return "Rex close failed"


LINUX = sys.platform.startswith("linux")
DOCKER_SOCKET = "unix:///var/run/docker.sock" if LINUX else "unix://" + str(Path.home() / ".docker/run/docker.sock")
DOCKER_CONTEXT = "default" if LINUX else "desktop-linux"
DOCKER_BIN = shutil.which("docker", path="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin")
VOLUME_LOG = (storage.DATA if LINUX else Path.home() / "Library/Logs") / "wtdeck-volumes.jsonl"


def host_path(source):
    if LINUX:
        return Path(source).resolve()
    return Path(str(Path(source.removeprefix("/host_mnt")).resolve()).casefold())


def docker(*args):
    # Pin operations to the local socket even if the selected context changes mid-run.
    if settings.docker == "off" or not DOCKER_BIN:
        raise RuntimeError("Docker checks disabled or unavailable")
    target = ("--context", DOCKER_CONTEXT) if args[0] == "context" else ("--host", DOCKER_SOCKET)
    logs = args[:2] == ("container", "logs")
    return subprocess.run(
        [DOCKER_BIN, *target, *args], env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin"},
        check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT if logs else subprocess.PIPE,
        text=True, errors="replace" if logs else "strict", timeout=60,
    ).stdout.splitlines()


def inventory(kind, fields, *filters):
    ids = docker(kind, "ls", "-q", "--no-trunc", *filters)
    template = "[" + ",".join("{{json ." + k + "}}" for k in ("Id", *fields.split())) + "]"
    for offset in range(0, len(ids), 64):
        batch = ids[offset:offset+64]
        if not all(re.fullmatch("[0-9a-f]{64}", key) for key in batch):
            raise RuntimeError("invalid Docker ID")
        rows = [json.loads(line) for line in docker(kind, "inspect", "--format", template, *batch)]
        if sorted(row[0] for row in rows) != sorted(batch):
            raise RuntimeError("incomplete Docker inventory")
        yield from rows


@dataclass
class DockerPlan:
    containers: dict = field(default_factory=dict)  # full ID -> (name, state, started_at)
    networks: set = field(default_factory=set)
    volumes: list = field(default_factory=list)
    overrides: set = field(default_factory=set)
    binds: set = field(default_factory=set)

    @property
    def running(self):
        return {cid for cid, (_, state, _) in self.containers.items() if state == "running"}

    def stopped(self):
        return replace(self, containers={
            cid: (name, "exited" if state == "running" else state, started)
            for cid, (name, state, started) in self.containers.items()})


def docker_plan(path, *, force=False):
    endpoint = docker("context", "inspect", DOCKER_CONTEXT, "--format", "{{.Endpoints.docker.Host}}")
    if endpoint != [DOCKER_SOCKET]:
        raise RuntimeError("unexpected Docker endpoint")
    prefix = "com.docker.compose."
    projects, foreign, shared = set(), set(), set()
    plan = DockerPlan()
    tree = host_path(str(path))

    fields = ("Name State.Status Config.Labels Mounts NetworkSettings.Networks HostConfig.NetworkMode "
              "HostConfig.AutoRemove State.StartedAt")
    for cid, name, state, labels, mounts, attached, mode, auto_remove, started in inventory("container", fields, "-a"):
        labels = labels or {}
        project = labels.get(prefix + "project")
        cwd = labels.get(prefix + "project.working_dir", "")
        configs = labels.get(prefix + "project.config_files", "").split(",")
        if cwd != str(path):
            # A nested Compose project may use only named volumes, without any bind mounts.
            for entry in (cwd, *configs):
                if entry and host_path(entry).is_relative_to(tree):
                    return None
            foreign.add(project)
            shared.update(attached or {})
            shared.add(mode)
            for mount in mounts:
                if mount["Type"] == "bind":
                    bind = host_path(mount["Source"])
                    if bind.is_relative_to(tree) or tree.is_relative_to(bind):
                        return None
            continue
        if not project or not labels.get(prefix + "service") or auto_remove is not False:
            return None
        if state not in ("exited", "created") and not (force and state == "running" and started):
            return None
        for index, config in enumerate(configs):
            source = Path(config)
            if not source.is_absolute():
                return None
            resolved = source.resolve()
            if resolved.is_relative_to(path):
                continue
            # Only supplemental temp overrides may live outside this checkout.
            # Inspect labels only, never execute Compose or read/delete the override.
            if not force or not index or resolved.parent not in (Path("/private/tmp"), Path(tempfile.gettempdir()).resolve()):
                return None
            plan.overrides.add(config)
        projects.add(project)
        plan.containers[cid] = (name.lstrip("/"), state, started)
        for mount in mounts:
            if mount["Type"] == "bind":
                source = Path(mount["Source"] if LINUX else mount["Source"].removeprefix("/host_mnt")).resolve()
                if source.is_relative_to(path):
                    plan.binds.add(str(source))
            if mount["Type"] == "volume":
                plan.volumes.append([name, mount["Destination"], mount["Name"]])
    if projects & foreign:
        return None
    if projects:
        for nid, name, labels, endpoints, driver, scope in inventory(
                "network", "Name Labels Containers Driver Scope", "--filter", "label=" + prefix + "project"):
            project = labels.get(prefix + "project")
            if (project in projects and name == project + "_default" and labels.get(prefix + "network") == "default"
                    and driver == "bridge" and scope == "local" and isinstance(endpoints, dict)
                    and set(endpoints) <= plan.running
                    and name not in shared and nid not in shared):
                plan.networks.add(nid)
    plan.volumes.sort()
    return plan


def remove_docker(path, plan):
    containers, networks, volumes = plan.containers, plan.networks, plan.volumes
    if volumes:
        # Preserve the association with anonymous database volumes after their containers disappear.
        VOLUME_LOG.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(VOLUME_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as log:
            print(json.dumps(dict(time=datetime.now().isoformat(), tree=str(path), mounts=volumes)), file=log)
    docker("container", "rm", *sorted(containers))
    if networks:
        docker("network", "rm", *sorted(networks))


def registered(path):
    if (path.resolve(strict=True) != path
            or not (path / ".git").is_file() or (path / ".git").is_symlink()):
        raise ValueError("unexpected worktree path")
    admin = Path(os.fsdecode(git(path, "rev-parse", "--absolute-git-dir").rstrip(b"\n")))
    common = Path(os.fsdecode(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").rstrip(b"\n")))
    if admin.parent != common / "worktrees" or (admin / "gitdir").read_bytes().rstrip(b"\n") != os.fsencode(path / ".git"):
        raise ValueError("worktree registration mismatch")
    ref = git(path, "rev-parse", "--symbolic-full-name", "HEAD").decode().strip()
    return common, admin, path.stat().st_ino, ref


# Shared only within this process. Keep locks out of the confirmation wait.
_rex_lock = threading.Lock()
_docker_lock = threading.Lock()
_git_locks = {}


def check(path, apply, *, selection=None, confirm=None, prs=None, report=None, force=False):
    if force and (not apply or selection is None or confirm is None):
        raise ValueError("force requires an interactive selection and confirmation")
    # Only the single-row confirmation flow may apply outside the scheduled root.
    if path.parent.parent not in settings.automatic(ROOT) and (selection is None or (apply and confirm is None)):
        raise ValueError("outside automatic cleanup scope")
    if confirm is not None and (not apply or selection is None):
        raise ValueError("confirmation requires one selected worktree")
    if apply and prs is not None:
        raise ValueError("apply requires a fresh PR lookup")
    if storage.pinned(path):
        return "keep", "pinned worktree"
    original = registered(path)
    common, admin, _, ref = original
    audit = FileAudit(detailed=confirm is not None, force=force)
    manual = selection is not None and (not apply or confirm is not None)
    state, reason, head = inspect_tree(path, datetime.now(timezone.utc), audit=audit, prs=prs, manual=manual)
    branch = "" if ref == "HEAD" else ref.removeprefix("refs/heads/")
    if selection is not None and selection != (str(path), branch, head):
        return "keep", "selected checkout changed"
    if report is not None:
        report.update(audit.counts)
    review = reason == "ignored files need review"
    if state != "eligible" and not review:
        return state, reason
    if registered(path) != original:
        return "keep", "checkout changed during PR lookup"
    panes = []

    with _docker_lock:
        plan = docker_plan(path, force=force)
    if plan is None:
        return "remind", "active or ambiguous Docker resources"
    activity_options = {"docker_binds": plan.binds} if force and plan.binds else {}
    if busy := in_use(path, panes=panes if force else None, **activity_options):
        return "keep", busy
    containers, networks = plan.containers, plan.networks
    if review and confirm is None:
        return "keep", reason
    if confirm is not None:
        extra = {"panes": tuple(panes)} if panes else {}
        if not confirm(path, ref, head, audit, plan, **extra):
            return "keep", "cancelled"
        fresh = FileAudit(detailed=True, force=force)
        result = inspect_tree(path, datetime.now(timezone.utc), audit=fresh, manual=True)
        if result != (state, reason, head) or fresh != audit:
            return "keep", "PR or files changed after preview"

    def recheck(expected):
        if storage.pinned(path):
            return "keep", "pinned worktree"
        current_panes = []
        if busy := in_use(path, panes=current_panes if force else None, **activity_options):
            return "keep", busy
        if current_panes != panes:
            return "keep", "Rex panes changed"
        with _docker_lock:
            if docker_plan(path, force=force) != expected:
                return "remind", "activity changed during Docker scan"
        current = FileAudit(detailed=audit.detailed, basis=audit.basis, force=force)
        if audit.primary_refs:
            current.primary_refs = tuple(scratch_refs(path, head))
        local, why, _ = local_status(path, admin, ref, head, current)
        if (local, why) != (state, reason) or current != audit:
            return "keep", "files or Git state changed during scan"
        if registered(path) != original or git(path, "rev-parse", "HEAD").strip() != head.encode():
            return "keep", "checkout changed during scan"

    # Hold the pin/restore lock only after the interactive confirmation.
    with storage.exclusive(path) if apply else nullcontext():
        if blocked := recheck(plan):
            return blocked
        if not apply and (not branch or audit.primary_refs):
            return "keep", "manual confirmation required"
        description = f"merged {settings.merged_after_hours}h+ and clean, containers={len(containers)}, networks={len(networks)}"
        if audit.counts:
            description += ", ignored=" + str(sum(audit.counts.values()))
        if not apply:
            return "would-remove", description
        backup = None
        if force and (audit.changes or audit.review):
            try:
                backup = backup_changes(path, head, ref, audit)
            except (OSError, ValueError) as exc:
                return "keep", f"backup failed ({type(exc).__name__})"
            if blocked := recheck(plan):
                return blocked
        receipt = storage.receipt(path, common, ref, head, backup,
                                  "force" if force else "manual" if manual else "auto")
        storage.record("started", **receipt)
        if plan.running:
            with _docker_lock:
                if docker_plan(path, force=True) != plan:
                    return "remind", "activity changed during Docker scan"
                try:
                    docker("container", "stop", *sorted(plan.running))
                except (OSError, subprocess.SubprocessError):
                    return "keep", "Docker stop failed"
            plan = plan.stopped()
            # Shutdown can flush new files into a bind mount or release Desktop handles.
            if blocked := recheck(plan):
                return blocked
        if panes:
            if failure := close_panes(path, panes, **activity_options):
                return "keep", failure
            panes.clear()
            if blocked := recheck(plan):
                return blocked
        if containers:
            with _docker_lock:
                if docker_plan(path, force=force) != plan:
                    return "remind", "activity changed during Docker scan"
                remove_docker(path, plan)
            plan = DockerPlan()
            if blocked := recheck(plan):
                return blocked
        args = ["worktree", "remove"]
        if force and backup and ("Tracked changes" in audit.counts or "Untracked" in audit.counts):
            args.append("--force")
        # Two worktrees of one clone share Git administration, even with different
        # remotes or branch names. Revalidate after waiting behind a sibling.
        lock = _git_locks.setdefault(common.resolve(), threading.Lock())
        waited = not lock.acquire(blocking=False)
        if waited:
            lock.acquire()
        try:
            if waited and (blocked := recheck(plan)):
                return blocked
            with storage.exclusive(common):
                git(common, *args, "--", str(path))
            if path.exists() or admin.exists():
                raise RuntimeError("incomplete removal")
        finally:
            lock.release()
        if force:
            description = f"Backup: {backup}" if backup else "branch retained"
        try:
            storage.record("removed", **receipt)
        except OSError:
            description += " · history update failed"
        return "removed", description


def decisions(*, apply=False):
    for path in sorted({p for root in settings.automatic(ROOT) for p in root.glob("*/*")}):
        if not (path / ".git").is_file():
            continue
        try:
            state, reason = check(path, apply)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            # Never print the full command, Git remotes or credentials to the log.
            state, reason = "skipped", type(exc).__name__
            if isinstance(exc, subprocess.SubprocessError):
                reason += " " + exc.cmd[0]
            elif isinstance(exc, RuntimeError):
                reason += " " + str(exc)
        yield path, state, reason


def run(*, apply=False):
    print(datetime.now().astimezone().isoformat(timespec="seconds"), "apply" if apply else "preview", flush=True)
    reminders = []
    failed = False
    for path, state, reason in decisions(apply=apply):
        name = str(path.relative_to(ROOT)) if settings.auto_roots is None else str(path)
        print(state, repr(name), "-", reason, flush=True)
        if state == "skipped":
            failed = True
        if state == "remind":
            reminders.append(f"{name} ({reason})")
    if apply and reminders and Path("/usr/bin/osascript").is_file():
        subprocess.run(["/usr/bin/osascript", "-e", 'on run argv\n display notification (item 1 of argv) with title "WTDeck · Worktree retained"\nend run',
                        "--", ", ".join(reminders)], timeout=15, check=True)
    return int(failed)
