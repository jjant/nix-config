# nixpkgs overlays applied to every host's package set (../parts/hosts.nix for
# the Linux desks, ../hosts/mac-m1.nix for the Mac).
[
  # tmux 3.8 takes the whole server down, and every session with it, when the
  # current session or window is killed with `x` from choose-tree (prefix s /
  # prefix w): https://github.com/tmux/tmux/issues/5728. The fix sits on the
  # release_3.8a branch, which has no release yet, so carry that commit here.
  #
  # An overlay rather than `programs.tmux.package`, because the server is
  # started by whichever tmux runs first: tmux-sessionizer and the SSH-login
  # attach in fish.nix use `pkgs.tmux` directly.
  #
  # Tied to 3.8 exactly, so it drops out by itself once nixpkgs moves to a
  # release that has the fix; delete this overlay then.
  (_: prev: {
    tmux = prev.tmux.overrideAttrs (old: {
      patches =
        (old.patches or [ ])
        ++ prev.lib.optional (old.version == "3.8") (
          prev.fetchpatch {
            name = "tmux-tree-mode-kill-crash.patch";
            url = "https://github.com/tmux/tmux/commit/b81e0cf7385f200288ace416895c2931dc64b8bb.patch";
            hash = "sha256-eON/raxgfjw20NmfK22cYgHEt6M/NUi6XbCR71PoVRM=";
          }
        );
    });
  })
]
