# syntax=docker/dockerfile:1
#
# Purpose-built Nix Studio sandbox image.
# Bakes in HOME=/root, flakes config, tmux, git, python3, jq, statix, deadnix, and the typed
# nixws-agent helper so sandboxes start instantly with zero first-login downloads.
#
#   docker build -t nixstudio-sandbox:latest -f deploy/sandbox/Dockerfile deploy/sandbox
#
FROM nixos/nix:latest

ARG NIXPKGS_REF=github:NixOS/nixpkgs/nixos-unstable

ENV HOME=/root \
    USER=root \
    PATH="/usr/local/bin:/root/.nix-profile/bin:/nix/var/nix/profiles/default/bin:/nix/var/nix/profiles/default/sbin"

RUN mkdir -p /etc/nix /usr/local/bin /root/projects /root/.cache/nixws/jobs \
    && printf 'experimental-features = nix-command flakes\nfilter-syscalls = false\n' > /etc/nix/nix.conf \
    && nix --extra-experimental-features "nix-command flakes" profile add \
        --no-write-lock-file \
        --accept-flake-config \
        "${NIXPKGS_REF}#tmux" \
        "${NIXPKGS_REF}#python3" \
        "${NIXPKGS_REF}#jq" \
        "${NIXPKGS_REF}#statix" \
        "${NIXPKGS_REF}#deadnix" \
    && nix-collect-garbage --delete-old

COPY nixws_agent.py /usr/local/bin/nixws-agent
RUN chmod 0755 /usr/local/bin/nixws-agent \
    && printf '%s' '{"op":"ping"}' | nixws-agent

WORKDIR /root
CMD ["sleep", "infinity"]
