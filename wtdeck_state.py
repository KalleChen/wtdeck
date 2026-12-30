"""Private pins, cleanup receipts and recovery into a new checkout."""
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import uuid


DATA = Path.home() / ".local/share/wtdeck"


def key(path):
    return hashlib.sha256(os.fsencode(path)).hexdigest()


@contextmanager
def exclusive(path):
    folder = DATA / "locks"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / key(path)).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("another WTDeck operation is using this path") from None
        yield


def pinned(path):
    try:
        (DATA / "pins" / key(path)).lstat()
    except FileNotFoundError:
        return False
    return True


def set_pin(path, enabled):
    marker = DATA / "pins" / key(path)
    with exclusive(path):
        if enabled:
            if not (path / ".git").is_file():
                raise ValueError("linked checkout no longer exists")
            marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not pinned(path):
                with marker.open("x") as f:
                    f.write(str(path))
        else:
            marker.unlink(missing_ok=True)


def record(status, **fields):
    folder = DATA / "history"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    item = dict(fields, status=status)
    with tempfile.NamedTemporaryFile("w", dir=folder, delete=False) as f:
        json.dump(item, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, folder / (item["id"] + ".json"))


def receipt(path, common, ref, head, backup, mode):
    return dict(id=uuid.uuid4().hex, time=datetime.now(timezone.utc).isoformat(),
                path=str(path), common=str(common), ref=ref, head=head,
                backup=str(backup) if backup else None, mode=mode)


def history():
    return sorted((json.loads(p.read_text()) for p in (DATA / "history").glob("*.json")),
                  key=lambda item: item["time"], reverse=True)


def restore(item, git, backup_root):
    """Never reset an existing ref or write into an existing directory."""
    path, common = Path(item["path"]), Path(item["common"])
    head, ref = item["head"], item["ref"]
    if item["status"] != "removed" or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
        raise ValueError("this entry has no completed removal")
    if not path.is_absolute() or not common.is_absolute() or common.resolve(strict=True) != common:
        raise ValueError("repository location has changed")
    backup = None
    if item["backup"]:
        backup = Path(item["backup"])
        if backup.parent != backup_root or backup.resolve(strict=True) != backup:
            raise ValueError("unexpected backup path")
        meta = json.loads((backup / "checkout.json").read_text())
        if any(meta[k] != item[k] for k in ("head", "ref", "path", "common")):
            raise ValueError("backup does not match the checkout")
        files = backup / "files"
        for name in meta["extras"]:
            source = files / name
            rel = Path(name)
            if (rel.is_absolute() or ".." in rel.parts or any(p.lower() == ".git" for p in rel.parts)
                    or not rel.parts or source.parent.resolve() != source.parent
                    or not (source.is_symlink() or source.is_file())):
                raise ValueError(f"missing or unsafe recovery file {name!r}")
        for name in ("staged.patch", "unstaged.patch"):
            patch = backup / name
            if patch.is_symlink() or patch.is_file() != (name in meta["patches"]):
                raise ValueError("missing or unexpected patch file")
    with exclusive(path), exclusive(common):
        if path.resolve() != path or os.path.lexists(path) or path.is_relative_to(common):
            raise ValueError("destination exists or is unsafe")
        actual = git(common, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if Path(os.fsdecode(actual.rstrip(b"\n"))) != common:
            raise ValueError("repository identity changed")
        if git(common, "rev-parse", "--verify", head + "^{commit}").strip().decode() != head:
            raise ValueError("commit no longer available")
        branch = ref.removeprefix("refs/heads/")
        if ref != "HEAD":
            if not ref.startswith("refs/heads/") or branch.startswith("-"):
                raise ValueError("invalid branch")
            git(common, "check-ref-format", ref)
            tip = git(common, "for-each-ref", "--format=%(objectname)", ref).strip().decode()
            if tip != head:
                raise ValueError("branch moved or deleted, restore manually at the recorded commit")
        path.mkdir(mode=0o700, parents=True)
        try:
            target = ["--detach", "--", str(path), head] if ref == "HEAD" else ["--", str(path), branch]
            git(common, "worktree", "add", "-q", *target)
        except Exception:
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()
            raise
        if git(path, "rev-parse", "HEAD").strip().decode() != head:
            raise ValueError("checkout changed, patches were not applied")
        if backup:
            for name, flags in (("staged.patch", ["--index"]), ("unstaged.patch", [])):
                patch = backup / name
                if patch.is_symlink():
                    raise ValueError("unsafe patch file")
                if patch.exists():
                    git(path, "apply", "--whitespace=nowarn", *flags, str(patch))
            for name in meta["extras"]:
                rel = Path(name)
                source = files / rel
                dest = path / rel
                if dest.parent.resolve() != dest.parent or os.path.lexists(dest):
                    raise ValueError(f"unsafe or existing recovery path {rel!r}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, dest, follow_symlinks=False)
        return path
