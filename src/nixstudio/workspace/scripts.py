"""Minimal shell bootstrap scripts for stock ``nixos/nix`` containers without ``nixws-agent``."""

from __future__ import annotations

import string

# Runs in the child once the PTY is its stdio; uvloop calls preexec_fn before that.
_LOGIN = "import os, sys; os.login_tty(0); os.execvp(sys.argv[1], sys.argv[1:])"
_FULL = "this sandbox is over its disk limit: run nix-collect-garbage -d, or delete files"
# Shells live in tmux inside the sandbox, so they outlast this server. $1 is the session id.
_FIND = 'T=$(command -v tmux || echo "$HOME/.nixws-tmux/bin/tmux"); '
# Sets $__conf to a system configuration of Nix in which the registry ($2) says where nixpkgs is
# ($1 names the folder), so that "nixpkgs#..." means the locked one.
_PIN_CONF = """__conf="/tmp/nixws-pin-$(printf %s "$1" | sha256sum | cut -c1-16)"
mkdir -p "$__conf"; cp /etc/nix/nix.conf "$__conf/" 2>/dev/null
printf %s "$2" >"$__conf/registry.json"
"""
# Remembers that the store path $1 was needed, and deletes pins beyond the $2 last used.
_RETIRE = r"""f="$HOME/.nixws-pins"; touch "$f"
{ while IFS= read -r p; do [ "$p" = "$1" ] || printf '%s\n' "$p"; done <"$f"
  printf '%s\n' "$1"; } >"$f.new"; mv "$f.new" "$f"
while [ "$(wc -l <"$f")" -gt "$2" ]; do
    old=$(head -n 1 "$f"); tail -n +2 "$f" >"$f.new"; mv "$f.new" "$f"
    nix-store --delete "$old" >/dev/null 2>&1
    rm -rf "$HOME/.cache/nix/tarball-cache"
done
true
"""
_SESSION = (
    _FIND
    + """
export PROMPT_COMMAND='history -a'  # save every command at once
# The pin goes into the session's own command, never into the tmux server's environment,
# where it would reach the sessions that have no pin.
run="env BASHOPTS=histappend"; hello=""
if [ -n "$2" ]; then
    sid=$1; set -- "$2" "$3"
"""
    + _PIN_CONF
    + """
    run="$run NIX_PATH=nixpkgs=$1 NIX_CONF_DIR=$__conf"
    hello="echo 'nixpkgs is locked in this terminal: $1'; "
    set -- "$sid"
fi
if [ ! -x "$T" ] && [ -d /tmp/nixws-setup.lock ]; then
    echo 'Setting up this sandbox (only once). You can close this tab; setup keeps going.'
    while [ -d /tmp/nixws-setup.lock ]; do printf .; sleep 2; done; echo
fi
echo $$ > "/tmp/$1"
[ -x "$T" ] && exec "$T" -u -L nixws start-server \\; set -g status off \\; \\
    set -g history-limit 10000 \\; set -g default-terminal xterm-256color \\; \\
    set -ga terminal-overrides ',xterm*:smcup@:rmcup@' \\; \\
    new-session -A -s "$1" "${hello}exec $run bash -l"
eval "${hello}exec $run bash -l"
"""
)
# exits 0 only when tmux is missing and nobody else is already installing it
_NEEDS_TMUX = (
    "test -x /root/.nixws-tmux/bin/tmux || command -v tmux >/dev/null && exit 1; "
    "mkdir /tmp/nixws-setup.lock 2>/dev/null"
)
_SETUP = (
    "nix build nixpkgs#tmux -o /root/.nixws-tmux >/tmp/nixws-setup.log 2>&1; "
    "rmdir /tmp/nixws-setup.lock"
)
_BUSY = _FIND + '[ -d /tmp/nixws-setup.lock ] && echo setup; "$T" -L nixws ls 2>/dev/null; true'
# Bash cells of one notebook share variables, functions and the current folder, via a file.
# Puts every variable name in __list. ``compgen`` would be shorter, but a Bash built without
# programmable completion, such as the one in a Nix build or dev shell, does not have it.
_LIST_VARIABLES = (
    "__all() { __list=("
    + " ".join(f'"${{!{first}@}}"' for first in "_" + string.ascii_letters)
    + "); }\n"
)
_CELL = (
    """__d="$HOME/.cache/nixws/cells"; mkdir -p "$__d"; __s="$__d/$1.sh"
__code=$2; __pin=$3; __registry=$4; set --
"""
    + _LIST_VARIABLES
    + """__all
for __v in "${__list[@]}"; do
    case $__v in __*) continue ;; esac
    __initial_var=__initial_$__v
    printf -v "$__initial_var" '%s' "$(declare -p "$__v" 2>/dev/null)"
done
[ -f "$__s" ] && . "$__s" >/dev/null 2>&1
__all
for __v in "${__list[@]}"; do
    case $__v in __*) continue ;; esac
    __loaded_var=__loaded_$__v
    printf -v "$__loaded_var" '%s' "$(declare -p "$__v" 2>/dev/null)"
done
if [ -n "$__pin" ]; then
    __path=${NIX_PATH-}; __dir=${NIX_CONF_DIR-}
    set -- "$__pin" "$__registry"
"""
    + _PIN_CONF
    + """
    export NIX_PATH="nixpkgs=$__pin" NIX_CONF_DIR="$__conf"; set --
fi
__save() {
    if [ -n "$__pin" ]; then
        if [ -n "$__path" ]; then NIX_PATH=$__path; else unset NIX_PATH; fi
        if [ -n "$__dir" ]; then NIX_CONF_DIR=$__dir; else unset NIX_CONF_DIR; fi
    fi
    { export -p
      __all
      for __v in "${__list[@]}"; do
          case $__v in __*) continue ;; esac
          __current=$(declare -p "$__v" 2>/dev/null) || continue
          __initial_var=__initial_$__v
          __loaded_var=__loaded_$__v
          __before=${!__initial_var-}
          __loaded_value=${!__loaded_var-}
          if [[ -n $__before && $__before == "$__loaded_value" \
              && $__loaded_value == "$__current" ]]; then
              continue
          fi
          declare -p "$__v"
      done
      declare -f; printf 'cd %q\\n' "$PWD"; } >"$__s" 2>/dev/null
}
trap __save EXIT
eval "$__code"
"""
)
_LIST = _FIND + '"$T" -L nixws list-sessions -F "#{session_name}"'
_PAST = _FIND + '"$T" -L nixws capture-pane -p -e -S -2000 -E -1 -t "$1"'
_KILL = (
    _FIND
    + """"$T" -L nixws kill-session -t "$1" 2>/dev/null
kill -HUP "$(cat "/tmp/$1")" 2>/dev/null; rm -f "/tmp/$1" """
)
# Types $2 into session $1, waiting for it to exist; prints "ok" once it is in.
_TYPE = (
    _FIND
    + """for _ in $(seq 150); do
    "$T" -L nixws has-session -t "=$1" 2>/dev/null && break
    sleep 0.2
done
"$T" -L nixws send-keys -t "=$1:" -l -- "$2" \\
    && "$T" -L nixws send-keys -t "=$1:" Enter && echo ok"""
)
# What the session $1 is running in the foreground.
# On gVisor, tmux's #{pane_current_command} can stay stuck at pane_start_command's first word
# (e.g. "env"); /proc/<pane_pid>/stat's tpgid gives the live foreground process group leader.
_PANE = (
    _FIND
    + """p=$("$T" -L nixws display-message -p -t "=$1:" "#{pane_pid}") || exit 1
if [ -r "/proc/$p/stat" ]; then
    st=$(cat "/proc/$p/stat")
    st=${st##*) }
    read -r _ _ _ _ _ tpgid _ <<<"$st"
    if [ -n "$tpgid" ] && [ "$tpgid" -gt 0 ] && [ -r "/proc/$tpgid/comm" ]; then
        cat "/proc/$tpgid/comm"; exit 0
    fi
fi
"$T" -L nixws display-message -p -t "=$1:" "#{pane_current_command}"
"""
)
# Records the process group of a cell, so that stopping it can end everything it started.
_TRACKED = 'echo $$ >"/tmp/nixws-run-$1"; shift; exec "$@"'
_STOP = 'kill -KILL -- "-$(cat "/tmp/nixws-run-$1")"'
