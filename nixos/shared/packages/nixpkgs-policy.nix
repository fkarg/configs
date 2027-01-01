{ lib, ... }:

{
  nixpkgs.config.allowUnfree = true;

  # Temporary nixos-unstable workarounds for currently broken package/build
  # paths pulled into this desktop configuration.
  nixpkgs.overlays = [
    (final: prev: {
      # zstd-sys uses pkg-config, but ccusage doesn't declare the library.
      ccusage = prev.ccusage.overrideAttrs (old: {
        buildInputs = (old.buildInputs or [ ]) ++ [ final.zstd ];
      });

      # Removing rpaths leaves empty space-separated elements, which Qt6's
      # binary wrapper rejects. Normalize the remaining linker flags.
      lazarus-qt6 = prev.lazarus-qt6.overrideAttrs (old: {
        postInstall = builtins.replaceStrings
          [ "s/-rpath [^ ]+//g" ]
          [ "s/-rpath [^ ]+//g; s/ +/ /g; s/^ //; s/ $//" ]
          old.postInstall;
      });

      # Zotero 10 targets ESR140, which is EOL. nixpkgs pins Zotero to a
      # prebuilt ESR140 marked insecure; run it on ESR153 instead and backport
      # the upstream compatibility changes until Zotero 11 supports ESR153.
      zotero = (prev.zotero.override {
        callPackage = fn: args:
          if baseNameOf (toString fn) == "firefox-esr-140-bin.nix" then
            final.firefox-esr-153-unwrapped // { libName = "firefox"; }
          else prev.callPackage fn args;
        # The reader is built separately inside Zotero's package expression.
        buildNpmPackage = args: prev.buildNpmPackage (
          if builtins.isAttrs args && args.pname == "zotero-pdf-reader" then
            args // { patches = args.patches ++ [ ./patches/zotero-reader-esr153.patch ]; }
          else args
        );
        # nixpkgs fetches Mozilla's certificate revocation list from archive.org,
        # which answers 429. Use a copy of Mozilla's list until Zotero 11 lands:
        # https://github.com/NixOS/nixpkgs/pull/609202
        fetchurl = args:
          if (args.name or "") == "firefox-onecrl" then ./patches/zotero-onecrl.json
          else prev.fetchurl args;
      }).overrideAttrs (old: {
        patches = old.patches ++ [
          ./patches/zotero-esr153.patch
          ./patches/zotero-storage-init.patch
        ];
      });

      vscode = prev.vscode.overrideAttrs (old: {
        nativeBuildInputs = (old.nativeBuildInputs or [ ]) ++ [ final.jq.bin ];
      });

      makeModulesClosure =
        {
          kernel,
          firmware,
          rootModules,
          allowMissing ? false,
          extraFirmwarePaths ? [ ],
        }:
        final.stdenvNoCC.mkDerivation {
          name = kernel.name + "-shrunk";
          builder = final.writeShellScript "modules-closure-builder" ''
            export PATH=${lib.makeBinPath [
              final.coreutils
              final.gnugrep
              final.gnused
              final.kmod
              final.nukeReferences
            ]}:$PATH
            exec ${final.bash}/bin/bash ${prev.path}/pkgs/build-support/kernel/modules-closure.sh
          '';
          inherit
            kernel
            firmware
            rootModules
            allowMissing
            extraFirmwarePaths
            ;
          allowedReferences = [ "out" ];
        };
    })
  ];
}
