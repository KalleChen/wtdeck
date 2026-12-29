# Park the calling shell outside linked worktrees while the dashboard runs.
wtdeck() {
  if (( $# )) || [[ ! -t 0 || ! -t 1 ]]; then
    command wtdeck "$@"
    return
  fi
  local start=$PWD previous=${OLDPWD:-} target root
  root=$(command git rev-parse --show-toplevel 2>/dev/null) || root=
  if [[ -n $root && -f $root/.git ]]; then
    setopt localoptions noautopushd
    builtin cd -q -- "$HOME" || return
    {
      target=$(WTDECK_ORIGIN="$start" command wtdeck --print-dir) || return $?
    } always {
      if [[ -d $start ]]; then
        builtin cd -q -- "$start"
        OLDPWD=$previous
      fi
    }
  else
    target=$(command wtdeck --print-dir) || return $?
  fi
  if [[ -n $target ]]; then
    builtin cd -- "$target"
  fi
}
