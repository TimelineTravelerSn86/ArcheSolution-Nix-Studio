"""The Nix functions that search a project's own nixpkgs.

``nix search`` evaluates every package and needs more memory than a sandbox has, so these look
at names first and evaluate only what matched. ``@term@`` and ``@base@`` are checked by the
caller: nothing but letters, digits and ``_ + - .`` gets in.
"""

from __future__ import annotations

PACKAGES = """pkgs:
let
  inherit (pkgs) lib;
  term = "@term@";
  base = @base@;
  rank = n:
    let l = lib.toLower n; in if l == term then 0 else if lib.hasPrefix term l then 1 else 2;
  found = builtins.filter (n: lib.hasInfix term (lib.toLower n)) (builtins.attrNames base);
  ranked = lib.sort (a: b: rank a < rank b || (rank a == rank b && a < b)) found;
  info = n:
    let
      got = builtins.tryEval (
        let
          p = base.${n};
          v = {
            name = n;
            version = toString (p.version or "");
            description = toString (p.meta.description or "");
          };
        in
        if lib.isDerivation p then builtins.deepSeq v v else null
      );
    in
    if got.success then got.value else null;
in
builtins.filter (x: x != null) (map info (lib.take 40 ranked))"""

OPTIONS = """pkgs:
let
  inherit (pkgs) lib;
  term = "@term@";
  eval = import (pkgs.path + "/nixos/lib/eval-config.nix") {
    system = null;
    modules = [ { nixpkgs.hostPlatform = pkgs.stdenv.hostPlatform.system; } ];
  };
  matches = builtins.filter (
    o: o.visible && !o.internal && lib.hasInfix term (lib.toLower o.name)
  ) (lib.optionAttrSetToDocList eval.options);
  rank = o:
    let n = lib.toLower o.name; in
    if n == term then 0
    else if lib.any (p: lib.hasPrefix p n) [ term "services.${term}." "programs.${term}." ] then 1
    else 2;
  ranked = lib.sort (
    a: b: rank a < rank b
      || (rank a == rank b && builtins.stringLength a.name < builtins.stringLength b.name)
  ) matches;
  info = o: {
    name = o.name;
    version = o.type or "";
    description =
      let d = o.description or ""; in
      if builtins.isString d then d else d.text or "";
  };
in
map info (lib.take 40 ranked)"""
