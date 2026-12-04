#!/bin/bash
# Adds the board hooks to Claude Code user settings (~/.claude/settings.json); keeps a backup; skips hooks already there.
# Usage: install-hooks.sh [path-to-board]   (default: `board` on the PATH)
set -e
B=${1:-$(command -v board)}; [ -x "$B" ] || { echo "board not found; pass its path"; exit 1; }
P=$HOME/.claude/settings.json; [ -f "$P" ] || echo '{}' > "$P"
cp -p "$P" "$P.bak-$(date +%Y%m%d-%H%M)-board"
python3 - "$P" "$B hook " <<'PY'
import json, sys
p, B = sys.argv[1], sys.argv[2]; d = json.load(open(p))
for ev, arg in {'SessionStart': 'session-start', 'PostCompact': 'session-start', 'UserPromptSubmit': 'prompt',
                'Stop': 'stop', 'PreCompact': 'capture', 'SessionEnd': 'capture'}.items():
    arr = d.setdefault('hooks', {}).setdefault(ev, [])
    if any(B in h.get('command', '') for e in arr for h in e.get('hooks', [])):
        continue
    arr.append({"hooks": [{"type": "command", "command": B + arg, "timeout": 6}]})
json.dump(d, open(p, 'w'), indent=2)
print("board hooks added to", p)
PY
