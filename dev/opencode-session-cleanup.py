#!/usr/bin/env python3
"""Delete opencode sessions older than 30 days from the SQLite database.

By default runs in DRY-RUN mode: reports what would be deleted without changing
anything. Pass --force to actually delete.

Cutoff uses session.time_updated (last touched). A session created long ago but
updated recently is kept.

Targets BOTH session tables (opencode v2 dual schema). All via ON DELETE
CASCADE foreign keys, requires PRAGMA foreign_keys = ON which this script sets:

    DELETE FROM session        (legacy v1 table)
      -> message               (FK session_id -> session.id, CASCADE)
         -> part               (FK message_id -> message.id, CASCADE)
      -> todo                  (FK session_id -> session.id, CASCADE)
      -> session_share         (FK session_id -> session.id, CASCADE)
    DELETE FROM session_v2     (v2 table)
      -> session_message       (FK session_id -> session_v2.id, CASCADE)
         -> session_part       (FK message_id -> session_message.id, CASCADE)
      -> session_part          (FK session_id -> session_v2.id, CASCADE)
      -> instruction_entry     (FK session_id -> session_v2.id, CASCADE)
      -> instruction_state     (FK session_id -> session_v2.id, CASCADE)
      -> session_inbox         (FK session_id -> session_v2.id, CASCADE)
      -> blob_ref              (FK session_id -> session_v2.id, CASCADE)

The event_sequence and event tables use aggregate_id = session.id but have NO
foreign key to session, so they do NOT cascade. This script deletes them
explicitly in the same transaction to prevent orphans:

    DELETE FROM event_sequence WHERE aggregate_id IN (deleted session ids)
      -> event            (FK aggregate_id -> event_sequence.aggregate_id, CASCADE)

Default mode auto-syncs magic-context: after deleting stale sessions from
opencode.db, the script cross-checks the magic-context DB (if it exists) and
purges orphan sessions (session_ids present in MC but absent from opencode.db)
and dead projects (projects with no remaining sessions).

Note: opencode.db is a live WAL database. If opencode is running, the DELETE may
wait on locks (busy_timeout=30s). Prefer running this while opencode is closed.

Version detection / v1 purge:
    Detects the installed opencode version via `opencode --version` (falling
    back to schema inspection: a session_v2 table implies v2+). When opencode
    v2+ is detected, the legacy v1 `session` table is purged properly: rows
    mirrored in session_v2 are deleted regardless of age (the v2 copy is
    authoritative), while v1-only rows keep following the 30-day cutoff so
    fresh sessions that exist only in the legacy table are never lost.
    event_sequence/event rows and the magic-context sync only touch sessions
    that cease to exist entirely (no surviving row in either table).
    Disable the purge with --no-purge-v1.

--magic-context mode:
Purges data from the magic-context knowledge DB (~/.local/share/cortexkit/magic-context/context.db)
for projects not touched in > N days. Uses project_path keys (opaque strings like
"dir:<hexhash>" or "git:<hexhash>"), NOT filesystem paths.

Excludes the sentinel project_path "__global__" (GLOBAL_USER_PROFILE_PROJECT_PATH)
which must never be deleted. Skips FTS5 tables and their shadow tables.

Introspects schema at runtime: tables with project_path column are project-scoped,
tables with only session_id column are session-scoped. Deletes session-scoped rows
first, then project-scoped rows, all in one transaction when --force is given.
"""
import argparse
import os
import re
import sqlite3
import subprocess
import sys
import time

DEFAULT_DB = os.path.expanduser("~/.local/share/opencode/opencode.db")
MC_DEFAULT_DB = os.path.expanduser("~/.local/share/cortexkit/magic-context/context.db")
MC_SENTINEL_PROJECT_PATH = "__global__"

# Legacy (v1) tables that cascade-delete when a `session` row is deleted.
# Shown for reporting only; missing tables are skipped at runtime.
LEGACY_CASCADE_DEPENDENTS = {
    "message": "session_id",
    "part": "session_id",
    "todo": "session_id",
    "session_share": "session_id",
    "session_context_epoch": "session_id",
    "session_input": "session_id",
}

# v2 tables that cascade-delete when a `session_v2` row is deleted.
# Shown for reporting only; missing tables are skipped at runtime.
V2_CASCADE_DEPENDENTS = {
    "session_message": "session_id",
    "session_part": "session_id",
    "instruction_entry": "session_id",
    "instruction_state": "session_id",
    "session_inbox": "session_id",
    "blob_ref": "session_id",
}

# event_sequence has no FK to session but its aggregate_id = session.id.
# Must be deleted explicitly; event cascades from event_sequence.
AGGREGATE_DEPENDENTS = {
    "event_sequence": "aggregate_id",
}


def is_fts_table(name):
    """Check if table name matches FTS5 or shadow table patterns."""
    if ".fts" in name:
        return True
    if name.endswith("_fts"):
        return True
    if name.endswith("_content"):
        return True
    if name.endswith("_data"):
        return True
    if name.endswith("_idx"):
        return True
    if name.endswith("_doclist"):
        return True
    if name.endswith("_config"):
        return True
    return False


def get_tables_with_columns(conn):
    """
    Introspect schema and classify tables by which target columns they have.
    Returns (project_scoped, session_scoped) where each is a list of (table_name, column_name).
    project_scoped: has project_path column (but not session_id)
    session_scoped: has session_id column (tables with both session_id and project_path go here)
    """
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite\\_%'")
    all_tables = [row[0] for row in cur.fetchall()]

    project_scoped = []
    session_scoped = []

    for table in all_tables:
        if is_fts_table(table):
            continue
        cur.execute(f"PRAGMA table_info({table})")
        cols = {row[1] for row in cur.fetchall()}
        if "session_id" in cols:
            # Tables with session_id go here, even if they also have project_path
            session_scoped.append((table, "session_id"))
        elif "project_path" in cols:
            project_scoped.append((table, "project_path"))

    return project_scoped, session_scoped


def has_session_projects(conn):
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_projects'")
    return cur.fetchone() is not None


def sync_magic_context(conn_oc, mc_path, args, force, pending_deletes=None):
    """
    Cross-check opencode.db against magic-context DB.
    Purge orphan sessions (in MC but not in opencode) and dead projects.
    Returns (orphan_count, dead_project_count, table_counts, mc_conn) or (0, 0, {}, None) on warning.
    """
    if not os.path.exists(mc_path):
        print(f"warning: magic-context DB not found at {mc_path}, skipping cross-check")
        return 0, 0, {}, None

    try:
        mc_conn = sqlite3.connect(mc_path, timeout=30, isolation_level=None)
        mc_conn.execute("PRAGMA foreign_keys = ON;")
        mc_conn.execute("PRAGMA busy_timeout = 30000;")
    except sqlite3.OperationalError as e:
        print(f"warning: magic-context DB locked or inaccessible: {e}, skipping cross-check")
        return 0, 0, {}, None

    mc_cur = mc_conn.cursor()

    if not has_session_projects(mc_conn):
        print(f"warning: magic-context DB has no session_projects table at {mc_path}, skipping cross-check")
        return 0, 0, {}, None

    # Get all session_ids in opencode.db (source of truth). In dry-run the stale
    # sessions are not yet deleted, so subtract the pending set to preview the
    # post-deletion state.
    cur = conn_oc.cursor()
    opencode_sessions = set()
    for table in ("session", "session_v2"):
        try:
            cur.execute(f"SELECT id FROM {table}")
            opencode_sessions.update(row[0] for row in cur.fetchall())
        except sqlite3.OperationalError:
            pass
    opencode_sessions -= set(pending_deletes or ())

    # Get all session_ids in MC's session_projects
    mc_cur.execute("SELECT DISTINCT session_id FROM session_projects")
    mc_sessions = {row[0] for row in mc_cur.fetchall()}

    # Orphans: in MC but not in opencode
    orphan_sessions = mc_sessions - opencode_sessions

    # Count orphan rows per session-scoped table
    project_scoped_tables, session_scoped_tables = get_tables_with_columns(mc_conn)

    table_counts = {}
    for table, col in session_scoped_tables:
        if orphan_sessions:
            placeholders = ",".join("?" * len(orphan_sessions))
            mc_cur.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} IN ({placeholders})", list(orphan_sessions))
        else:
            mc_cur.execute("SELECT COUNT(*) FROM session_projects WHERE 1=0")
        table_counts[table] = mc_cur.fetchone()[0]

    # Find connected projects (at least one session that is not an orphan)
    mc_cur.execute("SELECT DISTINCT session_id, project_path FROM session_projects")
    connected_projects = {
        row[1] for row in mc_cur.fetchall() if row[1] and row[0] not in orphan_sessions
    }

    # Dead projects: all project_paths in project-scoped tables minus connected, minus sentinel
    all_project_paths = set()
    for table, col in project_scoped_tables:
        mc_cur.execute(f"SELECT DISTINCT {col} FROM {table} WHERE {col} IS NOT NULL")
        for row in mc_cur.fetchall():
            if row[0] and row[0] != MC_SENTINEL_PROJECT_PATH:
                all_project_paths.add(row[0])

    dead_projects = (all_project_paths - connected_projects - {MC_SENTINEL_PROJECT_PATH}) - {None}

    # Count dead project rows per project-scoped table
    for table, col in project_scoped_tables:
        if dead_projects:
            placeholders = ",".join("?" * len(dead_projects))
            mc_cur.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} IN ({placeholders})", list(dead_projects))
        else:
            mc_cur.execute("SELECT COUNT(*) FROM session_projects WHERE 1=0")
        table_counts[table] = mc_cur.fetchone()[0]

    print()
    print("Magic-context cross-check:")
    print(f"  Orphan sessions: {len(orphan_sessions)}")
    print(f"  Dead projects: {len(dead_projects)}")
    print()

    if args.list and (orphan_sessions or dead_projects):
        if orphan_sessions:
            print("  Orphan session IDs:")
            for sid in sorted(orphan_sessions)[:20]:
                print(f"    {sid}")
            if len(orphan_sessions) > 20:
                print(f"    ... and {len(orphan_sessions) - 20} more")
        if dead_projects:
            print("  Dead project paths:")
            for proj in sorted(dead_projects):
                print(f"    {proj}")
        print()

    print("  Rows that will be deleted:")
    for table, col in session_scoped_tables:
        count = table_counts.get(table, 0)
        if count > 0:
            print(f"    {table} ({col}): {count}")
    for table, col in project_scoped_tables:
        count = table_counts.get(table, 0)
        if count > 0:
            print(f"    {table} ({col}): {count}")

    if not force:
        return len(orphan_sessions), len(dead_projects), table_counts, mc_conn

    # Actually delete
    print()
    print("Deleting magic-context orphans and dead projects...")
    mc_conn.execute("BEGIN")

    total_deleted = 0

    # Delete session-scoped rows (orphans)
    for table, col in session_scoped_tables:
        if orphan_sessions:
            placeholders = ",".join("?" * len(orphan_sessions))
            deleted = mc_conn.execute(
                f"DELETE FROM {table} WHERE {col} IN ({placeholders})",
                list(orphan_sessions)
            ).rowcount
            if deleted > 0:
                print(f"    {table}: {deleted} rows")
                total_deleted += deleted

    # Delete project-scoped rows (dead projects)
    for table, col in project_scoped_tables:
        if dead_projects:
            placeholders = ",".join("?" * len(dead_projects))
            deleted = mc_conn.execute(
                f"DELETE FROM {table} WHERE {col} IN ({placeholders})",
                list(dead_projects)
            ).rowcount
            if deleted > 0:
                print(f"    {table}: {deleted} rows")
                total_deleted += deleted

    mc_conn.execute("COMMIT")
    print(f"  Total: {total_deleted} rows deleted.")

    return len(orphan_sessions), len(dead_projects), table_counts, mc_conn


def detect_opencode_version(has_v2):
    """Detect the installed opencode major version.

    Prefers `opencode --version`; falls back to schema evidence (a session_v2
    table implies v2+). Returns (major, label) with label for the report.
    """
    try:
        out = subprocess.run(
            ["opencode", "--version"], capture_output=True, text=True, timeout=10
        )
        m = re.search(r"v(\d+)", out.stdout)
        if m:
            major = int(m.group(1))
            return major, f"v{major} (from `opencode --version`)"
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    major = 2 if has_v2 else 1
    schema_hint = "session_v2 present" if has_v2 else "session_v2 absent"
    return major, f"v{major}+ (inferred from schema: {schema_hint})"


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--db", default=None, help="Path to database (default: opencode.db or magic-context DB with --magic-context)")
    parser.add_argument("--mc-db", default=None, help="Path to magic-context DB for cross-check (default: ~/.local/share/cortexkit/magic-context/context.db)")

    parser.add_argument("--force", action="store_true", help="Actually delete. Without this flag, runs in dry-run mode.")
    parser.add_argument("--vacuum", action="store_true", help="Run VACUUM after deletion to reclaim disk space (slow on large DBs).")
    parser.add_argument("--list", action="store_true", help="Print the list of sessions that would be deleted.")
    parser.add_argument("--no-purge-v1", action="store_true", help="Disable the legacy v1 purge even when opencode v2+ is detected (legacy table then follows the 30-day cutoff only).")
    parser.add_argument("--magic-context", action="store_true", help="Target magic-context knowledge DB instead of opencode.db")
    args = parser.parse_args()

    # Determine default DB based on mode
    if args.db is None:
        args.db = MC_DEFAULT_DB if args.magic_context else DEFAULT_DB

    if not os.path.exists(args.db):
        print(f"error: database not found: {args.db}", file=sys.stderr)
        return 1

    cutoff_ms = int((time.time() - 30 * 86400) * 1000)
    cutoff_human = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cutoff_ms / 1000))

    # autocommit mode so VACUUM works and we control the delete transaction explicitly.
    conn = sqlite3.connect(args.db, timeout=30, isolation_level=None)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    cur = conn.cursor()

    if args.magic_context:
        # Magic-context mode: stale project_path based on session_projects.updated_at
        if not has_session_projects(conn):
            print(f"warning: magic-context DB has no session_projects table at {args.db}, nothing to clean")
            stale_projects = set()
            stale_sessions = set()
        else:
            cur.execute(
                "SELECT project_path, MAX(updated_at) FROM session_projects "
                "GROUP BY project_path HAVING MAX(updated_at) < ?",
                (cutoff_ms,)
            )
            stale_projects = {row[0] for row in cur.fetchall() if row[0] != MC_SENTINEL_PROJECT_PATH}

            # Get stale session_ids belonging to stale projects
            if stale_projects:
                placeholders = ",".join("?" * len(stale_projects))
                cur.execute(
                    f"SELECT DISTINCT session_id FROM session_projects WHERE project_path IN ({placeholders})",
                    list(stale_projects)
                )
                stale_sessions = {row[0] for row in cur.fetchall()}
            else:
                stale_sessions = set()

        # Introspect schema
        project_scoped_tables, session_scoped_tables = get_tables_with_columns(conn)

        # Count rows per table
        table_counts = {}
        for table, col in session_scoped_tables:
            if stale_sessions:
                cur.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} IN ({','.join('?'*len(stale_sessions))})", list(stale_sessions))
            else:
                cur.execute(f"SELECT COUNT(*) FROM {table} WHERE 1=0")  # Always 0
            table_counts[table] = cur.fetchone()[0]

        for table, col in project_scoped_tables:
            if stale_projects:
                cur.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} IN ({','.join('?'*len(stale_projects))})", list(stale_projects))
            else:
                cur.execute(f"SELECT COUNT(*) FROM {table} WHERE 1=0")  # Always 0
            table_counts[table] = cur.fetchone()[0]

        print(f"Database:      {args.db}")
        print(f"Mode:          magic-context (project cleanup)")
        print(f"Cutoff:        updated_at < 30 days ago ({cutoff_human})")
        print(f"Stale projects: {len(stale_projects)} (excludes sentinel: {MC_SENTINEL_PROJECT_PATH})")
        print(f"Stale sessions: {len(stale_sessions)}")
        print()

        if args.list and stale_projects:
            print("Stale projects:")
            for proj_path in sorted(stale_projects):
                cur.execute(
                    "SELECT MAX(updated_at) FROM session_projects WHERE project_path = ?",
                    (proj_path,)
                )
                max_ts = cur.fetchone()[0]
                max_human = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(max_ts / 1000))
                print(f"  {proj_path}  (last activity: {max_human})")
            print()

        print("Rows that will be deleted:")
        # Session-scoped first
        for table, col in session_scoped_tables:
            count = table_counts.get(table, 0)
            if count > 0:
                print(f"  {table} ({col}): {count}")
        # Then project-scoped
        for table, col in project_scoped_tables:
            count = table_counts.get(table, 0)
            if count > 0:
                print(f"  {table} ({col}): {count}")

        if not args.force:
            print()
            print("Dry-run: no rows deleted. Re-run with --force to delete.")
            conn.close()
            return 0

        print()
        print("Deleting...")
        conn.execute("BEGIN")

        total_deleted = 0
        # Delete session-scoped rows first
        for table, col in session_scoped_tables:
            if stale_sessions:
                deleted = conn.execute(
                    f"DELETE FROM {table} WHERE {col} IN ({','.join('?'*len(stale_sessions))})",
                    list(stale_sessions)
                ).rowcount
                if deleted > 0:
                    print(f"  {table}: {deleted} rows")
                    total_deleted += deleted

        # Then delete project-scoped rows
        for table, col in project_scoped_tables:
            if stale_projects:
                deleted = conn.execute(
                    f"DELETE FROM {table} WHERE {col} IN ({','.join('?'*len(stale_projects))})",
                    list(stale_projects)
                ).rowcount
                if deleted > 0:
                    print(f"  {table}: {deleted} rows")
                    total_deleted += deleted

        conn.execute("COMMIT")
        print(f"Total: {total_deleted} rows deleted.")

        if args.vacuum:
            print("Running VACUUM (this may take a while on a large DB)...")
            conn.execute("VACUUM")
            print("VACUUM done.")

        conn.close()
        return 0

    # Original opencode.db mode
    existing_tables = {row[0] for row in cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    has_v2 = "session_v2" in existing_tables

    # Version detection: with opencode v2+ the legacy `session` table is no
    # longer written; its rows are either mirrored in session_v2 (safe to
    # delete at any age) or v1-only (kept until they pass the cutoff).
    oc_major, oc_label = detect_opencode_version(has_v2)
    purge_v1 = not args.no_purge_v1 and oc_major >= 2 and has_v2

    if purge_v1:
        legacy_sub = ("SELECT id FROM session WHERE id IN (SELECT id FROM session_v2) "
                      "OR time_updated < ?")
    else:
        legacy_sub = "SELECT id FROM session WHERE time_updated < ?"
    legacy_params = (cutoff_ms,)
    v2_sub = "SELECT id FROM session_v2 WHERE time_updated < ?"
    v2_params = (cutoff_ms,)

    # Sessions that cease to exist entirely (no surviving row in either
    # table). Used for event_sequence cleanup and the magic-context sync so
    # data belonging to sessions that stay alive is never touched.
    if has_v2:
        gone_sub = ("SELECT id FROM session_v2 WHERE time_updated < ? "
                    "UNION SELECT id FROM session WHERE time_updated < ? "
                    "AND id NOT IN (SELECT id FROM session_v2)")
        gone_params = (cutoff_ms, cutoff_ms)
    else:
        gone_sub, gone_params = legacy_sub, legacy_params

    cascade_count = sum(
        1 for t in list(LEGACY_CASCADE_DEPENDENTS) + list(V2_CASCADE_DEPENDENTS)
        if t in existing_tables
    )

    cur.execute("SELECT COUNT(*) FROM session")
    all_sessions = cur.fetchone()[0]

    cur.execute(f"SELECT COUNT(*) FROM session WHERE id IN ({legacy_sub})", legacy_params)
    legacy_delete = cur.fetchone()[0]
    v2_stale = 0
    if has_v2:
        cur.execute(f"SELECT COUNT(*) FROM session_v2 WHERE id IN ({v2_sub})", v2_params)
        v2_stale = cur.fetchone()[0]

    kept_v1_only = 0
    if purge_v1:
        cur.execute(
            "SELECT COUNT(*) FROM session WHERE id NOT IN (SELECT id FROM session_v2) "
            "AND time_updated >= ?",
            (cutoff_ms,),
        )
        kept_v1_only = cur.fetchone()[0]

    print(f"Database:      {args.db}")
    print(f"opencode:      {oc_label}")
    print(f"Cutoff:        time_updated < 30 days ago ({cutoff_human})")
    print(f"Mode:          {'DELETE' if args.force else 'DRY-RUN (no changes)'}")
    print(f"v1 purge:      {'enabled (mirrored legacy rows deleted at any age; fresh v1-only rows kept)' if purge_v1 else 'disabled'}")
    print(f"Total sessions (legacy table): {all_sessions}")
    print(f"Legacy sessions to delete: {legacy_delete}")
    if has_v2:
        print(f"Stale sessions (session_v2):     {v2_stale}")
    if purge_v1:
        print(f"Fresh v1-only sessions kept (no v2 copy): {kept_v1_only}")
    print()

    print("Dependent rows that will cascade-delete (via session_id FK):")
    for table, col in LEGACY_CASCADE_DEPENDENTS.items():
        if table not in existing_tables:
            continue
        cur.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} IN ({legacy_sub})", legacy_params)
        print(f"  {table} (legacy): {cur.fetchone()[0]}")
    if has_v2:
        for table, col in V2_CASCADE_DEPENDENTS.items():
            if table not in existing_tables:
                continue
            cur.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} IN ({v2_sub})", v2_params)
            print(f"  {table} (v2): {cur.fetchone()[0]}")

    print()
    print("Dependent rows with no FK to session (deleted explicitly to prevent orphans):")
    for table, col in AGGREGATE_DEPENDENTS.items():
        if table not in existing_tables:
            continue
        cur.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} IN ({gone_sub})", gone_params)
        print(f"  {table}: {cur.fetchone()[0]}")
    # event cascades from event_sequence, report it too (only if both tables exist)
    if "event" in existing_tables and "event_sequence" in existing_tables:
        cur.execute(
            f"SELECT COUNT(*) FROM event WHERE aggregate_id IN "
            f"(SELECT aggregate_id FROM event_sequence WHERE aggregate_id IN ({gone_sub}))",
            gone_params,
        )
        print(f"  event (cascades from event_sequence): {cur.fetchone()[0]}")

    if args.list and (legacy_delete > 0 or v2_stale > 0):
        print()
        print(f"Sessions to delete (legacy {legacy_delete}, v2 {v2_stale}):")
        if has_v2:
            cur.execute(
                "SELECT 'legacy', id, title, datetime(time_updated/1000, 'unixepoch'), directory "
                f"FROM session WHERE id IN ({legacy_sub}) "
                "UNION ALL "
                "SELECT 'v2', id, title, datetime(time_updated/1000, 'unixepoch'), directory "
                f"FROM session_v2 WHERE id IN ({v2_sub}) "
                "ORDER BY 3 ASC",
                legacy_params + v2_params,
            )
        else:
            cur.execute(
                "SELECT 'legacy', id, title, datetime(time_updated/1000, 'unixepoch'), directory "
                f"FROM session WHERE id IN ({legacy_sub}) ORDER BY 3 ASC",
                legacy_params,
            )
        for src, sid, title, when, directory in cur.fetchall():
            title_short = (title or "").strip().replace("\n", " ")
            if len(title_short) > 80:
                title_short = title_short[:77] + "..."
            print(f"  [{src:>6}] {when}  {sid:<36}  {title_short}")
            if directory:
                print(f"           {directory}")

    if args.list and purge_v1 and kept_v1_only > 0:
        print()
        print(f"Fresh v1-only sessions KEPT ({kept_v1_only}, younger than cutoff, no v2 copy):")
        cur.execute(
            "SELECT id, title, datetime(time_updated/1000, 'unixepoch'), directory "
            "FROM session WHERE id NOT IN (SELECT id FROM session_v2) AND time_updated >= ? "
            "ORDER BY time_updated DESC",
            (cutoff_ms,),
        )
        for sid, title, when, directory in cur.fetchall():
            title_short = (title or "").strip().replace("\n", " ")
            if len(title_short) > 80:
                title_short = title_short[:77] + "..."
            print(f"  [ kept ] {when}  {sid:<36}  {title_short}")
            if directory:
                print(f"           {directory}")

    # Magic-context cross-check: preview in dry-run (subtracting sessions that
    # are about to be deleted), real sync after the opencode.db commit.
    mc_db_path = args.mc_db if args.mc_db else MC_DEFAULT_DB

    if not args.force:
        # Magic-context preview must see the post-deletion state: only
        # sessions that cease to exist entirely (no surviving row anywhere).
        cur.execute(gone_sub, gone_params)
        pending_deletes = {row[0] for row in cur.fetchall()}
        _, _, _, mc_conn = sync_magic_context(
            conn, mc_db_path, args, force=False, pending_deletes=pending_deletes
        )
        print()
        print("Dry-run: no rows deleted. Re-run with --force to delete.")
        conn.close()
        if mc_conn:
            mc_conn.close()
        return 0

    # Delete stale sessions from opencode.db
    print()
    print("Deleting...")

    # Collect per-table delete sets before starting the transaction. The two
    # tables are deleted independently so a session that is only stale on one
    # side never loses its fresh row on the other side.
    cur.execute(legacy_sub, legacy_params)
    legacy_ids = sorted({row[0] for row in cur.fetchall()})
    legacy_set = set(legacy_ids)
    v2_ids = []
    if has_v2:
        cur.execute(v2_sub, v2_params)
        v2_ids = sorted({row[0] for row in cur.fetchall()})
    v2_set = set(v2_ids)
    stale_session_ids = sorted(legacy_set | v2_set)
    total_to_delete = len(stale_session_ids)

    if total_to_delete == 0:
        print("Nothing to delete.")
        if args.vacuum:
            print("Running VACUUM anyway (this may take a while on a large DB)...")
            conn.execute("VACUUM")
            print("VACUUM done.")
        conn.close()
        return 0

    conn.execute("BEGIN")

    # Delete event_sequence first (cascades to event) — must run while session
    # rows still exist so the subquery can match aggregate_id = session.id.
    deleted_events = 0
    if "event_sequence" in existing_tables:
        deleted_events = conn.execute(
            f"DELETE FROM event_sequence WHERE aggregate_id IN ({gone_sub})",
            gone_params,
        ).rowcount
    print(f"  event_sequence: {deleted_events} rows (event cascades)")

    # Delete sessions in batches with progress reporting.
    # Cascading dependents (message, part, todo, session_share, and the v2
    # session_message/session_part/instruction_*/session_inbox/blob_ref chain)
    # are removed automatically by ON DELETE CASCADE foreign keys.
    BATCH_SIZE = 100
    total_deleted = 0
    legacy_rows = 0
    v2_rows = 0
    start_time = time.time()

    for i in range(0, total_to_delete, BATCH_SIZE):
        batch = stale_session_ids[i:i + BATCH_SIZE]
        legacy_batch = [sid for sid in batch if sid in legacy_set]
        v2_batch = [sid for sid in batch if sid in v2_set]
        if legacy_batch:
            legacy_rows += conn.execute(
                f"DELETE FROM session WHERE id IN ({','.join('?' * len(legacy_batch))})",
                legacy_batch,
            ).rowcount
        if v2_batch:
            v2_rows += conn.execute(
                f"DELETE FROM session_v2 WHERE id IN ({','.join('?' * len(v2_batch))})",
                v2_batch,
            ).rowcount
        total_deleted += len(batch)
        elapsed = time.time() - start_time
        pct = total_deleted / total_to_delete * 100
        rate = total_deleted / elapsed if elapsed > 0 else 0
        remaining = (total_to_delete - total_deleted) / rate if rate > 0 else 0
        print(
            f"\r  sessions: {total_deleted}/{total_to_delete} ({pct:.0f}%) "
            f"{elapsed:.0f}s elapsed, ~{remaining:.0f}s remaining "
            f"({cascade_count} tables cascade)",
            file=sys.stderr, end="", flush=True,
        )

    print(file=sys.stderr)  # newline after progress bar

    conn.execute("COMMIT")
    elapsed_total = time.time() - start_time
    print(
        f"Deleted {total_deleted} sessions ({legacy_rows} legacy rows, "
        f"{v2_rows} v2 rows) in {elapsed_total:.1f}s "
        f"({cascade_count} tables cascade)."
    )

    # Now do the magic-context cross-check with force
    orphan_count, dead_count, mc_table_counts, mc_conn = sync_magic_context(
        conn, mc_db_path, args, force=True
    )
    if mc_conn:
        mc_conn.close()

    if args.vacuum:
        print("Running VACUUM (this may take a while on a large DB)...")
        conn.execute("VACUUM")
        print("VACUUM done.")

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())