# Step 16: finishing the workbench (back end)

Search, problems, more templates, downloads, share links, live cell output and a safer terminal.

## API for the front end

Every route needs a signed-in account. Sandbox and project routes also need one that may use a
workspace. `sandbox` defaults to `main`.

| Route | Body or query | Answer |
|---|---|---|
| `DELETE /api/projects/{name}` | `?sandbox` | 204 |
| `POST /api/projects/{name}/rename` | `{sandbox, to}` | 204; 409 if taken |
| `POST /api/projects/{name}/search` | `{sandbox, kind: "packages" \| "options", term}` | `[{name, version, description}]`, at most 40. For options `version` is the type |
| `POST /api/projects/{name}/problems` | `{sandbox}` | `[{file, line, column, message}]`; `line` 0 if unknown |
| `GET /api/projects/{name}/jobs` | `?sandbox&status&limit` | recent build/command job records (`JobOut[]`) |
| `GET /api/projects/{name}/jobs/{job_id}` | `?sandbox` | status, exit code, `store_path`, `log_tail` |
| `POST /api/projects/{name}/jobs/{job_id}/cancel` | `{sandbox}` | cancel running job and return updated `JobOut` |
| `GET /api/projects/{name}/download` | `?what=source\|result&sandbox` | a file: `result` comes from `~/projects/{name}/result` |
| `DELETE /api/workspace/file` | `?path&sandbox` | 204; files only |
| `POST /api/workspace/file/rename` | `{sandbox, path, to}` | 204; never overwrites |
| `POST /api/notebooks/{id}/share` | | 201 `{token}` |
| `DELETE /api/notebooks/{id}/share` | | 204 |
| `GET /api/shared/{token}` | | `{title, cells: [{kind, source, mode, json_output}]}` |
| `POST /api/shared/{token}/copy` | | 201 `{notebook_id}` |

Changed:

- `POST /api/projects/{name}/run` takes two more actions, `lint` and `evaluate` (`output` is the
  configuration's name). It answers 409 when the project's terminal is busy.
- Outputs may have the kind `nixosConfigurations`. There are two more templates, `nixos` and `image`.
- `POST .../run/stream` now sends a sandbox cell's output while it runs. To stop a cell, abort
  the request: its processes are killed and nothing is saved.

Errors: 403 not allowed, 404 missing, 409 busy, taken or too large, 422 not accepted or Nix could
not read it, 429 server full.

A share token is returned once, because only its hash is stored. Making a new link ends the
old one. A link shows sources, never outputs.

## Settings

| Name | Default | |
|---|---|---|
| `project_download_mb` | 512 | largest download |
| `share_enabled` | true | share links |
| `workspace_build_sandbox` | false | **experimental**, see below |

## Sandboxed builds (experimental, not run under Docker or gVisor)

With `workspace_build_sandbox = true` and the `runsc` runtime, new containers get `SYS_ADMIN`
inside gVisor, `sandbox = true` and `sandbox-fallback = false`. Under any other runtime the
setting does nothing. Try it on a test server first. In a new sandbox this must succeed:

    nix build --impure --expr 'derivation { name = "probe"; system = builtins.currentSystem; builder = "/bin/sh"; args = [ "-c" "echo ok > $out" ]; }'

## Limits

- Search matches names, not descriptions. It uses the nixpkgs the project locks.
- `download?what=result` sends `~/projects/{name}/result`, strictly scoped per project.
- NixOS configurations can be evaluated, not booted: VM tests need KVM, which gVisor lacks.
- There is no language server; `problems` finds syntax errors and undefined names.
