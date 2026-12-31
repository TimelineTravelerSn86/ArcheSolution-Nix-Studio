{pkgs, ...}: {
  languages.python = {
    enable = true;
    package = pkgs.python314;
    venv.enable = true; # recommended by devenv so .devenv/state/venv is activated on shell entry
    uv = {
      enable = true;
      sync = {
        enable = true; # runs `uv sync` on shell entry
        allExtras = true;
        allGroups = true;
      };
    };
  };

  env = {
    PYTHONDONTWRITEBYTECODE = "1";
    PYTHONUNBUFFERED = "1";
  };
}
