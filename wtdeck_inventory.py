"""Read-only Git activity, GitLab merge requests and published port overlap."""
from collections import Counter, defaultdict
import json
from pathlib import Path
import time
from urllib.parse import quote

import wtdeck_state as storage


def git_activity(path, git):
    status = git(path, "status", "--porcelain=v2", "-z", "--branch",
                 "--untracked-files=normal", "--no-renames")
    counts = Counter()
    admin = Path(git(path, "rev-parse", "--absolute-git-dir").rstrip("\n"))
    signals = {"checkout": Path(path), "HEAD reflog": admin / "logs/HEAD",
               "index": admin / "index", "WTDeck visit": storage.DATA / "visits" / storage.key(path)}
    ahead = behind = None
    for row in status.split("\0"):
        if row.startswith("# branch.ab "):
            a, b = row.split()[-2:]
            ahead, behind = int(a), abs(int(b))
        elif row.startswith(("1 ", "u ", "? ")):
            if row.startswith("? "):
                kind, name = "?", row[2:]
            else:
                fields = row.split(" ", 10 if row.startswith("u ") else 8)
                xy, name = fields[1], fields[-1]
                kind = "!" if row.startswith("u ") else "+" if "A" in xy else "-" if "D" in xy else "~"
            counts[kind] += 1
            signals[name] = Path(path) / name
    latest, source = 0, None
    for label, entry in signals.items():
        try:
            stamp = entry.lstat().st_mtime
        except FileNotFoundError:
            continue
        if stamp > latest:
            latest = stamp
            source = label if label in ("checkout", "HEAD reflog", "index", "WTDeck visit") else "changed file"
    return dict(counts=dict(counts), ahead=ahead, behind=behind, timestamp=latest, source=source)


def git_label(info):
    if not info:
        return "?"
    parts = [f"{k}{info['counts'][k]}" for k in "+~-?!" if info["counts"].get(k)]
    for key, icon in (("ahead", "↑"), ("behind", "↓")):
        if info[key]:
            parts.append(f"{icon}{info[key]}")
    return " ".join(parts) or "clean"


def age(info):
    if not info:
        return "?"
    seconds = max(0, int(time.time() - info["timestamp"]))
    for units, suffix in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= units:
            return f"{seconds // units}{suffix}"
    return "now"


def gitlab_requests(repo, branch, run):
    project = quote(repo, safe="")
    rows = json.loads(run("glab", "api", "--hostname", "gitlab.com",
                          f"projects/{project}/merge_requests?scope=all&state=all&per_page=2"
                          f"&source_branch={quote(branch, safe='')}"))
    states = {"opened": "OPEN", "closed": "CLOSED", "merged": "MERGED", "locked": "LOCKED"}
    return [dict(number=int(m["iid"]), url=m["web_url"], state=states[m["state"]],
                 mergedAt=m["merged_at"], headRefName=m["source_branch"], headRefOid=m["sha"],
                 isCrossRepository=not m["source_project_id"] or m["source_project_id"] != m["target_project_id"])
            for m in rows]


def port_conflicts(containers):
    """Flag potential conflicts with running bindings, including unmapped containers."""
    used = defaultdict(list)
    for c in containers:
        if c["state"] == "running":
            for ip, port, protocol in c["bindings"]:
                used[port, protocol].append((ip, c))
    wildcard = {"", "0.0.0.0", "::"}
    for c in containers:
        conflicts = set()
        for ip, port, protocol in c["bindings"]:
            for addr, other in used[port, protocol]:
                if other is not c and (ip == addr or ip in wildcard or addr in wildcard):
                    conflicts.add(f"{port}/{protocol} · {other['name']}")
        c["conflicts"] = sorted(conflicts)
