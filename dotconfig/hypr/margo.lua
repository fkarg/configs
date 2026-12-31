hl.monitor({ output = "eDP-1", mode = "preferred", position = "0x0", scale = 1.175 })
hl.monitor({ output = "", mode = "preferred", position = "auto", scale = 1 })
hl.env("STEAM_FORCE_DESKTOPUI_SCALING", "1.175")
hl.config({ input = { touchpad = { natural_scroll = true, disable_while_typing = true } } })

-- Turn the laptop panel off while the 49" Philips is connected, or while the
-- lid is closed with any other external monitor. Hyprland then moves all
-- workspaces to the external monitor, and back once it is disconnected.
local function lid_closed()
    local f = io.open("/proc/acpi/button/lid/LID0/state")
    if not f then return false end
    local state = f:read("a")
    f:close()
    return state:find("closed") ~= nil
end

local function sync_panel()
    local panel, external, philips = false, false, false
    for _, m in ipairs(hl.get_monitors()) do
        if m.name == "eDP-1" then
            panel = true
        elseif m.name ~= "FALLBACK" then
            external = true
            philips = philips or m.description:find("PHL 49B2U5900", 1, true) ~= nil
        end
    end

    local want_panel = not (philips or (external and lid_closed()))
    if want_panel == panel then return end

    if want_panel and not external then
        -- With no active monitor left, hl.monitor() cannot bring the panel
        -- back; a full reload can (it re-runs the eDP-1 rule at the top).
        hl.exec_cmd("hyprctl reload")
    else
        hl.monitor({ output = "eDP-1", mode = "preferred", position = "0x0", scale = 1.175, disabled = not want_panel })
    end
end

-- Delayed so the lid state and monitor list have settled when we read them.
local function sync_panel_soon()
    hl.timer(sync_panel, { timeout = 300, type = "oneshot" })
end

hl.bind("switch:on:Lid Switch",  sync_panel_soon, { locked = true })
hl.bind("switch:off:Lid Switch", sync_panel_soon, { locked = true })
hl.on("monitor.added",   sync_panel_soon)
hl.on("monitor.removed", sync_panel_soon)
-- A reload re-enables the panel. Skip this without an external monitor:
-- sync_panel would then reload again, which could loop.
hl.on("config.reloaded", function()
    if #hl.get_monitors() > 1 then sync_panel_soon() end
end)
