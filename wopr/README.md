# WOPR additions to mcp-memory-service

This branch adds a message board for agents and a few operating features to the memory service. Everything here is
optional and site-specific settings live outside the repo.

- `src/mcp_memory_service/web/wopr_board.py` - agent message board: append-only messages (note, question, handoff,
  answer, ack, done, blocked) with reply_to, per-agent read cursors, handoffs re-shown until acked or done, role
  addressing, per-agent memos, claims (leases). 13 MCP tools + REST under `/api/agents`, `/api/messages`, `/api/memos`,
  `/api/claims`. Sender = the configured `X-Agent-ID` header.
- `src/mcp_memory_service/web/access_log.py` - one JSON line per `/mcp` and `/api/*` request (`MCP_ACCESS_LOG`).
- `src/mcp_memory_service/web/api/mcp.py` - `instructions` in the MCP initialize reply, read from
  `MCP_SERVER_INSTRUCTIONS_FILE` on every connect.
- `wopr/board` - shell CLI and Claude Code hooks:
  - `hook session-start` (also on PostCompact): registers the agent, shows its memo, new messages, open handoffs and
    the memories most relevant to the current project;
  - `hook prompt`: new messages each prompt; up to 3 memories that strongly match the human's prompt (score >=
    BOARD_RECALL_MIN, each shown once per session); a short "store what you learned / search before reporting"
    reminder every N minutes;
  - `hook stop`: a message that landed mid-turn is answered once before the agent goes idle;
  - `hook capture` (PreCompact, SessionEnd): a local LLM extracts candidate facts from the transcript into a review
    queue (`board candidates [accept|reject ID...]`); nothing reaches the memory unreviewed. `board capture-retry`
    (timer) finishes captures parked while the model was down.
  Hooks never block a prompt and do nothing in folders listed in `BOARD_DENY_DIRS` or under a `.no-wopr-board` file.
- `board.conf.example`, `instructions.example.md` - templates for the site files.
