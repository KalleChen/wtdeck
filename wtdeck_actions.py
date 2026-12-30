"""Interactive tools launched with fzf's execute action. Menu output stays on the TTY."""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from urllib.parse import urlsplit

import wtdeck as app
import wtdeck_cleanup as cleanup
import wtdeck_state as storage
from wtdeck_config import settings


HELP = """WTDeck   ·   Keyboard shortcuts

  j / k    Move down / up          Enter   Change directory with shell integration
  /        Search                  Esc     Leave search or quit
  f        Cycle filters           s       Toggle size order
  Tab      Expand details          Shift-↑ / ↓   Scroll details
  Space    Mark / unmark           a       Toggle all matching worktrees
  d / D    Preview clean / force   y / n   Confirm / cancel the displayed preview
  P        Pin / unpin             Ctrl-R  Refresh and clear selection
  N        New branch + worktree   b       Check out a PR or MR
  p        Open PR or MR           c       Copy path, branch, or URL
  g        Launch lazygit          o       Open editor
  l / v    Git log / diff          m       Docker services and ports
  h        Cleanup history         u       Restore from history
  ?        This guide              q       Quit

  GIT      + added   ~ modified   - deleted   ? untracked   ! conflict
           ↑ ahead   ↓ behind   (relative to the local upstream ref)
  LAST     Estimated activity. See the details pane for the source.
  ★        Pinned. Unpin before cleanup.
  AUTO     In batch scope. No schedule is installed by WTDeck.
  READY    Passed preview           WAIT     Merge grace period
  ACTIVE   In use                   REVIEW   Inspect with d
  BLOCKED  See Why in details       UNKNOWN  Check wtdeck doctor
  OPEN     Unmerged                 QUEUED   Approved, awaiting a slot
  CONFIRM  Review before y          REMOVING Approved, rechecking or removing
"""


def choose(title, lines):
    if not lines:
        raise ValueError("No matching entries")
    result = subprocess.run(["fzf", "--no-sort", "--reverse", "--header", title, "--delimiter", "\t",
                             "--with-nth=2..", "--accept-nth=1", "--no-multi"],
                            input="".join(f"{i}\t{app.clean(s)}\n" for i, s in enumerate(lines)),
                            text=True, capture_output=True)
    if result.returncode in (1, 130):
        raise KeyboardInterrupt
    result.check_returncode()
    return int(result.stdout)


def ask(prompt):
    return input(app.clean(prompt) + " [y/N] ").strip().lower() in ("y", "yes")


def create(repo, branch, base="HEAD", destination=None, number=None, interactive=False):
    root = Path(app.git(repo, "rev-parse", "--show-toplevel").rstrip("\n"))
    if number is not None:
        if not re.fullmatch(r"[1-9][0-9]*", str(number)):
            raise ValueError("Enter a positive PR or MR number")
        url = app.git(root, "remote", "get-url", "origin").strip()
        match = re.fullmatch(r"(?:git@|https://|ssh://git@)(github|gitlab)\.com[:/][\w./-]+", url)
        if not match:
            raise ValueError("Review checkouts require a github.com or gitlab.com origin")
        lab = match[1] == "gitlab"
        remote = "refs/" + ("merge-requests" if lab else "pull") + f"/{number}/head"
        branch = "review/" + ("mr" if lab else "pr") + f"-{number}"
        base = remote
    if not branch or branch.startswith("-") or branch == "HEAD":
        raise ValueError("Enter a new branch name")
    app.git(root, "check-ref-format", "refs/heads/" + branch)
    if destination:
        target = Path(destination).expanduser().absolute()
    else:
        primary = app.git(root, "worktree", "list", "--porcelain", "-z").split("\0", 1)[0][9:]
        target = cleanup.ROOT / Path(primary).name / branch.replace("/", "-")
    if os.path.lexists(target):
        raise ValueError("Destination already exists")
    if interactive and not ask(f"Create {branch} from {base} in {target}?"):
        return
    if number is not None:
        listing = app.git(root, "ls-remote", "--exit-code", "origin", remote).split()
        if len(listing) != 2 or listing[1] != remote or not re.fullmatch(r"[a-f0-9]{40,64}", listing[0]):
            raise ValueError("Cannot resolve review commit")
        app.git(root, "fetch", "--no-tags", "--no-write-fetch-head", "origin", remote)
        base = listing[0]
    commit = app.git(root, "rev-parse", "--verify", "--end-of-options", base + "^{commit}").strip()
    app.git(root, "worktree", "add", "-b", branch, "--", str(target), commit)
    print(app.clean(f"Created {branch} in {target}"))
    return target


def history_line(item):
    content = "backup" if item["backup"] else "Git only"
    return (f"{item['id'][:12]}  {item['time'][:16]} UTC  {item['status']}  {item['mode']}  "
            f"{content}  {item['ref'].removeprefix('refs/heads/')}  {item['head'][:10]}  {item['path']}")


def recover(item):
    print(app.clean(history_line(item)))
    if not ask("Recreate this checkout and apply any saved files? Containers and panes stay unchanged."):
        return False
    path = storage.restore(item, cleanup.git, cleanup.BACKUPS)
    print(app.clean(f"Restored {path}"))
    return True


def add_commands(commands):
    for name, help_text in (("new", "create a branch in a new worktree"),
                            ("checkout", "check out a GitHub PR or GitLab MR by number")):
        cmd = commands.add_parser(name, help=help_text)
        if name == "new":
            cmd.add_argument("branch")
            cmd.add_argument("--base", default="HEAD")
        else:
            cmd.add_argument("number")
        cmd.add_argument("--path")
        cmd.add_argument("--repo", default=".")
    for name in ("pin", "unpin"):
        cmd = commands.add_parser(name, help=f"{name} a linked worktree")
        cmd.add_argument("path", nargs="?", default=".")
    commands.add_parser("history", help="list cleanup receipts").add_argument("--json", action="store_true")
    commands.add_parser("restore", help="restore one checkout after confirmation").add_argument("id")


def cli(args):
    if args.command in ("new", "checkout"):
        create(args.repo, getattr(args, "branch", None), getattr(args, "base", "HEAD"),
               args.path, getattr(args, "number", None))
    elif args.command in ("pin", "unpin"):
        path = Path(app.git(args.path, "rev-parse", "--show-toplevel").rstrip("\n")).resolve()
        cleanup.registered(path)
        storage.set_pin(path, args.command == "pin")
        print(app.clean(f"{args.command} · {path}"))
    elif args.command == "history":
        rows = storage.history()
        if args.json:
            print(json.dumps(rows))
        else:
            for row in rows:
                print(app.clean(history_line(row)))
    elif args.command == "restore":
        rows = [r for r in storage.history() if r["id"].startswith(args.id)]
        if len(rows) != 1 or len(args.id) < 8 or rows[0]["status"] != "removed":
            raise ValueError("Use a unique completed removal ID from wtdeck history")
        recover(rows[0])


def pr_url(tree):
    prs = tree.prs or []
    if not prs:
        raise ValueError("No pull request found")
    i = 0 if len(prs) == 1 else choose("Open request", [p["url"] for p in prs])
    url = prs[i]["url"]
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc not in {"github.com", "gitlab.com"}:
        raise ValueError("Unsupported request URL")
    return url


def copy(tree):
    choices = {"Path": tree.path}
    if tree.branch:
        choices["Branch"] = tree.branch
    if tree.prs:
        choices["PR / MR URL"] = None
    label = list(choices)[choose("Copy to clipboard", list(choices))]
    value = choices[label] or pr_url(tree)
    for cmd in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        if shutil.which(cmd[0]):
            subprocess.run(cmd, input=value, text=True, check=True)
            return
    raise ValueError("Install pbcopy, wl-copy, xclip or xsel for clipboard access")


def services(path):
    warnings = []
    trees = app.discover(warnings)
    if warnings:
        raise ValueError("Incomplete inventory. Run wtdeck doctor.")
    return app.docker(trees)[0].get(str(path), [])


def service_action(path, selected, action):
    cid = selected["id"]
    if not re.fullmatch("[0-9a-f]{64}", cid):
        raise ValueError("Invalid container ID")
    with storage.exclusive(path):
        cleanup.registered(path)
        current = next((c for c in services(path) if c["id"] == cid), None)
        if not current or current != selected:
            raise ValueError("Service changed, refresh before retrying")
        if action == "logs":
            for line in cleanup.docker("container", "logs", "--tail", "100", cid):
                print(app.clean(line))
            return
        plan = cleanup.docker_plan(path, force=True)
        if not plan or cid not in plan.containers:
            raise ValueError("Cannot verify exclusive Compose ownership")
        if action not in ("start", "stop", "restart"):
            raise ValueError("Unknown container action")
        if action in ("start", "restart") and current["conflicts"]:
            raise ValueError("A running container already publishes this port")
        cleanup.docker("container", action, cid)


def docker_menu(path):
    rows = services(path)
    labels = []
    for c in rows:
        ports = c["ports"] or [f"{port}/{proto}" for _, port, proto in c["bindings"]]
        labels.append(f"{c['service']:<20} {c['state']:<12} {', '.join(ports)}  "
                      + "  ".join("Conflict " + x for x in c["conflicts"]))
    c = rows[choose("Docker · Select a service", labels)]
    print(app.clean(f"{c['name']}  {c['id'][:12]}  {c['state']}"))
    key = input("s Start   x Stop   r Restart   l Logs   Enter Back  ").strip()
    action = {"s": "start", "x": "stop", "r": "restart", "l": "logs"}.get(key)
    if action and (action == "logs" or ask(f"{action.title()} {c['name']}?")):
        service_action(path, c, action)
        return action != "logs"
    return False


def menu(key, token):
    if key == "help":
        print(HELP)
        return
    if key in ("h", "u"):
        rows = [r for r in storage.history() if key == "h" or r["status"] == "removed"]
        item = rows[choose("Cleanup history" if key == "h" else "Restore a checkout", list(map(history_line, rows)))]
        if key == "u":
            return recover(item)
        print(app.clean(history_line(item)))
        print("Backup", app.clean(item["backup"] or "none"), "\nID", item["id"])
        return
    if key in ("N", "b"):
        primary = [t for t in app.discover([]) if t.kind == "primary"]
        root = primary[choose("Choose a repository", [t.path for t in primary])].path
        if key == "b":
            return create(root, None, number=input("PR or MR number  ").strip(), interactive=True)
        return create(root, input("New branch  ").strip(), input("Base [HEAD]  ").strip() or "HEAD", interactive=True)
    if not re.fullmatch(r"\d+_\d+", token):
        raise ValueError("Select a worktree first")
    tree = app.Tree(**json.loads(Path(token + ".json").read_text()))
    path = Path(tree.path)
    _, _, _, ref = cleanup.registered(path)
    if (ref.removeprefix("refs/heads/") != (tree.branch or "HEAD")
            or app.git(path, "rev-parse", "HEAD").strip() != tree.head):
        raise ValueError("Checkout changed. Refresh with Ctrl-R.")
    if key == "m":
        return docker_menu(path)
    if key == "c":
        copy(tree)
    elif key == "p":
        subprocess.run(["xdg-open" if cleanup.LINUX else "open", pr_url(tree)], check=True)
    elif key == "g":
        subprocess.run(["lazygit"], cwd=path, check=True)
    elif key == "o":
        editor = settings.editor or os.getenv("VISUAL") or os.getenv("EDITOR") or "vi"
        subprocess.run([*shlex.split(editor), str(path)], cwd=path, check=True)
    elif key == "l":
        subprocess.run(["git", "log", "--oneline", "--decorate", "--graph", "-50"], cwd=path, check=True)
        return
    elif key == "v":
        subprocess.run(["git", "diff", "--no-ext-diff", "HEAD", "--"], cwd=path, check=True)
        return
    return False


def show():
    try:
        change = menu(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "")
        if change:
            Path("rescan").touch()
        if change is False:
            return
    except (KeyboardInterrupt, EOFError):
        return
    except app.ERRORS as error:
        print("WTDeck ·", app.clean(describe(error)))
    try:
        input("\nEnter to return to WTDeck ")
    except (KeyboardInterrupt, EOFError):
        pass


def describe(error):
    if isinstance(error, subprocess.CalledProcessError):
        return f"{error.cmd[0]} failed (exit {error.returncode}). Check the repository, permissions and service status."
    if isinstance(error, subprocess.TimeoutExpired):
        return f"{error.cmd[0]} timed out"
    return str(error)
