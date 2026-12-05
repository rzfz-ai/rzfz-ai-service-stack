# shellcheck shell=bash
# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
#
# scripts/lib-post-upgrade-hooks.sh — box-local steps that run at the end of `rzfz upgrade` (#3577).
# Sourced by cli/upgrade.sh. No top-level `set` (#382): options here would leak into the caller.
#
# Some boxes carry a local configuration that an upgrade's re-render replaces, and that has to be
# put back after every upgrade. A reminder in a runbook is not enough: when it is skipped, nothing
# turns red. So the upgrade runs the box's own hooks, and a failed hook ends the upgrade as
# INCOMPLETE instead of a quiet success.
#
# Where: RAZZFAZZ_POST_UPGRADE_HOOK_DIR, default /etc/rzfz/post-upgrade.d. Outside the stack
# checkout on purpose:
#   - no package, mirror, `git clean` or rollback of the checkout carries, changes or removes a hook;
#   - creating it needs root, while everything in the checkout is writable by the stack user and
#     parts of it are written by containers (the settings portal mounts .env and certs/
#     read-write); no container mounts /etc/rzfz;
#   - no directory (every box that never created one) = nothing happens, the upgrade is unchanged.
#
# Rules (run-parts style):
#   - the directory and each hook are owned by root (RAZZFAZZ_POST_UPGRADE_HOOK_OWNER_UID) and not
#     writable by group or others; anything else is REFUSED and counts as a failed hook;
#   - a hook is a regular, executable file named [A-Za-z0-9_-]+ (no dot: README, *.bak, *.disabled
#     and editor copies are never run); other entries are listed and skipped;
#   - hooks run one after another in byte order, as the user running the upgrade (a hook that
#     needs root uses `sudo -n` itself), with the stack checkout as working directory and
#     RZFZ_STACK_DIR, RZFZ_UPGRADE_FROM, RZFZ_UPGRADE_TO in the environment;
#   - each is bounded by RAZZFAZZ_POST_UPGRADE_HOOK_TIMEOUT seconds (default 1800);
#   - a non-zero exit, a timeout or a refusal is a failure. Every hook runs even after one failed.

RAZZFAZZ_POST_UPGRADE_HOOK_DIR_DEFAULT=/etc/rzfz/post-upgrade.d
RAZZFAZZ_POST_UPGRADE_HOOKS_FAILED=0
RAZZFAZZ_POST_UPGRADE_HOOKS_RAN=0

_puh_say() {   # <warning|error|info|success|step> <message>
    local level="$1"; shift
    if declare -F "print_${level}" >/dev/null 2>&1; then
        "print_${level}" "$*"
    else
        echo "[post-upgrade hooks] $*"
    fi
}

_puh_journal() {   # <status> <message>
    if declare -F journal_event >/dev/null 2>&1; then
        journal_event "post-upgrade-hook" "$1" "$2" || true
    fi
}

# _puh_trusted <path>: owned by the hook owner and not writable by group or others.
_puh_trusted() {
    local owner mode want="${RAZZFAZZ_POST_UPGRADE_HOOK_OWNER_UID:-0}"
    owner="$(stat -c '%u' -- "$1" 2>/dev/null)" || return 1
    mode="$(stat -c '%a' -- "$1" 2>/dev/null)" || return 1
    [ "$owner" = "$want" ] || return 1
    [ $(( 8#$mode & 8#022 )) -eq 0 ]
}

# razzfazz_post_upgrade_hooks_also_failed <count>: for an upgrade that ends on ANOTHER failure
# first (health gate, Valkey rotation, acceptance probes): its exit message must not hide that the
# hooks failed too. Prints nothing for 0.
razzfazz_post_upgrade_hooks_also_failed() {
    [ "${1:-0}" != 0 ] || return 0
    _puh_say error "Also: ${1} box-local post-upgrade hook(s) failed (see above, ${RAZZFAZZ_POST_UPGRADE_HOOK_DIR:-$RAZZFAZZ_POST_UPGRADE_HOOK_DIR_DEFAULT}); fix them too."
}

# razzfazz_post_upgrade_hooks <run|list> [<stack-dir> <from> <to>]
# run: runs them; returns 1 when any failed or was refused (RAZZFAZZ_POST_UPGRADE_HOOKS_FAILED).
# list: says what a run would do (for --check), runs nothing, returns 0.
razzfazz_post_upgrade_hooks() {
    local mode="${1:-run}" stack="${2:-$PWD}" from="${3:-}" to="${4:-}"
    local dir="${RAZZFAZZ_POST_UPGRADE_HOOK_DIR:-$RAZZFAZZ_POST_UPGRADE_HOOK_DIR_DEFAULT}"
    local timeout_s="${RAZZFAZZ_POST_UPGRADE_HOOK_TIMEOUT:-1800}" f name rc
    RAZZFAZZ_POST_UPGRADE_HOOKS_FAILED=0
    RAZZFAZZ_POST_UPGRADE_HOOKS_RAN=0
    # A dangling symlink is not "no directory": someone set hooks up, and they would silently not
    # run. Same verdict as any other refused directory.
    if [ -L "$dir" ] && [ ! -e "$dir" ]; then
        _puh_say error "Post-upgrade hooks: REFUSED: ${dir} is a symlink to nothing ($(readlink -- "$dir" 2>/dev/null || echo '?')). No hook ran."
        [ "$mode" = list ] && return 0
        RAZZFAZZ_POST_UPGRADE_HOOKS_FAILED=1
        _puh_journal fail "hook directory ${dir} is a dangling symlink"
        return 1
    fi
    [ -e "$dir" ] || return 0
    _puh_say step "Post-upgrade hooks (box-local, ${dir}):"
    if [ ! -d "$dir" ] || [ -L "$dir" ] || ! _puh_trusted "$dir"; then
        _puh_say error "  REFUSED: ${dir} must be a real directory owned by uid ${RAZZFAZZ_POST_UPGRADE_HOOK_OWNER_UID:-0}, not writable by group or others. No hook ran."
        [ "$mode" = list ] && return 0
        RAZZFAZZ_POST_UPGRADE_HOOKS_FAILED=1
        _puh_journal fail "hook directory ${dir} refused (owner/mode)"
        return 1
    fi
    while IFS= read -r f; do
        [ -n "$f" ] || continue
        name="${f##*/}"
        if ! [[ "$name" =~ ^[A-Za-z0-9_-]+$ ]]; then
            _puh_say info "  skipped ${name} (a hook name is letters, digits, - and _ only)"
            continue
        fi
        if [ -L "$f" ] || [ ! -f "$f" ]; then
            _puh_say info "  skipped ${name} (not a regular file)"
            continue
        fi
        if [ ! -x "$f" ]; then
            _puh_say info "  skipped ${name} (not executable)"
            continue
        fi
        if ! _puh_trusted "$f"; then
            _puh_say error "  REFUSED ${name}: a hook must be owned by uid ${RAZZFAZZ_POST_UPGRADE_HOOK_OWNER_UID:-0} and not writable by group or others; not run"
            [ "$mode" = list ] && continue
            RAZZFAZZ_POST_UPGRADE_HOOKS_FAILED=$((RAZZFAZZ_POST_UPGRADE_HOOKS_FAILED + 1))
            _puh_journal fail "hook ${f} refused (owner/mode)"
            continue
        fi
        if [ "$mode" = list ]; then
            _puh_say info "  would run ${name}"
            continue
        fi
        _puh_say info "  running ${name} ..."
        rc=0
        ( cd "$stack" && RZFZ_STACK_DIR="$stack" RZFZ_UPGRADE_FROM="$from" RZFZ_UPGRADE_TO="$to" \
            timeout --kill-after=30 "$timeout_s" "$f" ) </dev/null || rc=$?
        RAZZFAZZ_POST_UPGRADE_HOOKS_RAN=$((RAZZFAZZ_POST_UPGRADE_HOOKS_RAN + 1))
        if [ "$rc" -eq 0 ]; then
            _puh_say success "  ${name}: OK"
            _puh_journal ok "hook ${f} ok"
        else
            [ "$rc" -eq 124 ] && _puh_say error "  ${name}: timed out after ${timeout_s}s"
            _puh_say error "  ${name}: FAILED (exit ${rc})"
            RAZZFAZZ_POST_UPGRADE_HOOKS_FAILED=$((RAZZFAZZ_POST_UPGRADE_HOOKS_FAILED + 1))
            _puh_journal fail "hook ${f} exit ${rc}"
        fi
    done < <(LC_ALL=C find "$dir" -mindepth 1 -maxdepth 1 -print 2>/dev/null | LC_ALL=C sort)
    [ "$RAZZFAZZ_POST_UPGRADE_HOOKS_FAILED" -eq 0 ]
}
