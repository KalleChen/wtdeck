# WTDeck

A terminal dashboard for Git worktrees on macOS. Find a branch across repositories, jump into its directory, or see which merged worktrees you can clean up to reclaim disk space.

![WTDeck sorts worktrees by size, previews and cancels a cleanup, then searches for a branch and switches to it](docs/wtdeck.gif)

The demo uses disposable Git worktrees and sample pull request, Docker, and disk usage data. Try `s` to find the largest checkout, `d` to preview cleanup, and `n` to cancel.

## Quick start

You'll need **Python 3.9+**, **Git**, and **fzf** for the dashboard. WTDeck uses the Python standard library and works with worktrees created by Git, Worktrunk, or other tools. No background service is required.

### Install with zsh

On macOS with Homebrew, install any tools you're missing with `brew install python git fzf`. Then run these commands in zsh.

```zsh
git clone https://github.com/KalleChen/wtdeck.git "$HOME/Develop/wtdeck"
mkdir -p "$HOME/.local/bin"
ln -s "$HOME/Develop/wtdeck/wtdeck.py" "$HOME/.local/bin/wtdeck"
export PATH="$HOME/.local/bin:$PATH"
source "$HOME/Develop/wtdeck/wtdeck.zsh"
wtdeck
```

Keep the clone in place. Add the `export` and `source` lines to `~/.zshrc` to enable **Enter to change directories** in new shells. If the footer says `Enter Print cd`, WTDeck will print a command you can copy. Run the `source` line in your current zsh session to enable switching.

Prefer plain text or JSON? From the clone, run `python3 wtdeck.py list` or `python3 wtdeck.py list --json`. Both work without fzf or the shell integration.

### Find your worktrees

Open `wtdeck` in any Git checkout. WTDeck also looks for repositories under `~/Develop` (five levels deep), `~/.worktrees` and `~/.codex/worktrees` (two levels deep). It stops descending at each repository and asks Git for all its registered worktrees, including those stored elsewhere.

**Empty dashboard?** Run `git worktree list` inside your repository. WTDeck shows linked worktrees in the table and counts primary checkouts and stale registrations separately. If your repository lives outside the search paths, start `wtdeck` from that repository.

## Keyboard shortcuts

| Key | Action |
| --- | --- |
| `j` / `k` or ↓ / ↑ | Move down or up |
| `/` | Search by repository, branch, or PR number. Use `Ctrl-U` to clear the query |
| `Esc` | Leave search and keep the filter. Press again to quit |
| `Enter` | Exit and switch to the selected directory with the zsh integration |
| `Tab` | Expand or shrink the details pane. Scroll with `Shift-↑` / `Shift-↓` |
| `s` | Sort by size and select the largest worktree. Press again to restore the previous order |
| `d` / `Shift-D` | Preview standard or forced cleanup for the selected worktree |
| `y` / `n` | Confirm or cancel on the row marked `CONFIRM` |
| `Ctrl-R` | Refresh all checks and measure disk usage again |
| `q` | Quit and return to the original directory if it still exists |

While searching, letters are part of the query. Press `Esc` before using shortcuts like `j` or `d`.

## Read the dashboard

- **Pull request** shows the GitHub PR associated with a branch or detached commit. `≠` means the source or commit differs, or WTDeck couldn't verify a detached commit.
- **Size** estimates checkout disk usage with `du -sk`. Docker storage is separate. **Docker** shows running and total containers, so `2/3` means two of three are running. **Rex** counts matching panes when available.
- **Mode** tells you whether batch cleanup covers this path. **Cleanup** tells you what the checks found. For example, `AUTO · WAIT` means the path is in scope and the PR merged less than 72 hours ago.
- **Cached** means you're seeing a previous scan while fresh results arrive. A `?` means a value is pending or unavailable. Run `wtdeck doctor` if it persists.

## Preview cleanup

Select a worktree and press `d`. Open `Tab` to review the path, files, and containers. If you see `BLOCKED`, read **Why** in the details pane. At `CONFIRM`, press `n` to cancel or `y` to remove that checkout in the background. WTDeck keeps the local branch, Docker images, and volumes.

**Forced cleanup can stop containers, close Rex panes, and remove local changes.** Read the [cleanup guide](docs/cleanup.md) for the checks, backups, recovery steps, and batch behavior before using `Shift-D` or scheduling cleanup.

## Command line

```sh
wtdeck list                  # List linked worktrees
wtdeck list --sort size      # Show the largest first
wtdeck list --refresh        # Remeasure disk usage
wtdeck list --active         # Show worktrees with running containers or Rex panes
wtdeck list --merged --json  # Export worktrees associated with merged PRs
wtdeck list --cleanup        # Show the AUTO scope and reasons for keeping worktrees
wtdeck cleanup               # Preview batch cleanup without removing anything
wtdeck doctor                # Check integrations, stale entries, and schedule status
```

For scripts, check `health` and `warnings` before using the results. Filters apply to the `worktrees` array. The summary, primary checkouts, stale entries, unmatched containers, and schedule cover the full scan. Review local paths and pane names before sharing JSON.

## Dependencies by feature

| Feature | Requirements |
| --- | --- |
| Inventory | Python 3.9+ and Git with `git worktree list --porcelain -z` support. Disk measurements use `du` |
| Dashboard | fzf with Unix socket support for `--listen` and support for `--id-nth`. Tested with fzf 0.73.1 |
| Directory switching | zsh with [wtdeck.zsh](wtdeck.zsh) loaded |
| GitHub PRs and standard cleanup | GitHub CLI (`gh`) signed in to github.com with read access to your repositories. Run `gh auth login` to sign in |
| Container status | Docker CLI and a running Docker daemon |
| All cleanup modes | `lsof` and Docker Desktop for macOS, even when no containers are running. WTDeck checks the `desktop-linux` context, `~/.docker/run/docker.sock`, and `/usr/local/bin/docker` |
| Optional integrations | Rex for pane detection and launchd for scheduled cleanup. Installation leaves scheduling off |

## Development

Run `python3 -B -m unittest -v` from the repository root. Cleanup tests use disposable Git worktrees and simulated external services.
