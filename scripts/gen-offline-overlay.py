#!/usr/bin/env python3
# SPDX-License-Identifier: BUSL-1.1
# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.
# =============================================================================
# scripts/gen-offline-overlay.py   (#184 — 2026.08 offline / air-gap)
# =============================================================================
# Emit `compose.offline.yml` — the offline-mode container overlay. It sets
# `pull_policy: never` on EVERY service in the active compose model, so that on
# an air-gapped box `docker compose up` / module enable / disable never reach out
# to a registry: a present image is used, a MISSING image FAILS CLEAR (compose
# errors "image not found") instead of tripping the corporate firewall on a pull.
#
# WHY an overlay on top of the baked-in defaults:
#   - WS2a already bakes `pull_policy: never` into the 25 custom-BUILD services in
#     their module compose files (universal, all modes). This overlay is the
#     OFFLINE belt that ALSO covers the pinned-IMAGE services (postgres, valkey,
#     gpustack upstream, …): in offline mode those are loaded from the package,
#     never pulled — `never` makes a missing one fail clear rather than pull.
#   - It is the visible, gitignored artifact that says "offline is active",
#     added to COMPOSE_FILE exactly like the corporate-proxy overlay (#181) and
#     the hardware device overlays (modules/llm/compose.devices.*).
#
# Added to / removed from COMPOSE_FILE by scripts/lib.sh::ensure_network_mode_overlay
# (driven by RAZZFAZZ_NETWORK_MODE=offline). Box-local — never committed.
#
# Usage (normally invoked by ensure_network_mode_overlay / apply-network-mode.sh):
#   gen-offline-overlay.py [--services caddy,postgres,gpustack,…] \
#                          [--out compose.offline.yml]
# With no --services it asks `docker compose config --services` (honours the
# box's real COMPOSE_PROFILES / COMPOSE_FILE, so only active services are set —
# which is what we want to overlay).
#
# ── Talker telemetry suppression (#184 offline-hardening) ────────────────────
# The offline live-acceptance (2026-07-21) found a SECOND egress class distinct
# from the upgrade logic: the talker apps phone home on boot (reverse-DNS'd to
# GitHub / Fastly / GitHub-Pages / CloudFront on :443, FORWARD chain). On a truly
# air-gapped box a customer firewall LOGS that as noise ("nothing that triggers
# the firewall"). So — ONLY in offline mode, via THIS overlay — each talker gets
# its vendor-documented telemetry / update-check / analytics off-switch. Online /
# proxied boxes never compose this overlay, so they are unchanged (conservative +
# reversible). Every value is a real, confirmed switch (see the per-service note);
# values are quoted STRINGS so `docker compose config` stays warning-free (WS4).
# The env MERGES additively onto each service's base env (compose overrides by
# key), so nothing else the service defines is disturbed.
_HF_OFFLINE = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1"}
_DOCLING_MODELS = "/opt/app-root/src/.cache/docling/models"   # where the docling-models volume is mounted
_DOCLING_OFFLINE = {"DOCLING_SERVE_ARTIFACTS_PATH": _DOCLING_MODELS, "DOCLING_ARTIFACTS_PATH": _DOCLING_MODELS,
                    "GRADIO_ANALYTICS_ENABLED": "False",
                    # the Gradio UI is the only caller of raw.githubusercontent.com,
                    # huggingface.co and api.gradio.app (0 external names without it)
                    "DOCLING_SERVE_ENABLE_UI": "false"}

#: #2755: services whose launch command changes offline. {service: [argv…]};
#: compose replaces `command` wholesale, so the module's own flags are repeated.
#: gotenberg: Chromium reached five Google addresses (39 packets: component
#: updater, safe browsing, push channel). Gotenberg exposes no per-switch Chromium
#: flags; its documented network control is --chromium-host-resolver-rules, which
#: Chromium applies to ITS OWN traffic as well as the page's: every host but
#: loopback resolves to nothing, so no packet leaves. The module's four
#: *-deny-private-ips flags are repeated (#2651). Online, the module compose refuses only
#: mtalk.google.com, via --chromium-deny-list (#2912, keeps the pinning
#: proxy); offline the resolver rule below blocks every host anyway, and this
#: wholesale command drops those deny-list entries (Gotenberg's default
#: file: deny applies again).
COMMAND_OVERRIDE = {
    "gotenberg": ["gotenberg", "--chromium-deny-private-ips",
                  "--api-download-from-deny-private-ips", "--webhook-deny-private-ips",
                  "--libreoffice-deny-private-ips",
                  "--chromium-host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE localhost , EXCLUDE 127.0.0.1"],
}

TELEMETRY_OFF = {
    # Open WebUI (ghcr.io/open-webui/open-webui). OFFLINE_MODE is the master
    # switch: env.py sets HF_HUB_OFFLINE=1 AND forces the GitHub version-update
    # check off. The remaining flags are the individually-documented switches
    # (Chroma ANONYMIZED_TELEMETRY, Scarf, universal DO_NOT_TRACK, transformers).
    "openwebui": {
        "OFFLINE_MODE": "true",
        "ENABLE_VERSION_UPDATE_CHECK": "false",
        "ANONYMIZED_TELEMETRY": "false",
        "SCARF_NO_ANALYTICS": "true",
        "DO_NOT_TRACK": "true",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
    },
    # Dify Python services (api / worker / worker-beat). CHECK_UPDATE_URL="" is
    # Dify's documented way to disable the updates.dify.ai version check (empty →
    # api/controllers/console/version.py returns local version, no fetch). Sentry
    # DSNs pinned empty (already the default) so nothing reports out.
    # #2073: since #1981 this image LOADS a model through huggingface_hub (the
    # YOLOX layout model for image attachments, baked into the image with the
    # spaCy model), so all four carry the HF belt too. The image's build guard
    # (modules/dify/verify-api-extras.py, OFFLINE_ENV) proves exactly this env.
    "dify-api":         {"CHECK_UPDATE_URL": "", "SCARF_NO_ANALYTICS": "true", "SENTRY_DSN": "", "API_SENTRY_DSN": "",
                         "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                         "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                         "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1"},
    "dify-worker":      {"CHECK_UPDATE_URL": "", "SCARF_NO_ANALYTICS": "true", "SENTRY_DSN": "", "API_SENTRY_DSN": "",
                         "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                         "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                         "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1"},
    # #2510: the dataset/indexing worker split out of dify-worker; same image,
    # same offline overlay.
    "dify-worker-dataset": {"CHECK_UPDATE_URL": "", "SCARF_NO_ANALYTICS": "true", "SENTRY_DSN": "", "API_SENTRY_DSN": "",
                         "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                         "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                         "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1"},
    "dify-worker-beat": {"CHECK_UPDATE_URL": "", "SCARF_NO_ANALYTICS": "true", "SENTRY_DSN": "", "API_SENTRY_DSN": "",
                         "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                         "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                         "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1"},
    # Help Center (#2223): its post-install documentation MIRROR (`wget --mirror`
    # of the upstream doc sites, hours) is the largest source of blocked egress
    # on an idle air-gapped box — 362 packets in 10 minutes on a test box under a
    # proven cut, from a service that was outside this belt. HELP_AUTOWARM=0 is
    # the module's own switch (core/help/app.py): the mirror thread does not
    # start and the pages serve the baked/local documentation. This stops the
    # BACKGROUND thread; an operator's explicit refresh (/api/refresh,
    # /admin/cache) may still try and fail visibly. app.py compares the string
    # explicitly (`!= "0"`) — "0" is truthy in Python, a bare truth test would
    # have ENABLED the mirror. gotenberg was the other talker (33 packets in
    # 600 s to five Google addresses incl. the 5228 push channel) and its
    # Chromium already runs with --disable-background-networking,
    # --safebrowsing-disable-auto-update, --disable-sync and --disable-pings;
    # the channel opens anyway, so there is no flag to set and it is NOT
    # belted here — the network layer is the answer, stated rather than faked.
    "razzfazz-help":    {"HELP_AUTOWARM": "0", "DO_NOT_TRACK": "1"},
    # #2267: FerretDB (monitor profile) reported 9 packets to its telemetry
    # beacon from an air-gapped box; the compose default is already off, the
    # belt names it so the overlay is the second, explicit line.
    "ferretdb":         {"FERRETDB_TELEMETRY": "disable", "DO_NOT_TRACK": "1"},
    # Dify web (Next.js): Next telemetry off + Scarf + web Sentry empty.
    "dify-web":         {"NEXT_TELEMETRY_DISABLED": "1", "SCARF_NO_ANALYTICS": "true", "SENTRY_DSN": "", "WEB_SENTRY_DSN": ""},
    # Dify plugin daemon: Sentry off + Scarf (marketplace fetches are user-driven,
    # not boot-time, and fail closed offline anyway — left as a feature, not here).
    # #2261: the daemon builds each plugin's Python environment with uv, and uv
    # RESOLVES against the index even with a warm cache unless it is told it is
    # offline — journey D on 2026.09-rc10 (air-gapped, cut armed) measured the
    # bundled cache staged, locked and used, and two of three plugins still
    # failing on `https://pypi.org/simple/<name>/` after 3×45 s, 428 packets
    # from the daemon to PyPI. UV_OFFLINE makes uv resolve from the seeded cache
    # only and fail fast, by name, on a genuine miss — for the `uv venv` step,
    # which inherits the container environment. The `uv pip install` step that
    # RESOLVES runs in an environment the daemon builds from scratch
    # (UV_CACHE_DIR + VIRTUAL_ENV only; measured on a test box from the spawned uv's
    # own /proc/<pid>/environ; 208 packets to PyPI with the env line alone), so
    # no container variable reaches it. What does reach it is uv's user config
    # file, searched under $HOME (/home/dify, the daemon user's home):
    # CONFIG_FILES below binds one carrying `offline = true` (written beside
    # this overlay, present only in offline mode, part of the compose config so
    # it survives container recreation; the image is upstream's, not ours).
    "dify-plugin-daemon": {"PLUGIN_SENTRY_ENABLED": "false", "PLUGIN_SENTRY_DSN": "", "SCARF_NO_ANALYTICS": "true",
                           "UV_OFFLINE": "1"},
    # #2264: the LLM Manager's router IS LiteLLM and was belted nowhere — it
    # fetched its model-cost map from raw.githubusercontent.com once a minute
    # under journey B's egress cut (80 packets, its own log naming the URL).
    # The cost-map belt every LiteLLM loader gets, plus the HF belt in case a
    # tokenizer is ever pulled for token counting. (The manager itself needs no
    # belt: it reads RAZZFAZZ_NETWORK_MODE, now forwarded by its compose.)
    "llm-manager-router": {"LITELLM_LOCAL_MODEL_COST_MAP": "True", "HF_HUB_OFFLINE": "1",
                           "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1"},
    # #4413: the opt-in Mac gateway runs the same LiteLLM image as the router;
    # the same cost-map belt (it loads no HuggingFace model).
    "llm-mac-gateway": {"LITELLM_LOCAL_MODEL_COST_MAP": "True"},
    # #4413: Onyx's API and background workers run LiteLLM; the same belt.
    "onyx-api": {"LITELLM_LOCAL_MODEL_COST_MAP": "True"},
    "onyx-background": {"LITELLM_LOCAL_MODEL_COST_MAP": "True"},
    # GPUStack (gpustack/gpustack, Python + huggingface_hub): the model-catalog /
    # download path is the WAN talker. HF_HUB_OFFLINE + the HF telemetry disable
    # stop huggingface_hub reaching out; offline registers models from local GGUFs
    # anyway (source=local_path), so this changes nothing about offline operation.
    # All three profile variants (llm / llm-legacy / llm-cpu) pull from HF.
    "gpustack":        {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1"},
    "gpustack-legacy": {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1"},
    "gpustack-cpu":    {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1"},
    # docling-serve (ghcr.io/docling-project/docling-serve-cpu) + its RQ worker.
    # docling loads its layout / OCR / figure-classifier / granite-docling VLM
    # models through huggingface_hub, which does an online revision-check on EVERY
    # convert unless HF_HUB_OFFLINE=1. That check SYN-hangs behind the egress
    # firewall (CloudFront :443) and stalls EVERY conversion until the TCP timeout —
    # the whole doc→JSON extraction times out before it ever reaches a model. The
    # models are pre-cached in the docling-models volume, so the flags simply make
    # docling use them directly. BOTH the API and the rq-worker (which runs the
    # actual convert) need it. (#184 offline gap — found on a customer's air-gapped box,
    # 2026-08-02: docling omitted from this list while gpustack/openwebui had it.)
    # #2755: a fresh offline install still sent 16 packets to GitHub from this
    # service. The weights are in the docling-models volume, so docling is told
    # WHERE they are (#3742: the module compose sets the same path on every box
    # since 2026.11-ga.5; before that it was "", and docling then resolved its own
    # cache and fetched what it did not find) and the Gradio UI's analytics ping is
    # off (GRADIO_ANALYTICS_ENABLED).
    "docling":           {**_HF_OFFLINE, **_DOCLING_OFFLINE},
    # #2332: speaches (STT/TTS) loads faster-whisper/piper through huggingface_hub and
    # reaches huggingface.co on model load even with the models on disk; under an egress
    # cut the load hangs (test box, 2026-09-20: STT stuck at ~1% CPU behind a HTTPS connect).
    # Never set at 2026.08-ga.15 either — a pre-existing air-gap gap, closed here.
    "speaches":          {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1"},
    "docling-rq-worker": {**_HF_OFFLINE, **_DOCLING_OFFLINE},
    # #3742: the one-shot that fetches docling's on-request models (granite-docling,
    # code/formula) from the Hub. Offline it must not try: it reads HF_HUB_OFFLINE
    # and exits 0 with the names it did not fetch.
    "docling-models-fetch": dict(_HF_OFFLINE),
    # Authentik (server + worker, ghcr.io/goauthentik/server): error reporting →
    # sentry.io (pinned off), the built-in update-check (off), and AVATARS=initials
    # so per-user avatar lookups do NOT fetch gravatar.com. GeoIP is NOT auto-
    # updated in this stack (no geoipupdate sidecar; the bundled DB is loaded as-is),
    # so there is no GeoIP fetch to disable here.
    "authentik-server": {"AUTHENTIK_ERROR_REPORTING__ENABLED": "false", "AUTHENTIK_DISABLE_UPDATE_CHECK": "true", "AUTHENTIK_AVATARS": "initials",
                        "AUTHENTIK_DISABLE_STARTUP_ANALYTICS": "true"},
    "authentik-worker": {"AUTHENTIK_ERROR_REPORTING__ENABLED": "false", "AUTHENTIK_DISABLE_UPDATE_CHECK": "true", "AUTHENTIK_AVATARS": "initials",
                        "AUTHENTIK_DISABLE_STARTUP_ANALYTICS": "true"},
    # cognee (#186): offline behaviour override (not telemetry) — do NOT auto-run
    # the ladybug/Kuzu 0.16->0.17 graph migration, which pip-installs the old+new
    # engines from PyPI. In offline mode it degrades to detect-and-warn with the
    # documented manual-recovery command, so an air-gapped box makes no egress.
    # #2143 (Journey B, test box, 2026-09-15): cognee loads its embedding tokenizer
    # through huggingface_hub, whose revision check does an HTTP HEAD for
    # `<model>/config.json` — even from /health. Behind the egress firewall that
    # SYN-hangs to the TCP timeout: /health measured 159.5 s as shipped vs 0.1 s
    # with HF_HUB_OFFLINE=1, against a 10 s healthcheck — so cognee was `unhealthy`
    # forever and the offline install failed with a registry-reach count of 0.
    # The docling entry above describes the identical class; cognee was the one
    # HuggingFace-loading service without the belt.
    "cognee": {"COGNEE_KUZU_AUTO_MIGRATE": "false", "TELEMETRY_DISABLED": "1",
               "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
               "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1",
               "LITELLM_LOCAL_MODEL_COST_MAP": "True"},
    # cognee-mcp runs the same code with the same imports; it was outside the
    # belt only because nobody had listed it.
    # #2755: and 42 packets to AWS from its telemetry client (cognee's
    # TELEMETRY_DISABLED, read in cognee/shared/utils.py). The module compose
    # sets it in every mode; the belt repeats it so offline never depends on it.
    "cognee-mcp": {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
                   "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1",
                   "LITELLM_LOCAL_MODEL_COST_MAP": "True", "TELEMETRY_DISABLED": "1",
                   "SCARF_NO_ANALYTICS": "true"},
    # #2755: pipelines runs `pip install <requirements>` for each pipeline file
    # (start.sh) and pip's own version check: 10 packets to PyPI/Fastly. With
    # PIP_NO_INDEX a satisfied requirement installs from what the image has and a
    # missing one fails at once, by name, instead of reaching out.
    "pipelines": {"PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1"},
    # crawl4ai imports litellm for its extraction strategies.
    "crawl4ai": {"DO_NOT_TRACK": "1", "LITELLM_LOCAL_MODEL_COST_MAP": "True"},
}

#: Every service that loads models or tokenizers through huggingface_hub. The
#: guard tests/unit/consistency/test_2143_* asserts each of these carries the
#: offline pair above — cognee was missing from the belt while this list lived
#: only in people's heads (#184 docling 2026-08-02, #2143 cognee 2026-09-15).
# cognee-mcp added #2173: it runs cognee's codebase with cognee's imports
# (huggingface_hub and transformers both present in the image, measured), so it
# loads the same way and was outside the belt only because nobody listed it.
# This list means "loads models or tokenizers", not "has the package".
# Dify: yes since #1981 (see the entry; #2073). crawl4ai: settled by #2176's
# measurement (H31).
HF_LOADERS = ("openwebui", "gpustack", "gpustack-legacy", "gpustack-cpu",
              "docling", "docling-rq-worker", "cognee", "cognee-mcp",
              "speaches",  # #2332: loads whisper/piper via huggingface_hub
              # #2264: the router (LiteLLM) — its cost-map fetch is the measured reach;
              # listed here so the #2143 guard keeps its HF belt too.
              "llm-manager-router",
              # #2073/#2176: since #1981 the Dify API image LOADS a model through
              # huggingface_hub (unstructured-inference's YOLOX layout model for
              # image attachments). It is baked into the image; the belt makes an
              # offline box refuse any other hub fetch fast instead of timing out.
              # dify-worker-beat never loads a model itself: it runs the SAME image
              # as the three loaders and is listed with them.
              "dify-api", "dify-worker", "dify-worker-dataset", "dify-worker-beat",
              # #3742: fetches docling's on-request models through huggingface_hub.
              "docling-models-fetch")

#: #2261: bind-mounted config files. {service: [(host_file_beside_the_overlay,
#: container_path, content)]}. The generator WRITES the host file before the
#: overlay names it — a bind whose source is missing makes docker create an
#: empty DIRECTORY at the target, which would break uv's config read.
UV_TOML_SIDECAR = "compose.offline.uv.toml"
SEARXNG_SETTINGS_SIDECAR = "compose.offline.searxng.yml"


#: #2755: SearXNG's default plugin set (searx/settings.yml) WITHOUT
#: `tracker_url_remover`. That plugin's `init()` downloads the ClearURLs rule
#: lists (cdn.jsdelivr.net, clearurls.xyz) at EVERY start - and `init()` runs for
#: a registered plugin whether it is active or not, so `active: false` would not
#: silence it. A `plugins:` key in settings.yml REPLACES the default dict
#: (searx/settings_loader.py), so leaving the plugin out of it is what stops the
#: fetch. Offline-only: online boxes keep the default set and the URL cleaning.
SEARXNG_OFFLINE_PLUGINS = (
    ("searx.plugins.calculator.SXNGPlugin", True),
    ("searx.plugins.infinite_scroll.SXNGPlugin", False),
    ("searx.plugins.hash_plugin.SXNGPlugin", True),
    ("searx.plugins.self_info.SXNGPlugin", True),
    ("searx.plugins.unit_converter.SXNGPlugin", True),
    ("searx.plugins.ahmia_filter.SXNGPlugin", True),
    ("searx.plugins.hostnames.SXNGPlugin", True),
    ("searx.plugins.time_zone.SXNGPlugin", True),
    ("searx.plugins.oa_doi_rewrite.SXNGPlugin", False),
    ("searx.plugins.tor_check.SXNGPlugin", False),
)


def _searxng_offline_settings():
    """#2755: the module's settings.yml with every internet engine off.

    SearXNG is a metasearch over public search engines; on an offline box there
    is nothing to ask, and its engines probed Wikipedia (8 packets). The sidecar
    keeps the module's settings (server, limiter, formats) and (a) keeps only the
    engines the file itself names, (b) marks each of them disabled, so the
    service starts and answers with no results instead of dialling out."""
    import os
    import re
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "modules", "search", "searxng", "settings.yml")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    names = re.findall(r"^  - name: (\S+)\s*$", text, re.M)
    keep = "use_default_settings:\n  engines:\n    keep_only:\n" + "".join("      - %s\n" % n for n in names)
    text = re.sub(r"^use_default_settings:.*?(?=^general:)", keep + "\n", text, count=1, flags=re.M | re.S)
    text = re.sub(r"^(\s+)enabled: true\s*$", r"\1disabled: true", text, flags=re.M)
    assert not re.search(r"^plugins:", text, re.M), "the module settings now carry plugins: - merge them"
    text += ("\n# No tracker_url_remover: its init() fetches the ClearURLs rule lists at start (#2755).\n"
             "plugins:\n" + "".join("  %s:\n    active: %s\n" % (n, "true" if a else "false")
                                   for n, a in SEARXNG_OFFLINE_PLUGINS))
    return ("# GENERATED by scripts/gen-offline-overlay.py (#2755) - offline mode only.\n"
            "# Every internet search engine is disabled: an offline box has nothing to query.\n" + text)


_UV_OFFLINE_TOML = (
    "# GENERATED by scripts/gen-offline-overlay.py (#2261) - offline mode only.\n"
    "# uv's user config: the plugin daemon's `uv pip install` runs in an\n"
    "# environment it builds from scratch, so only this file can tell uv the\n"
    "# box is offline (#2261). #2272: resolution comes from the wheelhouse the\n"
    "# package carries and post-install stages, and from NOTHING else - the\n"
    "# daemon's index (an auto-detected mirror by default) is never consulted,\n"
    "# so uv's per-index cache identity cannot hide the package's contents.\n"
    "offline = true\n"
    "\n"
    "[pip]\n"
    "no-index = true\n"
    "find-links = [\"/app/storage/cwd/.wheelhouse\"]\n")

CONFIG_FILES = {
    "searxng": [(SEARXNG_SETTINGS_SIDECAR, "/etc/searxng/settings.yml", _searxng_offline_settings())],
    # uv looks for its user config under $HOME: the daemon image runs as its `dify`
    # user with HOME=/home/dify (0.6.12; 0.6.10 ran as root with HOME=/root).
    "dify-plugin-daemon": [(UV_TOML_SIDECAR, "/home/dify/.config/uv/uv.toml", _UV_OFFLINE_TOML)],
}

#: Every service that imports `litellm`. LiteLLM fetches its model-cost map from
#: raw.githubusercontent.com at import unless LITELLM_LOCAL_MODEL_COST_MAP is
#: set, and falls back to a bundled copy — instantly on a REJECTing firewall,
#: after the full TCP timeout on a real blackhole.
#:
#: That is NOT a HuggingFace host, so HF_HUB_OFFLINE cannot reach it and the
#: #2143 belt could never have caught it. Measured on a test box against a true
#: blackhole (journey B, #2126), cognee /health steady state:
#:
#:     as shipped                 >= 200 s   unhealthy
#:     #2143 HF belt only          ~22 s     unhealthy (healthcheck timeout 10 s)
#:     HF belt + this variable     ~1.7 s    healthy in 15 s
#:
#: The membership is MEASURED, not assumed: `python -c "import litellm"` inside
#: every running container on a full box. It is wider than cognee — Dify's three
#: Python services and crawl4ai import it too — which is exactly why this list
#: exists instead of one more variable on one more service.
LITELLM_LOADERS = ("cognee", "cognee-mcp", "crawl4ai",
                   "dify-api", "dify-worker", "dify-worker-dataset", "dify-worker-beat",
                   # #2264: the router IS LiteLLM; it was belted nowhere.
                   "llm-manager-router",
                   # #4413: the opt-in Mac gateway (profile mac-llm) runs the
                   # same LiteLLM image and was belted nowhere either.
                   "llm-mac-gateway",
                   # #4413 review: Onyx's backend image runs LiteLLM too
                   # (LITELLM_EXTRA_BODY in modules/apps/onyx/compose.yml); it
                   # was missing from the measured list.
                   "onyx-api", "onyx-background")
#: #4413: since then every service in this list
#: also carries LITELLM_LOCAL_MODEL_COST_MAP=True as a FIXED value in its module
#: compose, in every network mode. The entries below repeat the identical value
#: so the offline belt never depends on the module file; they must never carry
#: another value (guard: tests/unit/consistency/
#: test_4413_every_litellm_loader_uses_the_bundled_price_list.py).

# Pure stdlib (no PyYAML) — emits deterministic YAML by hand for a fixed shape.
# =============================================================================
import argparse
import json
import os
import re
import subprocess
import sys


def _yq(value):
    """Quote a scalar for YAML double-quoted flow so every emitted env value is a
    STRING (unquoted `false`/`1`/`` would be parsed as bool/int/null and make
    `docker compose config` warn). Mirrors gen-corporate-proxy-overlay.py::_yq."""
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _run(cmd, env=None):
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=60, check=False, env=env
        )
        if out.returncode != 0:
            return None
        return out.stdout
    except (OSError, subprocess.SubprocessError):
        return None


def discover_services(explicit):
    """Services defined in the CURRENT compose model.

    Prefers caller-supplied --services (test-friendly, no docker); else asks
    `docker compose config --services`.
    """
    if explicit:
        return [s.strip() for s in explicit.split(",") if s.strip()]
    out = _run(["docker", "compose", "config", "--services"])
    if out is None:
        return []
    return [s.strip() for s in out.splitlines() if s.strip()]


#: #2778: `repo:tag@sha256:<64 hex>` (same rule as core/config/app/services/digest_pins.py).
_DIGEST_REF = re.compile(r"^(?P<tag>[^@\s]+)@sha256:[0-9a-f]{64}$")


def tag_of_digest_ref(ref):
    """The `repo:tag` of a digest-pinned ref, or None (no digest / no tag)."""
    m = _DIGEST_REF.match(ref or "")
    if not m or ":" not in m.group("tag").rsplit("/", 1)[-1]:
        return None
    return m.group("tag")


def digest_pinned_images(services):
    """{service: "repo:tag"} for every active service whose image is pinned by digest.

    `docker save` / `docker load` drop RepoDigests, so a `tag@digest` ref never
    resolves on a box whose images came from a package, and compose may not pull
    offline. The overlay points those services at the TAG; the digest is verified
    where it can be (at packaging, and as the package-recorded image id by
    `rzfz verify-images`). Rendered WITHOUT this overlay in COMPOSE_FILE, or a
    regeneration would see the rewritten tags and drop the rewrite.
    """
    env = dict(os.environ)
    cf = [e for e in env.get("COMPOSE_FILE", "").split(":") if e and e != "compose.offline.yml"]
    if cf:
        env["COMPOSE_FILE"] = ":".join(cf)
    out = _run(["docker", "compose", "config", "--format", "json"], env=env)
    if out is None:
        return {}
    try:
        cfg = json.loads(out)
    except ValueError:
        return {}
    wanted = set(services)
    res = {}
    for name, svc in (cfg.get("services") or {}).items():
        tag = tag_of_digest_ref((svc or {}).get("image"))
        if tag and name in wanted:
            res[name] = tag
    return res


def render(services, image_overrides=None):
    lines = []
    lines.append("# SPDX-License-Identifier: BUSL-1.1")
    lines.append("# Copyright © 2024–2026 razzfazz.ai GmbH – Member of SEQIS Group.")
    lines.append("# ==============================================================================")
    lines.append("# compose.offline.yml  —  GENERATED, DO NOT EDIT BY HAND (#184)")
    lines.append("# ==============================================================================")
    lines.append("# Regenerate with:  rzfz setup --network-mode --mode offline")
    lines.append("# Added to COMPOSE_FILE like the hardware device overlays. Present only when")
    lines.append("# RAZZFAZZ_NETWORK_MODE=offline. Box-local — never committed (.gitignore).")
    lines.append("#")
    lines.append("# `pull_policy: never` on every service: an air-gapped box uses the images it")
    lines.append("# already has (built/pulled once at install, or loaded from the package) and")
    lines.append("# NEVER reaches a registry at runtime. A missing image fails clear (compose")
    lines.append("# 'image not found') — surfaced up-front by `rzfz verify-images` — instead of")
    lines.append("# attempting a pull that would trip the customer firewall.")
    lines.append("#")
    lines.append("# A service whose image is pinned `tag@sha256:...` is pointed at the TAG here: a")
    lines.append("# package-loaded image carries no repo digest; `rzfz verify-images` checks it by")
    lines.append("# the image id the package recorded for that digest.")
    lines.append("#")
    lines.append("# Talker services ALSO get their vendor-documented telemetry / update-check /")
    lines.append("# analytics off-switch (offline-hardening): apps phone home on boot (GitHub /")
    lines.append("# CDN :443) which a customer firewall logs as noise. Offline-only + additive.")
    lines.append("# ==============================================================================")
    lines.append("")
    lines.append("services:")
    for svc in services:
        lines.append("  %s:" % svc)
        lines.append("    pull_policy: never")
        if image_overrides and svc in image_overrides:
            lines.append("    image: %s" % _yq(image_overrides[svc]))
        cmd = COMMAND_OVERRIDE.get(svc)
        if cmd:
            lines.append("    command:")
            for arg in cmd:
                lines.append("      - %s" % _yq(arg))
        env = TELEMETRY_OFF.get(svc)
        if env:
            lines.append("    environment:")
            for key, val in env.items():
                lines.append("      %s: %s" % (key, _yq(val)))
        files = CONFIG_FILES.get(svc)
        if files:
            lines.append("    volumes:")
            for host_file, container_path, _content in files:
                # relative to the compose project root, where the overlay lives
                lines.append("      - %s" % _yq("./%s:%s:ro" % (host_file, container_path)))
    lines.append("")
    return "\n".join(lines)


def write_sidecars(out_path, services):
    """Write every bind-mounted config file next to the overlay, BEFORE the
    overlay that names it exists (#2261). Returns the paths written."""
    import os
    outdir = os.path.dirname(os.path.abspath(out_path)) if out_path != "-" else os.getcwd()
    written = []
    for svc in services:
        for host_file, _container_path, content in CONFIG_FILES.get(svc, []):
            path = os.path.join(outdir, host_file)
            with open(path, "w") as f:
                f.write(content)
            written.append(path)
    return written


def main(argv=None):
    ap = argparse.ArgumentParser(description="Generate compose.offline.yml (#184)")
    ap.add_argument("--services", default="",
                    help="CSV of active service names (else `docker compose config --services`)")
    ap.add_argument("--out", default="compose.offline.yml")
    args = ap.parse_args(argv)

    services = discover_services(args.services)
    if not services:
        print("gen-offline-overlay: no services discovered "
              "(pass --services or run where `docker compose config` works)",
              file=sys.stderr)
        return 3

    text = render(services, digest_pinned_images(services))
    sidecars = write_sidecars(args.out, services)   # before the overlay names them (#2261)

    if args.out == "-":
        sys.stdout.write(text)
    else:
        with open(args.out, "w") as f:
            f.write(text)
        print("Wrote %s (%d service(s), pull_policy: never)"
              % (args.out, len(services)), file=sys.stderr)
        for p_ in sidecars:
            print("Wrote %s (bind-mounted config, #2261)" % p_, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
