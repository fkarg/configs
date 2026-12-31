# # put here:
# modify config for i3status-rs (battery, network)
# adapt fish/config (greet on tux)
# add /datadisk to fstab
#
# modify startup script:
# - setting background
{ config, lib, pkgs, ... }: with pkgs;

let
  powerBudget = pkgs.writeShellScript "margo-power-budget" ''
    set -eu
    exec 9>/run/lock/margo-power-budget.lock
    ${pkgs.util-linux}/bin/flock 9
    cpus=
    sustained=30000000
    burst=60000000
    if [ "''${1-}" != --reset ]; then
      read -r online < /sys/class/power_supply/ACAD/online
      profile=$(${pkgs.power-profiles-daemon}/bin/powerprofilesctl get)
      if [ "$online" = 0 ] && [ "$profile" = power-saver ]; then
        cpus=8-17
        sustained=15000000
        burst=20000000
      fi
    fi

    # Match LPMD's cgroup enforcement without a second profile-policy owner.
    # init.scope, kernel threads and IRQs remain outside these slices.
    for slice in system.slice user.slice machine.slice; do
      ${pkgs.systemd}/bin/systemctl set-property --runtime "$slice" "AllowedCPUs=$cpus"
    done

    # Apply both MSR and MMIO package limits; leave core/psys zones alone.
    for zone in /sys/devices/virtual/powercap/intel-rapl*/intel-rapl*:0; do
      [ -f "$zone/name" ] || continue
      read -r name < "$zone/name"
      [ "$name" = package-0 ] || continue
      for constraint in "$zone"/constraint_*_name; do
        read -r name < "$constraint"
        case "$name" in
          long_term) limit=$sustained ;;
          short_term) limit=$burst ;;
          *) continue ;;
        esac
        printf '%s\n' "$limit" > "''${constraint%_name}_power_limit_uw"
      done
      printf '1\n' > "$zone/enabled"
    done
    printf 'Applied CPU mask "%s", package limits %s/%s uW\n' "$cpus" "$sustained" "$burst"
  '';
  powerWatcherPython = pkgs.python3.withPackages (p: [ p.dbus-python p.pygobject3 ]);
in rec

{
  imports = [
    ../shared/desktops/hyprland-session.nix
    ../shared/policy/writeback.nix
    ../shared/programs/languagetool.nix
  ];

  nix.settings.experimental-features = [ "nix-command" "flakes" ];

  # Offload builds to jolly over the LAN (its nix.sshServe side lives in
  # jolly.nix). The nix-daemon connects as root, hence the dedicated
  # passphrase-less /root/.ssh/nix-builder key. When jolly is unreachable,
  # builds fall back to local after the short ConnectTimeout below.
  nix.distributedBuilds = true;
  nix.buildMachines = [{
    hostName = "jolly";
    sshUser = "nix-ssh";
    sshKey = "/root/.ssh/nix-builder";
    protocol = "ssh-ng";
    publicHostKey = "c3NoLWVkMjU1MTkgQUFBQUMzTnphQzFsWkRJMU5URTVBQUFBSU5RdENIeEpIRWc1cHlqUXlqenlVUFoxS0tzQTFaNTcvZmxzaEdKVlhrOVE=";
    systems = [ "x86_64-linux" "i686-linux" ];
    maxJobs = 16;
    speedFactor = 4;
    supportedFeatures = [ "benchmark" "big-parallel" "kvm" "nixos-test" ];
  }];
  # jolly fetches cache.nixos.org paths itself instead of margo uploading them
  nix.settings.builders-use-substitutes = true;
  # jolly as a LAN cache, preferred over cache.nixos.org (priority 40). Only
  # paths jolly itself substituted carry cache.nixos.org signatures, so its
  # own unsigned builds are not pulled from here.
  nix.settings.extra-substituters = [
    "ssh-ng://nix-ssh@jolly?ssh-key=/root/.ssh/nix-builder&priority=30&base64-ssh-public-host-key=c3NoLWVkMjU1MTkgQUFBQUMzTnphQzFsWkRJMU5URTVBQUFBSU5RdENIeEpIRWc1cHlqUXlqenlVUFoxS0tzQTFaNTcvZmxzaEdKVlhrOVE="
  ];
  programs.ssh.extraConfig = ''
    Host jolly
      HostName 192.168.178.75
      # match the host key nix pins under the name "jolly", not the IP
      HostKeyAlias jolly
      ConnectTimeout 3
  '';
  networking.networkmanager.wifi.scanRandMacAddress = true;
  # per-SSID MAC: stable on one network, unlinkable across networks
  networking.networkmanager.wifi.macAddress = "stable";

  services.displayManager = {
    gdm.enable = true;
    defaultSession = "hyprland";
  };

  services.gnome.gnome-keyring.enable = true;
  security.pam.services.gdm-password.enableGnomeKeyring = true;
  programs.ssh.startAgent = lib.mkForce false;

  environment.sessionVariables = {
    HYPRLAND_HOST_CONFIG = "${/home/pars/configs/dotconfig/hypr/margo.lua}";
    HYPRLAND_WAYBAR_CONFIG = "${config.users.users.pars.home}/.config/waybar/margo.jsonc";
    LIBVA_DRIVER_NAME = "iHD";
  };

  system.autoUpgrade = {
    enable = true;
    operation = "boot";
    allowReboot = false;
    channel = "https://nixos.org/channels/nixpkgs-unstable";
  };

  # `i915.enable_psr=1`:  force-enable psr (should be enabled default in >=5.14) to reach deeper suspend states on idle
  # `mem_sleep_default=deep`: 'shutdown' system and go to deep suspension instead of `s2idle`. This trades reduced energy consumption for increased resume time delay.
  # boot.kernelParams = [ "mem_sleep_default=deep" "nvme.noacpi=1" "mitigations=off" "fsck.mode=force" "fsck.repair=yes" "i915.enable_psr=1"];
  boot.kernelParams = [ "fsck.mode=force" "fsck.repair=yes"];
  # Make RAPL available before the boot-time power budget service runs.
  boot.kernelModules = [ "intel_rapl_msr" ];
  # boot.kernelParams = [ "mem_sleep_default=deep" ];
  # run `sudo powertop --auto-tune` on startup. Reduces power consumption on idle
  powerManagement.powertop.enable = true;
  # CPU power policy (EPP / platform profile); without it intel_pstate sits on balance_performance
  services.power-profiles-daemon.enable = true;
  # switch to power-saver on battery, back to balanced on AC
  services.udev.extraRules = ''
    SUBSYSTEM=="power_supply", KERNEL=="ACAD", ATTR{online}=="0", RUN+="${pkgs.power-profiles-daemon}/bin/powerprofilesctl set power-saver"
    SUBSYSTEM=="power_supply", KERNEL=="ACAD", ATTR{online}=="1", RUN+="${pkgs.power-profiles-daemon}/bin/powerprofilesctl set balanced"
  '';
  # Only battery + power-saver restricts ordinary work to E/LP-E CPUs 8-17
  # and the package to 15 W sustained / 20 W short-term. AC, balanced and
  # performance restore unrestricted slice masks and firmware's 30 W / 60 W.
  # RAPL uses hardware averaging windows, not an instantaneous/laptop-wide cap.
  systemd.services.margo-power-budget = {
    description = "Apply margo's battery-saver CPU placement and power budget";
    wantedBy = [ "multi-user.target" "power-profiles-daemon.service" "upower.service" ];
    requires = [ "power-profiles-daemon.service" "upower.service" ];
    after = [ "systemd-modules-load.service" "power-profiles-daemon.service" "upower.service" ];
    partOf = [ "power-profiles-daemon.service" "upower.service" ];
    serviceConfig = {
      ExecStart = "${powerWatcherPython}/bin/python3 ${./margo-power-profile-watch.py} ${powerBudget}";
      ExecStopPost = "${powerBudget} --reset";
      Restart = "on-failure";
      RestartSec = 2;
    };
  };
  powerManagement.resumeCommands = ''
    ${powerBudget}
  '';
  # sched_ext scheduler. --autopower follows the power-profiles-daemon profile
  # (set by the AC/battery udev rule above); lavd derives its core order from
  # CPPC highest_perf (P 0-7: 57, E 8-15: 36, LP-E 16-17: 25, no L3):
  # - power-saver (battery): compaction onto E-cores 8-15, then P 0-7, LP-E last
  # - balanced (AC): compaction onto P-cores first
  # - performance: no compaction, all cores
  # With compaction, tasks that benefit from a big core go to P-cores in
  # proportion to the active P/E capacity. --cpu-pref-order is not used: lavd
  # (<= 1.1.4) ignores its value. Do not combine with intel_lpmd.
  services.scx-loader = {
    enable = true;
    config = {
      default_sched = "scx_lavd";
      scheds.scx_lavd.auto_mode = [ "--autopower" ];
    };
  };

  fileSystems."/" =
    { device = "/dev/disk/by-uuid/ba2ef340-5436-4a5e-a39c-791de5bf38a7";
      fsType = "ext4";
    };

  boot.initrd.luks.devices."crypted".device = "/dev/disk/by-uuid/3b04250a-2b83-4498-a590-c2de44dd7b60";

  fileSystems."/boot" =
    { device = "/dev/disk/by-uuid/4135-4CBC";
      fsType = "vfat";
    };

  # Disk backing for zswap, stored on the encrypted root filesystem.
  swapDevices = [{
    device = "/var/lib/swapfile";
    size = 16 * 1024; # MiB (16 GiB)
  }];

  # Use the systemd-boot EFI boot loader.
  boot.loader.systemd-boot.enable = true;
  boot.loader.efi.canTouchEfiVariables = true;

  # networking
  networking.hostName = "margo";
  # networking.wireless.enable = true;  # Enables wireless support via wpa_supplicant.
  networking.networkmanager.enable = true;

  # The global useDHCP flag is deprecated, therefore explicitly set to false here.
  # Per-interface useDHCP will be mandatory in the future, so this generated config
  # replicates the default behaviour.
  # networking.useDHCP = false; # already set globally in default
  networking.interfaces.wlp170s0.useDHCP = true;
  # networking.useDHCP = true;

  # virtualisation.lxd.enable = true;
  virtualisation.docker.enable = true;
  virtualisation.docker.daemon.settings = {
    # `-p 8000:8000` binds localhost; published ports bypass the NixOS firewall
    ip = "127.0.0.1";
    default-address-pools = [
      {
        base = "112.30.0.0/16"; # mhm, might be too large.
        # bd train network: 172.18.0.0
        size = 24;
      }
    ];
  };

  # enable touchpad support
  services.libinput = {
    enable = true;
    touchpad.disableWhileTyping = true;
    touchpad.naturalScrolling = true;
  };

  # enable fingerprent sensor
  services.fprintd.enable = true;

  # bluetooth
  # $ bluetoothctl
  # [bluetooth] # power on
  # [bluetooth] # agent on
  # [bluetooth] # default-agent
  # [bluetooth] # scan on
  # ...put device in pairing mode and wait [hex-address] to appear here...
  # [bluetooth] # pair [hex-address]
  # [bluetooth] # connect [hex-address]
  hardware.bluetooth.enable = true;
  hardware.bluetooth.powerOnBoot = true; # powers up the default Bluetooth controller on boot
  services.blueman.enable = true;

  hardware.acpilight.enable = true;
  # hardware.pulseaudio.extraConfig = "load-module module-udev-detect use_ucm=0 tsched=0\nload-module module-echo-cancel source_name=noechosource sink_name=noechosink\nset-default-source noechosource\nset-default-sink noechosink";
  # hardware.pulseaudio.daemon.config = {
  #   # flat-volumes=no
  #   resample-method="speex-float-5";
  #   default-sample-rate = 48000;
  #   # resample-method = "src-sinc-best-quality";
  #   default-sample-format = "s16le";
  # };

  # imports =
  #   [
  #     /home/pars/vpn/vpn_config.nix
  #   ];


  # steam
  environment.systemPackages = with pkgs; [
    # (steam.override { extraPkgs = pkgs: [ mono gtk3 gtk3-x11 libgdiplus zlib ]; nativeOnly = true; }).run
    # (steam.override { extraPkgs = pkgs: [
    #     mono
    #     gtk3
    #     gtk3-x11
    #     libgdiplus
    #     zlib
    #     dbus
    #     glib
    #     atk
    #     cairo
    #     pango
    #     fontconfig
    #     libxcb
    #     mesa
    #     libva
    #     intel-media-driver
    #     vaapiIntel
    #     libvdpau-va-gl
    # ]; }).run
    # actually non-steam
    acpilight
    # lxd
    docker
    vscode.fhs
    zotero
    age
  ];

  programs.steam.package = pkgs.steam.override {
    extraPkgs = pkgs: with pkgs; [
        mono
        gtk3
        gtk3-x11
        libgdiplus
        zlib
        dbus
        glib
        atk
        cairo
        pango
        fontconfig
        libxcb
        mesa
        libva
        intel-media-driver
        intel-vaapi-driver
        libvdpau-va-gl
    ];
  };

  programs.steam.enable = true;
  # hardware.graphics.extraPackages = [ pkgs.amdvlk ]; # Vulkan driver for AMD
  hardware.steam-hardware.enable = true; # additional controller support

  services.pulseaudio.support32Bit = true;
  nixpkgs.config.allowUnfreePredicate = pkg: builtins.elem (lib.getName pkg) [
    "steam"
    "steam-original"
    "steam-unwrapped"
    "steam-run"
  ];
  # steam end

  # experiment to enable more hardware accel and lower power draw on videos?
  nixpkgs.config.packageOverrides = pkgs: {
    intel-vaapi-driver = pkgs.intel-vaapi-driver.override { enableHybridCodec = true; };
  };
  hardware.graphics = {
    enable = true;
    enable32Bit = true;
    extraPackages32 = with pkgs.pkgsi686Linux; [ libva ];
    extraPackages = with pkgs; [
      intel-media-driver # LIBVA_DRIVER_NAME=iHD
      # vaapiIntel         # LIBVA_DRIVER_NAME=i965 (older but works better for Firefox/Chromium)
      # vaapiVdpau
      intel-vaapi-driver
      vaapi-intel-hybrid
      libva-vdpau-driver
      libvdpau-va-gl
    ];
  };

  # firmware updates
  services.fwupd.enable = true;

  # printer
  services.printing.enable = true;
  services.printing.drivers = with pkgs; [
    gutenprint
    epson-escpr
    epson-escpr2
  ];

  environment.etc."X11/xorg.conf.d/20-intel.conf" = {
    text = ''
      Section "Device"
        Identifier "Intel Graphics"
        Driver "intel"
        Option "TearFree" "true"
        Option "AccelMethod" "sna"
        Option "SwapbuffersWait" "true"
      EndSection
    '';
  };


  # this disables nix-env ?
  # nix = {
  #   package = pkgs.nixFlakes; # or versioned attributes like nix_2_7
  #   extraOptions = ''
  #     experimental-features = nix-command flakes
  #   '';
  # };

  # Logitech receiver tools and the Solaar peripheral manager.
  hardware.logitech.wireless.enable = true;
  programs.solaar.enable = true;
}
