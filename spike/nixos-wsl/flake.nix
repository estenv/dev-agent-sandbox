{
  description = "Spike: a NixOS WSL host for the sandbox, with in-place updates";
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";
    nixos-wsl.url = "github:nix-community/NixOS-WSL/release-26.11";
    nixos-wsl.inputs.nixpkgs.follows = "nixpkgs";
    # The previous release is the installed host that the test updates.
    nixpkgs-old.url = "github:NixOS/nixpkgs/nixos-26.05";
    nixos-wsl-old.url = "github:nix-community/NixOS-WSL/release-26.05";
    nixos-wsl-old.inputs.nixpkgs.follows = "nixpkgs-old";
  };
  outputs = { nixpkgs, nixos-wsl, nixpkgs-old, nixos-wsl-old, ... }:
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
      system.stateVersion = "26.05";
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
      environment.etc."sandbox-host-version".text = "${version}\n";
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
    build = nixpkgsInput: wsl: version: extra: (nixpkgsInput.lib.nixosSystem {
      inherit system;
      modules = [ wsl.nixosModules.default (host version) extra ];
    }).config.system.build;
    old = build nixpkgs-old nixos-wsl-old "1" { };
    new = build nixpkgs nixos-wsl "2" { };
    broken = build nixpkgs nixos-wsl "3" { virtualisation.podman.enable = false; };
    next = build nixpkgs nixos-wsl "5" { };
  in {
    packages.${system} = {
      old = old.toplevel;
      old-image = old.tarballBuilder;
      new = new.toplevel;
      new-image = new.tarballBuilder;
      next = next.toplevel;
      broken = broken.toplevel;
      # No init and no systemd, so WSL cannot boot it.
      unbootable = nixpkgs.legacyPackages.${system}.runCommand "unbootable-system" { } "mkdir $out";
    };
  };
}
