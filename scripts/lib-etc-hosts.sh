# shellcheck shell=bash
# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
#
# `rzfz setup --set-domain` moves the stack's names in /etc/hosts (#3659).
#
# init and post-install map the box's <module>.<MAIN_DOMAIN> names in
# /etc/hosts so the host's own calls reach Caddy on this box. A re-domain left
# the old names there and added none of the new ones.
#
#   rzfz_hosts_stack_names <domain> <env file>   the names the stack owns
#   rzfz_hosts_redomain <old> <new> <env file>   see below
#
# The stack's own lines are the ones it wrote: init's unmarked 127.0.0.1 line,
# post-install's unmarked lines at the address init recorded as HOST_IP in .env
# (both wrote the first address of `hostname -I`), and the lines this library
# adds, which carry RZFZ_HOSTS_MARK. Any other line is the operator's, even for
# a name the stack owns: a full-stack box can reach a fleet master's
# hub.<MAIN_DOMAIN> through a line naming the master, and renaming that line
# breaks every hub pull.
#
# Every write goes through _rzfz_hosts_install: backup, write in place, read
# back, and the backup is written back on any difference, so a write that stops
# half-way never leaves a short /etc/hosts behind.
#
# Sourced library: no top-level `set` (the options would leak into the caller).
# RAZZFAZZ_HOSTS_FILE points the functions at another file (tests).
# RZFZ_HOSTS_SUDO names the command that runs the privileged writes (default
# razzfazz_sudo); redomain-reconcile.sh passes a never-prompting sudo.

RZFZ_HOSTS_MARK="# razzfazz-stack"

rzfz_hosts_file() {
    printf '%s\n' "${RAZZFAZZ_HOSTS_FILE:-/etc/hosts}"
}

# The address new lines get: the same choice post-install has always made
# (the first of `hostname -I`).
rzfz_hosts_current_address() {
    hostname -I 2>/dev/null | awk '{print $1}'
}

# The address init recorded (HOST_IP in .env): the address of the stack's
# older, unmarked lines. Read by key, never by sourcing the file.
_rzfz_hosts_recorded_address() {
    local v
    v=$(grep -E '^HOST_IP=' "$1" 2>/dev/null | tail -n 1) || true
    v="${v#HOST_IP=}"; v="${v%\"}"; v="${v#\"}"
    printf '%s' "${v%%[[:space:]]*}"
}

# _rzfz_hosts_line_is_ours <line> <address> <recorded address>
_rzfz_hosts_line_is_ours() {
    case "$1" in *"$RZFZ_HOSTS_MARK"*) return 0 ;; esac
    [ -n "$3" ] && [ "$2" = "$3" ]
}

# _rzfz_hosts_put <privileged command or ""> <source> <hosts file>
# Writes <source> over the hosts file in place (tee, not a move: /etc/hosts
# keeps its inode, owner and mode).
_rzfz_hosts_put() {
    if [ -z "$1" ]; then
        cat -- "$2" > "$3"
    else
        "$1" tee "$3" < "$2" >/dev/null 2>&1
    fi
}

# _rzfz_hosts_same <privileged command or ""> <a> <b>
# cmp through the privileged command when the writer uses one: a hosts file
# only root can read must not read as "different" (#4395).
_rzfz_hosts_same() {
    if [ -z "$1" ]; then
        cmp -s -- "$2" "$3"
    else
        "$1" cmp -s -- "$2" "$3" 2>/dev/null
    fi
}

# _rzfz_hosts_error <message>
# print_error when the caller has one; stderr otherwise. redomain-reconcile.sh
# sources this lib without scripts/lib.sh, and a failure here must still name
# the backup (#4395).
_rzfz_hosts_error() {
    if declare -F print_error >/dev/null; then
        print_error "$*"
    else
        printf '  ERROR: %s\n' "$*" >&2
    fi
}

# _rzfz_hosts_install <hosts file> <new content> <backup name>   (#4395)
#   Backs the hosts file up to <backup name>, writes the new content over it and
#   reads it back. The write truncates first, so one that stops half-way would
#   leave a short /etc/hosts: on any difference the backup is written back and
#   the failure names it.
#   rc 0 written and checked · 1 nothing attempted: the backup could not be
#   taken (no sudo, or the copy failed; RZFZ_HOSTS_FAIL_CAUSE says which); the
#   file is as it was · 4 the write failed; the file is as
#   it was (unchanged, or restored from the backup) · 5 the write failed and so
#   did the restore: the file is damaged, the previous content is in the backup
#   (#4395). After 4 or 5 RZFZ_HOSTS_LAST_BACKUP names the backup.
_rzfz_hosts_install() {
    local hosts="$1" tmp="$2" backup="$3" priv=""
    RZFZ_HOSTS_LAST_BACKUP=""
    if ! { [ -w "$hosts" ] && [ -w "$(dirname "$hosts")" ]; }; then
        priv="${RZFZ_HOSTS_SUDO:-razzfazz_sudo}"
    fi
    if [ -z "$priv" ]; then
        if ! cp -p -- "$hosts" "$backup" 2>/dev/null; then
            rm -f -- "$backup" 2>/dev/null || true
            RZFZ_HOSTS_FAIL_CAUSE="the backup copy ${backup} could not be written (disk full?); nothing was changed"
            return 1
        fi
    elif ! "$priv" cp -p -- "$hosts" "$backup" 2>/dev/null; then
        # Which of the two: sudo refused, or sudo ran and the copy failed.
        if "$priv" true 2>/dev/null; then
            "$priv" rm -f -- "$backup" 2>/dev/null || true
            RZFZ_HOSTS_FAIL_CAUSE="the backup copy ${backup} could not be written (disk full?); nothing was changed"
        else
            RZFZ_HOSTS_FAIL_CAUSE="no passwordless sudo to write ${hosts}; nothing was changed"
        fi
        return 1
    fi
    _rzfz_hosts_put "$priv" "$tmp" "$hosts" || true
    if _rzfz_hosts_same "$priv" "$tmp" "$hosts"; then
        return 0
    fi
    RZFZ_HOSTS_LAST_BACKUP="$backup"
    if _rzfz_hosts_same "$priv" "$backup" "$hosts"; then
        _rzfz_hosts_error "${hosts} was not written; it is unchanged (backup: ${backup})."
        return 4
    fi
    _rzfz_hosts_put "$priv" "$backup" "$hosts" || true
    if _rzfz_hosts_same "$priv" "$backup" "$hosts"; then
        _rzfz_hosts_error "${hosts} was not written as intended; restored from ${backup}."
        return 4
    fi
    _rzfz_hosts_error "${hosts} was not written as intended and could not be restored; the previous content is in ${backup}."
    return 5
}

rzfz_hosts_stack_names() {
    local domain="$1" env_file="$2" _line key value static_sub
    [ -n "$domain" ] || return 0
    local -A seen=()
    seen["$domain"]=1
    while IFS= read -r _line; do
        # Split on the FIRST '=' only (#2663).
        key="${_line%%=*}"; value="${_line#*=}"
        [ "$key" = "MAIN_DOMAIN" ] && continue
        value="${value%\"}"; value="${value#\"}"
        value=$(printf '%s' "$value" | sed -E 's/[[:space:]]+#.*$//; s/[[:space:]]+$//')
        value="${value//\$\{MAIN_DOMAIN\}/$domain}"
        [ -z "$value" ] && continue
        case "$value" in
            *."${domain}"|"${domain}") seen["$value"]=1 ;;
        esac
    done < <(grep -E '^[A-Z][A-Z_0-9]*_DOMAIN=' "$env_file" 2>/dev/null)
    # Caddyfile sites without a per-module *_DOMAIN key.
    for static_sub in docling pdf; do
        seen["${static_sub}.${domain}"]=1
    done
    printf '%s\n' "${!seen[@]}" | LC_ALL=C sort
}

# The names init's own loopback line maps (cli/init.sh, `subdomains=`); some
# have no *_DOMAIN key any more, so rzfz_hosts_stack_names alone misses them.
RZFZ_HOSTS_INIT_SUBDOMAINS="chat auth dify llm admin setup help backup license git"

# #3659: `rzfz setup --set-domain` moves the stack's names in /etc/hosts.
#
#   rzfz_hosts_redomain <old domain> <new domain> <env file>
#        The box's names under <old> are the names of rzfz_hosts_stack_names
#        <new> with <new> put back to <old>, plus init's loopback names under
#        <old>. On the stack's OWN lines (_rzfz_hosts_line_is_ours, plus init's
#        unmarked 127.0.0.1 line: one that maps only such names) every name
#        EQUAL to one of them (case-insensitively; never a suffix match, so a
#        <new> under <old> is not renamed twice) gets its <new> form; the
#        address, spacing, the other names and the comment stay byte for byte.
#        A line that is not the stack's but names <old> (or a name under it
#        that is not under <new>) is left as it is and named (print_warning).
#        Then every name of rzfz_hosts_stack_names <new> that no line maps is
#        added as a marked line at rzfz_hosts_current_address.
#
#        The new content is built in memory, written to a temp file with every
#        write checked, and read back: the same number of lines, every line
#        that was not renamed byte for byte (the localhost line among them).
#        Only then is /etc/hosts replaced (_rzfz_hosts_install: one backup,
#        one write, read back, restored on a difference).
#
#        rc 0 done (or nothing to do) · 1 nothing was changed:
#        RZFZ_HOSTS_FAIL_CAUSE says why (no sudo, the backup copy failed, no
#        temp file, the temp file could not be written or read back in full,
#        the hosts file could not be read) · 2 names to add but no current
#        address (the renames are written) · 3 <old> names remain on lines
#        that are not the stack's · 4 the write failed, the file is as it was
#        · 5 the write failed and could not be undone (RZFZ_HOSTS_LAST_BACKUP;
#        see _rzfz_hosts_install).
#
# Safe under `set -euo pipefail` (redomain-reconcile.sh runs it so), and
# correct without errexit (it is called as `... || rc=$?`): every write is
# checked explicitly.
rzfz_hosts_redomain() {
    local old="${1:-}" new="${2:-}" env_file="${3:-}" hosts recorded tmp backup
    local line body addr rest s ws tok low out name hit only_old first current="" sub i n_lines
    local renamed=0 foreign=0 added=0 no_addr=0
    local -a orig=() res=() back=()
    local -A mapped=() owned=() changed=()
    RZFZ_HOSTS_FAIL_CAUSE=""
    old="${old,,}"; new="${new,,}"
    [ -n "$old" ] && [ -n "$new" ] && [ "$old" != "$new" ] || return 0
    hosts=$(rzfz_hosts_file)
    if [ ! -r "$hosts" ] || ! mapfile -t orig < "$hosts"; then
        RZFZ_HOSTS_FAIL_CAUSE="${hosts} could not be read; nothing was changed"
        return 1
    fi
    # The count from a second, independent reader: a read that stopped early
    # must not pass for the whole file.
    n_lines=$(awk 'END { print NR }' "$hosts" 2>/dev/null) || n_lines=-1
    if [ "$n_lines" != "${#orig[@]}" ]; then
        RZFZ_HOSTS_FAIL_CAUSE="${hosts} could not be read in full (${#orig[@]} of ${n_lines} lines); nothing was changed"
        return 1
    fi
    recorded=$(_rzfz_hosts_recorded_address "$env_file")
    # The box's names under <old>, exactly: from its names under <new>.
    while IFS= read -r name; do
        [ -n "$name" ] || continue
        name="${name,,}"
        if [ "$name" = "$new" ]; then owned["$old"]=1
        elif [[ "$name" == *."$new" ]]; then owned["${name:0:$(( ${#name} - ${#new} ))}${old}"]=1
        fi
    done < <(rzfz_hosts_stack_names "$new" "$env_file")
    for sub in $RZFZ_HOSTS_INIT_SUBDOMAINS; do owned["${sub}.${old}"]=1; done
    for (( i = 0; i < ${#orig[@]}; i++ )); do
        line="${orig[$i]}"
        body="${line%%#*}"
        addr=""; rest=""
        read -r addr rest <<< "$body" || true
        if [ -n "$addr" ] && [ -n "$rest" ]; then
            hit=0; only_old=1
            for name in $rest; do
                low="${name,,}"
                if [ -n "${owned[$low]:-}" ]; then hit=1; else only_old=0; fi
            done
            if [ "$hit" -eq 1 ] && { _rzfz_hosts_line_is_ours "$line" "$addr" "$recorded" \
                   || { [ "$addr" = 127.0.0.1 ] && [ "$only_old" -eq 1 ]; }; }; then
                # init's own line (cli/init.sh) is unmarked at 127.0.0.1: it is
                # the stack's when every name on it is one of the box's <old>
                # names. A loopback line with any other name is not.
                # Token by token; the whitespace between them is kept as it is.
                out=""; s="$body"; first=1
                while [ -n "$s" ]; do
                    ws="${s%%[![:space:]]*}"; s="${s#"$ws"}"; out+="$ws"
                    [ -n "$s" ] || break
                    tok="${s%%[[:space:]]*}"; s="${s#"$tok"}"
                    if [ "$first" -eq 1 ]; then
                        first=0    # the address
                    elif [ -n "${owned[${tok,,}]:-}" ]; then
                        tok="${tok:0:$(( ${#tok} - ${#old} ))}${new}"
                    fi
                    out+="$tok"
                done
                line="${out}${line:${#body}}"
                renamed=$((renamed + 1)); changed[$i]=1
                body="${line%%#*}"
                read -r addr rest <<< "$body" || true
            elif ! _rzfz_hosts_line_is_ours "$line" "$addr" "$recorded"; then
                # Not the stack's line: never renamed, named when it maps one
                # of the box's <old> names or another name under <old> (one
                # under <new>, when <new> lies under <old>, is already moved).
                for name in $rest; do
                    low="${name,,}"
                    if [ -n "${owned[$low]:-}" ] || { [[ "$low" == *."$old" || "$low" == "$old" ]] \
                            && [[ "$low" != "$new" && "$low" != *."$new" ]]; }; then
                        foreign=$((foreign + 1))
                        print_warning "Not renamed (the line is not one the stack wrote): ${line}"
                        break
                    fi
                done
            fi
            for name in $rest; do mapped["${name,,}"]=1; done
        fi
        res+=("$line")
    done
    while IFS= read -r name; do
        [ -n "$name" ] || continue
        [ -z "${mapped[${name,,}]:-}" ] || continue
        if [ -z "$current" ]; then
            current=$(rzfz_hosts_current_address) || current=""
            if [ -z "$current" ]; then no_addr=1; break; fi
        fi
        res+=("$(printf '%s   %s   %s' "$current" "$name" "$RZFZ_HOSTS_MARK")")
        mapped["${name,,}"]=1
        added=$((added + 1))
    done < <(rzfz_hosts_stack_names "$new" "$env_file")
    if [ "$renamed" -eq 0 ] && [ "$added" -eq 0 ]; then
        [ "$no_addr" -eq 0 ] || return 2
        [ "$foreign" -eq 0 ] || return 3
        return 0
    fi
    if ! tmp=$(mktemp "${TMPDIR:-/tmp}/rzfz-hosts.XXXXXX") || [ -z "$tmp" ]; then
        RZFZ_HOSTS_FAIL_CAUSE="no temp file could be created in ${TMPDIR:-/tmp} (disk full?); nothing was changed"
        return 1
    fi
    # One checked write, then read back: a full or size-limited TMPDIR must
    # never become a short /etc/hosts.
    if ! printf '%s\n' "${res[@]}" > "$tmp" 2>/dev/null || ! mapfile -t back < "$tmp" 2>/dev/null; then
        rm -f -- "$tmp" 2>/dev/null || true
        RZFZ_HOSTS_FAIL_CAUSE="the new content could not be written to the temp file in ${TMPDIR:-/tmp} (disk full?); nothing was changed"
        return 1
    fi
    local ok=1
    [ "${#back[@]}" -eq "${#res[@]}" ] && [ "${#res[@]}" -eq $(( ${#orig[@]} + added )) ] || ok=0
    for (( i = 0; ok == 1 && i < ${#res[@]}; i++ )); do
        [ "${back[$i]}" == "${res[$i]}" ] || ok=0
        if [ "$i" -lt "${#orig[@]}" ] && [ -z "${changed[$i]:-}" ]; then
            [ "${back[$i]}" == "${orig[$i]}" ] || ok=0
        fi
    done
    if [ "$ok" -ne 1 ]; then
        rm -f -- "$tmp" 2>/dev/null || true
        RZFZ_HOSTS_FAIL_CAUSE="the temp file in ${TMPDIR:-/tmp} did not read back as the full new content (${#back[@]} of ${#res[@]} lines; disk full?); nothing was changed"
        return 1
    fi
    backup="${hosts}.razzfazz-$(date -u +%Y%m%dT%H%M%SZ)"
    local _irc=0
    _rzfz_hosts_install "$hosts" "$tmp" "$backup" || _irc=$?
    rm -f -- "$tmp" 2>/dev/null || true
    [ "$_irc" -eq 0 ] || return "$_irc"
    print_substep "${hosts}: renamed ${renamed} of the stack's line(s) from ${old} to ${new}, added ${added} name(s)${current:+ at ${current}} (backup: ${backup})."
    [ "$no_addr" -eq 0 ] || return 2
    [ "$foreign" -eq 0 ] || return 3
    return 0
}
