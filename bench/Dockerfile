# Build environment for the unit-test evaluation. setup.sh passes the host user's IDs so that
# the container can write results into the bind-mounted bench/ directory on Linux hosts.
FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends build-essential cmake git lcov python3 ca-certificates libedit-dev jq && rm -rf /var/lib/apt/lists/*
ARG UID=1001
ARG GID=1001
RUN (getent passwd "$UID" >/dev/null && userdel -r "$(getent passwd "$UID" | cut -d: -f1)") || true; \
    getent group "$GID" >/dev/null || groupadd -g "$GID" bench; \
    useradd -m -u "$UID" -g "$GID" bench && mkdir -p /work && chown bench /work
USER bench
WORKDIR /work
