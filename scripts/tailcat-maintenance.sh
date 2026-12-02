#!/bin/bash
# Pair and run the maintenance listener under the device's SSH account.
set -eu
umask 077

state="$HOME/.local/state/pizero-tailcat"
identity_dir="$state/identity"
identity="$identity_dir/server.private.json"
address="$identity_dir/address"
allow="$state/mac-public-key"
lock="$state/listener.lock"
pid_file="$state/listener.pid"
ready="$state/listener.ready"
tailcat=$(type -P tailcat || true)

fail() {
    printf '%s\n' "$1" >&2
    exit 1
}

valid_key() {
    [[ $1 =~ ^nodekey:[[:xdigit:]]{64}$ && $1 != nodekey:0000000000000000000000000000000000000000000000000000000000000000 ]]
}

read_peer() {
    [ -s "$identity" ] && [ -s "$address" ] && [ -r "$allow" ] || return 1
    peer=$(<"$allow") && valid_key "$peer"
}

running() {
    [ -s "$pid_file" ] || return 1
    pid=$(<"$pid_file")
    [[ $pid =~ ^[1-9][0-9]*$ ]] || return 1
    # Termux can run the binary through Android's linker, so check its arguments.
    local args
    args=$(tr '\000' '\n' 2>/dev/null < "/proc/$pid/cmdline") || return 1
    grep -Eq '(^|/)tailcat$' <<< "$args" && grep -Fxq -- "--key=$identity" <<< "$args"
}

locked() {
    [ -f "$lock" ] && ! flock -n "$lock" true
}

usable() {
    [ -n "$tailcat" ] && "$tailcat" --help > /dev/null 2>&1
}

case ${1:-} in
    pair)
        valid_key "${2:-}" || fail 'Supply the Mac Tailcat public key (nodekey:…).'
        usable || fail 'Install a working Tailcat binary first.'
        mkdir -p -m 700 "$state"
        exec 9> "$lock"
        flock -n 9 || fail 'Stop Tailcat before changing its pairing.'
        if [ ! -d "$identity_dir" ]; then
            staged=$(mktemp -d "$identity_dir.XXXXXX")
            trap 'rm -rf -- "$staged"' EXIT
            tc_address=$("$tailcat" genkey --key="$staged/server.private.json" --fixed-region 2>/dev/null) ||
                fail 'Tailcat key generation failed. Check Internet access and try again.'
            [[ $tc_address =~ ^tc[[:alnum:]_-]+$ && -s "$staged/server.private.json" ]] || fail 'Tailcat did not return a saved identity and address.'
            printf '%s\n' "$tc_address" > "$staged/address"
            mv -- "$staged" "$identity_dir"
        elif [[ ! -s $identity || ! -s $address ]]; then
            fail 'The saved Tailcat identity is incomplete.'
        fi
        printf '%s\n' "$2" > "$state/mac-public-key.new"
        mv -f -- "$state/mac-public-key.new" "$allow"
        cat "$address"
        ;;
    serve)
        case ${2:-} in 22|2222) port=$2 ;; *) fail 'Expected SSH port 22 or 2222.' ;; esac
        [ -n "$tailcat" ] || fail 'Tailcat is not installed.'
        [ -d "$state" ] || fail 'Register the Mac Tailcat key first.'
        exec 9> "$lock"
        flock -n 9 || fail 'Tailcat is busy.'
        read_peer || fail 'Register the Mac Tailcat key first.'
        printf '%s\n' "$$" > "$pid_file"
        # Tailcat's regular startup output contains the preshared key.
        unset TAILCAT_ADDR_FILE
        exec "$tailcat" --key="$identity" --json serve --allow="$peer" \
            "22:127.0.0.1:$port" > "$ready" 2>/dev/null
        ;;
    status)
        if ! command -v flock > /dev/null; then
            printf '%s\n' unavailable
        elif locked && running; then
            if [ -s "$ready" ]; then
                printf '%s\n' on
            else
                printf '%s\n' starting
            fi
        elif [ -z "$tailcat" ]; then
            printf '%s\n' missing
        elif ! usable; then
            printf '%s\n' unavailable
        elif read_peer; then
            printf '%s\n' off
        else
            printf '%s\n' unpaired
        fi
        ;;
    stop)
        if locked && running; then
            kill -TERM "$pid" 2>/dev/null || true
            for ((attempt = 0; attempt < 50; attempt++)); do
                locked || exit 0
                sleep 0.1
            done
        fi
        if locked; then fail 'Tailcat is busy or did not stop.'; fi
        ;;
    *) fail 'Expected pair, serve, status, or stop.' ;;
esac
