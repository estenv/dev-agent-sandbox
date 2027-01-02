{
  description = "The WSL distro that runs the sandbox on Windows, updated in place";
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";
    nixos-wsl.url = "github:nix-community/NixOS-WSL/release-26.11";
    nixos-wsl.inputs.nixpkgs.follows = "nixpkgs";
  };
  outputs = { nixpkgs, nixos-wsl, ... }:
  let
    system = "x86_64-linux";
    host = version: { config, pkgs, lib, ... }: let
      init = pkgs.writeScript "sandbox-host-init" ''
        #!${pkgs.bash}/bin/bash
        PATH=${pkgs.coreutils}/bin
        ${builtins.readFile ./boot-guard.sh}
        exec -a "$0" ${config.system.build.nativeUtils}/bin/systemd-shim "$@"
      '';
      run = pkgs.writeShellApplication {
        name = "sandbox-host-run";
        text = builtins.readFile ./run.sh;
      };
    in {
      # NixOS-WSL links /sbin/init to its shim, which starts the system that the profile names.
      system.activationScripts.sandboxHostInit = lib.stringAfter [ "shimSystemd" ] ''
        cp ${init} /sbin/init.new && chmod 755 /sbin/init.new && mv -fT /sbin/init.new /sbin/init
      '';
      system.stateVersion = "26.11";
      wsl.enable = true;
      wsl.defaultUser = "sandbox";
      wsl.extraBin = [ { src = "${run}/bin/sandbox-host-run"; } ];
      # Not 1000: WSL distros with the same user ID can break each other's user session.
      users.users.sandbox = { uid = 1717; linger = true; autoSubUidGidRange = true; };
      virtualisation.podman.enable = lib.mkDefault true;
      systemd.user.sockets.podman.wantedBy = [ "sockets.target" ];
      # Runs here, not from Windows: an editor's SSH connection can also be what starts an updated host.
      systemd.services.sandbox-host-confirm = {
        wantedBy = [ "multi-user.target" ];
        unitConfig.ConditionPathExists = "/var/lib/sandbox-host/previous";
        environment.PATH = lib.mkForce "/run/wrappers/bin:/run/current-system/sw/bin";
        serviceConfig.Type = "exec";
        script = "runuser -u sandbox -- sandbox-host-health && sandbox-host-update confirm";
      };
      environment.etc."sandbox-host-version".text = "${toString version}\n";
      environment.systemPackages = [
        pkgs.python3 pkgs.openssh pkgs.jq pkgs.util-linux pkgs.git pkgs.file pkgs.zstd pkgs.procps
        (pkgs.writeShellApplication {
          name = "sandbox-host-health";
          text = builtins.readFile ./health.sh;
        })
        (pkgs.writeShellApplication {
          name = "sandbox-host-update";
          text = builtins.readFile ./update.sh;
        })
      ];
      # Saves more than 1 GiB unpacked: GPU drivers and a copy of the nixpkgs source.
      hardware.graphics.enable = lib.mkForce false;
      nixpkgs.flake = { setNixPath = false; setFlakeRegistry = false; };
      nix.channel.enable = false;
      documentation.enable = false;
    };
    # A build is the next release after the one that this checkout pins.
    version = (builtins.fromJSON (builtins.readFile ./release.json)).version + 1;
    build = version: extra: (nixpkgs.lib.nixosSystem {
      inherit system;
      modules = [ nixos-wsl.nixosModules.default (host version) extra ];
    }).config.system.build;
    new = build version { };
  in {
    packages.${system} = {
      new = new.toplevel;
      new-image = new.tarballBuilder;
      # Later updates, for the tests.
      broken = (build (version + 1) { virtualisation.podman.enable = false; }).toplevel;
      # No init and no systemd, so WSL cannot boot it.
      unbootable = nixpkgs.legacyPackages.${system}.runCommand "unbootable-system" { } "mkdir $out";
      next = (build (version + 3) { }).toplevel;
    };
  };
}
