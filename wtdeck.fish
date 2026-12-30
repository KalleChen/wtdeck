function wtdeck
    if test (count $argv) -ne 0; or not isatty stdin; or not isatty stdout
        command wtdeck $argv
        return $status
    end
    set -l start "$PWD"
    set -l root (command git rev-parse --show-toplevel 2>/dev/null)
    set -l parked 0
    if test -n "$root"; and test -f "$root/.git"
        set parked 1
        builtin cd "$HOME"; or return 1
    end
    set -lx WTDECK_ORIGIN "$start"
    set -l target (command wtdeck --print-dir)
    set -l result $status
    if test $parked -eq 1; and test -d "$start"
        builtin cd "$start"; or return 1
    end
    if test $result -ne 0
        return $result
    end
    if test -n "$target"
        builtin cd "$target"
    end
end
