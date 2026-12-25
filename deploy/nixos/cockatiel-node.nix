{ config, pkgs, lib, ... }:
# Cockatiel placement node service (NixOS).
#
# Import this file from /etc/nixos/configuration.nix and put the node's runtime
# configuration (COCKATIEL_ENGINE_IP/PORT, COCKATIEL_NODE_TOKEN, cert paths,
# fingerprint, COCKATIEL_MODULE_PATHS, ...) in /etc/cockatiel/node.env (mode
# 0600). Build the binaries first:
#   cd /home/vulbyte/cockatiel
#   cargo build --release -p cockatiel-node --manifest-path cockatiel_engine-rs/Cargo.toml
#   cargo build --release --manifest-path modules/cockatiel_module-tts-rs/Cargo.toml
let
  repo = "/home/vulbyte/cockatiel";
  nodeBin = "${repo}/cockatiel_engine-rs/target/release/cockatiel-node";
  # Prebuilt C++-linked modules (TTS via sherpa-onnx) need libstdc++/libgcc at
  # runtime; Node/system modules may need ALSA/OpenSSL/zlib as well.
  runtimeLibs = lib.makeLibraryPath [
    pkgs.stdenv.cc.cc.lib
    pkgs.alsa-lib
    pkgs.openssl
    pkgs.zlib
    pkgs.ffmpeg
  ];
in {
  systemd.services.cockatiel-node = {
    description = "Cockatiel placement node";
    wantedBy = [ "multi-user.target" ];
    wants = [ "network-online.target" ];
    after = [ "network-online.target" "tailscaled.service" ];
    environment = {
      LD_LIBRARY_PATH = runtimeLibs;
      RUST_LOG = lib.mkDefault "info";
    };
    serviceConfig = {
      Type = "simple";
      User = "vulbyte";
      Group = "users";
      SupplementaryGroups = [ "audio" "video" ];
      WorkingDirectory = repo;
      EnvironmentFile = "/etc/cockatiel/node.env";
      ExecStart = nodeBin;
      Restart = "always";
      RestartSec = "5s";
      # Keep restarts gentle and avoid tight crash loops on misconfiguration.
      StartLimitIntervalSec = 60;
      StartLimitBurst = 10;
    };
  };
}
