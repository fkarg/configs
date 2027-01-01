-- mpv often picks a "forced" German track (foreign-language lines only) even
-- when a full one exists. Switch to the full track unless the audio is German,
-- where forced subtitles are what you want. Many files mark forced tracks only
-- in the title, which mpv's subs-fallback-forced option does not look at.
local function is_german(track)
    local lang = track.lang or ""
    return lang == "ger" or lang == "deu" or lang:find("^de%f[%A]") ~= nil
end

local function is_forced(track)
    return track.forced or (track.title or ""):lower():find("forced", 1, true) ~= nil
end

mp.register_event("file-loaded", function()
    -- Leave an explicit --sid or a resumed file's saved choice alone.
    if mp.get_property("options/sid") ~= "auto" then return end

    local sub = mp.get_property_native("current-tracks/sub")
    local audio = mp.get_property_native("current-tracks/audio")
    if not (sub and is_german(sub) and is_forced(sub)) then return end
    if audio and is_german(audio) then return end

    local full
    for _, track in ipairs(mp.get_property_native("track-list")) do
        if track.type == "sub" and is_german(track) and not is_forced(track) then
            -- DVD subtitles are low resolution, so only use them as a last resort.
            if not full or (full.codec == "dvd_subtitle" and track.codec ~= "dvd_subtitle") then
                full = track
            end
        end
    end
    if full then mp.set_property_number("sid", full.id) end
end)
