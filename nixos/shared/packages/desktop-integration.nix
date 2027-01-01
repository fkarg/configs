{ pkgs, ... }:

{
  environment.systemPackages = with pkgs; [
    # desktop helpers
    gammastep
    feh
    screen-message
    baobab
    scrot
    shutter
    file-roller
    pavucontrol
    desktop-file-utils
    libnotify
    xdg-utils

    # desktop integration and hardware helpers
    networkmanagerapplet
    intel-gpu-tools
    libva-utils
  ];
}