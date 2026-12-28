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

_NIXOS = """{
  description = "A NixOS configuration";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/@nixpkgs@";

  outputs =
    { nixpkgs, ... }:
    {
      nixosConfigurations.server = nixpkgs.lib.nixosSystem {
        modules = [ ./configuration.nix ];
      };

      formatter.x86_64-linux = nixpkgs.legacyPackages.x86_64-linux.nixfmt-tree;
    };
}
"""

_CONFIGURATION = """{ pkgs, ... }:
{
  nixpkgs.hostPlatform = "x86_64-linux";
  boot.isContainer = true;

  services.openssh.enable = true;
  environment.systemPackages = [ pkgs.git ];

  system.stateVersion = "26.11";
}
"""

_IMAGE = _flake(
    "A container image",
    """    in
    {
      packages = forAllSystems (pkgs: {
        default = pkgs.dockerTools.buildLayeredImage {
          name = "hello-image";
          tag = "latest";
          config.Cmd = [ "${pkgs.hello}/bin/hello" ];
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
    Template(
        "nixos",
        "NixOS configuration",
        "A server described in Nix, which you can evaluate without installing it.",
        (("flake.nix", _NIXOS), ("configuration.nix", _CONFIGURATION)),
    ),
    Template(
        "image",
        "Container image",
        "Build a Docker image with Nix, then download it.",
        (("flake.nix", _IMAGE),),
    ),
)
