-- mpv picks the first subtitle track in the preferred language, which is often
-- a "forced" one (foreign-language lines only) or a low-resolution DVD one.
-- Switch to a better track in the same language if the file has one. Many files
-- mark forced tracks only in the title, which mpv's subs-fallback-forced option
-- does not look at.
local function badness(track)
    if track.forced or (track.title or ""):lower():find("forced", 1, true) then return 2 end
    if track.codec == "dvd_subtitle" then return 1 end
    return 0
end

mp.register_event("file-loaded", function()
    -- Leave an explicit --sid or a resumed file's saved choice alone.
    if mp.get_property("options/sid") ~= "auto" then return end

    local sub = mp.get_property_native("current-tracks/sub")
    if not sub then return end

    local best = sub
    for _, track in ipairs(mp.get_property_native("track-list")) do
        if track.type == "sub" and track.lang == sub.lang and badness(track) < badness(best) then
            best = track
        end
    end
    if best.id ~= sub.id then mp.set_property_number("sid", best.id) end
end)
