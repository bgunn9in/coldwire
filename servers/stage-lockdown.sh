#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
[[ $EUID == 0 ]] || exit 1
umask 077
state=/etc/coldwire-lockdown
pending=$state/pending.nft
active=$state/active.nft
timer=coldwire-lockdown-rollback
ticket=$state/pending.timer
pilot_upgrade=$state/pilot-upgrade
pilot_rollback=$state/pending.pilot-rollback
pilot_dropin=/etc/systemd/system/coldwire-spa-pilot.service.d/50-lockdown.conf
redirect=$state/pending.redirect
relay=/etc/blackice-relay.nft
sshd=$state/sshd.conf
exec 9>/run/coldwire-lockdown.lock
flock -x 9

if ! command -v nft >/dev/null; then
    nft() { /opt/coldwire-lockdown/nft "$@"; }
fi

rules() {
    if nft list table inet coldwire_lockdown >/dev/null 2>&1; then
        echo 'delete table inet coldwire_lockdown'
    fi
    if [[ -f $1 ]]; then cat -- "$1"; fi
}

reload_relay() {
    # Replace the table in a single transaction and retire just the old relay mappings.
    local result
    {
        if nft list table ip blackice_relay >/dev/null 2>&1; then echo 'delete table ip blackice_relay'; fi
        cat -- "$relay"
    } | nft -f - || return
    if ! result=$(conntrack -D -f ipv4 -p udp --orig-dst "$1" --dport "$2" 2>&1); then
        [[ $result == *'0 flow entries have been deleted.'* ]]
    fi
}

case "${1:-}" in
    stage|stage-node)
        [[ $# == 2 && ! -e $pending && -f $2 ]]
        if [[ $1 == stage-node ]]; then
            [[ -f $active && ! -e $redirect && ! -e $state/pending.node ]]
            cmp -s "$active" "$state/final.nft"
        fi
        if [[ ! -f $active ]] && nft list table inet coldwire_lockdown >/dev/null 2>&1; then
            echo KIT_ERROR=UNMANAGED_LOCKDOWN >&2
            exit 1
        fi
        rules "$2" | nft -c -f -
        systemctl enable coldwire-lockdown.service
        timer="$timer-$(cat /proc/sys/kernel/random/uuid)"
        install -m 600 -- "$2" "$pending"
        printf '%s\n' "$timer" > "$ticket"
        # Record eligibility before the first pilot upgrade creates its SSH override.
        if [[ -f /var/lib/coldwire-spa-pilot/confirmed && ! -e $active &&
              ! -e $pilot_upgrade && ! -e $pilot_dropin && ! -L $pilot_dropin ]] &&
            ! printf '%s\n' "$timer" > "$pilot_rollback"; then
            rm -f -- "$pending" "$ticket" "$pilot_rollback"
            exit 1
        fi
        if ! systemd-run --quiet --unit="$timer" --on-active="${CW_ROLLBACK_AFTER:-3min}" \
            --timer-property=AccuracySec=1s /bin/bash "$(realpath -- "$0")" rollback "$timer"; then
            rm -f -- "$pending" "$ticket" "$pilot_rollback"
            exit 1
        fi
        if [[ $1 == stage-node ]]; then touch "$state/pending.node"; fi
        rules "$pending" | nft -f -
        touch "$state/ssh-ready"
        ;;
    update-node)
        [[ $# == 2 && -s $pending && -f $state/pending.node ]]
        systemctl is-active --quiet "$(cat "$ticket").timer"
        rules "$2" | nft -c -f -
        install -m 600 -- "$2" "$pending.new"
        mv -T -- "$pending.new" "$pending"
        rules "$pending" | nft -f -
        ;;
    redirect)
        [[ $# == 5 && -s $pending && -f $state/pending.node && ! -e $redirect ]]
        systemctl is-active --quiet "$(cat "$ticket").timer"
        [[ $4 =~ ^[0-9.]+$ && $5 =~ ^[0-9]+$ ]]
        sshd -t -f "$3"
        { echo 'delete table ip blackice_relay'; cat -- "$2"; } | nft -c -f -
        install -d -m 700 "$redirect"
        cp -- "$relay" "$sshd" "$redirect/"
        printf '%s %s\n' "$4" "$5" > "$redirect/endpoint"
        install -m 600 -- "$2" "$relay"
        install -m 600 -- "$3" "$sshd"
        reload_relay "$4" "$5"
        systemctl kill --kill-who=main --signal=HUP coldwire-lockdown-ssh.service
        ;;
    confirm)
        [[ $# == 1 && -f $pending && -f $ticket ]]
        timer=$(cat "$ticket")
        systemctl is-active --quiet "$timer.timer"
        if [[ -f $state/pending.node ]]; then
            install -m 600 -- "$pending" "$state/final.nft.new"
            mv -T -- "$pending" "$active"
            mv -T -- "$state/final.nft.new" "$state/final.nft"
        else
            mv -T -- "$pending" "$active"
        fi
        rm -rf -- "$redirect"
        rm -f -- "$ticket" "$pilot_rollback" "$pilot_upgrade" "$state/pending.node"
        systemctl --no-block stop "$timer.timer"
        ;;
    rollback|load)
        reload_failed=
        if [[ $# == 2 ]]; then
            [[ $1 == rollback && -f $ticket && $(cat "$ticket") == "$2" ]] || exit 0
        else
            [[ $# == 1 ]]
        fi
        if [[ -f $pending || $1 == load ]]; then
            restore_pilot=
            if [[ ! -e $active && -f $pending && -f $pilot_upgrade && -s $ticket ]] && cmp -s "$ticket" "$pilot_rollback"; then
                restore_pilot=yes
            fi
            if [[ -s $redirect/endpoint && -f $pending ]]; then
                read -r host port < "$redirect/endpoint"
                install -m 600 -- "$redirect/blackice-relay.nft" "$relay"
                install -m 600 -- "$redirect/sshd.conf" "$sshd"
                if [[ $1 == rollback ]]; then
                    reload_relay "$host" "$port" || reload_failed=yes
                    systemctl kill --kill-who=main --signal=HUP coldwire-lockdown-ssh.service || reload_failed=yes
                fi
            fi
            if [[ ! -f $pending && -f $state/pending.node && -f $state/final.nft.new ]]; then
                mv -T -- "$state/final.nft.new" "$state/final.nft"
            fi
            rules "$active" | nft -f -
            rm -rf -- "$redirect"
            rm -f -- "$state/pending.node" "$state/final.nft.new"
            rm -f -- "$pending" "$pilot_rollback"
            if [[ -f $ticket ]]; then
                timer=$(cat "$ticket")
                rm -f -- "$ticket"
                systemctl --no-block stop "$timer.timer" 2>/dev/null || true
            fi
            if [[ ! -f $active ]]; then
                rm -f -- "$state/ssh-ready"
                systemctl --no-block stop coldwire-lockdown-ssh.service
                if [[ $restore_pilot ]]; then
                    rm -f -- "$pilot_dropin" "$pilot_upgrade"
                    systemctl daemon-reload
                    systemctl --no-block try-restart coldwire-spa-pilot.service
                fi
            fi
        fi
        if [[ $1 == load ]]; then
            [[ -s $active ]] || { echo KIT_ERROR=NO_CONFIRMED_LOCKDOWN >&2; exit 1; }
            nft list chain inet coldwire_lockdown wan >/dev/null
            nft list chain inet coldwire_lockdown forward_wan >/dev/null
            touch "$state/ssh-ready"
        fi
        [[ ! $reload_failed ]] || { echo KIT_ERROR=RELAY_RELOAD_FAILED >&2; exit 1; }
        ;;
    *) echo 'Usage: stage-lockdown.sh stage FILE | stage-node FILE | redirect RELAY SSHD A PORT | confirm | rollback | load' >&2; exit 2 ;;
esac
