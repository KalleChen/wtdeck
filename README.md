# WTDeck

A terminal dashboard for Git worktrees on macOS and Linux. Create a checkout for a pull request, jump between branches, inspect Docker services, and clean up finished work without leaving the terminal.

![WTDeck sorts worktrees by size, previews and cancels a cleanup, then searches for a branch and switches to it](docs/wtdeck.gif)

The demo uses disposable Git worktrees and sample pull request, Docker, and disk usage data. Try `s` to find the largest checkout, `d` to preview cleanup, and `n` to cancel.

## Quick start

You'll need **Python 3.9+**, **Git**, and **fzf** for the dashboard. WTDeck uses the Python standard library and works with worktrees created by Git, Worktrunk, or other tools. No background service is required.

### Homebrew

Install the latest code from `main` with the included [Homebrew formula](Formula/wtdeck.rb).

```sh
brew tap kallechen/wtdeck https://github.com/KalleChen/wtdeck.git
brew install --HEAD kallechen/wtdeck/wtdeck
source "$(brew --prefix wtdeck)/libexec/wtdeck.zsh"
wtdeck
```

For Bash or Fish, change the filename to `wtdeck.bash` or `wtdeck.fish`. In Fish, use `source (brew --prefix wtdeck)/libexec/wtdeck.fish`.

### Install from source with zsh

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

### Other shells

Use the same clone, symlink, and PATH as above. Source [wtdeck.bash](wtdeck.bash) in `~/.bashrc` for Bash. For Fish, run `fish_add_path ~/.local/bin` and add `source ~/Develop/wtdeck/wtdeck.fish` to `~/.config/fish/config.fish`.

### Find your worktrees

Open `wtdeck` in any Git checkout. WTDeck also looks for repositories under `~/Develop` (five levels deep), `~/.worktrees` and `~/.codex/worktrees` (two levels deep). It stops descending at each repository and asks Git for all its registered worktrees, including those stored elsewhere.

**Empty dashboard?** Run `git worktree list` inside your repository. WTDeck shows linked worktrees in the table and counts primary checkouts and stale registrations separately. If your repository lives outside the search paths, start `wtdeck` from that repository.

## Keyboard shortcuts

| Key | Action |
| --- | --- |
| `j` / `k` or ↓ / ↑ | Move down or up |
| `/` | Search by repository, branch, or PR number. Use `Ctrl-U` to clear the query |
| `Esc` | Leave search and keep the filter. Press again to quit |
| `Enter` | Exit and switch to the selected directory with shell integration |
| `Tab` | Expand or shrink the details pane. Scroll with `Shift-↑` / `Shift-↓` |
| `s` | Sort by size and select the largest worktree. Press again to restore the previous order |
| `f` | Cycle through All, Merged, Active, Ready, Blocked, and Pinned |
| `Space` / `a` | Mark one row or toggle all matching rows |
| `P` | Pin or unpin a worktree. A star marks a protected checkout |
| `Shift-N` / `b` | Create a worktree from a base ref or check out a GitHub PR or GitLab MR by number |
| `p` / `c` | Open a PR or MR in the browser, or copy a path, branch, or URL |
| `g` / `o` | Open lazygit or your editor in the checkout |
| `l` / `v` | Inspect recent commits or the tracked diff against HEAD |
| `m` | Select a Docker service to start, stop, restart, or view logs |
| `h` / `u` | Inspect cleanup history or restore a removed checkout |
| `?` | Show shortcuts, Git symbols, and cleanup states |
| `d` / `Shift-D` | Preview standard or forced cleanup for the marked worktrees, or the current row if none are marked |
| `y` / `n` | Approve or cancel the displayed preview on a `CONFIRM` row |
| `Ctrl-R` | Refresh all checks and measure disk usage again |
| `q` | Quit and return to the original directory if it still exists |

While searching, letters are part of the query. Press `Esc` before using shortcuts like `j` or `d`.

## Read the dashboard

- **Git** shows added (`+`), modified (`~`), deleted (`-`), untracked (`?`), and conflicted (`!`) entries. `↑` and `↓` compare commits with the local upstream ref. WTDeck does not fetch during a scan.
- **Last** estimates recent activity from directory and changed-file timestamps, the Git index, HEAD reflog, and visits through WTDeck. The details pane shows the source. Narrow terminals show Git and activity in the details pane only.
- **Pull request** shows a GitHub PR (`#`) or GitLab.com MR (`!`). GitLab status is informational. Standard cleanup requires GitHub evidence. `≠` means the source or commit differs, or WTDeck couldn't verify a detached commit.
- **Size** estimates checkout disk usage with `du -sk`. Docker storage is separate. **Docker** shows running and total containers, so `2/3` means two of three are running. **Rex** counts matching panes when available.
- **Mode** tells you whether batch cleanup covers this path. **Cleanup** tells you what the checks found. For example, `AUTO · WAIT` means the path is in scope and the PR merged less than 72 hours ago.
- **Cached** means you're seeing a previous scan while fresh results arrive. A `?` means a value is pending or unavailable. Run `wtdeck doctor` if it persists.

## Preview cleanup

Select a worktree and press `d`. Open `Tab` to review the path, files, and containers. If you see `BLOCKED`, read **Why** in the details pane. At `CONFIRM`, press `n` to cancel or `y` to remove that checkout in the background. WTDeck keeps the local branch, Docker images, and volumes.

For a group, mark rows with `Space` or `a` before pressing `d`. Read the combined preview with `Tab`. One `y` approves all eligible rows shown there. Blocked rows stay in place. Press `n` to cancel the group. Use `P` to protect a checkout from **all** cleanup modes.

**Forced cleanup can stop containers, close Rex panes, and remove local changes.** Read the [cleanup guide](docs/cleanup.md) for the checks, backups, recovery steps, and batch behavior before using `Shift-D` or scheduling cleanup.

## Command line

```sh
wtdeck new feat/search --base main  # Start a branch from a local ref
wtdeck checkout 42                  # Review request 42 from origin
wtdeck pin /path/to/worktree        # Protect a checkout until wtdeck unpin
wtdeck history                      # Find a removal ID
wtdeck restore REMOVAL_ID                 # Recreate a removed checkout after confirmation

wtdeck list                  # List linked worktrees
wtdeck list --sort size      # Show the largest first
wtdeck list --sort last_active
wtdeck list --refresh        # Remeasure disk usage
wtdeck list --active         # Show worktrees with running containers or Rex panes
wtdeck list --merged --json  # Export worktrees associated with merged PRs
wtdeck list --cleanup        # Show the AUTO scope and reasons for keeping worktrees
wtdeck cleanup               # Preview batch cleanup without removing anything
wtdeck doctor                # Check integrations, stale entries, and schedule status
```

Run `new` and `checkout` inside the repository, or pass `--repo /path/to/repo`. The default destination is `~/.worktrees/<repo>/<branch>` with slashes in the branch name replaced by dashes. Use `--path` to choose another location. Review checkouts use a new `review/pr-42` or `review/mr-42` branch. Existing branches and directories are never reset.

For scripts, check `health` and `warnings` before using the results. Filters apply to the `worktrees` array. The summary, primary checkouts, stale entries, unmatched containers, and schedule cover the full scan. Review local paths and pane names before sharing JSON.

## Configuration

The defaults work without a config file. To customize them, copy [config.example.toml](config.example.toml) to `~/.config/wtdeck/config.toml` or `$XDG_CONFIG_HOME/wtdeck/config.toml`. TOML requires Python 3.11+ or `tomli` installed for the interpreter. Restart WTDeck after editing.

- `scan.roots` and `scan.max_depth` control discovery. Only `cleanup.auto_roots` controls batch eligibility. Set it to `[]` to disable batch cleanup.
- `cleanup.merged_after_hours` defaults to 72. `cleanup.max_parallel` defaults to 3. `cleanup.protected_branches` adds exact names to the built-in protections for `main` and `master`.
- `dashboard.default_sort` accepts `default`, `size`, or `last_active`. Set `show_disk_usage = false` to skip disk scans. `editor` takes precedence over `VISUAL`, `EDITOR`, and `vi`.
- Integrations accept `"auto"` or `"off"`. Disabling Docker blocks cleanup. Disabling Rex leaves the open-file check in place.

## Dependencies by feature

| Feature | Requirements |
| --- | --- |
| Inventory | Python 3.9+ and Git with `git worktree list --porcelain -z` support. Disk measurements use `du` |
| Dashboard | fzf with Unix socket support for `--listen` and support for `--id-nth`. Tested with fzf 0.73.1 |
| Directory switching | zsh, Bash, or Fish with the matching integration loaded |
| GitHub PRs and standard cleanup | GitHub CLI (`gh`) signed in to github.com with read access to your repositories. Run `gh auth login` to sign in |
| GitLab MRs | `glab` authenticated with gitlab.com. Nested groups are supported |
| Docker panel and all cleanup modes | Local Docker CLI and daemon. macOS uses Docker Desktop (`desktop-linux`) at `~/.docker/run/docker.sock`. Linux uses the default context at `/var/run/docker.sock`. Remote contexts are excluded |
| Process detection during cleanup | `lsof`, even when no containers are running |
| Optional shortcuts | `lazygit`, `open` or `xdg-open`, and a clipboard tool (`pbcopy`, `wl-copy`, `xclip`, or `xsel`) |
| Optional integrations | Rex for pane detection and launchd for scheduled cleanup. Installation leaves scheduling off |

Press `m` to inspect a service. WTDeck compares configured host ports with running container bindings, including containers outside your worktrees. Potential collisions appear in the preview. This check does not cover unrelated host processes. Start, stop, and restart require a verified Compose project and explicit confirmation.

## Development

Run `python3 -B -m unittest -v` from the repository root. Cleanup tests use disposable Git worktrees and simulated external services. GitHub Actions runs the suite on macOS and Linux. Pushing a `v*` tag publishes a GitHub release with the tested source archive and its SHA-256 checksum.

## License

[MIT](LICENSE)
