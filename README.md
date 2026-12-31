# Arche, with Nix Studio

This repository contains two deliberately related projects:

- **Arche** is the reusable Python backend kernel: independent modules depend on contracts and
  are composed in one place. Its principles are executable checks, not just conventions
  (`docs/arche/principles.md`).
- **Nix Studio** is the application built on Arche: a real Nix learning and development workbench
  powered by **per-user Nix sandboxes** (`workspace`), **flake projects with structured job
  tracking and per-project build outputs** (`project`), **live Nix & Bash notebooks** (`notebooks`,
  `scope`), **dependency-closure analysis** (`closure`), **derivation diffs** (`diff`), **share
  links** (`share`), and **sign-in** (`auth`). An optional **simulated walkthrough terminal**
  (`terminal` + `catalog`) is also included strictly for offline / guided lessons with limited
  commands — open a Sandbox for real Nix.

Arche is the library; Nix Studio is the application layer that exercises the kernel in a
substantial real-world composition. Arche takes its name from ἀρχή, the *first principle*: the
design asks which few principles a whole system can be derived from, and then **checks that the
code obeys them**.

## Quick start

```sh
direnv allow                 # reproducible Nix dev shell (Python 3.14, uv -> .devenv/state/venv)
devenv up                    # API on http://127.0.0.1:8000  (docs at /docs, health at /health)
check                        # lint, types, principle audit, unit tests (what CI runs)
```

## Real sandbox image & split worker deployment

```sh
# 1. Build the purpose-built sandbox image (tmux, git, python3, jq, statix, deadnix, nixws-agent)
docker build -t nixstudio-sandbox:latest -f deploy/sandbox/Dockerfile deploy/sandbox

# 2. Apply egress firewall rules blocking RFC1918, loopback, and cloud metadata (169.254.169.254)
sudo deploy/workspace-firewall.sh

# 3. Run the isolated API + Worker + Redis (+ optional Postgres) topology
WORKER_TOKEN=$(openssl rand -hex 32) docker compose -f compose.worker.yaml up --build
```

For single-container local evaluation (simulated walkthrough + notebooks without Docker):

```sh
docker compose up --build                   # one container, data in a volume (docs/deploy.md)
```

## The seven principles, as commands

```sh
python -m arche check nixstudio.app:build_engine   # wire the system and audit P1-P7
python -m arche plan  nixstudio.app:build_engine --format mermaid
python -m arche lint  src/arche src/nixstudio --strict
python -m arche new   nixstudio.billing            # a module with the standard anatomy
python -m arche lock  nixstudio.app:build_engine   # write arche.lock: what this system is
python -m arche diff  old.lock arche.lock          # what changed, and does it break anything
python -m arche why   nixstudio.app:build_engine nixstudio.catalog arche.ext.database
python -m arche impact nixstudio.app:build_engine arche.ext.database   # what suffers if it fails
```

| | Principle |
|---|---|
| P1 | Depend on contracts, not on implementations |
| P2 | Every module has the same anatomy |
| P3 | Reserve, do not require |
| P4 | Compose in one place |
| P5 | Degrade, do not collapse |
| P6 | Be inspectable |
| P7 | Fail early and say why |

## Layout

```
src/arche/       the platform: core, engine, logging, settings, pool, limits, telemetry,
                 ext (database [SQLite + Postgres], redis), hosts (ASGI, FastAPI), audit, cli, scaffold
src/nixstudio/   the application: workspace (modular + worker/redis adapters), project (jobs + per-project results),
                 worker (isolated Docker RPC daemon), runner, scope, notebooks, share, nix, closure, diff,
                 catalog, terminal (simulated walkthrough), auth, api
deploy/          sandbox/ (Dockerfile + nixws-agent), worker/Dockerfile, Caddyfile, workspace-firewall.sh
docs/            nix-studio/step-1 ... step-16, arche/ (principles), deploy.md
tests/           unit, integration (Redis, stream disconnect), docker (real container/gVisor), real_nix
```

Programs sign in with an API token (`POST /api/auth/tokens` after signing in at a browser) and
send it as `Authorization: Bearer <token>`; see `docs/nix-studio/step-11.md`.
