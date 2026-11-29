#!/usr/bin/env bash
# sysup root broker: only used when SYSUP_AGENT_ROOT=1.
#
#   root-broker.sh serve DIR     (run as root by sysup: `sudo -n root-broker.sh serve DIR`)
#   root-broker.sh run DIR CMD…  (the client the agent calls; via the sysup-root wrapper)
#
# Agents run without a terminal, so they can't use the per-terminal sudo
# timestamp the user unlocked. Instead, sysup starts this server as root for
# the length of one run. The agent writes each request (argv, NUL-separated)
# into a private per-request directory under DIR (mode 700, owned by the
# user) and names it on a FIFO. The server runs it and writes stdout,
# stderr and the exit code back. Every request is logged to DIR/root.log.
# The server exits when sysup ends (it sends "quit", and sysup's EXIT trap
# kills it).
set -uo pipefail

mode=${1:-}; dir=${2:-}
[[ -n $mode && -n $dir ]] || { echo "usage: $0 serve|run DIR [CMD…]" >&2; exit 2; }
fifo="$dir/requests"

case $mode in
serve)
    (( EUID == 0 )) || { echo "root-broker: serve must run as root" >&2; exit 1; }
    owner=$(stat -c %u "$dir") || exit 1
    [[ -p $fifo && $(stat -c %a "$dir") == 700 ]] || { echo "root-broker: bad broker dir" >&2; exit 1; }
    exec 3<>"$fifo"                      # keep the FIFO open between clients
    while IFS= read -r req <&3; do
        [[ $req == quit ]] && break
        # Requests must be direct children of the broker dir, owned by the user.
        case $req in "$dir"/req.*) ;; *) continue ;; esac
        [[ -d $req && ! -L $req && $(stat -c %u "$req") == "$owner" ]] || continue
        mapfile -d '' -t argv < "$req/argv"
        (( ${#argv[@]} )) || continue
        printf '%s  %q' "$(date '+%F %T')" "${argv[0]}" >> "$dir/root.log"
        printf ' %q' "${argv[@]:1}" >> "$dir/root.log"; echo >> "$dir/root.log"
        ( cd / && "${argv[@]}" ) > "$req/stdout" 2> "$req/stderr" < /dev/null
        rc=$?
        echo "    -> exit $rc" >> "$dir/root.log"
        chown "$owner" "$req/stdout" "$req/stderr"
        printf '%s\n' "$rc" > "$req/rc.tmp" && chown "$owner" "$req/rc.tmp" && mv -f "$req/rc.tmp" "$req/rc"
    done
    ;;
run)
    shift 2
    (( $# )) || { echo "usage: sysup-root CMD [ARGS…]" >&2; exit 2; }
    [[ -p $fifo ]] || { echo "sysup-root: root broker is not running" >&2; exit 1; }
    req=$(mktemp -d "$dir/req.XXXXXX") || exit 1
    printf '%s\0' "$@" > "$req/argv"
    printf '%s\n' "$req" > "$fifo"
    # Wait for the result (commands like pacman can take a while).
    while [[ ! -f $req/rc ]]; do sleep 0.2; done
    cat "$req/stdout"; cat "$req/stderr" >&2
    rc=$(<"$req/rc"); rm -rf -- "$req"
    exit "$rc"
    ;;
*) echo "root-broker: unknown mode $mode" >&2; exit 2 ;;
esac
