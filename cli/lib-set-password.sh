# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
# shellcheck shell=bash
# ==============================================================================
# cli/lib-set-password.sh — shared "set a local-auth password for email X" lib
# ==============================================================================
# #54 (True-SSO epic #33). The ONE implementation of "set the password for a
# given account in a given local-auth backend", reused by BOTH:
#
#   * cli/set-admin-password.sh  (operator CLI — admin accounts)
#   * core/start-portal/password_broker.py  (self-service + admin reset, via
#     `rzfz set-password`, invoked through docker-socket-proxy)
#
# DESIGN — security-sensitive, read this before editing:
#   * The plaintext password is ALWAYS read from STDIN, never from argv. argv is
#     world-readable via /proc/<pid>/cmdline and lands in `ps`, shell history,
#     and audit logs. STDIN does not.
#   * The TARGET is an email address (resolved per-backend), NOT a hardcoded
#     admin user — so the same code path serves any user.
#   * No plaintext is ever echoed, logged, or interpolated into a shell string.
#     It is piped into the relevant container's own hashing routine (Dify
#     pbkdf2 / Cognee user-manager / Authentik set_password API) via an env var
#     or stdin inside `docker exec`, never as a command argument.
#   * SQL is parameterized: the Dify lookup uses psql `-v em=... :'em'` so a
#     hostile email cannot break out of the WHERE clause. The pbkdf2 hash is
#     base64 (safe charset) and computed inside the dify container.
#
# Sourceable, not executable. Idempotent re-source. Requires lib.sh already
# sourced by the caller (for read_env_value / check_container / print_*).
# ==============================================================================

# Sourceable guard — `return` only succeeds inside a sourced file.
(return 0 2>/dev/null) || {
    echo "cli/lib-set-password.sh must be sourced, not executed" >&2
    exit 1
}
[[ -n "${_RZFZ_LIB_SET_PASSWORD_LOADED:-}" ]] && return 0
readonly _RZFZ_LIB_SET_PASSWORD_LOADED=1

# The .env file the helper reads targeted keys from. Callers may override
# RZFZ_SET_PW_ENV_FILE before sourcing; defaults to the repo-root .env (one
# level up from cli/). Inside the broker container the stack .env is mounted at
# /stack/.env.
: "${RZFZ_SET_PW_ENV_FILE:=}"

_setpw_env_file() {
    if [[ -n "${RZFZ_SET_PW_ENV_FILE:-}" ]]; then
        printf '%s\n' "$RZFZ_SET_PW_ENV_FILE"; return 0
    fi
    # Resolve repo-root .env relative to this lib (cli/ -> repo root).
    local here; here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    if [[ -f "$here/.env" ]]; then printf '%s\n' "$here/.env"; return 0; fi
    # In-container fallback.
    if [[ -f /stack/.env ]]; then printf '%s\n' /stack/.env; return 0; fi
    printf '%s\n' "$here/.env"
}

# _setpw_value KEY [default]: resolve a config value, preferring the live
# ENVIRONMENT (the start portal names the keys it needs in its compose `environment:`) and
# falling back to a targeted .env file read (NEVER source). The env-first order
# matters on hardened installs where .env is mode 0600 and the container's
# non-root appuser cannot read the mounted /stack/.env — there the env var is
# the only available source (cf. core/start-portal/app.py _read_compose_profiles
# documenting the same 0600 case).
_setpw_value() {
    local key=$1 default=${2:-}
    local v="${!key:-}"
    if [[ -z "$v" ]]; then
        local f; f="$(_setpw_env_file)"; v="$(read_env_value "$f" "$key")"
    fi
    printf '%s\n' "${v:-$default}"
}

# #3661: the Authentik base URL for the caller's network position.
#   1. RZFZ_AUTHENTIK_BASE, when set, always wins.
#   2. Inside the stack network (the start portal's container) `authentik-server`
#      resolves: talk to it directly, as before.
#   3. On the box itself that Docker-DNS name does not resolve: go through Caddy at
#      https://<AUTHENTIK_DOMAIN> (the same route scripts/rotate-bootstrap-password.sh
#      takes; authentik_cacert_args adds the internal CA). An AUTHENTIK_DOMAIN that
#      still holds the unexpanded .env.example template (auth.${MAIN_DOMAIN}) falls
#      back to auth.<MAIN_DOMAIN>.
_setpw_authentik_base() {
    if [[ -n "${RZFZ_AUTHENTIK_BASE:-}" ]]; then
        printf '%s\n' "$RZFZ_AUTHENTIK_BASE"; return 0
    fi
    if getent hosts authentik-server >/dev/null 2>&1; then
        printf '%s\n' "http://authentik-server:9000"; return 0
    fi
    local d m
    d="$(_setpw_value AUTHENTIK_DOMAIN)"
    case "$d" in *'$'*) d="" ;; esac
    if [[ -z "$d" ]]; then
        m="$(_setpw_value MAIN_DOMAIN)"
        [[ -n "$m" ]] && d="auth.${m}"
    fi
    if [[ -n "$d" ]]; then printf 'https://%s\n' "$d"; else printf '%s\n' "http://authentik-server:9000"; fi
}

# #3292: the Dify accounts table is written as Dify's own role (it owns the
# table), never as the cluster superuser; the start portal holds no superuser.
_setpw_dify_db_user() { _setpw_value DIFY_DB_USER dify_user; }

# ──────────────────────────────────────────────────────────────────────────────
# Per-backend apply functions. Each:
#   * takes the target email as $1
#   * reads the plaintext password from STDIN
#   * returns 0 on success, 1 on failure, 2 = container not running (skip)
# Never logs/echoes the password.
# ──────────────────────────────────────────────────────────────────────────────

# Authentik: set a user's password via the REST API (set_password). Reuses the
# exact pattern from scripts/rotate-bootstrap-password.sh but generalised to an
# arbitrary email (resolve pk by email, not username). The token is read from
# .env; for a federated user this CREATES a usable local Authentik password
# (Authentik permits a federated identity to also hold one).
#
# #3696: after the password was accepted, every Authentik sign-in of the user
# is ended (set_password ends none, and single sign-on would let each signed-in
# browser back in). RZFZ_SETPW_KEEP_SESSIONS=1 keeps them. Returns 3 when the
# password changed but the sign-ins could not all be ended.
_setpw_apply_authentik() {
    local email=$1 pw; IFS= read -r pw || true
    command -v curl >/dev/null 2>&1 || { print_error "authentik: curl missing"; return 1; }
    command -v python3 >/dev/null 2>&1 || { print_error "authentik: python3 missing"; return 1; }
    local token base
    token="$(_setpw_value AUTHENTIK_BOOTSTRAP_TOKEN)"
    [[ -n "$token" ]] || { print_error "authentik: AUTHENTIK_BOOTSTRAP_TOKEN empty"; return 1; }
    # In-stack containers reach Authentik directly; host callers through Caddy (#3661).
    base="$(_setpw_authentik_base)"

    # Never `-k`/`--insecure`: these two calls carry the admin bootstrap token
    # and (below) the new plaintext password (#857).
    authentik_cacert_args

    local pk_json pk
    pk_json=$(curl -s --max-time 30 "${RZFZ_AUTHENTIK_CACERT_ARGS[@]}" \
        -K <(printf 'header = "Authorization: Bearer %s"\n' "${token}") -H "Accept: application/json" \
        "${base}/api/v3/core/users/?email=$(python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1]))' "$email")" || true)
    [[ -n "$pk_json" ]] || { print_error "authentik: API unreachable at ${base} (set RZFZ_AUTHENTIK_BASE to reach Authentik another way)"; return 1; }
    local username
    { read -r pk; read -r username; } < <(printf '%s' "$pk_json" \
        | python3 -c 'import sys,json; d=json.load(sys.stdin); r=d.get("results",[]); print(r[0]["pk"] if r else ""); print(r[0].get("username","") if r else "")' 2>/dev/null || true)
    [[ -n "$pk" ]] || { print_error "authentik: no user with email ${email}"; return 1; }

    # JSON-encode the password (handles quotes/specials) via python; the
    # plaintext is fed on stdin, never as an argv element.
    local body code
    body=$(printf '%s' "$pw" | python3 -c 'import sys,json; sys.stdout.write(json.dumps({"password": sys.stdin.read()}))')
    code=$(printf '%s' "$body" | curl -s --max-time 30 "${RZFZ_AUTHENTIK_CACERT_ARGS[@]}" -o /dev/null -w '%{http_code}' \
        -X POST -K <(printf 'header = "Authorization: Bearer %s"\n' "${token}") -H "Content-Type: application/json" \
        --data-binary @- "${base}/api/v3/core/users/${pk}/set_password/" || true)
    [[ "$code" == "204" || "$code" == "200" ]] || { print_error "authentik: set_password HTTP ${code}"; return 1; }

    [[ "${RZFZ_SETPW_KEEP_SESSIONS:-0}" == "1" ]] && return 0
    local n rc=0
    n="$(authentik_end_user_sessions "$base" "$token" "$pk" "$username")" || rc=$?
    if [[ "$rc" -ne 0 ]]; then
        print_warning "authentik: password changed, but the sign-ins of ${email} were NOT ended (${n} ended before an API error)."
        return 3
    fi
    return 0
}

# Dify: pbkdf2-sha256 (10k) into the `accounts` table. The hash + salt are
# computed inside the dify-api container; the UPDATE targets the row by email
# using a PARAMETERIZED psql variable (:'em') so the email can't inject SQL.
_setpw_apply_dify() {
    local email=$1 pw; IFS= read -r pw || true
    check_container dify-api || return 2
    local db pg
    db="$(_setpw_value DIFY_DB dify_db)"
    pg="$(_setpw_dify_db_user)"
    # Compute hash+salt inside dify-api; pw fed via env (DPW), not argv.
    local h s
    { read -r h; read -r s; } < <(DPW="$pw" docker exec -e DPW dify-api python3 -c "
import base64, hashlib, binascii, os
salt = os.urandom(16)
dk = hashlib.pbkdf2_hmac('sha256', os.environ['DPW'].encode('utf-8'), salt, 10000)
print(base64.b64encode(binascii.hexlify(dk)).decode())
print(base64.b64encode(salt).decode())
" 2>/dev/null)
    [[ -n "$h" && -n "$s" ]] || { print_error "dify: hash computation failed"; return 1; }
    # Parameterized UPDATE: -v binds the values; :'name' emits a safely-quoted
    # SQL literal so the (Authentik-sourced) email can't break out of / inject
    # into the WHERE clause. h/s are base64 (safe charset) but bound too for
    # consistency. CRITICAL: psql's :'var' substitution only works when the SQL
    # is read from a FILE or STDIN — NOT with -c (which is a literal string).
    # So the statement is fed on stdin (here-string) and docker exec needs -i.
    # (Same constraint provision-sso-users.sh documents for its :'em' lookups.)
    docker exec -i postgres psql -v ON_ERROR_STOP=1 -U "$pg" -d "$db" \
        -v em="$email" -v ph="$h" -v ps="$s" \
        <<< "UPDATE accounts SET password = :'ph', password_salt = :'ps' WHERE email = :'em';" \
        >/dev/null 2>&1 || { print_error "dify: UPDATE failed"; return 1; }
    return 0
}

# Cognee: set the password through fastapi-users' OWN user-manager (.update),
# NEVER hand-hash. Storage-agnostic; the target user is resolved by email.
# Password fed via env (CGPW), not argv. (Mirrors apply_cognee in
# set-admin-password.sh, but parameterised on email.)
_setpw_apply_cognee() {
    local email=$1 pw; IFS= read -r pw || true
    check_container cognee || return 2
    local pyscript
    pyscript="$(cat <<'PY'
import asyncio, os
from cognee.infrastructure.databases.relational import get_relational_engine
from cognee.modules.users.get_user_manager import get_user_manager_context
from cognee.modules.users.get_user_db import get_user_db_context
from cognee.modules.users.models.User import UserUpdate

async def main():
    email = os.environ["CGEMAIL"]
    engine = get_relational_engine()
    async with engine.get_async_session() as session:
        async with get_user_db_context(session) as user_db:
            async with get_user_manager_context(user_db) as user_manager:
                user = await user_db.get_by_email(email)
                if user is None:
                    raise SystemExit(3)
                await user_manager.update(UserUpdate(password=os.environ["CGPW"]), user)

asyncio.run(main())
PY
)"
    # #2595: `-e NAME` without a value takes it from this call's environment,
    # so the password is never in the docker client's argv.
    CGPW="$pw" CGEMAIL="$email" docker exec -e CGPW -e CGEMAIL cognee python3 -c "$pyscript" >/dev/null 2>&1 \
        || { print_error "cognee: user-manager update failed (user missing? rc above)"; return 1; }
    return 0
}

# Gitea: set a user's password through the admin API (#2746). Gitea's admin CLI
# takes a password ONLY as `--password <value>`, and that argv is readable by
# every user of the host (the container's processes are host processes). So:
# mint a short-lived admin token (the CLI call carries no password), PATCH the
# user with the JSON body on curl's STDIN and the token in a curl config on a
# file descriptor, then drop the token whatever the PATCH said.
#
#   rzfz_gitea_set_password_api <base_url> <user> <gitea_db> <pg_user>   # password on STDIN
#
# Returns 0 when Gitea accepted the password, 1 otherwise. Shared by
# cli/set-admin-password.sh and `rzfz post-install`.
rzfz_gitea_set_password_api() {
    local base=$1 user=$2 gdb=${3:-gitea_db} pg=${4:-docker} pw
    pw="$(cat)"
    command -v curl >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1 || return 1
    local name="rzfz-set-admin-password-$$" tok code
    tok="$(docker exec -u root gitea su-exec git gitea admin user generate-access-token \
        --username "$user" --token-name "$name" --raw --scopes write:admin 2>/dev/null | tr -d '[:space:]')"
    [ -n "$tok" ] || return 1
    code="$(printf '%s' "$pw" \
        | RZFZ_GU="$user" python3 -c 'import json, os, sys
print(json.dumps({"login_name": os.environ["RZFZ_GU"], "source_id": 0, "password": sys.stdin.read(), "must_change_password": False}))' \
        | curl -s --max-time 30 -o /dev/null -w '%{http_code}' -X PATCH \
            -K <(printf 'header = "Authorization: token %s"\n' "$tok") \
            -H "Content-Type: application/json" --data-binary @- \
            "${base}/api/v1/admin/users/${user}" 2>/dev/null || true)"
    # the token is single-use: remove it whatever the PATCH said
    docker exec -i postgres psql -U "$pg" -d "$gdb" -v n="$name" \
        <<< "DELETE FROM access_token WHERE name = :'n';" >/dev/null 2>&1 || true
    [ "$code" = 200 ] || [ "$code" = 204 ]
}

# ──────────────────────────────────────────────────────────────────────────────
# Public entry point.
#
#   rzfz_set_password_for_app <app> <email>     # password on STDIN
#
# <app> ∈ { authentik, dify, cognee }. Returns the apply function's rc
# (0 ok / 1 fail / 2 container-not-running).
# ──────────────────────────────────────────────────────────────────────────────
rzfz_set_password_for_app() {
    local app=$1 email=$2
    [[ -n "$app" && -n "$email" ]] || { print_error "set-password: app + email required"; return 1; }
    case "$app" in
        authentik) _setpw_apply_authentik "$email" ;;
        dify)      _setpw_apply_dify      "$email" ;;
        cognee)    _setpw_apply_cognee    "$email" ;;
        *) print_error "set-password: unknown app '$app' (authentik|dify|cognee)"; return 1 ;;
    esac
}
