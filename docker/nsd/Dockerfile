FROM debian:trixie-slim

# "distro" installs whatever debian stable ships; any other value is an
# upstream release built from source, verified against the pinned sha256
# below (add new versions there and in the CI integration matrix)
ARG NSD_VERSION=distro

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        openssl \
    && if [ "${NSD_VERSION}" = "distro" ]; then \
        apt-get install -y --no-install-recommends nsd; \
    else \
        case "${NSD_VERSION}" in \
            4.15.4) sha256="74a095fdb774a157c8aec9009e440fc3d2ba94c4372ae9ed86588c1719d1df2f" ;; \
            *) echo "no pinned sha256 for NSD ${NSD_VERSION} - add it to docker/nsd/Dockerfile" >&2; exit 1 ;; \
        esac \
        && apt-get install -y --no-install-recommends curl build-essential pkg-config libssl-dev libevent-dev \
        && curl -fsSL "https://nlnetlabs.nl/downloads/nsd/nsd-${NSD_VERSION}.tar.gz" -o /tmp/nsd.tar.gz \
        && echo "${sha256}  /tmp/nsd.tar.gz" | sha256sum -c - \
        && tar -xzf /tmp/nsd.tar.gz -C /tmp \
        && cd "/tmp/nsd-${NSD_VERSION}" \
        && ./configure --with-libevent --disable-dnstap \
        && make -j"$(nproc)" \
        && make install \
        && cd / \
        && rm -rf /tmp/nsd.tar.gz "/tmp/nsd-${NSD_VERSION}"; \
    fi \
    && rm -rf /var/lib/apt/lists/*

COPY docker/nsd/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
