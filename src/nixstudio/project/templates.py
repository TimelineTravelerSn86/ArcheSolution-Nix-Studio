"""The flakes a new project can start from. ``@nixpkgs@`` is filled in from the settings."""

from __future__ import annotations

from nixstudio.project.models import Template

_HEAD = """{
  description = "@description@";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/@nixpkgs@";

  outputs =
    { nixpkgs, ... }:
    let
      forAllSystems =
        make:
        nixpkgs.lib.genAttrs [ "x86_64-linux" "aarch64-linux" ] (
          system: make nixpkgs.legacyPackages.${system}
        );
"""
_TAIL = """
      formatter = forAllSystems (pkgs: pkgs.nixfmt-tree);
    };
}
"""


def _flake(description: str, body: str) -> str:
    return _HEAD.replace("@description@", description) + body + _TAIL


_SHELL = _flake(
    "A development shell",
    """    in
    {
      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell {
          packages = [
            pkgs.git
            pkgs.jq
            pkgs.ripgrep
          ];
        };
      });
""",
)

_TOOL = _flake(
    "A command-line tool with a test",
    """      tool =
        pkgs:
        pkgs.writeShellApplication {
          name = "hello-tool";
          text = builtins.readFile ./hello.sh;
        };
    in
    {
      packages = forAllSystems (pkgs: {
        default = tool pkgs;
      });

      checks = forAllSystems (pkgs: {
        greets = pkgs.runCommand "greets" { } ''
          ${tool pkgs}/bin/hello-tool Nix | grep -q "Hello, Nix"
          touch $out
        '';
      });

      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell { packages = [ pkgs.shellcheck ]; };
      });
""",
)

_PYTHON = _flake(
    "A Python program",
    """    in
    {
      packages = forAllSystems (pkgs: {
        default = pkgs.writers.writePython3Bin "app" {
          libraries = [ pkgs.python3Packages.rich ];
        } (builtins.readFile ./app.py);
      });

      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell {
          packages = [
            (pkgs.python3.withPackages (p: [
              p.rich
              p.pytest
            ]))
          ];
        };
      });
""",
)

TEMPLATES = (
    Template(
        "shell",
        "Development shell",
        "Tools for a project, the same on every machine.",
        (("flake.nix", _SHELL),),
    ),
    Template(
        "tool",
        "Command-line tool",
        "A shell script packaged with Nix, with a check that tests it.",
        (("flake.nix", _TOOL), ("hello.sh", 'echo "Hello, ${1:-world}!"\n')),
    ),
    Template(
        "python",
        "Python program",
        "A script with a library dependency and a shell to work on it.",
        (
            ("flake.nix", _PYTHON),
            ("app.py", 'from rich import print\n\nprint("[bold]Hello[/bold] from Nix")\n'),
        ),
    ),
)
