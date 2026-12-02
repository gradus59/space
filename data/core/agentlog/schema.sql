-- agentlog: journal of everything coding agents do (claude, pi, ...)
-- One row = one event. Raw payload is kept, so normalization can be recomputed (collect.py --renormalize).
-- Applied by collect.py whenever PRAGMA user_version is below SCHEMA_VERSION:
-- tables use IF NOT EXISTS, views are dropped and recreated, column additions live in collect.py (ADDED_COLUMNS).

PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS events (
    id            INTEGER PRIMARY KEY,
    ts            TEXT NOT NULL,     -- local time with offset, ISO 8601, ms
    agent         TEXT NOT NULL,     -- claude | pi | ...
    model         TEXT,              -- physical model that did the work, provider/model (pi: always)
    model_selection TEXT,            -- selected preset/virtual model (space-router/...), when routing hid `model`
    event         TEXT NOT NULL,     -- PreToolUse | PostToolUse | PostToolUseFailure | UserPromptSubmit | SessionStart | SessionEnd | PolicyDeny
    session_id    TEXT,
    tool_use_id   TEXT,              -- links PreToolUse with its PostToolUse
    cwd           TEXT,
    tool          TEXT,              -- native tool name (Read, Bash, read, bash, ...)
    action        TEXT,              -- normalized: read | write | edit | search | exec | fetch | mcp | agent | prompt | session | other
    target        TEXT,              -- what was touched: path, command, url, "pattern in path", prompt
    scope         TEXT,              -- human summary of the file part: "строки 1–20 из 350", "весь файл, 9 стр.", "+3 −1, строки 12–15"
    line_from     INTEGER,           -- read: first line read; edit: first changed line (new file numbering)
    line_to       INTEGER,           -- read: last line read;  edit: last changed line
    file_lines    INTEGER,           -- total lines in the file, when known
    added         INTEGER,           -- edit/write: lines added
    removed       INTEGER,           -- edit/write: lines removed
    diff          TEXT,              -- edit/overwrite: unified diff
    input_json    TEXT,              -- tool_input as JSON
    output_text   TEXT,              -- tool_response / error (truncated to MAX_TEXT)
    output_len    INTEGER,           -- full length before truncation
    output_sha256 TEXT,              -- hash of the full output
    ok            INTEGER,           -- 1 success, 0 failure, NULL n/a
    raw_json      TEXT               -- the rest of the payload (without tool_input / tool_response)
);

CREATE INDEX IF NOT EXISTS ix_events_ts      ON events(ts);
CREATE INDEX IF NOT EXISTS ix_events_agent   ON events(agent, ts);
CREATE INDEX IF NOT EXISTS ix_events_model   ON events(model, ts);
CREATE INDEX IF NOT EXISTS ix_events_sel     ON events(model_selection, ts);
CREATE INDEX IF NOT EXISTS ix_events_action  ON events(action, ts);
CREATE INDEX IF NOT EXISTS ix_events_session ON events(session_id, ts);
CREATE INDEX IF NOT EXISTS ix_events_tooluse ON events(tool_use_id);
CREATE INDEX IF NOT EXISTS ix_events_target  ON events(target);

-- Readable feed: results, prompts and sessions (PreToolUse rows hidden).
DROP VIEW IF EXISTS v_activity;
CREATE VIEW v_activity AS
SELECT id, ts, agent, model, model_selection, action, tool, target, scope, ok, session_id, cwd
FROM events
WHERE event <> 'PreToolUse'
ORDER BY id DESC;

-- Every successful file operation with what part of the file it touched.
DROP VIEW IF EXISTS v_file_ops;
CREATE VIEW v_file_ops AS
SELECT id, ts, agent, model, action, target AS path, scope,
       line_from, line_to, file_lines, added, removed, diff, session_id
FROM events
WHERE event LIKE 'PostToolUse%' AND ok = 1 AND action IN ('read', 'write', 'edit')
ORDER BY id DESC;

-- Per file: who read / wrote / edited it, how often, how many lines changed.
DROP VIEW IF EXISTS v_files;
CREATE VIEW v_files AS
SELECT target AS path, action, agent, model,
       COUNT(*) AS times, SUM(added) AS added, SUM(removed) AS removed,
       MIN(ts) AS first_ts, MAX(ts) AS last_ts
FROM events
WHERE event LIKE 'PostToolUse%' AND ok = 1 AND action IN ('read', 'write', 'edit')
GROUP BY target, action, agent, model
ORDER BY last_ts DESC;

-- Shell commands, the place where rg/grep/cat "running around" shows up.
DROP VIEW IF EXISTS v_shell;
CREATE VIEW v_shell AS
SELECT id, ts, agent, model, target AS command, cwd, ok, session_id
FROM events
WHERE event LIKE 'PostToolUse%' AND action = 'exec'
ORDER BY id DESC;

-- Calls that started but never finished: denied, interrupted or still running.
DROP VIEW IF EXISTS v_unfinished;
CREATE VIEW v_unfinished AS
SELECT p.id, p.ts, p.agent, p.model, p.tool, p.target, p.session_id
FROM events p
WHERE p.event = 'PreToolUse'
  AND p.tool_use_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM events q
                  WHERE q.tool_use_id = p.tool_use_id AND q.event LIKE 'PostToolUse%')
ORDER BY p.id DESC;

-- Blocked calls: which policy rule denied what (policy.yaml, collect.py --enforce).
DROP VIEW IF EXISTS v_denied;
CREATE VIEW v_denied AS
SELECT id, ts, agent, model, tool, action, target, cwd, session_id,
       json_extract(raw_json, '$.policy_rule') AS rule,
       json_extract(raw_json, '$.policy_reason') AS reason
FROM events
WHERE event = 'PolicyDeny'
ORDER BY id DESC;

PRAGMA user_version = 5;
