# Step 14: what step 13 left open

## A package no longer floods the output

`nix-instantiate --eval --strict` on a package walks every attribute of it, and nixpkgs
packages refer back to themselves: thousands of deprecation warnings, then a stack overflow,
with the error cut off by the output limit. A cell that can produce a derivation (it says
`import`, `derivation` or `<...>`) is now passed to a small printer with `--arg`, so its own
line numbers are kept, and a derivation is shown as `type`, `name`, `drvPath` and `outPath`.
Other cells run exactly as before. Of stderr over the limit, the beginning **and the end** are
kept, because Nix prints the error last.

## The lock reaches Bash and terminals

A Bash cell of a locked notebook gets `NIX_PATH=nixpkgs=<store path>` and a system flake
registry that points `nixpkgs#...` at the same path. Neither is saved with the notebook's shell
state. `POST /api/workspace/sessions` takes an optional `notebook`, and the new terminal is
opened with that notebook's lock. `nix-env -iA nixpkgs.x` reads channels, and is not covered.

The cell itself is now given the store path too: Nix 2.20 refuses a URL under
`restrict-eval`, which broke every locked cell of the subprocess runner on that version.

## Out-of-date outputs

Each run records a fingerprint of what it was made from: the cell, its mode, the definitions
above it and the lock. When a notebook is read, a saved output whose fingerprint no longer
matches is marked `stale`, and every edit answers with the list of stale cells. Putting an
edit back makes the outputs current again. Every Nix cell below a changed definition is marked,
whether or not it uses the name. Bash shell state (variables set by earlier Bash cells) is not
part of the fingerprint.

## Old copies of nixpkgs

A store keeps the `runner_kept_pins` (3) locked copies used most recently; `nix-store --delete`
removes the others, and refuses any that something still uses. A copy downloaded only by a
terminal is not counted.

## A full server

Running a cell when `workspace_max_active` sandboxes are up answered 500. It now answers 429
with `Retry-After`, like the runner's own queue.
