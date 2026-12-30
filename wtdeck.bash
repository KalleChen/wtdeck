# Source this file in Bash. Keep the parent shell outside a linked checkout.
wtdeck() {
  if (( $# )) || [[ ! -t 0 || ! -t 1 ]]; then
    command wtdeck "$@"
    return
  fi
  local start=$PWD previous=${OLDPWD:-} target root result=0
  root=$(command git rev-parse --show-toplevel 2>/dev/null) || root=
  if [[ -n $root && -f $root/.git ]]; then
    builtin cd -- "$HOME" || return
    target=$(WTDECK_ORIGIN="$start" command wtdeck --print-dir) || result=$?
    if [[ -d $start ]]; then
      builtin cd -- "$start" || return
      OLDPWD=$previous
    fi
    if (( result )); then return "$result"; fi
  else
    target=$(command wtdeck --print-dir) || return $?
  fi
  if [[ -n $target ]]; then
    builtin cd -- "$target"
  fi
}
