# agyr — "agy resume": pick a saved agy conversation with fzf and resume it.
# `agy --conversation` / `-r` / `--resume` need an ID; this supplies one.
#
#   agyr                  pick from all conversations, newest first
#   agyr <query>          start fzf filtered by <query> (title, date, ID)
#   agyr <uuid> [args]    resume that ID directly, passing extra args to agy
#   agyr -c               resume the most recent conversation (agy -c)
#
# The fzf preview shows the conversation's opening prompt from its transcript.
function agyr --description 'Pick an agy conversation with fzf and resume it'
    if test (count $argv) -gt 0
        switch $argv[1]
            case -h --help
                sed -n '2,8s/^# \{0,1\}//p' (functions --details agyr)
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

    if not command -q fzf
        echo "agyr: fzf not installed; use: agy conversations list" >&2
        return 1
    end

    # Rows look like: <uuid>  <size> <unit>  <date> <time>  <status>  <title>.
    # Reverse the age-sorted (oldest first) list so the newest is on top.
    set -l rows (agy conversations list --sort age --limit 0 2>/dev/null \
        | string match -r '^[0-9a-f]{8}-[0-9a-f-]{27}\s.*$' \
        | string replace -r '^(\S+)\s+\S+\s+\S+\s+(\S+ \S+)\s+(\S+)\s+(.*)$' '$1\t$2\t$3\t$4')
    if test (count $rows) -eq 0
        echo "agyr: no saved agy conversations" >&2
        return 1
    end

    set -l brain ~/.gemini/antigravity-cli/brain
    set -l pick (printf '%s\n' $rows[-1..1] | fzf \
        --delimiter '\t' --with-nth '2..' --nth '1..' --no-sort \
        --query "$argv" --prompt 'agy resume> ' \
        --preview "jq -r 'select(.type==\"USER_INPUT\") | .content' $brain/{1}/.system_generated/logs/transcript.jsonl 2>/dev/null | head -c 4000" \
        --preview-window 'down,40%,wrap')
    or return 130

    agy --conversation (string split -f1 \t -- $pick)
end
