# agyr — "agy resume": pick a saved agy conversation with fzf and resume it.
# `agy --conversation` / `-r` / `--resume` need an ID; this supplies one.
#
#   agyr                  pick a conversation, most recently modified first
#   agyr <query>          start fzf with <query> (matches title and location)
#   agyr <uuid> [args]    resume that ID directly, passing extra args to agy
#   agyr -c               resume the most recent conversation (agy -c)
#
# Lists every titled, idle conversation (subagents are untitled, live ones are
# hidden), including those synced from other hosts; see scripts/agy-sessions.
# The preview shows the prompts you sent in that conversation.
function agyr --description 'Pick an agy conversation with fzf and resume it'
    if test (count $argv) -gt 0
        switch $argv[1]
            case -h --help
                sed -n '2,11s/^# \{0,1\}//p' (functions --details agyr)
                return 0
            case -c --continue
                agy -c $argv[2..]
                return
        end
        if string match -rq '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' -- $argv[1]
            agy --conversation $argv
            return
        end
    end

    for tool in fzf agy-sessions
        if not command -q $tool
            echo "agyr: $tool not found on PATH" >&2
            return 1
        end
    end

    # Fields: id, age, modified, title, location. fzf shows 2.. and matches
    # title and location only, so a query never hits on the ID or the date.
    # --nth counts fields of the --with-nth view: 3,4 = title, location.
    # Terms combine across both, e.g. `pitch marketing`.
    set -l rows (agy-sessions)
    if test (count $rows) -eq 0
        echo "agyr: no idle, titled agy conversations" >&2
        return 1
    end

    set -l brain ~/.gemini/antigravity-cli/brain
    set -l pick (printf '%s\n' $rows | fzf \
        --delimiter '\t' --with-nth '2..' --nth '3,4' \
        --tiebreak index --layout reverse --tabstop 1 \
        --query "$argv" --prompt 'agy resume> ' \
        --preview "printf '%s\n%s\n\n' {4} {5}; jq -r 'select(.type==\"USER_INPUT\") | .content' $brain/{1}/.system_generated/logs/transcript.jsonl 2>/dev/null | head -c 6000" \
        --preview-window 'down,40%,wrap')
    or return 130

    agy --conversation (string split -f1 \t -- $pick)
end
