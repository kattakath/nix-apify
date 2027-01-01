# Read by both `formatter` (nix fmt) and the `formatting` check, so they cannot disagree.
let
  # templates/actor's vendored Apify files stay byte-equal to upstream (checks.actor-template-upstream-drift),
  # so no formatter touches them. The list is templates/actor/UPSTREAM's plain and `+` lines (one source).
  upstream =
    builtins.filter
      (
        l:
        l != ""
        && !(builtins.elem (builtins.substring 0 1 l) [
          "#"
          "-"
        ])
      )
      (
        builtins.filter builtins.isString (
          builtins.split "\n" (builtins.readFile ./templates/actor/UPSTREAM)
        )
      );
  vendored = map (
    l: "templates/actor/${if builtins.substring 0 1 l == "+" then builtins.substring 1 (-1) l else l}"
  ) upstream;
in
{
  projectRootFile = "flake.nix";
  programs.nixfmt.enable = true;
  programs.ruff-format.enable = true;
  settings.global.excludes = [
    "flake.lock"
    "result"
    "result-*"
    # The plugin moved in from kattakath/skills as-is, and hooks/shellseg.py is held byte-identical
    # to kattakath/plugin-lib (checks.plugin-lib-parity): no formatter rewrites the plugin tree.
    "plugins/**"
  ]
  ++ vendored;
}
