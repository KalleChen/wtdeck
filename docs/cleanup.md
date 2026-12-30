# Cleaning up worktrees

[Back to WTDeck](../README.md)

Start with `d` on one row or run `wtdeck cleanup` for a batch preview. Both let you inspect the proposed changes before anything is removed. **Cleanup keeps local branches, Docker images, and volumes.** Removing a checkout deletes its working directory, including any ignored files you approve for removal.

## Choose the scope

| Action | Scope | When removal starts |
| --- | --- | --- |
| `d` | One or more marked worktrees | After you press `y` on a confirmation row |
| `Shift-D` | One or more marked worktrees, with [force options](#forced-cleanup) | After you press `y` on a confirmation row |
| `wtdeck cleanup` | All `AUTO` worktrees | Preview only |
| `wtdeck cleanup --apply` | All eligible `AUTO` worktrees | Immediately, without a prompt |

**Mode** describes the path. By default, registered linked worktrees directly under `~/.worktrees/<repo>/<name>` are `AUTO`. Other locations are `MANUAL`. You can preview either mode in the dashboard. Installing WTDeck leaves scheduling off.

**Cleanup** describes the latest check. A worktree can be `MANUAL` and `READY`, or `AUTO` and `BLOCKED`.

| Status | What to do |
| --- | --- |
| `READY` | Press `d` and review the proposed removal |
| `OPEN` | The associated pull request is still open. Check its status on GitHub |
| `WAIT` | Wait until 72 hours have passed since the merge |
| `REVIEW` | Press `d` and inspect the PR match or ignored files with `Tab` |
| `ACTIVE` | Save your work, leave the directory in other shells, and check for running services |
| `BLOCKED` | Read **Why** and the file list in the details pane. Resolve the cause and retry |
| `UNKNOWN` | Run `wtdeck doctor` to find missing data or unavailable integrations |

For example, `no PR · clean` means Git found a clean working directory but WTDeck couldn't find a qualifying PR. A merged PR with `≠` may still leave local commits to review. The **exact** count includes unique merged PRs with a matching source repository, branch, and HEAD.

## Remove one or more worktrees

1. Save your work. If you're in search mode, press `Esc` to return to the filtered list.
2. Select a checkout or mark several with `Space`. Press `d`. Press `Tab` to review the full path, branch, commit, files, and Docker resources.
3. When the row shows `CONFIRM`, press `n` to cancel or `y` to approve. When you mark several rows, wait for the combined preview. One `y` on a group member approves the listed eligible checkouts. Skipped rows remain untouched. The group can partially succeed if a later check fails. **Approval is final**, including for queued jobs.

You can keep navigating during cleanup. By default, up to three previews and three removals can run at once per dashboard. Previews move from `PENDING` to `CHECKING`. Approved jobs start in confirmation order, showing `QUEUED` while they wait and `REMOVING` while they run. The final Git removal runs one at a time within each repository.

Successful rows disappear. A `BLOCKED` or `FAILED` row keeps its reason while other jobs continue. Quitting or reloading cancels unconfirmed previews and waits for approved work to finish.

Pinned paths and protected branches block force, standard, and scheduled cleanup. Use `P` to toggle a pin or run `wtdeck unpin /path/to/worktree`. Pins stay local to your user.

## Standard checks

The examples below use the default 72-hour grace period. Change `cleanup.merged_after_hours` in the [configuration](../README.md#configuration) to adjust it.

For an ordinary branch, WTDeck looks for a unique PR from the same repository and branch, merged at least 72 hours ago. The local HEAD must match the PR head. A configured upstream must point to the same branch on `origin`, and its local remote-tracking ref must match HEAD if present.

Tracked changes, untracked files, project `.env` files, `local_settings.py`, and customized `settings.py` files block standard cleanup. Batch cleanup allows ignored Python caches, `.ruff_cache`, `.pytest_cache`, `node_modules`, and ignored `settings.py` copies that exactly match the adjacent `settings.py.default` in HEAD. Project settings remain protected inside cache directories.

Some cases require a **manual preview with `d`**, even in an `AUTO` directory.

- **Ignored files.** Inspect logs, Celery data, virtual environment packages, and other ignored files before confirming. WTDeck distinguishes settings inside installed packages under `.venv` or `node_modules` from project settings. Save anything you want to keep elsewhere before standard cleanup.
- **Detached HEAD.** WTDeck looks up the full commit SHA on GitHub. A single same-repository PR must have merged at least 72 hours ago. The SHA must match the PR head or appear in its commit list.
- **Scratch branches.** If GitHub finds no PR for a branch named `scratch-*`, WTDeck checks whether its HEAD is already in `origin/main`, `origin/master`, or `origin/develop`. A scratch directory name alone is insufficient. WTDeck uses local remote-tracking refs. Run `git fetch origin` yourself if you need newer refs.

All modes check Git registration, local activity, and Docker ownership again before removal. Standard and batch cleanup leave running containers and Rex panes alone. See the [dependency list](../README.md#dependencies-by-feature) if a check is unavailable.

## Forced cleanup

Press `Shift-D` to preview removal without the PR, merge age, or upstream checks. For example, if you see `different PR tip`, review your local commits before proceeding. The branch and its commits stay in Git.

**Save your work before you confirm.** Forced cleanup can discard working files, stop containers, and close the Rex panes listed in the preview. Backups cannot capture unsaved editor buffers.

WTDeck still protects primary checkouts, `main`, `master`, detached HEADs, nested repositories, sparse checkouts, special index entries such as submodules, locked worktrees, and Git operations in progress. Unverified activity, ambiguous Docker ownership, failed backups, or changes detected after the preview can also stop cleanup.

### Docker and terminal sessions

- **Docker.** Check `STOP + REMOVE` for running containers and `REMOVE` for exited or created containers. Only force can stop a running container. WTDeck verifies the Compose working directory and primary configuration, then uses full container IDs. Force allows extra configuration files in `/private/tmp` or the system temporary directory. WTDeck leaves these external files untouched.
- **Shared resources.** Cross-checkout Compose projects, conflicting bind mounts, auto-removing containers, and paused or restarting containers can block removal. WTDeck can remove an empty, exclusive Compose default network. Mount records go to `~/Library/Logs/wtdeck-volumes.jsonl`.
- **Your shell.** When launched from a linked worktree, the shell integration temporarily moves the calling shell to your home directory. Quitting returns you to the original directory if it still exists. Without the integration, start WTDeck outside the directory you plan to remove.
- **Other panes.** If Rex is on your PATH, WTDeck checks it for activity. Force can close verified local panes listed in the preview. Closing the last pane closes its window. Unverified working directories, resume records alone, other processes, or an unreachable Rex installation can block cleanup.

Removal happens in stages. After any required backup, WTDeck stops approved containers, closes approved panes, removes eligible Docker resources, then removes the checkout. It repeats checks between stages. If a container writes to a bind mount during shutdown, for example, cleanup may stop with the checkout still present. **Completed steps aren't rolled back.** Inspect the changes before retrying.

### Restore from history

Use `h` to inspect receipts or `u` to choose a completed removal and confirm recovery. In a shell, use `wtdeck history` followed by `wtdeck restore REMOVAL_ID`. Receipts live under `~/.local/share/wtdeck/history/`. A `started` entry without a completed removal can indicate an interrupted or blocked operation. Inspect that checkout before retrying.

A Git-only restore recreates the checkout at its original commit. With a backup, WTDeck also restores staged and unstaged changes, untracked files, and saved ignored files. Restoration stops if the branch moved, the destination exists, or the backup doesn't match. If patching fails after creation, the partial checkout and backup remain for manual recovery. Containers, panes, and discarded files outside the backup cannot be restored this way.

### Recover local changes after forced cleanup

When local changes or ignored files require a backup, forced cleanup saves them under `~/.local/share/wtdeck/backups/`. Keep this directory private. It may contain plaintext credentials and `.env` files. Rebuildable caches, default settings copies, and ordinary dependency packages are excluded.

For older backups without a receipt or for manual recovery, follow these steps.

1. Find the backup directory for the removal. Read `checkout.json` for the original path, branch ref, and commit.
2. Create a clean worktree at the recorded commit and change into it.
3. Set `backup` to the actual backup directory. Apply the staged patch first, then the unstaged patch. Skip missing patches and stop if either command fails.

```sh
backup="$HOME/.local/share/wtdeck/backups/REPLACE_WITH_BACKUP_DIRECTORY"
git apply --index "$backup/staged.patch"
git apply "$backup/unstaged.patch"
```

4. Copy the untracked and ignored files you need from `files/` back to their original relative paths. Review the result with `git status` and `git diff`.

## Batch cleanup and scheduling

Run `wtdeck cleanup` to review the entire `AUTO` scope. **`wtdeck cleanup --apply` rescans that entire scope and removes eligible worktrees without confirmation, regardless of dashboard filters.** It never uses force. A scratch directory at least seven days old with no PR can trigger a reminder only.

If you configure a user LaunchAgent named `local.wtdeck-cleanup`, use `wtdeck doctor` to check it. Schedule status `PENDING` means the job is loaded and awaiting its first run. `STALE` means more than 25 hours have passed since the last successful run. Check `~/Library/Logs/wtdeck-cleanup.log` for details.

## Cached results and disk usage

The dashboard can display a snapshot less than 24 hours old while it refreshes in the background. Disk estimates are cached for up to 30 minutes. Press `Ctrl-R` or run `wtdeck list --refresh` after changing files deep in a checkout. **Cached data never authorizes removal.**

The cache lives in `$XDG_CACHE_HOME/wtdeck` or `~/.cache/wtdeck` and may contain local paths, PR information, and container and pane names. Sizes use powers of 1024. JSON reports `size_bytes` in bytes or `null` when unavailable. Shared files, hard links, and filesystem snapshots can affect how much space removal frees.
