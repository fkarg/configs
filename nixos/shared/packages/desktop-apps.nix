{ lib, pkgs, ... }:

{
  # without this, vlc claims video files
  xdg.mime.defaultApplications = lib.genAttrs [
    "video/x-matroska"
    "video/mp4"
    "video/webm"
    "video/quicktime"
    "video/mpeg"
    "video/x-msvideo"
    "video/vnd.avi"
    "video/mp2t"
    "video/ogg"
  ] (_: "mpv.desktop");

  environment.systemPackages = with pkgs; [
    # media and document tools
    vlc
    mpv  # tone-maps HDR video properly on SDR displays, unlike vlc
    klavaro
    pdftk

    # office and content creation
    libreoffice-stable
    languagetool
    tinymist
    gimp

    # browsers and desktop-entry providers
    # Keep browsers here when they should be selectable as system defaults.
    (chromium.override {
      commandLineArgs = "--ozone-platform-hint=auto --enable-features=WaylandWindowDecorations --enable-wayland-ime=true";
    })
    firefox
    (google-chrome.override {
      commandLineArgs = "--ozone-platform-hint=auto --enable-features=WaylandWindowDecorations --enable-wayland-ime=true";
    })
    tor-browser

    # communication
    discord
    telegram-desktop
    teams-for-linux
    element-desktop
    thunderbird
    signal-desktop
    karere  # gtk4 client for whatsapp
    protonmail-desktop
    proton-vpn

    # tailscale GUI
    trayscale

    # reading and presentations
    evince
    pdfpc

    # desktop applications
    seahorse
    kdePackages.dolphin
    kdePackages.kio-extras
    marktext
    obsidian
    vscode.fhs
    zotero
    subsurface

    # misc heavy applications
    proton-pass
    ollama
    lmstudio
    # ytmdesktop currently source-builds through Electron/Yarn and can stall
    # unattended NixOS upgrades when no cache substitute is available.
    # ytmdesktop
  ];
}
