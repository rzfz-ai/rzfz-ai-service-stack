# llama-server CPU runtime — thin wrapper around
# ghcr.io/ggml-org/llama.cpp:server.
#
# Why a wrapper image instead of using ghcr.io/ggml-org/llama.cpp:server
# directly: same reason as llm/runners/llama-rocm/Dockerfile — operators
# want `--flag=value` (one UI row per backend_parameter) but upstream
# llama-server rejects that form. We drop the llama-server-shim onto PATH
# to translate. See llm/runners/llama-server-shim for details.
#
# In the upstream image, llama-server lives at /app/llama-server (the
# image's ENTRYPOINT defaults to it). We add /usr/local/bin/llama-server
# (the shim) and point it at /app/llama-server, so the name `llama-server`
# resolves to the shim through PATH.
#
# #2017: this paragraph used to say we ALSO override ENTRYPOINT to the shim.
# We do not, and must not — see the ENTRYPOINT line below. The two statements
# contradicted each other for as long as nothing depended on either.
#
# Build (context is llm/runners so the shared shim is reachable):
#   docker build -t llama-runner:b12110-cpu \
#       -f llm/runners/llama-cpu/Dockerfile llm/runners

# rzfz-os-upgrade-exempt: two build modes, neither runs an OS upgrade. (1) Default: digest-pinned upstream engine image (#1309, #1782). The digest IS the measured engine build (b12110 = llama.cpp v0.9.0: image label revision cd959bae99ff, version b12110, tag server-b12110, measured 2026-11-08); re-pinning is an engine bump with its own CPU acceptance run, not an OS refresh, so no apt upgrade runs on top of it. (2) Tarball mode (#3732, the experimental CPU target: LLAMA_CPP_TAG + LLAMA_CPP_SHA256): a digest-pinned plain ubuntu base plus apt-get install of the four runtime packages and the sha256-checked upstream release tarball, as the Vulkan runner does; the OS is refreshed by re-pinning the base digest, not by an apt upgrade at build time.
# #3403: the base is a build ARG so the experimental channel builds from the
# same file (runners.yaml passes LLAMA_CPU_BASE=<server-bNNNNN@sha256:...>). The
# default IS the stable pin; every value either side carries a digest — the
# runner-base guards resolve the ARG and check both (test_1309, test_2336).
ARG LLAMA_CPU_BASE=ghcr.io/ggml-org/llama.cpp:server@sha256:1145e8de3111dc9358c6d8daffb755c4cf8a862d93391c26ba521b9a810bbe3e
FROM ${LLAMA_CPU_BASE}

# #3732: the second, OPT-IN source — upstream's CPU release tarball, for a build
# that ghcr publishes no server image of (b12977 = llama.cpp v1.1.1: server-b12977
# -> 404, measured 2026-12-04). Both args empty (the default) = this RUN does
# nothing and the image is the server image above, exactly as before. Both set
# = install llama-<tag>-bin-ubuntu-x64.tar.gz, sha256-checked the way
# llama-vulkan/Dockerfile checks its tarball, into /app — the same layout the
# server image has, so the shim, LLAMA_SERVER_BIN and the driver argv do not
# change. That mode needs a plain OS base: runners.yaml passes the digest-pinned
# ubuntu:24.04 as LLAMA_CPU_BASE next to the two args, and the build refuses a
# base that already carries /app/llama-server (a half-configured target would
# otherwise ship the server image's binary under the tarball's tag).
# Runtime deps measured with readelf on the b12977 tarball: libgomp, libssl3 /
# libcrypto, libstdc++/libgcc_s (base); RUNPATH $ORIGIN finds the bundled .so.
ARG LLAMA_CPP_TAG=
ARG LLAMA_CPP_SHA256=
RUN set -eu; \
    if [ -z "${LLAMA_CPP_TAG}" ] && [ -z "${LLAMA_CPP_SHA256}" ]; then exit 0; fi; \
    if [ -z "${LLAMA_CPP_TAG}" ] || [ -z "${LLAMA_CPP_SHA256}" ]; then \
        echo "llama-cpu: tarball mode needs BOTH LLAMA_CPP_TAG and LLAMA_CPP_SHA256" >&2; exit 1; fi; \
    if [ -e /app/llama-server ]; then \
        echo "llama-cpu: tarball mode needs a plain OS base as LLAMA_CPU_BASE, not a llama.cpp server image" >&2; exit 1; fi; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        ca-certificates curl libgomp1 libssl3t64; \
    rm -rf /var/lib/apt/lists/*; \
    curl -fsSL "https://github.com/ggml-org/llama.cpp/releases/download/${LLAMA_CPP_TAG}/llama-${LLAMA_CPP_TAG}-bin-ubuntu-x64.tar.gz" \
        -o /tmp/llama.tar.gz; \
    echo "${LLAMA_CPP_SHA256}  /tmp/llama.tar.gz" | sha256sum -c -; \
    mkdir -p /app; \
    tar -xzf /tmp/llama.tar.gz -C /app --strip-components=1; \
    rm /tmp/llama.tar.gz; \
    test -x /app/llama-server

COPY llama-server-shim /usr/local/bin/llama-server
RUN chmod +x /usr/local/bin/llama-server
ENV LLAMA_SERVER_BIN=/app/llama-server

# #3930: the node asks llama.cpp's own memory projection (tools/fit-params,
# `llama-fit-params --fit-print on`) before it starts an engine. The release
# tarball ships the tool as its own binary; the ghcr server image carries it
# inside the multi-call `/app/llama` (`llama fit-params`). Either way it goes
# on PATH under the one name every runner uses; a base with neither fails here.
RUN set -eu; \
    if [ -x /app/llama-fit-params ]; then \
        ln -s /app/llama-fit-params /usr/local/bin/llama-fit-params; \
    elif [ -x /app/llama ]; then \
        printf '#!/bin/sh\nexec /app/llama fit-params "$@"\n' > /usr/local/bin/llama-fit-params; \
        chmod 0755 /usr/local/bin/llama-fit-params; \
    else \
        echo "llama-cpu: no fit-params tool in this llama.cpp build" >&2; exit 1; \
    fi

# LOAD-BEARING since #2017 — do not restore an entrypoint here.
#
# The caller is the node-agent, not GPUStack (that stopped being true at the
# #1447 cutover; the old comment here still said otherwise). The agent supplies
# the COMPLETE argv, program included: drivers/cpu.py passes
# binary="llama-server", which resolves to the shim copied above via PATH.
#
# So an entrypoint here would be prepended to an argv that already starts with
# the program — `llama-server llama-server --model …`. Before #2017 the driver
# passed no binary, this empty entrypoint left the container with NO program at
# all, and every engine died on `exec: "--model"`. Pinned by
# tests/unit/llm-node-agent/test_2017_every_llamacpp_driver_leads_with_the_binary.py.
ENTRYPOINT []

# Sanity check at build time
RUN /app/llama-server --version 2>&1 | head -3 || true
