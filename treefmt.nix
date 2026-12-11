# Read by both `formatter` (nix fmt) and the `formatting` check, so they cannot disagree.
{
  projectRootFile = "flake.nix";
  programs.nixfmt.enable = true;
  programs.ruff-format.enable = true;
  settings.global.excludes = [
    "flake.lock"
    "result"
    "result-*"
  ];
}
