# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
"""Settings blueprint — Domain/TLS, Auth, SMTP, Chat (Open WebUI), GPUStack, Secrets, Personal Agents configuration pages."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request

import requests as http_requests
from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, session, url_for

from app.services import gpustack_client, mcp_provider_apps, model_sideload
from app.services.compose_allowlist import compose_argv, compose_env
from app.services.config_manager import normalize_domain_list
from app.services.model_sideload import SideloadError

settings_bp = Blueprint('settings', __name__, url_prefix='/settings')

CERTS_DIR = '/stack/certs'

#: The compose SERVICE (and container) name of Open WebUI, modules/chat/compose.yml.
OWUI_SERVICE = 'openwebui'
#: Open WebUI's compose profile — a disabled module is never started by a save (#176).
CHAT_PROFILE = 'chat'
# #3044: Vaultwarden's mail host, wired to the internal relay by the SMTP page.
VAULTWARDEN_PROFILE = 'vaultwarden'
VAULTWARDEN_SERVICE = 'vaultwarden'
VAULTWARDEN_SMTP_KEY = 'VAULTWARDEN_SMTP_HOST'


def _certs_dir():
    """Resolve the TLS certs directory. Honors a patched module-level
    CERTS_DIR (tests) but otherwise derives from STACK_ROOT so it tracks
    the live mount (../certs:/stack/certs)."""
    if CERTS_DIR != '/stack/certs':
        return CERTS_DIR
    return os.path.join(current_app.config.get('STACK_ROOT', '/stack'), 'certs')


# ---------------------------------------------------------------------------
# Domain & TLS
# ---------------------------------------------------------------------------

@settings_bp.route('/domain')
def domain():
    cfg = current_app.config_manager.get_domain_tls_config()
    cfg['cert_status'] = _get_cert_status()
    return render_template('settings/domain.html', config=cfg)


@settings_bp.route('/domain', methods=['POST'])
def domain_save():
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
    changes = []

    new_domain = request.form.get('domain', '').strip()
    old_domain = current_app.config_manager.get_domain_tls_config().get('domain', '')
    domain_changed = bool(new_domain) and new_domain != old_domain
    if new_domain:
        current_app.config_manager.update_domain(new_domain)
        changes.append(f'domain={new_domain}')

    data = {
        'tls_mode': request.form.get('tls_mode', 'letsencrypt'),
        'letsencrypt_email': request.form.get('letsencrypt_email', ''),
    }
    current_app.config_manager.update_domain_tls(data)
    changes.append(f'tls={data["tls_mode"]}')

    if data['tls_mode'] == 'certificate':
        cert_file = request.files.get('cert_file')
        key_file = request.files.get('key_file')
        if cert_file and cert_file.filename and key_file and key_file.filename:
            # #22: PEM sanity-check + restrictive perms, ported from the
            # retired razzfazz-setup /api/upload-certificate handler. The
            # private key must never be world-readable.
            cert_bytes = cert_file.read()
            key_bytes = key_file.read()
            try:
                cert_text = cert_bytes.decode('utf-8')
                key_text = key_bytes.decode('utf-8')
            except UnicodeDecodeError:
                flash('Certificate or key file is not a valid text/PEM file.', 'error')
                return redirect(url_for('settings.domain'))
            if '-----BEGIN CERTIFICATE-----' not in cert_text:
                flash('Certificate file is not a valid PEM certificate.', 'error')
                return redirect(url_for('settings.domain'))
            if '-----BEGIN' not in key_text or 'PRIVATE KEY' not in key_text:
                flash('Key file is not a valid PEM private key.', 'error')
                return redirect(url_for('settings.domain'))
            certs_dir = _certs_dir()
            os.makedirs(certs_dir, exist_ok=True)
            cert_path = os.path.join(certs_dir, 'cert.pem')
            key_path = os.path.join(certs_dir, 'key.pem')
            with open(cert_path, 'wb') as f:
                f.write(cert_bytes)
            os.chmod(cert_path, 0o644)
            with open(key_path, 'wb') as f:
                f.write(key_bytes)
            os.chmod(key_path, 0o600)
            changes.append('cert_uploaded')

    risk = 'danger' if new_domain else 'caution'
    current_app.audit_logger.log(
        'config.change', user=user, source_ip=source_ip,
        category='settings', action='update', target='domain_tls',
        detail=f'Updated domain/TLS: {", ".join(changes)}',
        risk=risk, outcome='success',
    )

    # Apply. A real domain CHANGE needs the full re-domain apply (ga.15):
    # OpenWebUI DB reconcile + Authentik blueprint re-template + cache clear +
    # recreate every running domain-baking service. A TLS-only change just
    # restarts Caddy.
    if domain_changed:
        action_id, err = current_app.apply_manager.apply_domain_change(
            old_domain, new_domain, user, source_ip, risk=risk)
        ok_msg = ('Domain changed. Reconciling OpenWebUI, re-templating Authentik, '
                  'and recreating services...')
    else:
        action_id, err = current_app.apply_manager.apply_service_restart(
            ['caddy'], f'Updated {", ".join(changes)}', user, source_ip, risk=risk)
        ok_msg = 'Domain & TLS settings saved. Caddy restarting...'
    if err:
        flash(f'Settings saved but apply failed: {err}', 'error')
    else:
        flash(ok_msg, 'success')
    return redirect(url_for('settings.domain'))


def _get_cert_status():
    cert_path = os.path.join(_certs_dir(), 'cert.pem')
    if not os.path.exists(cert_path):
        return None
    try:
        result = subprocess.run(
            ['openssl', 'x509', '-in', cert_path, '-noout',
             '-subject', '-issuer', '-enddate', '-dates'],
            capture_output=True, text=True, timeout=5,
        )
        info = {}
        for line in result.stdout.strip().splitlines():
            if line.startswith('issuer='):
                info['issuer'] = line.split('=', 1)[1].strip()
            elif line.startswith('notAfter='):
                info['expiry'] = line.split('=', 1)[1].strip()
        try:
            from datetime import datetime
            expiry_dt = datetime.strptime(info.get('expiry', ''), '%b %d %H:%M:%S %Y %Z')
            info['days_remaining'] = (expiry_dt - datetime.utcnow()).days
        except Exception:
            info['days_remaining'] = None
        return info
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

@settings_bp.route('/auth')
def auth():
    cfg = current_app.config_manager.get_auth_config()
    # The save redirects here with the id of the background apply; the page
    # polls its status and only then says whether it worked (#2794).
    apply_id = request.args.get('apply', '')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', apply_id):
        apply_id = ''
    return render_template('settings/auth.html', config=cfg, apply_id=apply_id)


# #2794: the inputs of the SSO source blueprints (mirrors init-authentik.sh's
# sso_state_hash). A change in any of them needs authentik-init to run.
SSO_SOURCE_KEYS = ('ENABLE_GOOGLE_OAUTH', 'GOOGLE_CLIENT_ID', 'GOOGLE_CLIENT_SECRET', 'GOOGLE_OAUTH_DOMAIN',
                   'ENABLE_ENTRA_OAUTH', 'ENTRA_TENANT_ID', 'ENTRA_CLIENT_ID',
                   'ENTRA_CLIENT_SECRET', 'ENTRA_OAUTH_DOMAIN')


@settings_bp.route('/auth', methods=['POST'])
def auth_save():
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)

    data = {}
    for key in ('ENABLE_GOOGLE_OAUTH', 'GOOGLE_CLIENT_ID', 'GOOGLE_CLIENT_SECRET', 'GOOGLE_OAUTH_DOMAIN',
                'ENABLE_ENTRA_OAUTH', 'ENTRA_CLIENT_ID', 'ENTRA_CLIENT_SECRET',
                'ENTRA_TENANT_ID', 'ENTRA_OAUTH_DOMAIN',
                'ENABLE_OPENWEBUI_OIDC', 'OPENWEBUI_OIDC_CLIENT_ID', 'OPENWEBUI_OIDC_CLIENT_SECRET',
                'ENABLE_GITEA_AUTHENTIK_OIDC', 'GITEA_OIDC_CLIENT_ID', 'GITEA_OIDC_CLIENT_SECRET'):
        val = request.form.get(key, '')
        if key.startswith('ENABLE_'):
            data[key] = 'true' if val in ('true', 'on', '1') else 'false'
        elif val.strip():  # Only update non-empty values (preserve existing secrets)
            data[key] = val.strip()
    if 'GOOGLE_OAUTH_DOMAIN' in data:
        try:
            data['GOOGLE_OAUTH_DOMAIN'] = normalize_domain_list(data['GOOGLE_OAUTH_DOMAIN'])
        except ValueError as exc:
            flash(f'Google domain not saved: {exc}', 'error')
            return redirect(url_for('settings.auth'))

    env_before = current_app.config_manager.read_env()
    result = current_app.config_manager.update_auth(data)
    env_after = current_app.config_manager.read_env()
    # #2794: the Google/Entra source blueprints are delivered by authentik-init,
    # not by an Authentik restart. Re-run it whenever an SSO input changed.
    def _sso_val(env, key):
        val = env.get(key, '')
        return 'false' if key.startswith('ENABLE_') and not val else val  # unset == false
    sso_changed = any(_sso_val(env_before, k) != _sso_val(env_after, k) for k in SSO_SOURCE_KEYS)

    current_app.audit_logger.log(
        'config.change', user=user, source_ip=source_ip,
        category='settings', action='update', target='auth',
        detail=('Updated authentication settings; derived: '
                + (', '.join(result['derived_changed']) or 'none')),
        risk='caution', outcome='success',
    )

    # Restart Authentik + affected services; Open WebUI reads the derived
    # OWUI_* keys from its environment, so a recreate is what applies them (#2535).
    services = ['authentik-server', 'authentik-worker']
    chat_on = CHAT_PROFILE in current_app.profile_manager.get_enabled_profiles()
    # Recreate Open WebUI only when a value it reads changed: a recreate drops
    # every session, so an unrelated Entra/Gitea edit must not trigger it.
    owui_restart = chat_on and bool(result['owui_changed'])
    if owui_restart:
        services.append(OWUI_SERVICE)
    action_id, err = current_app.apply_manager.apply_service_restart(
        services, 'Updated authentication settings', user, source_ip, risk='caution',
        followup=['authentik-init'] if sso_changed else None)
    if err:
        flash(f'Saved, but the restart failed: {err}. It applies on the next recreate.', 'error')
    else:
        # Not "success": the apply runs in the background and can still fail
        # (a bad tenant does). The auth page polls it and reports the outcome (#2794).
        flash('Saved \u2014 applying\u2026', 'info')
        return redirect(url_for('settings.auth', apply=action_id))
    return redirect(url_for('settings.auth'))


# ---------------------------------------------------------------------------
# SMTP
# ---------------------------------------------------------------------------

@settings_bp.route('/smtp')
def smtp():
    cfg = current_app.config_manager.get_smtp_config()
    return render_template('settings/smtp.html', config=cfg)


@settings_bp.route('/smtp', methods=['POST'])
def smtp_save():
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)

    data = {
        'mode': request.form.get('mode', 'relay'),
        'from': request.form.get('from', ''),
        'relay_host': request.form.get('relay_host', ''),
        'relay_port': request.form.get('relay_port', '587'),
        'relay_username': request.form.get('relay_username', ''),
        'relay_password': request.form.get('relay_password', ''),
    }
    vw_before = current_app.config_manager.read_env().get(VAULTWARDEN_SMTP_KEY, '')
    current_app.config_manager.update_smtp(data)
    # #3044: Vaultwarden mails only when SMTP_HOST is set, and with mail on it
    # refuses to set a first master password when the mail cannot be sent.
    # Point it at the internal relay exactly when mail can leave the box, and
    # clear it when mail is off, so the vault never waits on a dead host.
    vw_after = current_app.config_manager.sync_vaultwarden_smtp()
    vw_recreate = (vw_after != vw_before
                   and VAULTWARDEN_PROFILE in current_app.profile_manager.get_enabled_profiles())

    current_app.audit_logger.log(
        'config.change', user=user, source_ip=source_ip,
        category='settings', action='update', target='smtp',
        detail=(f'Updated SMTP settings (mode: {data["mode"]}); '
                f'Vaultwarden mail: {"on" if vw_after else "off"}'),
        risk='safe', outcome='success',
    )

    # Restart the SMTP relay; recreate Vaultwarden only when its mail host
    # changed (a recreate drops its sessions, so an unrelated edit must not).
    services = ['smtp-relay']
    if vw_recreate:
        services.append(VAULTWARDEN_SERVICE)
    action_id, err = current_app.apply_manager.apply_service_restart(
        services, f'Updated SMTP ({data["mode"]})', user, source_ip, risk='safe')
    if err:
        flash(f'SMTP settings saved, but the restart failed: {err}. It applies on the next recreate.', 'error')
    elif vw_recreate:
        flash('SMTP settings saved. SMTP relay and Vaultwarden restarting...', 'success')
    else:
        flash('SMTP settings saved. SMTP relay restarting...', 'success')
    return redirect(url_for('settings.smtp'))


@settings_bp.route('/smtp/test', methods=['POST'])
def smtp_test():
    # #1312 review: the audit entry sat INSIDE the `try`, after the subprocess.
    # A timeout, a missing `smtp-relay` container or any other raise left the
    # trail empty — the exact case the comment below promises to make
    # distinguishable from "never attempted". `to_addr` and the identity are
    # read out here so the failure path can name them, and the entry is written
    # in `finally`-style from a single place at the end.
    to_addr = request.form.get('to', 'admin@localhost')
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)

    def _audit(outcome: str, detail: str) -> None:
        current_app.audit_logger.log(
            'settings.smtp_test', user=user, source_ip=source_ip,
            category='settings', action='smtp_test', target=to_addr,
            detail=detail, risk='caution', outcome=outcome,
        )

    try:
        if not re.match(r'^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$', to_addr):
            # A rejected recipient is not a non-event: it is somebody trying to
            # make this box mail an address it refused.
            _audit('failure', f'Refused an SMTP test to an invalid address: {to_addr[:120]!r}')
            return jsonify({'success': False, 'message': 'Invalid email address.'}), 400
        result = subprocess.run(
            ['docker', 'exec', 'smtp-relay', 'sendmail', '-v', to_addr],
            input=f'Subject: razzfazz.ai SMTP Test\n\nThis is a test email from razzfazz.ai Configuration.\n',
            capture_output=True, text=True, timeout=15,
            cwd=current_app.config['STACK_ROOT'],
            env=compose_env(current_app.config['STACK_ROOT']),
        )
        # #1312 (BS-SECCOMP-BUG-03): this route makes the box SEND MAIL to an
        # address the caller chooses. It changes no configuration, but it uses
        # the stack's relay against an arbitrary recipient — an action an
        # operator must be able to account for afterwards. The outcome is part
        # of the entry, so a failed relay is distinguishable from no attempt.
        ok = result.returncode == 0
        _audit('success' if ok else 'failure',
               f'Sent an SMTP test message to {to_addr}' if ok else
               f'SMTP test to {to_addr} was refused by the relay '
               f'(rc {result.returncode})')
        if ok:
            return jsonify({'success': True, 'message': 'Test email sent.'})
        return jsonify({'success': False, 'message': 'SMTP delivery failed. Check relay configuration.'})
    except Exception as exc:
        _audit('failure', f'SMTP test to {to_addr} could not run: '
                          f'{type(exc).__name__}: {str(exc)[:160]}')
        return jsonify({'success': False, 'message': 'SMTP test failed. Is the smtp-relay container running?'})


# ---------------------------------------------------------------------------
# GPUStack
# ---------------------------------------------------------------------------

@settings_bp.route('/gpustack')
def gpustack():
    cfg = current_app.config_manager.get_gpustack_config()
    return render_template('settings/gpustack.html', config=cfg)


@settings_bp.route('/gpustack/api-key', methods=['GET'])
def gpustack_api_key():
    """CFG-28 — hand out the full GPUStack API key ON DEMAND, never in the page.

    The copy-to-clipboard button used to carry `data-api-key="{{
    config.api_key_full }}"`, so the complete key was pre-loaded into the DOM
    on EVERY render of this page — visible to any injected script and to any
    screenshot or screen-share of the settings page, whether or not the
    operator ever clicked copy. The sibling Mac-LLM panel already gets this
    right (it only ever ships the masked form). Same auth as the page itself:
    the app-wide `register_auth_middleware` admin gate plus the #377 source-IP
    anchor; and the fetch is a plain read, so nothing changes state.

    Audited, because a key disclosure is worth a trail even when authorised.
    """
    key = current_app.config_manager.get_gpustack_config().get('api_key_full', '')
    current_app.audit_logger.log(
        'config.read', user=session.get('admin_username', 'admin'),
        source_ip=request.headers.get('X-Forwarded-For', request.remote_addr),
        category='settings', action='reveal', target='gpustack_api_key',
        detail='Revealed the GPUStack API key for clipboard copy',
        risk='caution', outcome='success',
    )
    return jsonify({'ok': bool(key), 'api_key': key})


@settings_bp.route('/gpustack', methods=['POST'])
def gpustack_save():
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)

    # #1450 (C10b / D7): the mode question is gone. GPUStack is an optional
    # BACKEND behind the LLM Manager from 2026.09 on (#1442); a master/worker
    # choice here would compete with the manager's own worker enrolment. The
    # form no longer offers it, and this handler no longer accepts it — a
    # posted `mode` from a stale page or a script is ignored rather than
    # silently rewriting GPUSTACK_MODE/GPUSTACK_BIND behind the operator.
    data = {
        'api_key': request.form.get('api_key', ''),
    }
    written = current_app.config_manager.update_gpustack(data)

    # Re-review, finding 6: an empty "Save & Apply" wrote nothing and still
    # logged "Updated the GPUStack backend API key" and restarted `gpustack`
    # plus `model-sync`. An audit line for a change that did not happen is a
    # false record, and bouncing the LLM backend because someone pressed a
    # button on an unchanged form is a small outage for nothing. The return
    # value already says what was written — use it.
    if not written:
        flash('Nothing to save — the API key field was empty.', 'info')
        return redirect(url_for('settings.gpustack'))

    current_app.audit_logger.log(
        'config.change', user=user, source_ip=source_ip,
        category='settings', action='update', target='gpustack',
        detail='Updated the GPUStack backend API key',
        risk='caution', outcome='success',
    )

    # Restart GPUStack + model-sync
    action_id, err = current_app.apply_manager.apply_service_restart(
        ['gpustack', 'model-sync'],
        'Updated the GPUStack backend API key', user, source_ip, risk='caution')
    flash('GPUStack settings saved. GPUStack restarting...', 'success')
    return redirect(url_for('settings.gpustack'))


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------

@settings_bp.route('/secrets')
def secrets_page():
    status = current_app.config_manager.get_secrets_status()
    needs_regen = sum(1 for s in status.values() if s['needs_regeneration'])
    return render_template('settings/secrets.html', secrets=status, needs_regen=needs_regen)


@settings_bp.route('/secrets/regenerate', methods=['POST'])
def secrets_regenerate():
    scope = request.form.get('scope', 'application')
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
    risk = 'danger' if scope == 'database' else 'caution'

    def _audit(outcome, detail, action=None):
        current_app.audit_logger.log(
            'secret.regenerate', user=user, source_ip=source_ip,
            category='secrets', action=action or f'regenerate_{scope}',
            target=scope, detail=detail, risk=risk, outcome=outcome,
        )

    password = request.form.get('password', '')
    if password != current_app.config.get('ADMIN_PASSWORD', ''):
        # #1312 re-review, finding 2: this is a second password prompt, and it
        # guards the regeneration of the DATABASE secrets. Unlike the login in
        # auth.py it has neither log_auth() nor a rate limiter, so a guessing
        # run against ADMIN_PASSWORD through this route was a non-event in the
        # trail while every successful regeneration next to it was recorded.
        _audit('failure',
               f'Refused a {scope} secret regeneration: wrong admin password')
        flash('Invalid admin password.', 'error')
        return redirect(url_for('settings.secrets_page'))

    # `regenerate_secrets` raises on an unknown scope (S03-BUG-02 guard), and
    # `scope` comes straight off the form. Unhandled, that was a 500 with no
    # entry at all — the one shape of this route's failure that leaves the
    # operator with nothing to read.
    try:
        count = current_app.config_manager.regenerate_secrets(scope)
    except ValueError as exc:
        _audit('failure', f'Refused a secret regeneration: {exc}')
        flash(f'Refused: {exc}', 'error')
        return redirect(url_for('settings.secrets_page'))

    # A run that rotated nothing is not a success. Hardcoding 'success' here is
    # the same defect the review removed from clear_logs, one file over.
    _audit('success' if count else 'failure',
           f'Regenerated {count} {scope} secrets')
    if not count:
        flash(f'Regenerated no {scope} secrets.', 'error')
        return redirect(url_for('settings.secrets_page'))
    flash(f'Regenerated {count} {scope} secrets. Restart the stack to apply.', 'success')
    return redirect(url_for('settings.secrets_page'))


@settings_bp.route('/secrets/regenerate-one', methods=['POST'])
def secrets_regenerate_one():
    """Regenerate a single secret by key name."""
    key_name = request.form.get('key', '')
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)

    def _audit(outcome, detail):
        current_app.audit_logger.log(
            'secret.regenerate', user=user, source_ip=source_ip,
            category='secrets', action='regenerate_single',
            target=key_name or '<empty>', detail=detail,
            risk='caution', outcome=outcome,
        )

    password = request.form.get('password', '')
    if password != current_app.config.get('ADMIN_PASSWORD', ''):
        # #1312 re-review, finding 2 — same reasoning as secrets_regenerate:
        # a wrong password here was invisible.
        _audit('failure', 'Refused a single secret regeneration: wrong admin password')
        return jsonify({'error': 'Invalid admin password'}), 403

    count = current_app.config_manager.regenerate_single_secret(key_name)
    if count == 0:
        _audit('failure', f'Unknown secret: {key_name}')
        return jsonify({'error': f'Unknown secret: {key_name}'}), 400

    _audit('success', f'Regenerated {key_name}')
    return jsonify({'success': True, 'message': f'Regenerated {key_name}'})


# ---------------------------------------------------------------------------
# Personal Agents
# ---------------------------------------------------------------------------

AGENT_MANAGER_BASE = 'http://agent-manager:5000'


def _agent_api_get(path):
    """GET from the Agent Manager admin API. Returns (data, error)."""
    try:
        resp = http_requests.get(f'{AGENT_MANAGER_BASE}{path}', timeout=5,
                                    headers={'X-Authentik-Username': 'config-ui-admin'})
        resp.raise_for_status()
        return resp.json(), None
    except http_requests.ConnectionError:
        return None, 'Agent Manager is not running. Enable the agents profile first.'
    except Exception as exc:
        return None, str(exc)


def _agent_api_put(path, payload):
    """PUT to the Agent Manager admin API. Returns (data, error)."""
    try:
        resp = http_requests.put(
            f'{AGENT_MANAGER_BASE}{path}',
            json=payload, timeout=10,
            headers={'X-Authentik-Username': 'config-ui-admin'},
        )
        resp.raise_for_status()
        return resp.json(), None
    except http_requests.ConnectionError:
        return None, 'Agent Manager is not running.'
    except http_requests.HTTPError as exc:
        # The Agent Manager may return a non-JSON error body (e.g. a Flask HTML
        # 500 page). Decoding that blindly raised JSONDecodeError INSIDE this
        # handler and turned a clean error flash into a Config-UI 500.
        try:
            body = exc.response.json() if exc.response.content else {}
        except ValueError:
            body = {}
        return None, body.get('error', str(exc))
    except Exception as exc:
        return None, str(exc)


@settings_bp.route('/agents')
def agents():
    env_config = current_app.config_manager.get_agents_config()
    agent_types, types_err = _agent_api_get('/admin/api/types')
    quota_tiers, tiers_err = _agent_api_get('/admin/api/tiers')
    # #36 / PR #84 — DB-backed memory governance (global budget + per-user cap +
    # the DYNAMIC per-box host ceiling). Fetched live from the Agent Manager
    # admin API (persists in agent-manager's DB, not .env — live, no inode bug).
    mem_config, mem_err = _agent_api_get('/admin/api/config')
    return render_template('settings/agents.html',
                           config=env_config,
                           agent_types=agent_types,
                           types_err=types_err,
                           quota_tiers=quota_tiers,
                           tiers_err=tiers_err,
                           mem_config=mem_config or {},
                           mem_err=mem_err)


@settings_bp.route('/agents/limits', methods=['POST'])
def agents_limits_save():
    """Save global agent limits to .env."""
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)

    data = {
        'max_instances': request.form.get('max_instances', '20'),
        'idle_timeout_lightweight': request.form.get('idle_timeout_lightweight', '1800'),
        'idle_timeout_heavy': request.form.get('idle_timeout_heavy', '7200'),
        'cleanup_after_days': request.form.get('cleanup_after_days', '30'),
    }
    current_app.config_manager.update_agents_config(data)

    current_app.audit_logger.log(
        'config.change', user=user, source_ip=source_ip,
        category='settings', action='update', target='agents_limits',
        detail=f'Updated agent limits: max={data["max_instances"]}, cleanup={data["cleanup_after_days"]}d',
        risk='caution', outcome='success',
    )

    action_id, err = current_app.apply_manager.apply_service_restart(
        ['agent-manager'], 'Updated agent limits', user, source_ip, risk='caution')
    if err:
        flash(f'Settings saved but restart failed: {err}', 'error')
    else:
        flash('Agent limits saved. Agent Manager restarting...', 'success')
    return redirect(url_for('settings.agents'))


@settings_bp.route('/agents/memory', methods=['POST'])
def agents_memory_save():
    """#36 / PR #84 — save the agents memory budget + per-user cap.

    Persisted via the Agent Manager admin API (DB-backed agent_settings), NOT
    .env: it applies LIVE (the running provisioner reads it on the next launch —
    no agent-manager recreate) and avoids the known Config-UI single-file .env
    inode-rewrite bug. The global budget is CLAMPED server-side to the dynamic
    host ceiling (host RAM minus the core-stack reserve).

    Inputs are in GB from the form (operator-friendly); converted to MB for the
    admin API (which stores MB).
    """
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)

    def _gb_to_mb(field):
        raw = request.form.get(field, '').strip()
        if raw == '':
            return None
        try:
            return int(round(float(raw) * 1024))
        except ValueError:
            return None

    payload = {}
    budget_mb = _gb_to_mb('global_mem_budget_gb')
    per_user_mb = _gb_to_mb('per_user_mem_gb')
    if budget_mb is not None:
        payload['global_mem_budget_mb'] = budget_mb
    if per_user_mb is not None:
        payload['per_user_mem_mb'] = per_user_mb

    if not payload:
        flash('No memory settings to save.', 'error')
        return redirect(url_for('settings.agents'))

    _, err = _agent_api_put('/admin/api/config', payload)
    if err:
        flash(f'Failed to save memory budget: {err}', 'error')
    else:
        current_app.audit_logger.log(
            'config.change', user=user, source_ip=source_ip,
            category='settings', action='update', target='agents_memory_budget',
            detail=f'Updated agents memory governance: {payload}',
            risk='caution', outcome='success',
        )
        flash('Agents memory budget saved (applied live).', 'success')
    return redirect(url_for('settings.agents'))


@settings_bp.route('/agents/types/<type_id>', methods=['POST'])
def agents_type_save(type_id):
    """Update a single agent type via the Agent Manager admin API."""
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)

    payload = {
        'mem_limit': request.form.get('mem_limit', '256m'),
        'idle_timeout': int(request.form.get('idle_timeout', '1800')),
    }
    # The form posts a hidden enabled=false followed by the checkbox's
    # enabled=true, so the LAST value is the checkbox state. `.get()` returns
    # the first (always the hidden "false") and disabled every saved type.
    # No `enabled` field at all: leave it out, the Agent Manager keeps it.
    enabled_values = request.form.getlist('enabled')
    if enabled_values:
        payload['enabled'] = enabled_values[-1] in ('true', 'on', '1')
    _, err = _agent_api_put(f'/admin/api/types/{type_id}', payload)
    if err:
        flash(f'Failed to update agent type: {err}', 'error')
    else:
        current_app.audit_logger.log(
            'config.change', user=user, source_ip=source_ip,
            category='settings', action='update', target=f'agent_type:{type_id}',
            detail=(f'Updated agent type {type_id}: enabled={payload.get("enabled", "unchanged")}, '
                    f'mem={payload["mem_limit"]}'),
            risk='caution', outcome='success',
        )
        flash(f'Agent type "{type_id}" updated.', 'success')
    return redirect(url_for('settings.agents'))


@settings_bp.route('/agents/tiers/<tier_id>', methods=['POST'])
def agents_tier_save(tier_id):
    """Update a quota tier via the Agent Manager admin API."""
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)

    allowed_raw = request.form.get('allowed_types', '')
    allowed_types = [t.strip() for t in allowed_raw.split(',') if t.strip()] if allowed_raw else None

    # #959/W3: max_running — blank means unlimited (NULL), matching the
    # semantics of the agent-manager's own quota_tiers column. Do NOT default
    # a blank/absent field to 0 (0 would mean "always at cap").
    max_running_raw = request.form.get('max_running', '').strip()
    max_running = int(max_running_raw) if max_running_raw != '' else None

    payload = {
        'display_name': request.form.get('display_name', tier_id),
        'max_per_type': int(request.form.get('max_per_type', '1')),
        'max_heavy': int(request.form.get('max_heavy', '0')),
        'max_running': max_running,
        'allowed_types': allowed_types,
        'priority': int(request.form.get('priority', '0')),
    }
    _, err = _agent_api_put(f'/admin/api/tiers/{tier_id}', payload)
    if err:
        flash(f'Failed to update quota tier: {err}', 'error')
    else:
        current_app.audit_logger.log(
            'config.change', user=user, source_ip=source_ip,
            category='settings', action='update', target=f'quota_tier:{tier_id}',
            detail=(f'Updated tier {tier_id}: max_per_type={payload["max_per_type"]}, '
                    f'max_heavy={payload["max_heavy"]}, max_running={payload["max_running"]}'),
            risk='caution', outcome='success',
        )
        flash(f'Quota tier "{payload["display_name"]}" updated.', 'success')
    return redirect(url_for('settings.agents'))


# ---------------------------------------------------------------------------
# MCP Integrations governance (#36 follow-up)
# ---------------------------------------------------------------------------
# Which per-user MCP integrations are AVAILABLE + their min tier
# (regular/power/admin). Persisted DB-backed in mcp-manager (NOT .env — no inode
# bug), reached via mcp-manager's token-gated /internal/governance endpoints.

MCP_MANAGER_BASE = 'http://mcp-manager:5000'


def _mcp_internal_headers():
    tok = os.environ.get('MCP_INTERNAL_TOKEN', '')
    return {'X-MCP-Internal-Token': tok} if tok else {}


def _mcp_api_get(path):
    try:
        resp = http_requests.get(f'{MCP_MANAGER_BASE}{path}', timeout=5,
                                 headers=_mcp_internal_headers())
        resp.raise_for_status()
        return resp.json(), None
    except http_requests.ConnectionError:
        return None, 'MCP Manager is not running. Enable the mcp profile first.'
    except Exception as exc:
        return None, str(exc)


def _mcp_api_put(path, payload):
    try:
        resp = http_requests.put(f'{MCP_MANAGER_BASE}{path}', json=payload,
                                 timeout=10, headers=_mcp_internal_headers())
        resp.raise_for_status()
        return resp.json(), None
    except http_requests.ConnectionError:
        return None, 'MCP Manager is not running.'
    except http_requests.HTTPError as exc:
        # The Agent Manager may return a non-JSON error body (e.g. a Flask HTML
        # 500 page). Decoding that blindly raised JSONDecodeError INSIDE this
        # handler and turned a clean error flash into a Config-UI 500.
        try:
            body = exc.response.json() if exc.response.content else {}
        except ValueError:
            body = {}
        return None, body.get('error', str(exc))
    except Exception as exc:
        return None, str(exc)


def _mcp_api_post(path, payload):
    try:
        resp = http_requests.post(f'{MCP_MANAGER_BASE}{path}', json=payload,
                                  timeout=20, headers=_mcp_internal_headers())
        resp.raise_for_status()
        return resp.json(), None
    except http_requests.ConnectionError:
        return None, 'MCP Manager is not running.'
    except http_requests.HTTPError as exc:
        # The Agent Manager may return a non-JSON error body (e.g. a Flask HTML
        # 500 page). Decoding that blindly raised JSONDecodeError INSIDE this
        # handler and turned a clean error flash into a Config-UI 500.
        try:
            body = exc.response.json() if exc.response.content else {}
        except ValueError:
            body = {}
        return None, body.get('error', str(exc))
    except Exception as exc:
        return None, str(exc)


@settings_bp.route('/mcp-integrations')
def mcp_integrations():
    """Governance page: enable/disable each MCP integration + set its min tier.

    #3430: above it, one row per integration with what this box still needs
    (modules, the provider app, the redirect URI, the help page) — read from
    the stack tree and .env, so it renders with the MCP Manager down too."""
    data, err = _mcp_api_get('/internal/governance')
    env = current_app.config_manager.read_env()
    setup_rows = mcp_provider_apps.rows(current_app.config['STACK_ROOT'], env,
                                        current_app.profile_manager.get_enabled_profiles())
    m365_access = (mcp_provider_apps.m365_access(env)
                   if any(r['id'] == 'm365' for r in setup_rows) else None)
    if m365_access is not None:
        m365_access.update(_m365_runtime(m365_access))
    m365_tools = _m365_tools(env) if m365_access is not None else None
    google_access = (mcp_provider_apps.google_access(env)
                     if any(r['id'] == 'google' and not r.get('unavailable') for r in setup_rows)
                     else None)
    if google_access is not None:
        google_access.update(_google_runtime(env))
    return render_template('settings/mcp_integrations.html',
                           integrations=(data or {}).get('integrations', []),
                           tiers=(data or {}).get('tiers', ['regular', 'power', 'admin']),
                           mcp_err=err, setup_rows=setup_rows, m365_access=m365_access,
                           m365_tools=m365_tools, google_access=google_access)


# ---------------------------------------------------------------------------
# #3467: Google Workspace access. The per-user Google proxy reads the keys;
# it gets them from mcp-manager's environment at launch, and the manager's
# instance roll (about 20 s after it starts, then every 15 min) restarts a
# running proxy whose settings differ. So a save recreates mcp-manager only.

GOOGLE_ACCESS_APPLY = 'Google Workspace access changed'
GOOGLE_ACTION_SESSION_KEY = 'google_access_action'
GOOGLE_ROLL_NOTE = ('Running Google Workspace connections pick this up within about 15 minutes '
                    '(the MCP manager restarts each one whose settings changed).')


def _google_measure(env):
    return mcp_provider_apps.google_running(
        current_app.config['STACK_ROOT'], env,
        current_app.profile_manager.get_enabled_profiles())


def _google_last_action():
    am = current_app.apply_manager
    action_id = session.get(GOOGLE_ACTION_SESSION_KEY)
    action = am.get_action(action_id) if action_id else None
    if action is None:
        mine = [a for a in list(am._actions.values()) if a.description == GOOGLE_ACCESS_APPLY]
        action = max(mine, key=lambda a: a.start_time) if mine else None
    return action


def _google_runtime(env):
    """The running mcp-manager's Google settings against the saved ones."""
    running = _google_measure(env)
    warnings = []
    if running['mismatches']:
        action = _google_last_action()
        if action is not None and not action.done:
            why = 'the restart is still running'
        elif action is not None and not action.success:
            last = next((ln for ln in reversed(action.lines) if ln.strip()), '')
            why = f'recreate failed: {action.error or "unknown error"}' + (f' ({last[:200]})' if last else '')
        else:
            why = 'it was not recreated after the change'
        for m in running['mismatches']:
            warnings.append(f'{m["setting"]} is saved as {m["saved"]}, but the running {m["container"]} '
                            f'still hands out {m["running"]} — {why}.')
    return {'runtime_warnings': warnings, 'runtime_problems': running['problems'],
            'restart_services': mcp_provider_apps.mismatched_services(running)}


@settings_bp.route('/mcp-integrations/google-access', methods=['POST'])
def mcp_google_access_save():
    """#3467: Google Workspace read-write (default) or read-only, sending,
    and send/delete by agents."""
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
    try:
        updates = mcp_provider_apps.google_access_updates(request.form)
    except mcp_provider_apps.ProviderAppError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('settings.mcp_integrations'))
    before_env = current_app.config_manager.read_env()
    after_env = {**before_env, **updates}
    written = sorted(k for k, v in updates.items() if (before_env.get(k) or '') != v)
    was, will = (mcp_provider_apps.google_read_values(before_env),
                 mcp_provider_apps.google_read_values(after_env))
    effective = sorted(k for k in will if will[k] != was[k])
    if not written:
        return mcp_google_access_restart()
    services = (_mcp_readers(effective) if effective
                else mcp_provider_apps.mismatched_services(_google_measure(after_env)))
    refused = _mcp_precheck(services)
    if refused:
        flash(refused, 'error')
        return redirect(url_for('settings.mcp_integrations'))
    current_app.config_manager.update_env_vars(updates)
    after = mcp_provider_apps.google_access(after_env)
    current_app.audit_logger.log(
        'config.change', user=user, source_ip=source_ip,
        category='settings', action='update', target='mcp_google_access',
        detail=('Google Workspace access: ' + ', '.join(f'{k}={updates[k]}' for k in sorted(updates))
                + f' (was {was["GOOGLE_MCP_MODE"]})'),
        risk='danger' if after['mode'] == 'read-write' else 'caution', outcome='success')
    if services:
        msg, cat, action_id = _apply_mcp_app_keys(services, GOOGLE_ACCESS_APPLY, user, source_ip)
        session[GOOGLE_ACTION_SESSION_KEY] = action_id
        if cat == 'success':
            msg += ' ' + GOOGLE_ROLL_NOTE
    else:
        msg, cat = 'Saved; Google Workspace already worked this way, nothing restarted.', 'success'
    flash(msg, cat)
    return redirect(url_for('settings.mcp_integrations'))


@settings_bp.route('/mcp-integrations/google-access/restart', methods=['POST'])
def mcp_google_access_restart():
    """#3467: recreate mcp-manager when the Google settings it holds differ
    from the saved ones — measured here, never taken from the form."""
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
    env = current_app.config_manager.read_env()
    services = mcp_provider_apps.mismatched_services(_google_measure(env))
    if not services:
        flash('The MCP manager already holds the saved Google Workspace settings; nothing restarted.',
              'success')
        return redirect(url_for('settings.mcp_integrations'))
    refused = _mcp_precheck(services)
    if refused:
        flash(refused, 'error')
        return redirect(url_for('settings.mcp_integrations'))
    current_app.audit_logger.log(
        'config.change', user=user, source_ip=source_ip,
        category='settings', action='restart', target='mcp_google_access',
        detail=f'Restart of {", ".join(services)} to apply the saved Google Workspace access',
        risk='caution', outcome='success')
    msg, cat, action_id = _apply_mcp_app_keys(services, GOOGLE_ACCESS_APPLY, user, source_ip)
    session[GOOGLE_ACTION_SESSION_KEY] = action_id
    if cat == 'success':
        msg += ' ' + GOOGLE_ROLL_NOTE
    flash(msg, cat)
    return redirect(url_for('settings.mcp_integrations'))


@settings_bp.route('/mcp-integrations/m365-access', methods=['POST'])
def mcp_m365_access_save():
    """#3430/#3433: Microsoft 365 read-write (default) or read-only, sending,
    send/delete for agents and workflows, and the chat confirmation."""
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
    try:
        updates = mcp_provider_apps.m365_access_updates(request.form)
    except mcp_provider_apps.ProviderAppError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('settings.mcp_integrations'))
    before_env = current_app.config_manager.read_env()
    before = mcp_provider_apps.m365_access(before_env)
    after_env = {**before_env, **updates}
    after = mcp_provider_apps.m365_access(after_env)
    # Written explicitly whenever the stored text differs (an unset key
    # becomes its value); recreated when what the readers take from it
    # changes, else whatever runs differently from the saved state.
    written = sorted(k for k, v in updates.items() if (before_env.get(k) or '') != v)
    was, will = (mcp_provider_apps.m365_read_values(before_env),
                 mcp_provider_apps.m365_read_values(after_env))
    effective = sorted(k for k in will if will[k] != was[k])
    if not written:
        # #3430 review: an unchanged save is the retry after a failed
        # recreate — the running servers, not .env, decide whether to act.
        return mcp_m365_access_restart()
    services = (_mcp_readers(effective) if effective
                else mcp_provider_apps.mismatched_services(_m365_measure(after)))
    refused = _mcp_precheck(services)
    if refused:
        flash(refused, 'error')
        return redirect(url_for('settings.mcp_integrations'))
    current_app.config_manager.update_env_vars(updates)
    current_app.audit_logger.log(
        'config.change', user=user, source_ip=source_ip,
        category='settings', action='update', target='mcp_m365_access',
        detail=('Microsoft 365 access: ' + ', '.join(f'{k}={updates[k]}' for k in sorted(updates))
                + f' (was {before["mode"]})'),
        risk='danger' if after['mode'] == 'read-write' else 'caution', outcome='success')
    if services:
        msg, cat, action_id = _apply_mcp_app_keys(services, M365_ACCESS_APPLY, user, source_ip)
        session[M365_ACTION_SESSION_KEY] = action_id
    else:
        msg, cat = 'Saved; the gateway already worked this way, nothing restarted.', 'success'
    if mcp_provider_apps.m365_scopes_widen(before, after):
        msg += (' Each person must reconnect Microsoft 365 on their MCP Integrations card to grant '
                'the new permissions; until then their connection keeps its old ones.')
    flash(msg, cat)
    return redirect(url_for('settings.mcp_integrations'))


#: The apply description of a Microsoft 365 access change, and where the
#: last one's action id is kept, so the page can name why it failed.
M365_ACCESS_APPLY = 'Microsoft 365 access changed'
M365_ACTION_SESSION_KEY = 'm365_access_action'


def _m365_last_action():
    am = current_app.apply_manager
    action_id = session.get(M365_ACTION_SESSION_KEY)
    action = am.get_action(action_id) if action_id else None
    if action is None:
        mine = [a for a in list(am._actions.values()) if a.description == M365_ACCESS_APPLY]
        action = max(mine, key=lambda a: a.start_time) if mine else None
    return action


def _m365_runtime(saved):
    """#3430 review: what the RUNNING Microsoft 365 readers do, measured from
    the containers (never .env alone), and a warning while it differs from
    what is saved. Returns {'runtime_warnings': [...], 'runtime_problems': [...]}."""
    running = _m365_measure(saved)
    mismatches, problems = running['mismatches'], running['problems']
    warnings = []
    if mismatches:
        action = _m365_last_action()
        if action is not None and not action.done:
            why = 'the restart is still running'
        elif action is not None and not action.success:
            last = next((ln for ln in reversed(action.lines) if ln.strip()), '')
            why = f'recreate failed: {action.error or "unknown error"}' + (f' ({last[:200]})' if last else '')
        else:
            why = 'it was not recreated after the change'
        for m in mismatches:
            warnings.append(f'{m["setting"]} is saved as {m["saved"]}, but the running {m["container"]} '
                            f'is still {m["running"]} — {why}.')
    orphans = [f'The module of {o["container"]} is off, but {o["container"]} is still running with the '
               f'settings it started with. Disable the module again under Modules, or stop it on the box: '
               f'docker compose stop {o["service"]}' for o in running['orphans']]
    return {'runtime_warnings': warnings, 'runtime_problems': problems, 'runtime_orphans': orphans,
            'restart_services': mcp_provider_apps.mismatched_services(running)}


def _m365_measure(saved):
    return mcp_provider_apps.m365_running(
        current_app.config['STACK_ROOT'], saved,
        current_app.profile_manager.get_enabled_profiles())


@settings_bp.route('/mcp-integrations/m365-access/restart', methods=['POST'])
def mcp_m365_access_restart():
    """#3430 review: recreate exactly the Microsoft 365 readers whose running
    state differs from what is saved — measured again here, never taken
    from the form — after the same checks as a save."""
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
    saved = mcp_provider_apps.m365_access(current_app.config_manager.read_env())
    services = mcp_provider_apps.mismatched_services(_m365_measure(saved))
    if not services:
        flash('The running servers already match the saved settings; nothing restarted.', 'success')
        return redirect(url_for('settings.mcp_integrations'))
    refused = _mcp_precheck(services)
    if refused:
        flash(refused, 'error')
        return redirect(url_for('settings.mcp_integrations'))
    current_app.audit_logger.log(
        'config.change', user=user, source_ip=source_ip,
        category='settings', action='restart', target='mcp_m365_access',
        detail=f'Restart of {", ".join(services)} to apply the saved Microsoft 365 access ({saved["mode"]})',
        risk='caution', outcome='success')
    msg, cat, action_id = _apply_mcp_app_keys(services, M365_ACCESS_APPLY, user, source_ip)
    session[M365_ACTION_SESSION_KEY] = action_id
    flash(msg, cat)
    return redirect(url_for('settings.mcp_integrations'))


# ---------------------------------------------------------------------------
# #3583: the Microsoft 365 tool groups (M365_MCP_PRESET), read by ms365-mcp.
M365_TOOLS_APPLY = 'Microsoft 365 tool groups changed'


def _m365_tools_measure():
    return mcp_provider_apps.m365_preset_running(
        current_app.config['STACK_ROOT'], current_app.profile_manager.get_enabled_profiles())


def _m365_tools(env):
    """The tool-groups card: the saved value read with the server's rule, and
    what the running ms365-mcp actually offers (measured from its container)."""
    key = mcp_provider_apps.M365_PRESET_KEY
    saved = mcp_provider_apps.m365_preset(env.get(key))
    running = _m365_tools_measure()
    warnings = []
    if saved['invalid']:
        warnings.append(f'M365_MCP_PRESET={env.get(key)} names an unknown tool group'
                        f'{" (" + ", ".join(saved["unknown"]) + ")" if saved["unknown"] else ""}; '
                        f'ms365-mcp uses {mcp_provider_apps.M365_PRESET_DEFAULT} instead. Saving this form '
                        f'writes a valid value.')
    restart = False
    if running and running['problem']:
        warnings.append(f'Could not read the running server ({running["problem"]}); what it offers now is unknown.')
    elif running and running['running'] and not running['reads_key']:
        warnings.append(f'The running {running["container"]} does not read M365_MCP_PRESET: a box-local compose '
                        f'overlay replaces its command, or it was started before this setting existed. Remove '
                        f'such an overlay from COMPOSE_FILE on the box; until then this setting has no effect.')
        restart = True
    elif running and running['running'] and running['value'] != saved['value']:
        shown = running['value'] or 'every tool'
        warnings.append(f'Saved as {saved["value"] or "every tool"}, but the running {running["container"]} '
                        f'still offers {shown}.')
        restart = True
    return {'saved': saved, 'presets': mcp_provider_apps.M365_PRESETS, 'warnings': warnings,
            'restart': restart}


@settings_bp.route('/mcp-integrations/m365-tools', methods=['POST'])
def mcp_m365_tools_save():
    """#3583: which tool groups ms365-mcp offers (its --preset). Every tool of
    an offered group goes into every chat request with a model."""
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
    key = mcp_provider_apps.M365_PRESET_KEY
    try:
        updates = mcp_provider_apps.m365_preset_updates(request.form)
    except mcp_provider_apps.ProviderAppError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('settings.mcp_integrations'))
    before_env = current_app.config_manager.read_env()
    stored = before_env.get(key)
    was = mcp_provider_apps.m365_preset(stored)['value']
    will = updates[key]
    running = _m365_tools_measure()
    stale = bool(running and running['running'] and running['value'] != will)
    services = _mcp_readers([key]) if (will != was or stale) else []
    if stored == will and not services:
        flash('Saved; ms365-mcp already offers these tools, nothing restarted.', 'success')
        return redirect(url_for('settings.mcp_integrations'))
    refused = _mcp_precheck(services)
    if refused:
        flash(refused, 'error')
        return redirect(url_for('settings.mcp_integrations'))
    if stored != will:
        current_app.config_manager.update_env_vars(updates)
        current_app.audit_logger.log(
            'config.change', user=user, source_ip=source_ip,
            category='settings', action='update', target='mcp_m365_tools',
            detail=f'Microsoft 365 tool groups: {will or "every tool"} (was {was or "every tool"})',
            risk='caution', outcome='success')
    msg, cat, _ = _apply_mcp_app_keys(services, M365_TOOLS_APPLY, user, source_ip)
    if running and running['running'] and not running['reads_key']:
        msg += (f' The running {running["container"]} does not read this setting (a box-local overlay?); '
                'remove that overlay from COMPOSE_FILE on the box.')
        cat = 'warning' if cat == 'success' else cat
    flash(msg, cat)
    return redirect(url_for('settings.mcp_integrations'))


def _mcp_readers(keys):
    """#3430: the running-module services that read `keys` and must be recreated."""
    return mcp_provider_apps.services_reading(
        current_app.config['STACK_ROOT'], keys,
        current_app.profile_manager.get_enabled_profiles())


def _mcp_precheck(services):
    """#3430 review: why the recreate of `services` cannot run, judged BEFORE
    .env is written (the #3412 rule: a refused change leaves the box exactly
    as it was), or None. Nothing to recreate needs no check."""
    if not services:
        return None
    am = current_app.apply_manager
    reason = am._host_path_block_reason() or am._compose_chain_block_reason()
    if reason:
        return reason
    current = am._current_action
    if current is not None and not current.done:
        return f'Nothing was changed. Another change is being applied ({current.description}); try again when it has finished.'
    return None


def _apply_mcp_app_keys(services, description, user, source_ip):
    """#3430: recreate `services` (mcp-manager, and ms365-mcp for the
    Microsoft 365 keys). Returns (message, category, action_id)."""
    if not services:
        return ('Saved. It takes effect when the MCP module starts.', 'success', None)
    action_id, err = current_app.apply_manager.apply_service_restart(
        services, description, user, source_ip, risk='caution')
    if err:
        return (f'Saved, but restarting {", ".join(services)} failed: {err}. '
                'It takes effect on the next restart of the MCP module.', 'error', None)
    return (f'Saved. Restarting {", ".join(services)} so the change takes effect...', 'success', action_id)


@settings_bp.route('/mcp-integrations/apps/<provider>', methods=['POST'])
def mcp_provider_app_save(provider):
    """#3430: store a provider's OAuth app (client id, secret, tenant) in .env.
    An empty field keeps the stored value; values are never shown or logged."""
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
    root = current_app.config['STACK_ROOT']
    if provider not in mcp_provider_apps.providers(root):
        flash('Unknown integration.', 'error')
        return redirect(url_for('settings.mcp_integrations'))
    try:
        updates = mcp_provider_apps.prepare_updates(root, provider, request.form)
    except mcp_provider_apps.ProviderAppError as exc:
        current_app.audit_logger.log(
            'config.change', user=user, source_ip=source_ip,
            category='settings', action='update', target=f'mcp_oauth_app:{provider}',
            detail=f'Refused the {provider} MCP app: {exc}',
            risk='caution', outcome='failure')
        flash(str(exc), 'error')
        return redirect(url_for('settings.mcp_integrations'))
    if not updates:
        flash('Nothing entered, nothing changed.', 'warning')
        return redirect(url_for('settings.mcp_integrations'))
    before = current_app.config_manager.read_env()
    changed = sorted(k for k, v in updates.items() if before.get(k) != v)
    services = _mcp_readers(changed)
    refused = _mcp_precheck(services)
    if refused:
        flash(refused, 'error')
        return redirect(url_for('settings.mcp_integrations'))
    current_app.config_manager.update_env_vars(updates)
    current_app.audit_logger.log(
        'config.change', user=user, source_ip=source_ip,
        category='settings', action='update', target=f'mcp_oauth_app:{provider}',
        detail=(f'Stored the {provider} MCP app: {", ".join(sorted(updates))} '
                f'({len(changed)} changed; values not logged)'),
        risk='caution', outcome='success')
    if not changed:
        flash('Saved; the values were already in place, nothing restarted.', 'success')
    else:
        msg, cat, _ = _apply_mcp_app_keys(services, f'MCP {provider} app updated', user, source_ip)
        flash(msg, cat)
    return redirect(url_for('settings.mcp_integrations'))


@settings_bp.route('/mcp-integrations/apps/<provider>/remove', methods=['POST'])
def mcp_provider_app_remove(provider):
    """#3430: empty a provider's client id and secret; new connections are
    refused from then on."""
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
    root = current_app.config['STACK_ROOT']
    try:
        if provider not in mcp_provider_apps.providers(root):
            raise mcp_provider_apps.ProviderAppError('Unknown integration.')
        keys = mcp_provider_apps.clear_keys(root, provider)
    except mcp_provider_apps.ProviderAppError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('settings.mcp_integrations'))
    before = current_app.config_manager.read_env()
    changed = sorted(k for k in keys if before.get(k))
    if not changed:
        flash('Nothing stored, nothing removed.', 'warning')
        return redirect(url_for('settings.mcp_integrations'))
    services = _mcp_readers(changed)
    refused = _mcp_precheck(services)
    if refused:
        flash(refused, 'error')
        return redirect(url_for('settings.mcp_integrations'))
    current_app.config_manager.update_env_vars({k: '' for k in keys})
    current_app.audit_logger.log(
        'config.change', user=user, source_ip=source_ip,
        category='settings', action='delete', target=f'mcp_oauth_app:{provider}',
        detail=f'Removed the {provider} MCP app: {", ".join(changed)} emptied',
        risk='caution', outcome='success')
    msg, cat, _ = _apply_mcp_app_keys(services, f'MCP {provider} app removed', user, source_ip)
    flash(msg, cat)
    return redirect(url_for('settings.mcp_integrations'))


@settings_bp.route('/mcp-integrations/<mcp_id>', methods=['POST'])
def mcp_integration_save(mcp_id):
    """Update one integration's availability + min tier (server-side enforced in
    mcp-manager; this only writes the governance row)."""
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
    payload = {
        'available': request.form.get('available') in ('true', 'on', '1'),
        'min_tier': request.form.get('min_tier', 'regular'),
    }
    _, err = _mcp_api_put(f'/internal/governance/{mcp_id}', payload)
    if err:
        flash(f'Failed to update MCP integration: {err}', 'error')
    else:
        current_app.audit_logger.log(
            'config.change', user=user, source_ip=source_ip,
            category='settings', action='update', target=f'mcp_integration:{mcp_id}',
            detail=(f'Set MCP integration {mcp_id}: available={payload["available"]}, '
                    f'min_tier={payload["min_tier"]}'),
            risk='caution', outcome='success',
        )
        flash(f'MCP integration "{mcp_id}" updated (applied live).', 'success')
    return redirect(url_for('settings.mcp_integrations'))


@settings_bp.route('/mcp-integrations/company-brain', methods=['POST'])
def mcp_company_brain_create():
    """#36 two-tier cognee: create a shared Company Brain dataset (admin curates).

    Calls mcp-manager's token-gated /internal/company-brain, which creates the
    cognee dataset and records it against the cognee-company governance row so
    provisioned instances are scoped to it. WRITE stays gated to power+."""
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
    name = (request.form.get('company_dataset') or '').strip()
    if not name:
        flash('Company brain dataset name required.', 'error')
        return redirect(url_for('settings.mcp_integrations'))
    _, err = _mcp_api_post('/internal/company-brain', {'name': name})
    if err:
        flash(f'Failed to create company brain: {err}', 'error')
    else:
        current_app.audit_logger.log(
            'config.change', user=user, source_ip=source_ip,
            category='settings', action='create', target=f'company_brain:{name}',
            detail=f'Created/curated shared Cognee company brain "{name}" (write gated to power+)',
            risk='caution', outcome='success',
        )
        flash(f'Company brain "{name}" ready (readable by entitled users; '
              f'write reserved for power/admin).', 'success')
    return redirect(url_for('settings.mcp_integrations'))


# ---------------------------------------------------------------------------
# RAG Models (Cognee + LightRAG) — migrated from razzfazz-setup (#22)
# ---------------------------------------------------------------------------

GPUSTACK_API = 'http://gpustack:9090'


def _read_gpustack_api_key():
    """Read GPUSTACK_API_KEY from .env (for the model-list dropdown)."""
    return current_app.config_manager.read_env().get('GPUSTACK_API_KEY', '')


def _gpustack_model_ids():
    """Return the list of model IDs GPUStack currently exposes, for the
    RAG model dropdowns. Returns [] on any failure (no key, gpustack down,
    profile disabled) — the page degrades to a free-text input."""
    api_key = _read_gpustack_api_key()
    if not api_key:
        return []
    try:
        req = urllib.request.Request(
            f'{GPUSTACK_API}/v1-openai/models',
            headers={'Authorization': f'Bearer {api_key}'},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
        return [m['id'] for m in data.get('data', []) if m.get('id')]
    except Exception:
        return []


@settings_bp.route('/rag-models')
def rag_models():
    cfg = current_app.config_manager.get_rag_config()
    return render_template('settings/rag_models.html',
                           config=cfg, available_models=_gpustack_model_ids())


@settings_bp.route('/rag-models/cognee', methods=['POST'])
def rag_models_cognee_save():
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)

    llm_model = request.form.get('llm_model', '').strip()
    embedding_model = request.form.get('embedding_model', '').strip()
    if not llm_model or not embedding_model:
        flash('Cognee requires both an LLM model and an embedding model.', 'error')
        return redirect(url_for('settings.rag_models'))

    current_app.config_manager.set_cognee_models(
        llm_model, embedding_model, request.form.get('embedding_dim', '768'))

    current_app.audit_logger.log(
        'config.change', user=user, source_ip=source_ip,
        category='settings', action='update', target='cognee_models',
        detail=f'Updated Cognee models: llm={llm_model}, embedding={embedding_model}',
        risk='caution', outcome='success',
    )

    action_id, err = current_app.apply_manager.apply_service_restart(
        ['cognee'], 'Updated Cognee models', user, source_ip, risk='caution')
    if err:
        flash(f'Settings saved but restart failed: {err}', 'error')
    else:
        flash('Cognee model settings saved. Cognee restarting...', 'success')
    return redirect(url_for('settings.rag_models'))


@settings_bp.route('/rag-models/lightrag', methods=['POST'])
def rag_models_lightrag_save():
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)

    llm_model = request.form.get('llm_model', '').strip()
    embedding_model = request.form.get('embedding_model', '').strip()
    if not llm_model or not embedding_model:
        flash('LightRAG requires both an LLM model and an embedding model.', 'error')
        return redirect(url_for('settings.rag_models'))

    current_app.config_manager.set_lightrag_models(
        llm_model, embedding_model,
        rerank_binding=request.form.get('rerank_binding', 'null'),
        rerank_model=request.form.get('rerank_model', ''))

    current_app.audit_logger.log(
        'config.change', user=user, source_ip=source_ip,
        category='settings', action='update', target='lightrag_models',
        detail=f'Updated LightRAG models: llm={llm_model}, embedding={embedding_model}',
        risk='caution', outcome='success',
    )

    action_id, err = current_app.apply_manager.apply_service_restart(
        ['lightrag'], 'Updated LightRAG models', user, source_ip, risk='caution')
    if err:
        flash(f'Settings saved but restart failed: {err}', 'error')
    else:
        flash('LightRAG model settings saved. LightRAG restarting...', 'success')
    return redirect(url_for('settings.rag_models'))


# ---------------------------------------------------------------------------
# Chat (Open WebUI) — #2521 follow-up (K4, operator decision 2026-09-27)
# ---------------------------------------------------------------------------
# One .env key, OWUI_FORWARD_USER_INFO_HEADERS, applied the way every other
# page here applies an env-backed setting: write .env, then recreate the one
# service that reads it (`apply_service_restart` = `compose up -d --no-deps
# --force-recreate`). Open WebUI reads ENABLE_FORWARD_USER_INFO_HEADERS from
# its environment only (not a PersistentConfig), so a recreate is exactly what
# applies it.


@settings_bp.route('/chat')
def chat():
    chat_enabled = CHAT_PROFILE in current_app.profile_manager.get_enabled_profiles()
    code_tools = (current_app.config_manager.get_owui_code_tools() if chat_enabled
                  else {'items': [], 'error': 'The Chat module is disabled.'})
    return render_template(
        'settings/chat.html', config=current_app.config_manager.get_chat_config(),
        chat_enabled=chat_enabled, code_tools=code_tools)


@settings_bp.route('/chat', methods=['POST'])
def chat_save():
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)

    enabled = request.form.get('forward_user_info_headers', '') in ('true', 'on', '1')
    before = current_app.config_manager.get_chat_config()['forward_user_info_headers']
    if enabled == before:
        flash('Nothing changed — Open WebUI was not restarted.', 'info')
        return redirect(url_for('settings.chat'))

    current_app.config_manager.set_chat_forward_user_info_headers(enabled)
    state = 'on' if enabled else 'off'
    current_app.audit_logger.log(
        'config.change', user=user, source_ip=source_ip,
        category='settings', action='update', target='owui_forward_user_info_headers',
        detail=f'Open WebUI user-header forwarding {"off" if enabled else "on"} -> {state} '
               f'(OWUI_FORWARD_USER_INFO_HEADERS={"true" if enabled else "false"})',
        risk='caution', outcome='success',
    )

    if CHAT_PROFILE not in current_app.profile_manager.get_enabled_profiles():
        flash(f'Saved (forwarding {state}). The Chat module is disabled, so nothing '
              'was started; Open WebUI uses the value when the module is enabled.', 'success')
        return redirect(url_for('settings.chat'))

    action_id, err = current_app.apply_manager.apply_service_restart(
        [OWUI_SERVICE], f'Open WebUI user-header forwarding {state}', user, source_ip,
        risk='caution')
    if err:
        flash(f'Saved, but Open WebUI could not be recreated: {err}. It applies on the '
              'next recreate (e.g. `rzfz upgrade` or a module restart).', 'error')
    else:
        flash(f'Saved (forwarding {state}). Open WebUI is being recreated — chats '
              'reconnect in about a minute.', 'success')
    return redirect(url_for('settings.chat'))


# ---------------------------------------------------------------------------
# Sideload a model (#184 P1 / WS7d) — self-service local-GGUF install
# ---------------------------------------------------------------------------
# The operator supplies a GGUF they obtained themselves (upload a .gguf / .zip,
# or point at a path already on the box). We validate the GGUF magic, stream it
# into the gpustack-data volume under local-models/ (via `docker exec gpustack`,
# since the config container does NOT mount that volume), and register it with
# GPUStack from the LOCAL file (source=local_path) — never HuggingFace. Works in
# all three network modes; the easy on-ramp for offline / air-gapped boxes.


def _sideload_allowed_roots():
    """Roots a local-path (Input B) sideload may read from, as seen by the
    razzfazz-config container. Defaults to the stack directory (mounted at its
    host path); operators who bind-mount a staging/USB directory into
    razzfazz-config can add it via RAZZFAZZ_SIDELOAD_DIRS (colon-separated)."""
    roots = [current_app.config.get('STACK_ROOT', '')]
    extra = os.environ.get('RAZZFAZZ_SIDELOAD_DIRS', '')
    roots += [p for p in extra.split(':') if p.strip()]
    return [r for r in roots if r]


def _sideload_from_upload(file_storage, staging_dir):
    """Stage an uploaded .gguf / .zip into ``staging_dir`` and return
    ``(config_visible_gguf_path, on_disk_filename)`` after the GGUF magic
    check. Raises SideloadError on anything that isn't a real GGUF."""
    if not file_storage or not file_storage.filename:
        raise SideloadError('No file was uploaded.')
    saved = os.path.join(staging_dir, 'upload.bin')
    file_storage.save(saved)  # werkzeug streams to disk (large files spool)
    if model_sideload.is_zip(saved, file_storage.filename):
        gguf_path = model_sideload.extract_gguf_from_zip(saved, staging_dir)
        filename = model_sideload.sanitize_gguf_filename(os.path.basename(gguf_path))
    else:
        gguf_path = saved
        filename = model_sideload.sanitize_gguf_filename(file_storage.filename)
    if not model_sideload.gguf_magic_ok(gguf_path):
        raise SideloadError('That file is not a valid GGUF (the GGUF magic is '
                            'missing). Nothing was installed.')
    return gguf_path, filename


def _sideload_from_local_path(raw_path):
    """Resolve an operator-supplied local path (file or directory) to a
    validated ``(config_visible_gguf_path, on_disk_filename)``."""
    real = model_sideload.resolve_local_source(raw_path, _sideload_allowed_roots())
    if os.path.isdir(real):
        ggufs = model_sideload.find_ggufs_in_dir(real)
        if not ggufs:
            raise SideloadError('No .gguf file was found directly in that '
                                'directory.')
        if len(ggufs) > 1:
            names = ', '.join(os.path.basename(g) for g in ggufs)
            raise SideloadError(f'That directory holds multiple .gguf files '
                                f'({names}). Point at a single .gguf file.')
        real = ggufs[0]
    filename = model_sideload.sanitize_gguf_filename(os.path.basename(real))
    if not model_sideload.gguf_magic_ok(real):
        raise SideloadError('That file is not a valid GGUF (the GGUF magic is '
                            'missing). Nothing was installed.')
    return real, filename


@settings_bp.route('/sideload-model')
def sideload_model():
    llm_enabled = bool({'llm', 'llm-legacy', 'llm-cpu'} &
                       set(current_app.profile_manager.get_enabled_profiles()))
    return render_template('settings/sideload_model.html',
                           categories=model_sideload.VALID_CATEGORIES,
                           llm_enabled=llm_enabled,
                           local_models_dir=model_sideload.LOCAL_MODELS_DIR,
                           stack_root=current_app.config.get('STACK_ROOT', ''))


@settings_bp.route('/sideload-model', methods=['POST'])
def sideload_model_save():
    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)

    name = request.form.get('name', '').strip()
    category = request.form.get('category', 'llm').strip()
    source_type = request.form.get('source_type', 'upload').strip()
    staging_dir = None
    try:
        # #3637: the portal serves requests on several threads; one sideload
        # at a time (the quarantine cleanup removes every .part file).
        with model_sideload.sideload_slot():
            if source_type == 'local_path':
                gguf_path, filename = _sideload_from_local_path(
                    request.form.get('local_path', ''))
            else:
                staging_dir = tempfile.mkdtemp(prefix='rzfz-sideload-')
                gguf_path, filename = _sideload_from_upload(
                    request.files.get('model_file'), staging_dir)

            if not name:
                name = os.path.splitext(filename)[0]

            # Refuse to clobber an existing GGUF of the same name.
            if model_sideload.target_exists(filename):
                raise SideloadError(f'A model file named "{filename}" already '
                                    f'exists in the gpustack volume. Rename the '
                                    f'file or remove the existing one first.')

            # Free-space guard on the target volume before we write anything.
            avail = model_sideload.gpustack_available_bytes()
            size = os.path.getsize(gguf_path)
            if not model_sideload.has_enough_space(avail, size):
                gib = size / (1024 ** 3)
                avail_gib = (avail or 0) / (1024 ** 3)
                raise SideloadError(
                    f'Not enough free space in the gpustack volume: the model is '
                    f'{gib:.1f} GiB but only {avail_gib:.1f} GiB is free.')

            # Quarantine + atomic place into local-models/ (nothing half-written
            # survives on failure).
            model_sideload.cleanup_stale_quarantine()
            model_sideload.place_gguf(gguf_path, filename)

            # Register from the LOCAL file (source=local_path) — never HuggingFace.
            api_key = _read_gpustack_api_key()
            payload = model_sideload.build_register_payload(name, filename, category)
            model_id, err = gpustack_client.register_local_model(api_key, payload)
            if err:
                # The GGUF is in place but GPUStack rejected it — roll back the
                # file so we don't leave an unregistered orphan behind.
                model_sideload.remove_remote(
                    f'{model_sideload.LOCAL_MODELS_DIR}/{filename}')
                raise SideloadError(f'The GGUF was staged into the volume but '
                                    f'GPUStack registration failed: {err}')

            current_app.audit_logger.log(
                'config.change', user=user, source_ip=source_ip,
                category='settings', action='sideload', target='gpustack_model',
                detail=(f'Sideloaded model "{name}" (category={category}, '
                        f'file={filename}, source={source_type}) → GPUStack '
                        f'id={model_id}'),
                risk='caution', outcome='success',
            )
            flash(f'Model "{name}" sideloaded and registered with GPUStack '
                  f'(from {filename}). It will load on the next scheduler pass.',
                  'success')
    except SideloadError as exc:
        current_app.audit_logger.log(
            'config.change', user=user, source_ip=source_ip,
            category='settings', action='sideload', target='gpustack_model',
            detail=f'Sideload failed ({source_type}): {exc}',
            risk='caution', outcome='failure',
        )
        flash(str(exc), 'error')
    finally:
        if staging_dir:
            shutil.rmtree(staging_dir, ignore_errors=True)
    return redirect(url_for('settings.sideload_model'))


# ---------------------------------------------------------------------------
# Factory Reset
# ---------------------------------------------------------------------------

@settings_bp.route('/factory-reset')
def factory_reset():
    return render_template('settings/factory_reset.html')


@settings_bp.route('/factory-reset', methods=['POST'])
def factory_reset_execute():
    password = request.form.get('password', '')
    confirmation = request.form.get('confirmation', '')

    if password != current_app.config.get('ADMIN_PASSWORD', ''):
        flash('Invalid admin password.', 'error')
        return redirect(url_for('settings.factory_reset'))

    if confirmation != 'DELETE':
        flash('Confirmation phrase incorrect. Type DELETE.', 'error')
        return redirect(url_for('settings.factory_reset'))

    user = session.get('admin_username', 'admin')
    source_ip = request.headers.get('X-Forwarded-For', request.remote_addr)
    current_app.audit_logger.log(
        'factory.reset', user=user, source_ip=source_ip,
        category='system', action='factory_reset', target='stack',
        detail='Factory reset initiated',
        risk='danger', outcome='success',
    )

    # Execute factory reset (this will kill this container too)
    action_id, err = current_app.apply_manager.apply_service_restart(
        [], 'Factory reset — docker compose down -v', user, source_ip,
        category='system', risk='danger')

    # The actual reset command
    import threading, subprocess
    def _do_reset():
        import time
        time.sleep(2)
        subprocess.run(
            compose_argv(current_app.config['STACK_ROOT'], 'down', '-v'),
            cwd=current_app.config['STACK_ROOT'],
            env=compose_env(current_app.config['STACK_ROOT']),
        )
    threading.Thread(target=_do_reset, daemon=True).start()

    flash('Factory reset initiated. The stack is shutting down...', 'success')
    return redirect(url_for('settings.factory_reset'))
