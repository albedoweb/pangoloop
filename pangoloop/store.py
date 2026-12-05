"""The record of runs: one SQLite file with the telemetry of every run (numbers, states, times, sizes and the paths of the files
that hold the texts). Added December 3, 2026. The engine writes a run at its end (`record_end`), and
`pangoloop db sync` writes the runs made before, or the ones whose files changed. `pangoloop db path|sync|query|schema`.

Texts (prompts, transcripts, answers) and task files stay files; this file holds what an analysis needs: the run, its nodes,
workers, commands, reviews and requests as the run report (pangoloop/report.py) states them, the report whole as text, the
list of what could not be known, and per worker the events of its stream reduced to kinds, names and SIZES (no text of a
prompt, a tool input or a tool output). A number that is not known is NULL, never 0.

The schema is the list MIGRATIONS (numbered); opening an older file applies the missing ones, opening a newer one is refused.
DESCRIPTIONS says in one line what each table and view is for; `db schema` prints those lines.
"""
import argparse
import datetime
import json
import os
import re
import sqlite3
import sys
import time

import pangoloop
from pangoloop import paths, project, report, requests, status
from pangoloop.plan import parse_nodes

DB_FILE = 'pangoloop.db'
OFF_WORDS = ('none', 'off')
TOKEN_NAMES = ('input', 'output', 'cache_read', 'cache_write')
BATCH = 5000
LABEL_NAME = re.compile(r'^[A-Za-z0-9_-]+$')
LABEL_VALUE_LIMIT = 200


class StoreError(Exception):
    """A fault with a sentence for the person (a newer file, a refused statement)."""


# ---------------------------------------------------------------- the schema

TOKEN_COLUMNS = 'tokens_input INTEGER, tokens_output INTEGER, tokens_cache_read INTEGER, tokens_cache_write INTEGER'

MIGRATION_1 = [
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)",
    f"""CREATE TABLE runs (
        run_key INTEGER PRIMARY KEY, project TEXT NOT NULL, run TEXT NOT NULL, folder TEXT, plan TEXT, state TEXT, verdict TEXT,
        stop_reason TEXT, started TEXT, started_epoch REAL, ended TEXT, ended_epoch REAL, wall_seconds REAL, isolated INTEGER,
        base TEXT, result_branch TEXT, result_commit TEXT, landed INTEGER, runner TEXT, slot TEXT, cost_usd REAL,
        cost_partial INTEGER, reported_usd REAL, unattributed_usd REAL, {TOKEN_COLUMNS}, sessions INTEGER, model_calls INTEGER,
        rulings INTEGER, engine_version TEXT, report_version INTEGER, report_json TEXT, synced_at TEXT, synced_epoch REAL,
        events_synced INTEGER, UNIQUE (project, run))""",
    f"""CREATE TABLE run_labels (run_key INTEGER NOT NULL REFERENCES runs(run_key) ON DELETE CASCADE, name TEXT NOT NULL,
        value TEXT, PRIMARY KEY (run_key, name))""",
    f"""CREATE TABLE nodes (run_key INTEGER NOT NULL REFERENCES runs(run_key) ON DELETE CASCADE, node TEXT NOT NULL,
        position INTEGER, kind TEXT, role TEXT, state TEXT, reason TEXT, seconds REAL, repair_rounds INTEGER, sessions INTEGER,
        cost_usd REAL, cost_partial INTEGER, {TOKEN_COLUMNS}, depends_on TEXT, PRIMARY KEY (run_key, node))""",
    f"""CREATE TABLE workers (run_key INTEGER NOT NULL REFERENCES runs(run_key) ON DELETE CASCADE, worker TEXT NOT NULL,
        node TEXT, kind TEXT, model TEXT, provider TEXT, runner TEXT, started TEXT, started_epoch REAL, seconds REAL, exit INTEGER,
        ok INTEGER, limit_waits INTEGER, {TOKEN_COLUMNS}, cost_usd REAL, cost_source TEXT, model_calls INTEGER, folder TEXT,
        PRIMARY KEY (run_key, worker))""",
    """CREATE TABLE commands (run_key INTEGER NOT NULL REFERENCES runs(run_key) ON DELETE CASCADE, node TEXT, round INTEGER,
        position INTEGER, kind TEXT, what TEXT, started TEXT, seconds REAL, exit INTEGER)""",
    """CREATE TABLE reviews (run_key INTEGER NOT NULL REFERENCES runs(run_key) ON DELETE CASCADE, node TEXT, worker TEXT,
        round INTEGER, verdict TEXT)""",
    """CREATE TABLE requests (run_key INTEGER NOT NULL REFERENCES runs(run_key) ON DELETE CASCADE, id TEXT NOT NULL, node TEXT,
        worker TEXT, for_whom TEXT, state TEXT, asked_at TEXT, answered_at TEXT, answered_by TEXT, waited_seconds REAL,
        escalated INTEGER, question TEXT, answer TEXT, PRIMARY KEY (run_key, id))""",
    """CREATE TABLE worker_events (run_key INTEGER NOT NULL REFERENCES runs(run_key) ON DELETE CASCADE, worker TEXT NOT NULL,
        seq INTEGER NOT NULL, at REAL, kind TEXT, name TEXT, ok INTEGER, input_chars INTEGER, output_chars INTEGER,
        tokens_input INTEGER, tokens_output INTEGER, PRIMARY KEY (run_key, worker, seq))""",
    """CREATE TABLE missing (run_key INTEGER NOT NULL REFERENCES runs(run_key) ON DELETE CASCADE, field TEXT, reason TEXT)""",
    "CREATE INDEX runs_started ON runs(started_epoch)",
    "CREATE INDEX workers_model ON workers(model, provider)",
    "CREATE INDEX events_name ON worker_events(name, kind)",
    "CREATE INDEX commands_run ON commands(run_key, node)",
]

MIGRATION_2 = [
    """CREATE VIEW v_runs AS
        SELECT r.run_key, r.project, r.run, r.folder, r.plan, r.state, r.verdict, r.stop_reason, r.started, r.started_epoch,
               r.ended, r.ended_epoch, r.wall_seconds, r.isolated, r.base, r.result_branch, r.result_commit, r.landed, r.runner,
               r.slot, r.cost_usd, r.cost_partial, r.reported_usd, r.unattributed_usd, r.tokens_input, r.tokens_output,
               r.tokens_cache_read, r.tokens_cache_write, r.sessions, r.model_calls, r.rulings, r.engine_version,
               r.report_version, r.synced_at,
               COALESCE((SELECT json_group_object(l.name, l.value) FROM run_labels l WHERE l.run_key = r.run_key), '{}') AS labels
        FROM runs r""",
    """CREATE VIEW v_model_usage AS
        SELECT r.project, w.model, w.provider, COUNT(*) AS sessions, SUM(w.seconds) AS seconds,
               SUM(w.tokens_input) AS tokens_input, SUM(w.tokens_output) AS tokens_output,
               SUM(w.tokens_cache_read) AS tokens_cache_read, SUM(w.tokens_cache_write) AS tokens_cache_write,
               SUM(w.cost_usd) AS cost_usd, SUM(CASE WHEN w.cost_usd IS NULL THEN 1 ELSE 0 END) AS sessions_without_cost
        FROM workers w JOIN runs r ON r.run_key = w.run_key
        WHERE w.kind NOT IN ('script', 'spend')
        GROUP BY r.project, w.model, w.provider""",
    """CREATE VIEW v_node_kinds AS
        SELECT r.project, n.kind, n.role, COUNT(*) AS nodes,
               SUM(CASE WHEN n.repair_rounds > 0 THEN 1 ELSE 0 END) AS nodes_repaired,
               1.0 * SUM(CASE WHEN n.repair_rounds > 0 THEN 1 ELSE 0 END) / COUNT(*) AS share_repaired,
               SUM(n.seconds) AS seconds_sum, AVG(n.seconds) AS seconds_avg, SUM(n.cost_usd) AS cost_sum, AVG(n.cost_usd) AS cost_avg
        FROM nodes n JOIN runs r ON r.run_key = n.run_key
        GROUP BY r.project, n.kind, n.role""",
    """CREATE VIEW v_tools AS
        SELECT r.project, w.model, e.name AS tool, SUM(CASE WHEN e.kind = 'tool_call' THEN 1 ELSE 0 END) AS calls,
               SUM(CASE WHEN e.kind = 'tool_result' AND e.ok = 0 THEN 1 ELSE 0 END) AS failed_calls,
               AVG(CASE WHEN e.kind = 'tool_result' THEN e.output_chars END) AS avg_output_chars
        FROM worker_events e JOIN runs r ON r.run_key = e.run_key
             LEFT JOIN workers w ON w.run_key = e.run_key AND w.worker = e.worker
        WHERE e.kind IN ('tool_call', 'tool_result')
        GROUP BY r.project, w.model, e.name""",
]

MIGRATION_3 = [
    "ALTER TABLE workers ADD COLUMN events_reader TEXT",
    "ALTER TABLE workers ADD COLUMN tokens_source TEXT",
    "ALTER TABLE workers ADD COLUMN model_calls_stream INTEGER",
    "ALTER TABLE worker_events ADD COLUMN chunks INTEGER",
    """CREATE TABLE prices (model TEXT PRIMARY KEY, input REAL, output REAL, cache_read REAL, cache_write REAL, source TEXT)""",
    "DROP VIEW v_model_usage",
    """CREATE VIEW v_workers_priced AS
        SELECT x.*, CASE WHEN x.cost_usd IS NOT NULL THEN 'recorded' WHEN x.cost_estimated_usd IS NOT NULL THEN 'estimated' END
               AS cost_basis
        FROM (SELECT w.*, r.project, r.run, p.model AS price_model,
                     CASE WHEN p.model IS NOT NULL AND w.kind NOT IN ('script', 'spend')
                               AND (w.tokens_input IS NOT NULL OR w.tokens_output IS NOT NULL)
                          THEN (COALESCE(w.tokens_input, 0) * p.input + COALESCE(w.tokens_output, 0) * p.output
                                + COALESCE(w.tokens_cache_read, 0) * p.cache_read
                                + COALESCE(w.tokens_cache_write, 0) * p.cache_write) / 1000000.0 END AS cost_estimated_usd
              FROM workers w JOIN runs r ON r.run_key = w.run_key
                   LEFT JOIN prices p ON p.model = (SELECT p2.model FROM prices p2
                                                    WHERE substr(w.model, 1, length(p2.model)) = p2.model
                                                    ORDER BY length(p2.model) DESC LIMIT 1)) x""",
    """CREATE VIEW v_model_usage AS
        SELECT project, model, provider, COUNT(*) AS sessions, SUM(seconds) AS seconds,
               SUM(tokens_input) AS tokens_input, SUM(tokens_output) AS tokens_output,
               SUM(tokens_cache_read) AS tokens_cache_read, SUM(tokens_cache_write) AS tokens_cache_write,
               SUM(cost_usd) AS cost_usd,
               SUM(CASE WHEN cost_basis = 'estimated' THEN cost_estimated_usd END) AS cost_estimated_usd,
               SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS sessions_without_cost
        FROM v_workers_priced WHERE kind NOT IN ('script', 'spend') GROUP BY project, model, provider""",
    """CREATE VIEW v_model_usage_all AS
        SELECT model, provider, COUNT(*) AS sessions, SUM(seconds) AS seconds,
               SUM(tokens_input) AS tokens_input, SUM(tokens_output) AS tokens_output,
               SUM(tokens_cache_read) AS tokens_cache_read, SUM(tokens_cache_write) AS tokens_cache_write,
               SUM(cost_usd) AS cost_usd,
               SUM(CASE WHEN cost_basis = 'estimated' THEN cost_estimated_usd END) AS cost_estimated_usd,
               SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS sessions_without_cost
        FROM v_workers_priced WHERE kind NOT IN ('script', 'spend') GROUP BY model, provider""",
]

MIGRATION_4 = [
    """CREATE TABLE scope_checks (run_key INTEGER NOT NULL REFERENCES runs(run_key) ON DELETE CASCADE, node TEXT, position INTEGER,
        worker TEXT, who TEXT, scope TEXT, files_outside TEXT, enforced INTEGER, second_call INTEGER, fixed INTEGER,
        second_worker TEXT, still_outside TEXT, restored TEXT)""",
    """CREATE TABLE frozen_files (run_key INTEGER NOT NULL REFERENCES runs(run_key) ON DELETE CASCADE, path TEXT NOT NULL, node TEXT,
        PRIMARY KEY (run_key, path))""",
    "CREATE INDEX scope_checks_run ON scope_checks(run_key, node)",
]

MIGRATION_5 = [
    # what the engine records since the limits, slots and shared resources (all NULL when the run did not say)
    "ALTER TABLE runs ADD COLUMN landed_at TEXT",
    "ALTER TABLE runs ADD COLUMN landed_on TEXT",
    "ALTER TABLE runs ADD COLUMN run_seconds_limit REAL",
    "ALTER TABLE runs ADD COLUMN max_cost_usd_limit REAL",
    "ALTER TABLE nodes ADD COLUMN exclusive TEXT",
    "ALTER TABLE nodes ADD COLUMN exclusive_wait_seconds REAL",
    "ALTER TABLE nodes ADD COLUMN fix_rounds_limit INTEGER",
    "ALTER TABLE workers ADD COLUMN project_wait_seconds REAL",
    "ALTER TABLE commands ADD COLUMN started_epoch REAL",
    "ALTER TABLE reviews ADD COLUMN findings INTEGER",
    "ALTER TABLE requests ADD COLUMN no_answer_at TEXT",
    "DROP VIEW v_runs",
    """CREATE VIEW v_runs AS
        SELECT r.run_key, r.project, r.run, r.folder, r.plan, r.state, r.verdict, r.stop_reason, r.started, r.started_epoch,
               r.ended, r.ended_epoch, r.wall_seconds, r.isolated, r.base, r.result_branch, r.result_commit, r.landed, r.landed_at,
               r.landed_on, r.runner, r.slot, r.run_seconds_limit, r.max_cost_usd_limit, r.cost_usd, r.cost_partial, r.reported_usd,
               r.unattributed_usd, r.tokens_input, r.tokens_output, r.tokens_cache_read, r.tokens_cache_write, r.sessions,
               r.model_calls, r.rulings, r.engine_version, r.report_version, r.synced_at,
               COALESCE((SELECT json_group_object(l.name, l.value) FROM run_labels l WHERE l.run_key = r.run_key), '{}') AS labels
        FROM runs r""",
]

MIGRATION_6 = [
    # the queue of tasks (pangoloop/queue.py): written by the queue on every event, and by `db sync` from the events files
    """CREATE TABLE tasks (project TEXT NOT NULL, id TEXT NOT NULL, revision INTEGER NOT NULL, type TEXT, title TEXT, state TEXT,
        outcome TEXT, base TEXT, result_branch TEXT, result_commit TEXT, sealed_key TEXT, attempts INTEGER, first_at TEXT, last_at TEXT,
        entered TEXT, seconds_in TEXT, merge_facts TEXT, PRIMARY KEY (project, id, revision))""",
    """CREATE TABLE task_events (project TEXT NOT NULL, id TEXT NOT NULL, revision INTEGER NOT NULL, seq INTEGER NOT NULL, at TEXT,
        state TEXT, who TEXT, why TEXT, facts TEXT, PRIMARY KEY (project, id, revision, seq))""",
    "CREATE INDEX task_events_state ON task_events(state)",
    """CREATE VIEW v_task_runs AS
        SELECT r.project, a.value AS id, CAST(b.value AS INTEGER) AS revision, COALESCE(c.value, 'run') AS stage, r.run_key, r.run,
               r.state, r.verdict, r.wall_seconds, r.cost_usd, r.cost_partial, r.sessions, r.tokens_input, r.tokens_output,
               r.tokens_cache_read, r.tokens_cache_write,
               (SELECT SUM(n.repair_rounds) FROM nodes n WHERE n.run_key = r.run_key) AS repair_rounds,
               (SELECT SUM(x.cost_estimated_usd) FROM v_workers_priced x WHERE x.run_key = r.run_key AND x.cost_basis = 'estimated')
                   AS cost_estimated_usd
        FROM runs r JOIN run_labels a ON a.run_key = r.run_key AND a.name = 'task'
             JOIN run_labels b ON b.run_key = r.run_key AND b.name = 'revision'
             LEFT JOIN run_labels c ON c.run_key = r.run_key AND c.name = 'stage'""",
    """CREATE VIEW v_tasks AS
        SELECT t.*,
               (SELECT COUNT(*) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision) AS runs,
               (SELECT SUM(x.sessions) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision)
                   AS sessions,
               (SELECT SUM(x.tokens_input) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision)
                   AS tokens_input,
               (SELECT SUM(x.tokens_output) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision)
                   AS tokens_output,
               (SELECT SUM(x.cost_usd) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision)
                   AS cost_usd,
               (SELECT SUM(x.cost_usd) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision
                       AND x.stage = 'seal') AS cost_seal_usd,
               (SELECT SUM(x.cost_usd) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision
                       AND x.stage = 'run') AS cost_run_usd,
               (SELECT SUM(x.cost_usd) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision
                       AND x.stage = 'merge') AS cost_merge_usd,
               (SELECT SUM(x.cost_estimated_usd) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id
                       AND x.revision = t.revision) AS cost_estimated_usd,
               (SELECT SUM(x.repair_rounds) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision)
                   AS repair_rounds,
               (SELECT SUM(x.wall_seconds) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision
                       AND x.stage = 'seal') AS seconds_seal,
               (SELECT SUM(x.wall_seconds) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision
                       AND x.stage = 'run') AS seconds_run,
               (SELECT SUM(x.wall_seconds) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision
                       AND x.stage = 'merge') AS seconds_merge
        FROM tasks t""",
]

MIGRATION_7 = [
    # a cost is known only when every model session of the set has one: a run with no model session adds nothing and proves nothing
    "DROP VIEW v_tasks",
    "DROP VIEW v_task_runs",
    """CREATE VIEW v_task_runs AS
        SELECT r.project, a.value AS id, CAST(b.value AS INTEGER) AS revision, COALESCE(c.value, 'run') AS stage, r.run_key, r.run,
               r.state, r.verdict, r.wall_seconds, r.cost_usd, r.cost_partial, r.sessions, r.tokens_input, r.tokens_output,
               r.tokens_cache_read, r.tokens_cache_write,
               (SELECT SUM(n.repair_rounds) FROM nodes n WHERE n.run_key = r.run_key) AS repair_rounds,
               (SELECT SUM(x.cost_estimated_usd) FROM v_workers_priced x WHERE x.run_key = r.run_key AND x.cost_basis = 'estimated')
                   AS cost_estimated_usd,
               (SELECT COUNT(*) FROM workers w WHERE w.run_key = r.run_key AND w.kind NOT IN ('script', 'spend')) AS model_sessions,
               (SELECT COUNT(*) FROM workers w WHERE w.run_key = r.run_key AND w.kind NOT IN ('script', 'spend') AND w.cost_usd IS NULL)
                   AS sessions_without_cost
        FROM runs r JOIN run_labels a ON a.run_key = r.run_key AND a.name = 'task'
             JOIN run_labels b ON b.run_key = r.run_key AND b.name = 'revision'
             LEFT JOIN run_labels c ON c.run_key = r.run_key AND c.name = 'stage'""",
    """CREATE VIEW v_tasks AS
        SELECT t.*,
               (SELECT COUNT(*) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision) AS runs,
               (SELECT SUM(x.sessions) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision)
                   AS sessions,
               (SELECT SUM(x.tokens_input) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision)
                   AS tokens_input,
               (SELECT SUM(x.tokens_output) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision)
                   AS tokens_output,
               (SELECT CASE WHEN SUM(x.sessions_without_cost) = 0 AND SUM(x.model_sessions) > 0 THEN SUM(x.cost_usd) END
                FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision) AS cost_usd,
               (SELECT CASE WHEN SUM(x.sessions_without_cost) > 0 AND SUM(x.model_sessions) > SUM(x.sessions_without_cost) THEN 1
                            ELSE 0 END
                FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision) AS cost_partial,
               (SELECT CASE WHEN SUM(x.model_sessions) > SUM(x.sessions_without_cost) THEN SUM(x.cost_usd) END
                FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision) AS cost_known_usd,
               (SELECT SUM(x.model_sessions) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision)
                   AS model_sessions,
               (SELECT SUM(x.sessions_without_cost) FROM v_task_runs x
                WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision) AS sessions_without_cost,
               (SELECT CASE WHEN SUM(x.sessions_without_cost) = 0 AND SUM(x.model_sessions) > 0 THEN SUM(x.cost_usd) END
                FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision AND x.stage = 'seal')
                   AS cost_seal_usd,
               (SELECT CASE WHEN SUM(x.sessions_without_cost) = 0 AND SUM(x.model_sessions) > 0 THEN SUM(x.cost_usd) END
                FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision AND x.stage = 'run')
                   AS cost_run_usd,
               (SELECT CASE WHEN SUM(x.sessions_without_cost) = 0 AND SUM(x.model_sessions) > 0 THEN SUM(x.cost_usd) END
                FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision AND x.stage = 'merge')
                   AS cost_merge_usd,
               (SELECT SUM(x.cost_estimated_usd) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id
                       AND x.revision = t.revision) AS cost_estimated_usd,
               (SELECT SUM(x.repair_rounds) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision)
                   AS repair_rounds,
               (SELECT SUM(x.wall_seconds) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision
                       AND x.stage = 'seal') AS seconds_seal,
               (SELECT SUM(x.wall_seconds) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision
                       AND x.stage = 'run') AS seconds_run,
               (SELECT SUM(x.wall_seconds) FROM v_task_runs x WHERE x.project = t.project AND x.id = t.id AND x.revision = t.revision
                       AND x.stage = 'merge') AS seconds_merge
        FROM tasks t""",
]

MIGRATION_8 = [
    # the run's time split into what the limit counts and what it does not, and the reason a cost is not (wholly) known
    "ALTER TABLE runs ADD COLUMN waited_seconds REAL",
    "ALTER TABLE runs ADD COLUMN working_seconds REAL",
    "ALTER TABLE runs ADD COLUMN cost_unknown_reason TEXT",
    "DROP VIEW v_runs",
    """CREATE VIEW v_runs AS
        SELECT r.run_key, r.project, r.run, r.folder, r.plan, r.state, r.verdict, r.stop_reason, r.started, r.started_epoch,
               r.ended, r.ended_epoch, r.wall_seconds, r.waited_seconds, r.working_seconds, r.isolated, r.base, r.result_branch,
               r.result_commit, r.landed, r.landed_at, r.landed_on, r.runner, r.slot, r.run_seconds_limit, r.max_cost_usd_limit,
               r.cost_usd, r.cost_partial, r.cost_unknown_reason, r.reported_usd, r.unattributed_usd, r.tokens_input, r.tokens_output,
               r.tokens_cache_read, r.tokens_cache_write, r.sessions, r.model_calls, r.rulings, r.engine_version, r.report_version,
               r.synced_at,
               COALESCE((SELECT json_group_object(l.name, l.value) FROM run_labels l WHERE l.run_key = r.run_key), '{}') AS labels
        FROM runs r""",
]

MIGRATIONS = [(1, MIGRATION_1), (2, MIGRATION_2), (3, MIGRATION_3), (4, MIGRATION_4), (5, MIGRATION_5), (6, MIGRATION_6), (7, MIGRATION_7),
              (8, MIGRATION_8)]
LATEST = MIGRATIONS[-1][0]

DESCRIPTIONS = {
    'meta': 'key/value facts of the file; `schema_version` is the number of the last migration applied',
    'runs': 'one row per run (a project and a run name): state, times, result, cost, tokens, and the whole report as text',
    'run_labels': 'the labels a caller gave a run with `--label name=value` (which task, which purpose)',
    'nodes': 'one row per plan node: kind, role, state, time, repair rounds, cost, tokens, dependencies (JSON list)',
    'workers': 'one row per model session or script step: model, provider, time, tokens, cost, and its folder (the transcript)',
    'commands': 'every command the engine ran for a node: acceptance (with its round), script steps and the integration check (kind, start, seconds, exit status)',
    'reviews': 'the verdict of each review round of a review node, with the reviewer worker and the number of findings',
    'requests': 'the requests nodes made to a person or the coordinator, with their question and answer',
    'scope_checks': 'each check of a worker\'s change against its node\'s write scope: who, the files outside (JSON list), whether enforced, whether a second call fixed it',
    'frozen_files': 'the files a `freeze: yes` node froze, with the node (the run\'s `frozen` map)',
    'worker_events': 'per worker the events of its stream: kind, tool name, success, sizes in characters, tokens; no text',
    'missing': 'what the report could not state for a run, and why (a NULL somewhere has its reason here)',
    'v_runs': 'one row per run, without the report text, with its labels as one JSON object; `wall_seconds` is the whole time, `waited_seconds` the part in which every unfinished node waited for an answer (the run\'s time limit does not count it), `working_seconds` the rest; `cost_usd` is NULL when not known, with the reason in `cost_unknown_reason`',
    'prices': 'dollars per million tokens by model id or prefix, copied from [prices] of the configuration by every `db sync`',
    'v_workers_priced': 'each worker with its recorded cost, an estimate (tokens times the longest matching price) and which of them is the basis',
    'v_model_usage': 'per project, model and provider: sessions, seconds, tokens, recorded cost, estimated cost of the sessions with none, sessions without a recorded cost',
    'v_model_usage_all': 'the same as v_model_usage over all projects (a model once, whatever the run folders\' projects)',
    'v_node_kinds': 'per project, node kind and role: nodes, how many (share) needed a repair, sums and averages of seconds and cost',
    'tasks': 'one row per task revision of the queue (`pangoloop queue`): state, outcome, base and result commits, sealed key, attempts, the time of each state\'s first entry and the seconds spent in each (JSON), the merge\'s facts (JSON)',
    'task_events': 'the queue\'s event log of each task revision: time, new state (NULL for a note), who, why, and the facts of the step (JSON)',
    'v_task_runs': 'the runs that carry a task\'s labels, one row each: stage (seal, run or merge), state, verdict, seconds, cost, estimated cost, sessions, model sessions and those without a cost, tokens, repair rounds',
    'v_tasks': 'a task revision with its runs summed: sessions, tokens, cost (known only when every model session has a cost; else NULL, with the known part and the number of sessions without a cost), estimated cost, the cost of each stage on the same rule, repair rounds, seconds of each stage',
    'v_tools': 'per project, model and tool name: calls, failed calls, average size of the output in characters',
}


def schema_version(conn) -> int:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    except sqlite3.OperationalError:
        return 0
    try:
        return int(row[0]) if row else 0
    except (TypeError, ValueError):
        return 0


def retry(action, seconds: float = 30.0):
    """Calls `action` again while SQLite says the database is locked or busy (the busy timeout does not cover every case,
    such as the switch of a new file to WAL while another process does the same)."""
    end = time.time() + seconds
    while True:
        try:
            return action()
        except sqlite3.OperationalError as error:
            if not re.search(r'locked|busy', str(error)) or time.time() > end:
                raise
            time.sleep(0.05)


def migrate(conn, upto: int | None = None) -> None:
    """Brings the file up to migration `upto` (default the latest). A file made by a newer pangoloop is refused."""
    target = LATEST if upto is None else upto
    found = schema_version(conn)
    if found > LATEST:
        raise StoreError(f'this database has schema version {found}, but this pangoloop knows only up to {LATEST}; it was made '
                         'by a newer pangoloop: update pangoloop, or point PANGOLOOP_DB at another file')
    if found >= target:
        return
    retry(lambda: conn.execute('BEGIN IMMEDIATE'))
    try:
        found = schema_version(conn)   # another process may have done it while this one waited
        if found > LATEST:
            raise StoreError(f'this database has schema version {found}, but this pangoloop knows only up to {LATEST}')
        for number, statements in MIGRATIONS:
            if found < number <= target:
                for statement in statements:
                    conn.execute(statement)
                conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)", (str(number),))
        conn.execute('COMMIT')
    except BaseException:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        raise


def connect(path: str, upto: int | None = None) -> sqlite3.Connection:
    """Opens (and makes or brings up to date) the file: WAL journal, 30 seconds busy timeout, foreign keys on."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        conn.execute('PRAGMA busy_timeout = 30000')
        conn.execute('PRAGMA foreign_keys = ON')
        retry(lambda: conn.execute('PRAGMA journal_mode = WAL'))
        migrate(conn, upto)
    except BaseException:
        conn.close()
        raise
    return conn


def schema_lines(conn=None) -> list[str]:
    """The tables, their columns and the views, each with its one line (the text of `db schema` and of the reference)."""
    own = conn is None
    if own:
        conn = sqlite3.connect(':memory:')
        migrate(conn)
    try:
        lines = []
        for kind, title in (('table', 'tables'), ('view', 'views')):
            lines.append(f'{title}:')
            names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = ? AND name NOT LIKE 'sqlite_%' "
                                                    'ORDER BY rowid', (kind,))]
            for name in names:
                lines.append(f'  {name}: {DESCRIPTIONS.get(name, "")}')
                columns = [row[1] for row in conn.execute(f'PRAGMA table_info({name})')]
                lines.append('    ' + ', '.join(columns))
        return lines
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------- where the file is

def db_path(runs: str | None = None) -> str | None:
    """The file: $PANGOLOOP_DB, else `[paths] db` of the project's pangoloop.toml (relative to the project, `~` expanded), else
    `<runs folder>/pangoloop.db`. None when turned off (`none`)."""
    given = os.environ.get('PANGOLOOP_DB', '').strip()
    if given:
        return None if given.lower() in OFF_WORDS else os.path.abspath(os.path.expanduser(given))
    root = os.environ.get('PANGOLOOP_PROJECT', '').strip()
    if root:
        value = project.read_table(root, 'paths').get('db')
        if isinstance(value, str) and value.strip():
            if value.strip().lower() in OFF_WORDS:
                return None
            return os.path.abspath(os.path.join(root, os.path.expanduser(value.strip())))
    return os.path.join(os.path.abspath(runs or paths.runs_folder()), DB_FILE)


# ---------------------------------------------------------------- labels

def parse_labels(items: list[str]) -> dict[str, str]:
    """`name=value` items to a dict; a bad one raises ValueError with the sentence."""
    found: dict[str, str] = {}
    for item in items:
        name, separator, value = item.partition('=')
        if not separator or not LABEL_NAME.match(name):
            raise ValueError(f'bad label {item!r}: write name=value, the name of letters, digits, dashes and underscores')
        if not value or '\n' in value or '\r' in value or len(value) > LABEL_VALUE_LIMIT:
            raise ValueError(f'bad label {name!r}: the value is one line of 1 to {LABEL_VALUE_LIMIT} characters')
        if name in found:
            raise ValueError(f'bad label {name!r}: given twice')
        found[name] = value
    return found


# ---------------------------------------------------------------- writing a run

def now_text() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def flag(value) -> int | None:
    return None if value is None else int(bool(value))


def epoch_text(value) -> tuple[str | None, float | None]:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return datetime.datetime.fromtimestamp(value, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), float(value)
    return None, None


def project_of(folder: str, saved: dict, result: dict) -> str:
    """The project a run belongs to: the one its state names, else (a run folder `<p>/.pangoloop/runs/<name>`) that folder,
    else the runs folder itself. Never empty, so that (project, run) identifies a run."""
    for source in (saved, result):
        for key in ('project', 'repo'):
            if isinstance(source.get(key), str) and source[key]:
                return source[key]
    runs = os.path.dirname(folder)
    if os.path.basename(runs) == 'runs' and os.path.basename(os.path.dirname(runs)) == '.pangoloop':
        return os.path.dirname(os.path.dirname(runs))
    return runs


def tokens_of(block: dict | None) -> list:
    block = block or {}
    return [block.get(name) for name in TOKEN_NAMES]


COMMAND_KINDS = {'script step': 'script', 'integration check': 'integration'}   # the engine's words to the table's


def rows_of_run(folder: str, data: dict) -> dict:
    """Every table's rows (without the run key) for one run, from its report and the few facts the report does not carry."""
    facts = status.run_state(folder)
    saved, result = facts['saved'] or {}, facts['result'] or {}
    records = saved.get('records') if isinstance(saved.get('records'), list) else result.get('workers')
    started_of = {r.get('worker'): r.get('started') for r in records or [] if isinstance(r, dict)}
    try:
        plan_nodes = parse_nodes(status._text(os.path.join(folder, 'plan.md')) or '', strict=False)
    except Exception:
        plan_nodes = []
    deps = {node['id']: node.get('deps') for node in plan_nodes}
    asks = {item['id']: item for item in requests.load_requests(folder)}
    runner = data.get('runner')
    out: dict[str, list] = {key: [] for key in ('labels', 'nodes', 'workers', 'commands', 'reviews', 'requests', 'missing',
                                                 'scope_checks', 'frozen_files')}
    for name, value in (data.get('labels') or {}).items():
        out['labels'].append((name, value))
    for position, node in enumerate(data['nodes']):
        cost = node['cost']
        out['nodes'].append((node['id'], position, node['kind'], node['role'], node['state'], node['reason'], node['seconds'],
                             node['repair_rounds'], node['sessions'], cost['usd'], flag(cost['partial']),
                             *tokens_of(node['tokens']),
                             json.dumps(deps[node['id']]) if deps.get(node['id']) is not None else None,
                             json.dumps(node['exclusive']) if node.get('exclusive') else None, node.get('exclusive_wait_seconds'),
                             node.get('fix_rounds_limit')))
        for index, worker in enumerate(node['workers']):
            tag = worker['worker'] if worker['worker'] else f"{node['id']}#{index}"
            began, began_epoch = epoch_text(started_of.get(worker['worker']))
            where = os.path.join(folder, 'workers', str(tag))
            out['workers'].append((tag, node['id'], worker['kind'], worker['model'], worker['provider'], runner, began, began_epoch,
                                   worker['seconds'], worker['exit'], flag(worker['ok']), worker['limit_waits'],
                                   *tokens_of(worker['tokens']), worker['cost_usd'], worker['cost_source'], worker['model_calls'],
                                   where if os.path.isdir(where) else None, None,
                                   'record' if any(v is not None for v in tokens_of(worker['tokens'])) else None, None,
                                   worker.get('project_wait_seconds')))
        if node['kind'] == 'review':
            if isinstance(node.get('reviews'), list):   # the engine's own record: each verdict with its worker
                for number, item in enumerate(node['reviews']):
                    out['reviews'].append((node['id'], item.get('worker'), number, item.get('verdict'), item.get('findings')))
            else:   # a run of an engine that did not record it: the workers are matched only when their count agrees
                reviewers = [w['worker'] for w in node['workers'] if w['kind'] == 'review']
                verdicts = node['review_verdicts']
                for number, verdict in enumerate(verdicts):
                    out['reviews'].append((node['id'], reviewers[number] if len(reviewers) == len(verdicts) else None, number,
                                           verdict, None))
        if isinstance(node['commands'], list):
            for number, command in enumerate(node['commands']):
                began, began_epoch = epoch_text(command.get('started'))
                out['commands'].append((node['id'], command.get('round'), number, COMMAND_KINDS.get(command.get('kind'), command.get('kind')),
                                        command['what'], began, command['seconds'], command['exit'], began_epoch))
        for number, check in enumerate(node.get('scope_checks') or []):
            if not isinstance(check, dict):
                continue
            lists = [json.dumps(check[key]) if isinstance(check.get(key), list) else None
                     for key in ('files_outside', 'still_outside', 'restored')]
            out['scope_checks'].append((node['id'], number, check.get('worker'), check.get('who'), check.get('scope'), lists[0],
                                        flag(check.get('enforced')), flag(check.get('second_call')), flag(check.get('fixed')),
                                        check.get('second_worker'), lists[1], lists[2]))
        if node['integration'] and not isinstance(node['commands'], list):   # an older engine logged no command of a build node
            seconds = node['integration'].get('integrate_seconds')
            out['commands'].append((node['id'], None, 0, 'integration', 'integration ' + json.dumps(node['integration'], sort_keys=True),
                                    None, seconds if isinstance(seconds, (int, float)) else None, None, None))
    for path, who in (data.get('frozen') or {}).items():
        out['frozen_files'].append((path, who))
    for item in data['requests']:
        full = asks.get(item['id']) or {}
        out['requests'].append((item['id'], item['node'], item['worker'], item['for'], item['state'], item['asked_at'],
                                item['answered_at'], item['answered_by'], item['waited_seconds'], flag(item['escalated']),
                                full.get('request'), full.get('answer'), item.get('no_answer_at')))
    for entry in data['missing']:
        field, separator, reason = entry.partition(': ')
        out['missing'].append((field, reason if separator else None))
    out['project'] = project_of(folder, saved, result)
    return out


RUN_COLUMNS = ('folder', 'plan', 'state', 'verdict', 'stop_reason', 'started', 'started_epoch', 'ended', 'ended_epoch',
               'wall_seconds', 'isolated', 'base', 'result_branch', 'result_commit', 'landed', 'runner', 'slot', 'cost_usd',
               'cost_partial', 'reported_usd', 'unattributed_usd', 'tokens_input', 'tokens_output', 'tokens_cache_read',
               'tokens_cache_write', 'sessions', 'model_calls', 'rulings', 'engine_version', 'report_version', 'report_json',
               'synced_at', 'synced_epoch', 'events_synced', 'landed_at', 'landed_on', 'run_seconds_limit', 'max_cost_usd_limit',
               'waited_seconds', 'working_seconds', 'cost_unknown_reason')


def run_values(folder: str, data: dict, synced_epoch: float) -> list:
    cost, tokens = data['cost'], data['tokens']
    began, ended = report.parse_time(data['started']), report.parse_time(data['ended'])
    return [folder, 'plan.md', data['state'], data['verdict'], data['stop_reason'], data['started'], began, data['ended'], ended,
            data['wall_seconds'], flag(data['isolated']), data['base'], data['result_branch'], data['result_commit'],
            flag(data['landed']), data['runner'], None if data.get('slot') is None else str(data['slot']), cost['usd'], flag(cost['partial']), cost['reported_usd'],
            data['unattributed_usd'], *tokens_of(tokens), data['sessions'], data['model_calls'], data['rulings'],
            pangoloop.__version__, data['report_version'], json.dumps(data), now_text(), synced_epoch, 0,   # events_synced: set once the streams are in
            data.get('landed_at'), data.get('landed_on'), (data.get('limits') or {}).get('run_seconds'),
            (data.get('limits') or {}).get('max_cost_usd'),
            data.get('waited_seconds'), data.get('working_seconds'), cost.get('why_unknown')]


CHILDREN = ('run_labels', 'nodes', 'workers', 'commands', 'reviews', 'requests', 'missing', 'scope_checks', 'frozen_files')


def write_rows(conn, folder: str, data: dict, rows: dict, synced_epoch: float, events: bool) -> int:
    """One short transaction: the run's row is replaced and every child row of it with it."""
    name = data['run']
    retry(lambda: conn.execute('BEGIN IMMEDIATE'))
    try:
        marks = ', '.join('?' * (len(RUN_COLUMNS) + 2))
        update = ', '.join(f'{column} = excluded.{column}' for column in RUN_COLUMNS)
        conn.execute(f'INSERT INTO runs(project, run, {", ".join(RUN_COLUMNS)}) VALUES ({marks}) '
                     f'ON CONFLICT(project, run) DO UPDATE SET {update}',
                     [rows['project'], name, *run_values(folder, data, synced_epoch)])
        key = conn.execute('SELECT run_key, events_synced FROM runs WHERE project = ? AND run = ?', (rows['project'], name)).fetchone()[0]
        for table in CHILDREN:
            conn.execute(f'DELETE FROM {table} WHERE run_key = ?', (key,))
        if not events:   # the events of an earlier sync stay, and the row says whether they are there
            conn.execute('UPDATE runs SET events_synced = (SELECT CASE WHEN COUNT(*) > 0 THEN 1 ELSE 0 END FROM worker_events '
                         'WHERE run_key = ?) WHERE run_key = ?', (key, key))
        inserts = {
            'run_labels': ('INSERT INTO run_labels(run_key, name, value) VALUES (?, ?, ?)', rows['labels']),
            'nodes': ('INSERT INTO nodes(run_key, node, position, kind, role, state, reason, seconds, repair_rounds, sessions, '
                      'cost_usd, cost_partial, tokens_input, tokens_output, tokens_cache_read, tokens_cache_write, depends_on, '
                      'exclusive, exclusive_wait_seconds, fix_rounds_limit) '
                      'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', rows['nodes']),
            'workers': ('INSERT OR REPLACE INTO workers(run_key, worker, node, kind, model, provider, runner, started, '
                        'started_epoch, seconds, exit, ok, limit_waits, tokens_input, tokens_output, tokens_cache_read, '
                        'tokens_cache_write, cost_usd, cost_source, model_calls, folder, events_reader, tokens_source, model_calls_stream, '
                        'project_wait_seconds) VALUES '
                        '(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', rows['workers']),
            'commands': ('INSERT INTO commands(run_key, node, round, position, kind, what, started, seconds, exit, started_epoch) '
                         'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', rows['commands']),
            'reviews': ('INSERT INTO reviews(run_key, node, worker, round, verdict, findings) VALUES (?, ?, ?, ?, ?, ?)', rows['reviews']),
            'requests': ('INSERT OR REPLACE INTO requests(run_key, id, node, worker, for_whom, state, asked_at, answered_at, '
                         'answered_by, waited_seconds, escalated, question, answer, no_answer_at) '
                         'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', rows['requests']),
            'missing': ('INSERT INTO missing(run_key, field, reason) VALUES (?, ?, ?)', rows['missing']),
            'scope_checks': ('INSERT INTO scope_checks(run_key, node, position, worker, who, scope, files_outside, enforced, second_call, '
                             'fixed, second_worker, still_outside, restored) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                             rows['scope_checks']),
            'frozen_files': ('INSERT INTO frozen_files(run_key, path, node) VALUES (?, ?, ?)', rows['frozen_files']),
        }
        for table in CHILDREN:
            sql, items = inserts[table]
            conn.executemany(sql, [(key, *item) for item in items])
        conn.execute('COMMIT')
        return key
    except BaseException:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        raise


# ---------------------------------------------------------------- the streams of workers

def clip(value, limit: int = 80) -> str | None:
    return None if value is None else str(value)[:limit]


def size_of(value) -> int:
    if isinstance(value, str):
        return len(value)
    try:
        return len(json.dumps(value, ensure_ascii=False))
    except (TypeError, ValueError):
        return len(str(value))


def content_size(content) -> int:
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(len(str(item.get('text', ''))) if isinstance(item, dict) else len(str(item)) for item in content)
    return 0


def whole(value) -> int | None:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def stamp_of(value) -> float | None:
    """The time of an event: epoch seconds from a number (milliseconds when it is that large) or an ISO 8601 text."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) / 1000 if value > 1e11 else float(value)
    if isinstance(value, str):
        try:
            return datetime.datetime.fromisoformat(value).timestamp()
        except ValueError:
            return None
    return None


def row(at, kind, name=None, ok=None, input_chars=None, output_chars=None, tokens_input=None, tokens_output=None, chunks=None) -> tuple:
    return (at, kind, clip(name), ok, input_chars, output_chars, tokens_input, tokens_output, chunks)


def totals_of(**stated) -> dict:
    """The session totals a `result` event states: only the kinds it states."""
    return {kind: int(value) for kind, value in stated.items() if isinstance(value, (int, float)) and not isinstance(value, bool)}


def claude_events(event: dict, memory: dict) -> list[tuple]:
    """Rows for one event of Claude Code's stream-json: an `assistant` event is a model call (its tokens are the message's
    `usage`; a message that arrives in several events is counted once), its `tool_use` blocks are tool calls, the `tool_result`
    blocks of a `user` event are results (their tool is found by the call's id)."""
    kind, at = event.get('type'), stamp_of(event.get('timestamp'))
    if kind == 'system':
        sub = event.get('subtype')
        if sub in ('permission_denied', 'api_retry'):
            return [row(at, 'error', event.get('tool_name') or sub, 0)]
        return [row(at, 'other', f'system/{sub}' if sub else 'system')]
    if kind in ('assistant', 'user'):
        message = event.get('message') if isinstance(event.get('message'), dict) else {}
        content = message.get('content') if isinstance(message.get('content'), list) else []
        found = []
        if kind == 'assistant':
            usage = message.get('usage') if isinstance(message.get('usage'), dict) else {}
            ident = message.get('id')
            first = not (isinstance(ident, str) and ident in memory['messages'])
            if isinstance(ident, str):
                memory['messages'].add(ident)
            if first:
                chars = sum(len(str(b.get('text') or b.get('thinking') or '')) for b in content
                            if isinstance(b, dict) and b.get('type') in ('text', 'thinking'))
                found.append(row(at, 'model', message.get('model'), None, None, chars, whole(usage.get('input_tokens')),
                                 whole(usage.get('output_tokens')), 1))
            for block in content:
                if isinstance(block, dict) and block.get('type') == 'tool_use':
                    if isinstance(block.get('id'), str):
                        memory['tools'][block['id']] = str(block.get('name'))
                    found.append(row(at, 'tool_call', block.get('name'), None, size_of(block.get('input'))))
            return found
        for block in content:
            if isinstance(block, dict) and block.get('type') == 'tool_result':
                found.append(row(at, 'tool_result', memory['tools'].get(block.get('tool_use_id')), 0 if block.get('is_error') else 1,
                                 None, content_size(block.get('content'))))
        return found or [row(at, 'other', 'user')]
    if kind == 'result':
        usage = event.get('usage') if isinstance(event.get('usage'), dict) else {}
        memory['totals'] = totals_of(input=usage.get('input_tokens'), output=usage.get('output_tokens'),
                                     cache_read=usage.get('cache_read_input_tokens'), cache_write=usage.get('cache_creation_input_tokens'))
        return [row(at, 'error' if event.get('is_error') else 'other', 'result', 0 if event.get('is_error') else None, None,
                    len(event['result']) if isinstance(event.get('result'), str) else None, whole(usage.get('input_tokens')),
                    whole(usage.get('output_tokens')))]
    return [row(at, 'other', kind if isinstance(kind, str) else 'unknown')]


def hermes_events(event: dict, memory: dict) -> list[tuple]:
    """Rows for one event of Hermes' stream-json: `text` is a model message, `tool_use` a call, `tool_result` a result."""
    kind, at = event.get('type'), stamp_of(event.get('timestamp'))
    if kind == 'text':
        return [row(at, 'model', None, None, None, size_of(event.get('text') or ''), None, None, 1)]   # merged by read_events
    if kind == 'tool_use':
        return [row(at, 'tool_call', event.get('name'), None, size_of(event.get('input')))]
    if kind == 'tool_result':
        return [row(at, 'tool_result', event.get('name'), 0 if event.get('is_error') else 1, None, size_of(event.get('output') or ''))]
    if kind == 'result':
        tokens = event.get('tokens') if isinstance(event.get('tokens'), dict) else {}
        failed = str(event.get('exit_code')) not in ('0', 'None')
        memory['totals'] = totals_of(input=tokens.get('input'), output=tokens.get('output'), cache_read=tokens.get('cache_read'),
                                     cache_write=tokens.get('cache_write'))
        return [row(at, 'error' if failed else 'other', 'result', 0 if failed else None, None,
                    len(event['text']) if isinstance(event.get('text'), str) else None, whole(tokens.get('input')),
                    whole(tokens.get('output')))]
    if kind == 'system':
        sub = event.get('subtype')
        return [row(at, 'other', f'system/{sub}' if sub else 'system')]
    return [row(at, 'other', kind if isinstance(kind, str) else 'unknown')]


def plain_events(event: dict, memory: dict) -> list[tuple]:
    """A runner this module does not know: every event is `other`, named by its own type."""
    kind = event.get('type')
    return [row(stamp_of(event.get('timestamp')), 'other', kind if isinstance(kind, str) else 'unknown')]


READERS = {'claude-code': claude_events, 'claude_code': claude_events, 'hermes': hermes_events}
SHAPE_LINES = 50


def detect_reader(path: str, runner: str | None) -> tuple:
    """(function, label): the runner's own reader when it has one; else the one the shape of the first parseable events (up to
    50) suggests: a top-level `text`, `tool_use` or `tool_result` is the Hermes shape, an `assistant` or `user` event whose `message`
    holds `content` blocks is the Claude Code shape; else the plain reader. The label says which and why."""
    if runner in READERS:
        return READERS[runner], f'{"claude-code" if READERS[runner] is claude_events else "hermes"} (runner)'
    seen = 0
    try:
        with open(path, errors='replace') as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                seen += 1
                if event.get('type') in ('text', 'tool_use', 'tool_result'):
                    return hermes_events, 'hermes (by shape)'
                message = event.get('message')
                if event.get('type') in ('assistant', 'user') and isinstance(message, dict) and isinstance(message.get('content'), list):
                    return claude_events, 'claude-code (by shape)'
                if seen >= SHAPE_LINES:
                    break
    except OSError:
        pass
    return plain_events, 'plain' + (f' (runner {clip(runner, 40)} has no reader)' if runner else '')


def read_events(path: str, runner: str | None, stats: dict | None = None):
    """Yields (seq, at, kind, name, ok, input_chars, output_chars, tokens_input, tokens_output, chunks) for each event of a stream,
    one line at a time. A line that is not JSON, or an event of a shape the reader does not know, is a row of kind `other`.
    In the Hermes shape each maximal run of consecutive `text` events (stream fragments) is ONE `model` row (`at` of the first,
    `output_chars` the sum, `chunks` their number). `stats` gets `reader` (its label), `totals` (what the last `result` event states
    of the session's tokens) and `turns` (model turns as the stream shows them: the groups of model and call rows between results)."""
    reader, label = detect_reader(path, runner)
    memory = {'messages': set(), 'tools': {}, 'totals': None}
    merging = reader is hermes_events
    seq, turns, grouped, kinds_seen = 0, 0, False, False
    chunk = None

    def numbered(item):
        nonlocal seq, turns, grouped, kinds_seen
        if item[1] in ('model', 'tool_call'):
            kinds_seen = True
            if not grouped:
                turns += 1
                grouped = True
        elif item[1] == 'tool_result':
            grouped = False
        seq += 1
        return (seq - 1, *item)

    with open(path, errors='replace') as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                event = json.loads(line)
                rows = reader(event, memory) if isinstance(event, dict) else [row(None, 'other', 'unparsed')]
            except Exception:   # a shape the reader did not expect
                event, rows = None, [row(None, 'other', 'unparsed')]
            if merging and isinstance(event, dict) and event.get('type') == 'text' and rows and rows[0][1] == 'model':
                if chunk is None:
                    chunk = list(rows[0][:8]) + [0]
                    chunk[5] = 0
                chunk[5] += rows[0][5] or 0
                chunk[8] += 1
                continue
            if chunk is not None:
                yield numbered(tuple(chunk))
                chunk = None
            for item in rows:
                yield numbered(item)
    if chunk is not None:
        yield numbered(tuple(chunk))
    if stats is not None:
        stats.update(reader=label, totals=memory['totals'], turns=turns if kinds_seen else None)


def write_events(conn, key: int, worker: str, path: str | None, runner: str | None, stats: dict | None = None) -> int:
    """Replaces the events of one worker, in batches, in one transaction. Returns how many rows."""
    retry(lambda: conn.execute('BEGIN IMMEDIATE'))
    count = 0
    try:
        conn.execute('DELETE FROM worker_events WHERE run_key = ? AND worker = ?', (key, worker))
        if path and os.path.isfile(path):
            batch = []
            sql = ('INSERT INTO worker_events(run_key, worker, seq, at, kind, name, ok, input_chars, output_chars, tokens_input, '
                   'tokens_output, chunks) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)')
            for item in read_events(path, runner, stats):
                batch.append((key, worker, *item))
                count += 1
                if len(batch) >= BATCH:
                    conn.executemany(sql, batch)
                    batch = []
            if batch:
                conn.executemany(sql, batch)
        conn.execute('COMMIT')
        return count
    except BaseException:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        raise


# ---------------------------------------------------------------- the entry points

W_FOLDER = 19   # the place of a worker's folder in its row (see rows_of_run)


def apply_stream_facts(conn, key: int, found: list) -> None:
    """After the events of a run are in: each worker's reader and turn count; the tokens of a worker whose record had none, from the
    totals its stream's `result` event states (`tokens_source` is then `stream`; only stated kinds, never a guess); and the sums of
    the nodes and of the run, which then include them. One transaction."""
    retry(lambda: conn.execute('BEGIN IMMEDIATE'))
    try:
        by_node: dict[str, dict] = {}
        for worker, stats in found:
            if not stats:
                continue
            conn.execute('UPDATE workers SET events_reader = ?, model_calls_stream = ? WHERE run_key = ? AND worker = ?',
                         (stats.get('reader'), stats.get('turns'), key, worker[0]))
            totals = stats.get('totals')
            if totals and worker[21] is None:
                columns = {kind: totals.get(kind) for kind in TOKEN_NAMES}
                conn.execute('UPDATE workers SET tokens_input = ?, tokens_output = ?, tokens_cache_read = ?, tokens_cache_write = ?, '
                             "tokens_source = 'stream' WHERE run_key = ? AND worker = ?", (*columns.values(), key, worker[0]))
                add = by_node.setdefault(worker[1], {kind: None for kind in TOKEN_NAMES})
                for kind, value in columns.items():
                    if value is not None:
                        add[kind] = (add[kind] or 0) + value
        for node, add in by_node.items():
            for kind, value in add.items():
                if value is None:
                    continue
                for table, where, args in (('nodes', 'run_key = ? AND node = ?', (key, node)), ('runs', 'run_key = ?', (key,))):
                    conn.execute(f'UPDATE {table} SET tokens_{kind} = COALESCE(tokens_{kind}, 0) + ? WHERE {where}', (value, *args))
        conn.execute('COMMIT')
    except BaseException:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        raise


def sync_run(run_folder: str, events: bool = True, db: str | None = None) -> dict:
    """Builds the report of a run (pangoloop/report.py) and replaces every row of the run in one transaction; then, with
    `events`, replaces the events of each worker that has a stream. Works for a run in any state. Returns a summary."""
    folder = os.path.abspath(run_folder).rstrip(os.sep)
    file = db or db_path(os.path.dirname(folder))
    if file is None:
        raise StoreError('the record of runs is turned off (PANGOLOOP_DB or [paths] db is "none")')
    began = time.time()
    data = report.build(folder)
    rows = rows_of_run(folder, data)
    conn = connect(file)
    try:
        key = write_rows(conn, folder, data, rows, began, events)
        total = 0
        if events:
            found = []
            for worker in rows['workers']:
                stats: dict = {}
                if worker[W_FOLDER]:
                    total += write_events(conn, key, worker[0], os.path.join(worker[W_FOLDER], 'events.jsonl'), worker[5], stats)
                found.append((worker, stats))
            apply_stream_facts(conn, key, found)
            conn.execute('UPDATE runs SET events_synced = 1 WHERE run_key = ?', (key,))
    finally:
        conn.close()
    return {'run': data['run'], 'run_key': key, 'state': data['state'], 'workers': len(rows['workers']), 'events': total,
            'database': file}


def add_labels(run_folder: str, labels: dict) -> str | None:
    """Adds labels to a run that exists: into its state.json and its result.json (each through a temporary file and a rename, so a
    killed process leaves no half file; a file that is not there is skipped), then the run is synced into the record. Returns a
    sentence when the sync did not work (the record is a help: its fault never ends the caller), else None."""
    folder = os.path.abspath(run_folder).rstrip(os.sep)
    for file in ('state.json', 'result.json'):
        path = os.path.join(folder, file)
        try:
            with open(path) as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        old = data.get('labels') if isinstance(data.get('labels'), dict) else {}
        data['labels'] = {**old, **{str(key): str(value) for key, value in labels.items()}}
        temp = f'{path}.tmp'
        with open(temp, 'w') as handle:
            json.dump(data, handle, indent=1)
        os.replace(temp, path)
    try:
        sync_run(folder)
    except StoreError:
        return None   # the record is turned off
    except Exception as error:   # noqa: BLE001
        return f'the record of runs was not written: {" ".join(str(error).split()) or type(error).__name__}; run `pangoloop db sync` later'
    return None


def record_end(run_folder: str) -> None:
    """The engine's last act: the run is written to the record. Never raises, never changes the run's verdict or exit status;
    a fault is one line. Nothing happens when the record is turned off."""
    try:
        if db_path(os.path.dirname(os.path.abspath(run_folder))) is None:
            return
        sync_run(run_folder)
    except BaseException as error:   # noqa: BLE001 (nothing here may change how the run ends)
        if isinstance(error, KeyboardInterrupt):
            raise
        reason = ' '.join(str(error).split()) or type(error).__name__
        print(f'telemetry: not written: {reason}; run pangoloop db sync later', flush=True)


def latest_change(folder: str) -> float:
    """The newest modification time among the run's own files: its top level, the request files, the workers' folders and
    their streams (not the whole tree)."""
    newest = 0.0

    def see(path: str) -> None:
        nonlocal newest
        try:
            newest = max(newest, os.stat(path).st_mtime)
        except OSError:
            pass

    see(folder)
    for sub in ('', 'human', 'workers'):
        base = os.path.join(folder, sub)
        try:
            names = os.listdir(base)
        except OSError:
            continue
        see(base)
        for name in names:
            path = os.path.join(base, name)
            see(path)
            if sub == 'workers':
                see(os.path.join(path, 'events.jsonl'))
    return newest


def run_folders(runs: str) -> list[str]:
    try:
        names = sorted(os.listdir(runs))
    except OSError:
        return []
    return [os.path.join(runs, name) for name in names if not name.startswith('.') and report.is_run_folder(os.path.join(runs, name))]


def sync_prices(conn) -> int:
    """Replaces the `prices` table by the `[prices]` of the configuration in effect (empty when there is none). Returns the count."""
    prices, sources = {}, {}
    try:
        from pangoloop import config
        loaded = config.load()
        prices, sources = loaded.prices, loaded.sources
    except (SystemExit, Exception):   # no readable configuration: the table is left empty
        pass
    retry(lambda: conn.execute('BEGIN IMMEDIATE'))
    try:
        conn.execute('DELETE FROM prices')
        conn.executemany('INSERT INTO prices(model, input, output, cache_read, cache_write, source) VALUES (?, ?, ?, ?, ?, ?)',
                         [(model, p['input'], p['output'], p['cache_read'], p['cache_write'], sources.get(f'prices.{model}', 'configuration'))
                          for model, p in prices.items()])
        conn.execute('COMMIT')
    except BaseException:
        if conn.in_transaction:
            conn.execute('ROLLBACK')
        raise
    return len(prices)


def needs_sync(conn, folder: str, events: bool) -> bool:
    row_ = conn.execute('SELECT state, synced_epoch, events_synced FROM runs WHERE run = ? AND folder = ?',
                        (os.path.basename(folder), folder)).fetchone()
    if row_ is None or row_[0] == 'running' or row_[1] is None:
        return True
    if events and not row_[2]:
        return True
    return latest_change(folder) > row_[1]


# ---------------------------------------------------------------- the commands

def single_select(text: str) -> str:
    """The statement without its trailing semicolon, when it is ONE `SELECT` (or `WITH ... SELECT`) with no comment;
    anything else raises StoreError before it reaches SQLite."""
    body = text.strip()
    while body.endswith(';'):
        body = body[:-1].rstrip()
    quote, index = None, 0
    while index < len(body):
        char = body[index]
        if quote:
            if char == quote:
                quote = None
        elif char in '\'"`':
            quote = char
        elif char == '[':
            quote = ']'
        elif char == ';':
            raise StoreError('only one statement is allowed')
        elif body.startswith('--', index) or body.startswith('/*', index):
            raise StoreError('comments are not allowed in a query')
        index += 1
    if quote:
        raise StoreError('the statement has an unclosed quote')
    if not re.match(r'(?is)^(select|with)\b', body):
        raise StoreError('only a SELECT statement (or WITH ... SELECT) is allowed')
    return body


def allow_reading(action, arg1, arg2, database, source):
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def query(file: str, text: str, limit: int = 200) -> tuple[list[str], list[tuple], bool]:
    """Runs one SELECT on the file opened read-only. Returns the column names, at most `limit` rows, and whether there are more."""
    body = single_select(text)
    if not os.path.isfile(file):
        raise StoreError(f'there is no database at {file}; `pangoloop db sync` makes it from the runs folder')
    conn = sqlite3.connect(f'file:{file}?mode=ro', uri=True, timeout=30)
    try:
        conn.execute('PRAGMA busy_timeout = 30000')
        conn.execute('PRAGMA query_only = ON')
        conn.set_authorizer(allow_reading)
        try:
            cursor = conn.execute(body)
            rows = cursor.fetchmany(limit + 1)
        except sqlite3.Error as error:
            raise StoreError(f'the query failed: {error}') from None
        columns = [item[0] for item in cursor.description or []]
        return columns, rows[:limit], len(rows) > limit
    finally:
        conn.close()


def cell(value, width: int = 60) -> str:
    text = 'NULL' if value is None else str(value).replace('\n', ' ')
    return text if len(text) <= width else text[:width - 3] + '...'


def print_table(columns: list[str], rows: list[tuple]) -> None:
    shown = [[cell(value) for value in item] for item in rows]
    widths = [max([len(name)] + [len(item[i]) for item in shown]) for i, name in enumerate(columns)]
    print('  '.join(name.ljust(widths[i]) for i, name in enumerate(columns)).rstrip())
    print('  '.join('-' * width for width in widths))
    for item in shown:
        print('  '.join(value.ljust(widths[i]) for i, value in enumerate(item)).rstrip())


DB_HELP = '''usage: pangoloop db path
       pangoloop db sync [--run <name>] [--all] [--no-events] [--force]
       pangoloop db query "<one SELECT statement>" [--json] [--limit N]
       pangoloop db schema

The record of runs: one SQLite file with the telemetry of every run (numbers, states, times, sizes, labels and the paths of the
files that hold texts). The engine writes a run at its end; `sync` writes the runs made before, or changed since. The file is
$PANGOLOOP_DB, else `[paths] db` of pangoloop.toml, else <runs folder>/pangoloop.db; `none` turns the record off.
  path      print the file and whether it exists
  sync      write the runs whose files are newer than their last sync (--force: all; --run: one; --no-events: skip the
            workers' streams, which are read for sizes and kinds, never stored as text)
  query     one SELECT (or WITH ... SELECT), run read-only; a table of at most 200 rows (--limit N), or --json
  schema    the tables, their columns and the views

example:
  pangoloop db query "select run, state, cost_usd from v_runs order by started desc"
'''


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog='pangoloop db', add_help=False)
    parser.add_argument('action', nargs='?')
    parser.add_argument('rest', nargs='*')
    parser.add_argument('--run')
    parser.add_argument('--all', action='store_true')
    parser.add_argument('--no-events', action='store_true')
    parser.add_argument('--force', action='store_true')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--limit', type=int, default=200)
    parser.add_argument('-h', '--help', action='store_true')
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        print(DB_HELP, file=sys.stderr)
        return 2
    if args.help or args.action not in ('path', 'sync', 'query', 'schema'):
        print(DB_HELP, file=sys.stderr if not args.help else sys.stdout)
        return 0 if args.help else 2
    runs = paths.runs_folder()
    file = db_path(runs)
    try:
        if args.action == 'schema':
            print('\n'.join(schema_lines()))
            return 0
        if file is None:
            print('the record of runs is turned off (PANGOLOOP_DB or [paths] db is "none")')
            return 0 if args.action == 'path' else 2
        if args.action == 'path':
            print(f"{file} ({'exists' if os.path.isfile(file) else 'not made yet'})")
            return 0
        if args.action == 'query':
            if len(args.rest) != 1 or args.limit < 1:
                print(DB_HELP, file=sys.stderr)
                return 2
            columns, rows, more = query(file, args.rest[0], args.limit)
            if args.json:
                print(json.dumps([dict(zip(columns, item)) for item in rows], indent=1))
            else:
                print_table(columns, rows)
                print(f'({len(rows)} rows' + (f', more not shown; use --limit' if more else '') + ')')
            return 0
        return sync_command(args, runs, file)
    except StoreError as error:
        print(f'pangoloop: {error}', file=sys.stderr)
        return 2
    except sqlite3.Error as error:
        print(f'pangoloop: the database {file} could not be used: {error}', file=sys.stderr)
        return 2


def sync_command(args, runs: str, file: str) -> int:
    if args.rest:
        print(DB_HELP, file=sys.stderr)
        return 2
    if args.run:
        folder = os.path.abspath(args.run).rstrip(os.sep) if os.sep in args.run else os.path.join(runs, args.run)
        if not report.is_run_folder(folder):
            print(f'pangoloop: no run {os.path.basename(folder)} in {os.path.dirname(folder)}', file=sys.stderr)
            return 2
        folders = [folder]
    else:
        folders = run_folders(runs)
    conn = connect(file)
    done = skipped = failed = events = 0
    try:
        priced = sync_prices(conn)
        for folder in folders:
            name = os.path.basename(folder)
            if not (args.force or args.run) and not needs_sync(conn, folder, not args.no_events):
                skipped += 1
                print(f'up to date: {name}')
                continue
            try:
                summary = sync_run(folder, events=not args.no_events, db=file)
            except Exception as error:   # one run that cannot be read does not stop the others
                failed += 1
                print(f'failed: {name}: {error}', file=sys.stderr)
                continue
            done += 1
            events += summary['events']
            print(f"synced: {name} ({summary['state']}, {summary['workers']} workers, {summary['events']} events)")
    finally:
        conn.close()
    root = os.environ.get('PANGOLOOP_PROJECT', '').strip()
    if root and not args.run:   # the queue's tasks (pangoloop/queue.py) are written from their events files too
        try:
            from pangoloop import queue as task_queue
            if task_queue.task_ids():
                print(f'queue: {task_queue.sync_tables(root, db=file)} task revisions written')
        except Exception as error:   # noqa: BLE001
            failed += 1
            print(f'failed: the queue\'s tasks: {error}', file=sys.stderr)
    print(f'db sync: {done} synced, {skipped} up to date, {failed} failed, {events} events, {priced} prices -> {file}')
    return 1 if failed else 0
