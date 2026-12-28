# Step 15: flake projects

Notebooks teach Nix one cell at a time. A developer works on a project: a folder with a
`flake.nix`, its locked inputs, and commands that build, run and check it. `nixstudio.project`
adds that, on top of the sandbox of the earlier steps.

A project is a folder `~/projects/<name>` in a sandbox. It can start from a template (a
development shell, a command-line tool with a check, a Python program) or be cloned from an
`https://` Git address.

| Route | What it does |
|---|---|
| `GET /api/projects/templates` | the starting points |
| `GET /api/projects?sandbox=` | the projects of a sandbox |
| `POST /api/projects` | `{name, template, sandbox}` |
| `POST /api/projects/import` | `{name, url, sandbox}`, clones in a terminal |
| `POST /api/projects/{name}/inspect` | outputs (`nix flake show`) and inputs (`nix flake metadata`) |
| `POST /api/projects/{name}/run` | `{action, output, sandbox}` |

`run` and `import` answer `{session, command}`. The command is **typed into a terminal session**
kept for that project: the person sees exactly what runs, the output is live, Ctrl+C stops it,
and it goes on when the page is closed. Actions are `build`, `run`, `develop`, `check`, `show`,
`update` and `format`. A build links its result at `~/result`, which the closure and diff
routes of the workspace read by default.

## Limits

- `inspect` stops after 90 seconds. The first download of nixpkgs can take longer: run `show`
  in the terminal, then inspect again. It writes `flake.lock`, as `nix flake show` does.
- Only outputs of the sandbox's own system are listed, and only those with plain names
  (letters, digits, `_ + ' -`), because a name is typed into a shell.
- Projects are started from `project_nixpkgs` (default `nixos-26.11`).
- A command is typed into whatever the project's terminal is running at that moment.
