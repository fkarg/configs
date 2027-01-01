# hypr-fix: repair the desktop after a Hyprland or DMS crash. Hyprland restarts
# in safe mode then, without hyprland.lua: US layout, none of our keybinds.
#
#   hypr-fix        # Neo layout + restart DMS (in a DMS session)
#   hypr-fix neo    # only the layout: German Neo
#   hypr-fix de     # only the layout: regular German
#   hypr-fix dms    # only restart DMS
function hypr-fix --description 'Restore keyboard layout and DMS after a Hyprland crash'
    switch "$argv"
        case ''
            hypr-fix neo; or return
            test "$HYPRLAND_SHELL" = dms; or return 0
            hypr-fix dms; or return
            # DMS reloads the Hyprland config a few seconds after starting, which
            # in safe mode resets the layout to US. Keep reapplying past that.
            for i in (seq 10)
                sleep 1
                hypr-fix neo >/dev/null; or return
            end
        case neo de
            set -l variant (string replace de '' -- $argv)
            # -i 0: a shell in tmux can still hold the crashed instance's signature.
            hyprctl -i 0 eval "hl.config({ input = { kb_layout = [[de]], kb_variant = [[$variant]] } })"
        case dms
            # After repeated crashes systemd refuses to start it until reset.
            systemctl --user reset-failed dms.service
            systemctl --user restart dms.service
        case '*'
            echo 'usage: hypr-fix [neo|de|dms]' >&2
            return 2
    end
end
complete -c hypr-fix -f -a 'neo de dms'
