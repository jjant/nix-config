{ pkgs, lib, ... }:
let
  revive = pkgs.stdenvNoCC.mkDerivation {
    name = "revive";
    src = ./.;
    dontConfigure = true;
    dontBuild = true;
    nativeBuildInputs = [ pkgs.makeWrapper ];
    installPhase = ''
      runHook preInstall
      install -Dm755 revive.py "$out/libexec/revive"
      makeWrapper ${lib.getExe pkgs.python3} "$out/bin/revive" \
        --add-flags "-I $out/libexec/revive" \
        --prefix PATH : ${lib.makeBinPath [ pkgs.tmux ]}
      runHook postInstall
    '';
    doInstallCheck = true;
    nativeInstallCheckInputs = with pkgs; [
      python3
      ruff
      tmux
    ];
    installCheckPhase = ''
      runHook preInstallCheck
      ruff check --no-cache revive.py revive_test.py
      python3 revive_test.py "$out/bin/revive"
      runHook postInstallCheck
    '';
  };
in
# Linux only: it reads /proc, and the sessions worth reviving run on the
# cloud desktops.
lib.mkIf pkgs.stdenv.hostPlatform.isLinux {
  home.packages = [ revive ];

  systemd.user = {
    services.revive-save = {
      Unit.Description = "Record which Claude sessions are open in tmux";
      Service = {
        Type = "oneshot";
        ExecStart = "${revive}/bin/revive save";
        # Where programs.tmux puts the server's socket (secureSocket).
        Environment = [ "TMUX_TMPDIR=%t" ];
      };
    };
    timers.revive-save = {
      Unit.Description = "Record open Claude sessions every minute";
      Timer = {
        OnActiveSec = "1min";
        OnUnitActiveSec = "1min";
        AccuracySec = "10s";
      };
      Install.WantedBy = [ "timers.target" ];
    };
  };
}
