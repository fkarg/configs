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

      # hid-parser (needed by solaar) caps flit_core below 4, but nixpkgs ships 4.
      # Same patch as https://github.com/NixOS/nixpkgs/pull/607160; drop once
      # that reaches the channel.
      pythonPackagesExtensions = prev.pythonPackagesExtensions ++ [
        (_: pyprev: {
          hid-parser = pyprev.hid-parser.overridePythonAttrs {
            postPatch = ''
              substituteInPlace pyproject.toml \
                --replace-fail "'flit_core >=3.2,<4'" "'flit_core'"
            '';
          };
        })
      ];

      # The Python project is named proton-vpn-gtk-app, so the metadata check
      # fails on pname. Same fix as https://github.com/NixOS/nixpkgs/pull/607213;
      # drop once that reaches the channel.
      proton-vpn = prev.proton-vpn.overrideAttrs {
        dontCheckPythonMetadata = true;
      };

      # Newer cargo moved the build-script output dir, so the pre-seeded nvtop
      # sources aren't found and the build tries to download them. Fixed by
      # https://github.com/NixOS/nixpkgs/pull/607267 (merged 2026-12-25); drop
      # once that reaches the channel.
      mission-center = prev.mission-center.overrideAttrs (old: {
        postPatch = builtins.replaceStrings
          [ "debug/build/native/" ]
          [ "debug/build/magpie-platform-linux/native/" ]
          old.postPatch;
      });

      # Backport Codex's system-library declarations from nixpkgs:
      # https://github.com/NixOS/nixpkgs/commit/16b463698a5b9f20881b6c5f1150ce37e2456db9
      codex = prev.codex.overrideAttrs (old: {
        buildInputs = (old.buildInputs or [ ]) ++ [
          final.aws-lc
          final.oniguruma
          final.sqlite
          final.zstd
        ];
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
