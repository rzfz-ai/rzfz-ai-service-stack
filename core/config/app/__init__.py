# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
import os
import yaml

from razzfazz_common.flask_app import create_base_app
from razzfazz_common.env_utils import expand_env_refs

from .services.env_utils import read_env_file, read_env_key  # locked (#3637)


def create_app():
    # M026 S05 #5 + #148 followup: shared base app provides /healthz,
    # session security flags, the {razzfazz_version, stack_version,
    # main_domain, brand_color} template context, and (via context_extras)
    # this container's nav-data injection. Cookie name passed via the new
    # cookie_name kwarg (was a local app.config override pre-#148).
    # require_auth=False because this container runs its OWN before_request
    # gate in app/auth.py. As of #18 (Option A) that gate TRUSTS the
    # Authentik SSO it sits behind (X-Authentik-* headers, admin-group
    # check) — same model as the Help UI — and keeps the static
    # ADMIN_PASSWORD only as a break-glass fallback for direct host-port
    # access. We can't just set require_auth=True because we still need the
    # break-glass password path when SSO/Authentik is down.
    app = create_base_app(
        __name__,
        service_name='razzfazz-config',
        secret_key_env='CONFIG_SECRET_KEY',
        cookie_name='razzfazz_config',
        require_auth=False,
        context_extras=lambda: _nav_extras(app),
        # Flask defaults to static_url_path='/static' but this app's
        # templates, CSS (`background: url('/branding/media/razzfazz.png')`),
        # auth middleware exemption (auth.py line ~30 checks both '/static/'
        # and '/branding/'), and the cycle release-notes markdown (every
        # `<img src="/branding/media/X.png">`) all assume `/branding`. The
        # path was lost when the shared `create_base_app` factory replaced
        # the per-container Flask() call. Restoring it makes /branding/<rel>
        # serve /app/app/static/<rel> — fixes broken icons in the Release
        # Notes / What's New modals (v2026.05-ga.4 hotfix).
        static_url_path='/branding',
    )

    # CFG-13 (deliberately NOT applied here): the Start Portal sets
    # `MAX_CONTENT_LENGTH` because its largest legal body is a ~683 KB
    # base64 avatar. The Configuration Portal cannot: `settings.py`'s model
    # sideload streams MULTI-GIGABYTE .gguf uploads through
    # `request.files['model_file']`, so any global ceiling low enough to be
    # useful would break the feature. The sideload path has its own guards
    # (free-space check on the target volume, admin-only route, staged to a
    # temp dir), and this portal is admin-only behind Authentik — a body cap
    # belongs at the ingress (Caddy `request_body max_size` on the non-upload
    # routes), not here.

    # Load stack root path (mounted volume)
    app.config['STACK_ROOT'] = os.environ.get('STACK_ROOT', '/stack')
    app.config['ADMIN_PASSWORD'] = os.environ.get('ADMIN_PASSWORD', '')
    app.config['AUDIT_LOG_PATH'] = os.environ.get('AUDIT_LOG_PATH', '/var/log/razzfazz/config-audit.log')

    # Load profiles manifest
    manifest_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'profiles.yaml')
    with open(manifest_path) as f:
        app.config['PROFILES'] = yaml.safe_load(f)

    # Initialize services (stored on app for access from blueprints)
    from app.services.audit_logger import AuditLogger
    from app.services.profile_manager import ProfileManager
    from app.services.resource_monitor import ResourceMonitor
    from app.services.apply_manager import ApplyManager
    from app.services.config_manager import ConfigManager
    from app.services.checksum_manager import ChecksumManager
    from app.services.image_checker import ImageChecker

    app.audit_logger = AuditLogger(app.config['AUDIT_LOG_PATH'])
    app.profile_manager = ProfileManager(
        manifest_path,
        env_path=os.path.join(app.config['STACK_ROOT'], '.env')
    )
    app.config_manager = ConfigManager(app.config['STACK_ROOT'])
    app.resource_monitor = ResourceMonitor(app.profile_manager, app.config_manager)
    app.resource_monitor.start()
    # #1556: the return leg of the post-toggle probe. The host runner (`rzfz
    # probe --pending`, #1223/#1506) writes its verdict next to the request as
    # JSON and cannot reach the audit trail — that lives in a named volume and
    # this app is the tree's only writer to it. So the Portal carries every
    # verdict over as its own `probe.result` entry, on a tick rather than on a
    # page render: a trail that only fills when somebody opens the UI is not
    # one. Started here, next to the other poll loop, so the two are found
    # together.
    from app.services.post_toggle_probe import ProbeVerdictRecorder
    app.probe_verdict_recorder = ProbeVerdictRecorder(
        app.audit_logger, app.config['STACK_ROOT'])
    app.probe_verdict_recorder.start()
    app.apply_manager = ApplyManager(
        app.config['STACK_ROOT'],
        app.profile_manager,
        app.resource_monitor,
        app.audit_logger,
        config_manager=app.config_manager,
        state_dir=app.config.get('APPLY_STATE_DIR') or os.path.join(
            os.path.dirname(app.config['AUDIT_LOG_PATH']), 'apply-state'),
    )
    app.checksum_manager = ChecksumManager()
    app.apply_manager.checksum_manager = app.checksum_manager
    app.image_checker = ImageChecker(app.profile_manager)

    # Register auth middleware (#18: Authentik-SSO trust + admin-group gate
    # via razzfazz_common.auth, with the static ADMIN_PASSWORD demoted to a
    # break-glass fallback). Kept as an app-wide before_request rather than
    # per-route decorators because this container gates the whole portal.
    from app.auth import auth_bp, register_auth_middleware
    app.register_blueprint(auth_bp)
    register_auth_middleware(app)

    # CFG-1 (#1018) — app-wide CSRF, the same way the Start Portal turned it
    # on in #388. Before this, the Configuration Portal — by auth.py's own
    # description "the single most powerful UI in the stack" — had NO CSRF
    # anywhere: every state-changing route (secrets regenerate, .env writes,
    # profile toggles, factory reset, backup restore, /api/apply) was
    # cross-site forgeable from any page the admin's browser visited while
    # holding a portal session or an Authentik SSO cookie.
    #
    # Registered AFTER register_auth_middleware on purpose: Flask runs
    # before_request hooks in registration order and stops at the first one
    # that returns a response, so an UNauthenticated POST still gets the
    # login redirect it always got (no behaviour change for the break-glass
    # flow), and the CSRF hook only sees requests that already passed the
    # auth gate. Fail-closed for every route, including ones added later —
    # which is exactly the failure mode #1018 describes (new state-changing
    # routes shipping without protection).
    #
    # Client side: base.html puts the token in `<meta name="csrf-token">`
    # (read by static/main.js for its fetch() calls + per-page inline JS)
    # and on `<body hx-headers>` so every HTMX request inherits the
    # `X-CSRF-Token` header. Plain <form method="POST"> carries the hidden
    # `_csrf_token` field.
    #
    # Nothing POSTs to this container service-to-service (it is a
    # browser-only admin UI; the day1 probes only GET), so there is no
    # server-side caller to exempt. /healthz is exempt inside
    # razzfazz_common.csrf.
    from razzfazz_common.csrf import enable_csrf
    enable_csrf(app)

    # Register blueprints
    from app.blueprints.dashboard import dashboard_bp
    from app.blueprints.modules import modules_bp
    from app.blueprints.api import api_bp
    from app.blueprints.settings import settings_bp
    from app.blueprints.backup import backup_bp
    from app.blueprints.docs import docs_bp
    from app.blueprints.governance import governance_bp
    from app.blueprints.logs import logs_bp
    from app.blueprints.licenses import licenses_bp
    from app.blueprints.security import security_bp
    from app.blueprints.offline import offline_bp
    from app.blueprints.network_policy import network_policy_bp
    from app.blueprints.mac_backends import mac_backends_bp
    from app.blueprints.technical_users import technical_users_bp
    from app.blueprints.knowledge_access import knowledge_access_bp

    app.register_blueprint(dashboard_bp)
    app.register_blueprint(modules_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(settings_bp)
    app.register_blueprint(backup_bp)
    app.register_blueprint(docs_bp)
    app.register_blueprint(governance_bp)
    app.register_blueprint(logs_bp)
    app.register_blueprint(licenses_bp)
    app.register_blueprint(security_bp)
    app.register_blueprint(offline_bp)
    app.register_blueprint(network_policy_bp)
    # #2473 D7: Settings -> Technical users. The secret_id rotator starts in
    # A19 (with the OpenBao adapter); the owner check below does not wait
    # for it: a technical user's Authentik tokens exist without OpenBao.
    app.register_blueprint(technical_users_bp)
    # #2473 D6: Settings -> Knowledge access (read-only report of the reconcile).
    app.register_blueprint(knowledge_access_bp)
    _start_technical_user_owner_check(app)
    # #2476: the Dify secret_id rotator (hourly) and the deleted-user purge
    # (every 10 minutes), both only while the openbao profile is enabled.
    _start_openbao_loops(app)
    # #168 P2 (2026.08) — Mac LLM backends panel (mac-llm profile). The blueprint
    # itself guards on the profile being enabled; the nav link is likewise gated.
    app.register_blueprint(mac_backends_bp, url_prefix='/mac-backends')

    # Read MAIN_DOMAIN from .env (cached at startup — only changes on reinstall).
    # Uses razzfazz_common.read_env_key so the parser semantics match
    # razzfazz-upgrade.sh's read_env_value (rc6.2+).
    env_path = os.path.join(app.config['STACK_ROOT'], '.env')
    main_domain = read_env_key(env_path, 'MAIN_DOMAIN')
    if main_domain:
        app.config['MAIN_DOMAIN'] = main_domain

    # #1876 / #1200 — the Portal's OWN address is SETTINGS_DOMAIN. `CONFIG_DOMAIN`
    # is the retired host, kept one cycle as a 301 onto this one
    # (config/.env.example: "Point nothing new at CONFIG_DOMAIN"), so a surface
    # that prints `config.<domain>` advertises the name the operator is being
    # migrated OFF.
    #
    # READ the key, never rebuild `settings.<MAIN_DOMAIN>` from MAIN_DOMAIN:
    # SETTINGS_DOMAIN is an operator-settable value and #1200 explicitly allows
    # a name off the template (`SETTINGS_DOMAIN=portal.acme.com` — upgrade.sh's
    # pre-flight only forbids it COLLIDING with CONFIG_DOMAIN). A reconstructed
    # string would print an address the box does not serve.
    #
    # Expanded because the shipped default is a template
    # (`settings.${MAIN_DOMAIN}`) and .env carries it verbatim on boxes whose
    # writer didn't expand it — but expanded against THE FILE, not the process
    # env: this container also carries MAIN_DOMAIN as an env var (compose), and
    # where the two disagree the file is what the box is configured from, which
    # is why MAIN_DOMAIN above is read from the file too. Falls back to the
    # documented default for boxes that predate the #1200 migration and have no
    # key at all.
    env_file = read_env_file(env_path)
    settings_domain = expand_env_refs(env_file.get('SETTINGS_DOMAIN', ''), env_file)
    if not settings_domain and main_domain:
        settings_domain = f'settings.{main_domain}'
    if settings_domain:
        app.config['SETTINGS_DOMAIN'] = settings_domain

    # Nav-data extras (#148): wired in above via create_base_app's
    # context_extras kwarg. razzfazz_common.register_context_processor
    # already injects `razzfazz_version`, `stack_version`,
    # `main_domain`, and `brand_color`; this just adds the bits config
    # templates additionally rely on.

    # #3058: the Portal repairs its own `.env` bind. The state lives next to the
    # audit log, on the volume the recreated container still sees.
    from app.blueprints.self_heal import handle_stale_env, self_heal_bp
    from app.services.env_mount import StaleEnvMountError, host_command
    from app.services.self_heal import PortalSelfHeal
    app.self_heal = PortalSelfHeal(
        app.config['STACK_ROOT'],
        os.path.join(os.path.dirname(app.config['AUDIT_LOG_PATH']), 'self-heal'),
        audit_logger=app.audit_logger, apply_manager=app.apply_manager)
    app.register_blueprint(self_heal_bp)
    app.register_error_handler(StaleEnvMountError, handle_stale_env)
    app.jinja_env.globals['host_command'] = host_command
    try:
        app.self_heal.on_boot()
    except Exception as exc:  # noqa: BLE001 - a repair record must never stop the portal
        app.logger.error('self-heal: could not finish the repair at boot: %r', exc)

    # Jinja2 filter: country code → flag emoji (e.g. "US" → "🇺🇸")
    @app.template_filter('flag')
    def country_flag(code):
        if not code or code.lower() == 'razzfazz':
            return code or ''
        code = code.upper()
        # EU is not a country code but widely recognized
        if len(code) == 2 and code.isalpha():
            return ''.join(chr(0x1F1E6 + ord(c) - ord('A')) for c in code)
        return code

    return app


def _start_technical_user_owner_check(app):
    """#2473 D7 ruling (owner left): every OWNER_SWEEP_INTERVAL seconds, a
    technical user whose owner is deactivated, deleted or no longer a person
    in Authentik is revoked (deactivated, tokens and AppRole removed; the
    record stays for a reassign). Started only when the stack .env holds
    AUTHENTIK_BOOTSTRAP_TOKEN (init writes it before the portal first
    starts; every upgrade restarts the portal). The first tick runs a minute
    after start. Every tick re-reads the .env with the already-imported
    parser, so a token rotation is picked up and no import happens in the
    thread."""
    env_path = os.path.join(app.config['STACK_ROOT'], '.env')
    if not read_env_key(env_path, 'AUTHENTIK_BOOTSTRAP_TOKEN'):
        return
    import requests  # noqa: F401 — imported here, never first in the thread
    from app.services.mcp_technical_mirror import MCPMirror, mcp_enabled
    from app.services.openbao_admin import OpenBaoAdmin
    from app.services.technical_users import (AuthentikAPI, AuthentikUnavailable, OwnerSweep,
                                              TechnicalUserRegistry)

    def audit(*, category, action, target, user, detail='', outcome='success'):
        app.audit_logger.log('config.change', user=user, category=category, action=action,
                             target=target, detail=detail, risk='caution', outcome=outcome)

    def factory():
        token = read_env_key(env_path, 'AUTHENTIK_BOOTSTRAP_TOKEN')
        if not token:
            return None
        try:
            api = AuthentikAPI({'AUTHENTIK_BOOTSTRAP_TOKEN': token})
        except AuthentikUnavailable:
            return None
        # #2472: an owner revocation reaches the MCP gateway in the same
        # step (its tokens and vaulted credentials); every tick reconciles it.
        profiles = [p.strip() for p in (read_env_key(env_path, 'COMPOSE_PROFILES') or '').split(',')]
        mirror = MCPMirror() if mcp_enabled(profiles) else None
        # #2476: a revocation also removes the AppRole (its secret_ids die with it)
        bao = getattr(app, 'openbao_admin', None) or (OpenBaoAdmin() if 'openbao' in profiles else None)
        # #2554: a technical user's Gitea service user is revoked in the same step.
        from app.services.gitea_admin import gitea_admin_for
        gitea = gitea_admin_for(lambda k: read_env_key(env_path, k), profiles)
        return TechnicalUserRegistry(api, bao, audit=audit, mcp_mirror=mirror, gitea=gitea)

    app.technical_user_owner_check = OwnerSweep(
        factory, log=app.logger,
        status_path=os.path.join(app.config['STACK_ROOT'], '.technical-users-state', 'owner-check.status'))
    app.technical_user_owner_check.start()


def _gated_loop(name, interval, first_delay, is_on, run, log):
    """A daemon thread that calls `run()` every `interval` seconds while
    `is_on()` holds; whatever one run raises is logged, never fatal."""
    import threading
    import time

    def loop():
        time.sleep(first_delay)
        while True:
            try:
                if is_on():
                    run()
            except Exception:  # noqa: BLE001 — the rzfz status row reports a stale LAST_RUN
                log.exception('%s: the run failed', name)
            time.sleep(interval)
    threading.Thread(target=loop, daemon=True, name=name).start()


def _start_openbao_loops(app):
    """#2476 D7/D9: the secret_id rotator (A17's rules, hourly) and the
    deleted-user purge (ruling 12, every 10 minutes). Each tick checks that
    the openbao profile is enabled and re-reads the .env, so enabling the
    profile or setting OPENBAO_SUB_IS_UID after A19's box gate needs no Portal
    restart. Started only with an AUTHENTIK_BOOTSTRAP_TOKEN, like the owner
    check (init writes it before the portal first starts)."""
    env_path = os.path.join(app.config['STACK_ROOT'], '.env')
    if not read_env_key(env_path, 'AUTHENTIK_BOOTSTRAP_TOKEN'):
        return
    import requests  # noqa: F401 — imported here, never first in a thread
    from pathlib import Path
    from app.blueprints.technical_users import build_registry, openbao_on
    from app.services.openbao_admin import OpenBaoAdmin, OpenBaoHTTP
    from app.services.openbao_purge import PURGE_INTERVAL, AuthentikUids, build_purge_reconciler
    from app.services.secret_id_rotation import DifyConsole, SecretIdRotator

    state_dir = Path(app.config['STACK_ROOT']) / '.openbao-state'

    def env():
        return read_env_file(env_path)

    def audit(*, category, action, target, user, detail='', outcome='success'):
        app.audit_logger.log('config.change', user=user, category=category, action=action,
                             target=target, detail=detail, risk='caution', outcome=outcome)

    class _Registry:
        """A registry per run, from the current .env and profiles."""
        def list(self):
            return build_registry(app).list()

    app.secret_id_rotator = SecretIdRotator(_Registry(), OpenBaoAdmin(), DifyConsole(env()), state_dir)
    bao_http = OpenBaoHTTP()

    def purge():
        build_purge_reconciler(env(), bao=bao_http, authentik=AuthentikUids(env), state_dir=state_dir,
                               audit=audit).run_once()

    on = lambda: openbao_on(app)  # noqa: E731
    _gated_loop('secret-id-rotation', 3600.0, 60.0, on, app.secret_id_rotator.run_once, app.logger)
    _gated_loop('openbao-purge', PURGE_INTERVAL, 90.0, on, purge, app.logger)


def _nav_extras(app):
    """Return the per-request template extras config UI templates expect.

    Pulled out of create_app() so it can be passed to create_base_app's
    context_extras kwarg (#148). Closure over `app` lets us reach
    profile_manager + resource_monitor at request time.
    """
    profiles = app.profile_manager.get_all_profiles()
    enabled = app.profile_manager.get_enabled_profiles()
    profile_resources = app.resource_monitor.get_profile_resources()

    total = len(profiles)
    enabled_count = sum(1 for pid in profiles if pid in enabled or pid == 'core')
    running_count = sum(1 for pid in profiles
                       if pid in profile_resources and profile_resources[pid].get('total_mb', 0) > 0)
    disabled_count = total - enabled_count

    # ga.1 (Issue E): the Security Documentation nav link 404s on public/Codeberg
    # boxes because docs/security-architecture.md is culled from the public export
    # (only docs/community ships). Gate the nav entry on the doc being present so
    # those boxes don't advertise a link that dead-ends in a 404. Checked per-request
    # (cheap os.path.exists) so an on-box generate/overlay-sync lights it up live.
    # #171: also count the box-local Enterprise overlay copy — customer/Codeberg
    # boxes render the current gated doc via the security blueprint's overlay
    # fallback (see blueprints/security.py:_resolve_doc_path), so the nav link must
    # light up when EITHER the tracked doc OR the overlay copy is present.
    stack_root = app.config['STACK_ROOT']
    security_doc_path = os.path.join(stack_root, 'docs', 'security-architecture.md')
    security_overlay_path = os.path.join(
        stack_root, 'overlay', 'enterprise', 'security-architecture.md')

    # #1189: is the Portal's single-file .env bind still the host's file?
    # Two stat/readdir probes per request; a failing probe hides the banner
    # rather than the page.
    try:
        from app.services import env_mount as _env_mount
        env_mount_state = _env_mount.inspect_env_mounts(stack_root)
    except Exception:
        env_mount_state = None
    # #3058: a change the repair could not resume, once its page is gone.
    try:
        self_heal_notice = app.self_heal.notice()
    except Exception:
        self_heal_notice = None

    return {
        'nav_module_counts': {
            'total': total,
            'enabled': enabled_count,
            'running': running_count,
            'disabled': disabled_count,
        },
        'enabled_profiles': enabled,
        # #1876: the Portal's own address, resolved once at startup from
        # SETTINGS_DOMAIN (create_app). Empty on a box with neither key — the
        # sidebar then falls back to a generic label rather than inventing a
        # hostname.
        'settings_domain': app.config.get('SETTINGS_DOMAIN', ''),
        'security_doc_available': (
            os.path.isfile(security_doc_path) or os.path.isfile(security_overlay_path)),
        'env_mount': env_mount_state,
        'self_heal_notice': self_heal_notice,
    }
