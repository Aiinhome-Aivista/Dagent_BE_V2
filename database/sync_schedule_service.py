"""
sync_schedule_service.py — Dynamic user/workspace-scoped incremental sync scheduler.

Manages:
  - `workspace_sync_schedules` & `workspace_sync_logs` MySQL tables
  - Dynamic APScheduler CronTrigger registration (1, 2, or N daily times)
  - Per-(session_id, connection_id) concurrency locking
  - Automated incremental pipeline:
      connect -> detect & apply incremental/metadata changes ->
      update Knowledge Graph -> update Vector Store -> refresh Summary cache
"""

import gc
import json
import re
import threading
from datetime import datetime

from apscheduler.triggers.cron import CronTrigger
from database.config import MYSQL_CONFIG
from database.db_connection import get_db_connection as _pymysql_conn

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

_scheduler_ref = None
_locks_guard = threading.Lock()
_sync_locks: dict[str, threading.Lock] = {}

_NON_DB_TYPES = {
    "web_search",
    "google_sheets",
    "saved_web_result",
    "doc_upload",
    "doc_chunk_upload",
    "csv_upload",
    "csv_chunk_upload",
}


def _get_lock(session_id: str, connection_id: int | None) -> threading.Lock:
    key = f"{session_id}:{connection_id or 'all'}"
    with _locks_guard:
        if key not in _sync_locks:
            _sync_locks[key] = threading.Lock()
        return _sync_locks[key]


def ensure_sync_schedule_tables(conn=None):
    """Create `workspace_sync_schedules` and `workspace_sync_logs` if missing."""
    owns_conn = conn is None
    if owns_conn:
        conn = _pymysql_conn()
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS workspace_sync_schedules (
                id INT AUTO_INCREMENT PRIMARY KEY,
                user_id INT NOT NULL,
                workspace_id INT NULL,
                session_id VARCHAR(128) NOT NULL,
                connection_id INT NULL,
                schedule_times JSON NOT NULL,
                timezone VARCHAR(64) NOT NULL DEFAULT 'Asia/Kolkata',
                is_active TINYINT(1) NOT NULL DEFAULT 1,
                last_run_at DATETIME NULL,
                next_run_at DATETIME NULL,
                last_status VARCHAR(32) NULL,
                last_error TEXT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                INDEX idx_ws_sched_user_session (user_id, session_id),
                INDEX idx_ws_sched_workspace (workspace_id),
                INDEX idx_ws_sched_active (is_active)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS workspace_sync_logs (
                id INT AUTO_INCREMENT PRIMARY KEY,
                schedule_id INT NULL,
                user_id INT NOT NULL,
                workspace_id INT NULL,
                session_id VARCHAR(128) NOT NULL,
                connection_id INT NULL,
                started_at DATETIME NOT NULL,
                finished_at DATETIME NULL,
                status VARCHAR(32) NOT NULL,
                rows_synced INT NOT NULL DEFAULT 0,
                metadata_changed TINYINT(1) NOT NULL DEFAULT 0,
                details JSON NULL,
                error_message TEXT NULL,
                INDEX idx_ws_log_schedule (schedule_id),
                INDEX idx_ws_log_session (session_id, started_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS workspace_sync_snapshots (
                id INT AUTO_INCREMENT PRIMARY KEY,
                schedule_id INT NULL,
                log_id INT NULL,
                user_id INT NOT NULL,
                session_id VARCHAR(128) NOT NULL,
                connection_id INT NULL,
                workspace_db VARCHAR(128) NOT NULL,
                table_name VARCHAR(128) NOT NULL,
                change_type VARCHAR(32) NOT NULL,
                before_row_count INT NOT NULL DEFAULT 0,
                after_row_count INT NOT NULL DEFAULT 0,
                rows_added INT NOT NULL DEFAULT 0,
                rows_updated INT NOT NULL DEFAULT 0,
                rows_removed INT NOT NULL DEFAULT 0,
                before_sample JSON NULL,
                after_sample JSON NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                INDEX idx_ws_snap_session (session_id, created_at),
                INDEX idx_ws_snap_schedule (schedule_id, created_at),
                INDEX idx_ws_snap_log (log_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        conn.commit()
        cur.close()
    finally:
        if owns_conn and conn:
            conn.close()


def validate_schedule_times(times_list) -> list[str]:
    """Validate and deduplicate a list of 'HH:MM' 24-hour time strings."""
    if not isinstance(times_list, list) or not times_list:
        raise ValueError("schedule_times must be a non-empty list of 'HH:MM' strings (e.g. ['09:00', '21:00']).")
    cleaned = []
    seen = set()
    for t in times_list:
        t_str = str(t).strip()
        if not _TIME_RE.match(t_str):
            raise ValueError(f"Invalid time format '{t_str}'. Expected 24-hour 'HH:MM' (e.g. '09:00').")
        if t_str not in seen:
            seen.add(t_str)
            cleaned.append(t_str)
    return sorted(cleaned)


def _parse_times_field(raw_times) -> list[str]:
    if isinstance(raw_times, list):
        return raw_times
    if isinstance(raw_times, str):
        try:
            parsed = json.loads(raw_times)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


def remove_schedule_jobs(schedule_id: int):
    """Remove all APScheduler jobs belonging to `schedule_id`."""
    if _scheduler_ref is None:
        return
    prefix = f"ws_sync_{schedule_id}_"
    for job in list(_scheduler_ref.get_jobs()):
        if job.id.startswith(prefix):
            try:
                _scheduler_ref.remove_job(job.id)
            except Exception:
                pass


def register_schedule_jobs(schedule_row: dict) -> datetime | None:
    """
    Register (or replace) APScheduler CronTrigger jobs for a schedule row.
    Returns the earliest upcoming `next_run_time` (naive UTC/local) or None.
    """
    if _scheduler_ref is None:
        return None

    schedule_id = int(schedule_row["id"])
    remove_schedule_jobs(schedule_id)

    if not int(schedule_row.get("is_active", 1)):
        return None

    times = _parse_times_field(schedule_row.get("schedule_times"))
    tz = schedule_row.get("timezone") or "Asia/Kolkata"
    next_runs = []

    for idx, t_str in enumerate(times):
        if not _TIME_RE.match(str(t_str).strip()):
            continue
        hour_str, minute_str = str(t_str).strip().split(":")
        job_id = f"ws_sync_{schedule_id}_{idx}"
        trigger = CronTrigger(hour=int(hour_str), minute=int(minute_str), timezone=tz)
        job = _scheduler_ref.add_job(
            func=run_workspace_sync_job,
            trigger=trigger,
            args=[schedule_id],
            id=job_id,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        if job and job.next_run_time:
            next_runs.append(job.next_run_time.replace(tzinfo=None))

    return min(next_runs) if next_runs else None


def is_workspace_sync_enabled(conn, workspace_id: int | None = None, session_id: str | None = None) -> bool:
    """Return True iff Admin enabled `sync_schedule_enabled` on `workspaces` (defaults False if column missing)."""
    try:
        with conn.cursor() as cur:
            if workspace_id:
                cur.execute("SELECT sync_schedule_enabled FROM workspaces WHERE id=%s LIMIT 1", (int(workspace_id),))
            elif session_id:
                cur.execute("SELECT sync_schedule_enabled FROM workspaces WHERE session_id=%s LIMIT 1", (session_id,))
            else:
                return False
            row = cur.fetchone()
        return bool(row and int(row.get("sync_schedule_enabled") or 0) == 1)
    except Exception:
        return False


def _get_workspace_info(conn, session_id: str) -> tuple[str, str]:
    """Return `(workspace_name, workspace_db)` for a session_id."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT workspace_name, workspace_db FROM workspaces WHERE session_id=%s LIMIT 1",
            (session_id,),
        )
        ws_row = cur.fetchone()
    if not ws_row:
        return ("Unknown Workspace", "")
    ws_name = ws_row.get("workspace_name") or ws_row.get("workspace_db") or session_id
    return (ws_name, ws_row.get("workspace_db") or "")


def check_and_log_sync_schedules():
    """Periodic heartbeat log (matching [Mailer] style) showing active schedules, workspaces, and connectors."""
    now = datetime.now()
    day_name = now.strftime("%A")
    time_str = now.strftime("%H:%M:%S")
    print(f"[SyncScheduler] Checking schedules for {day_name} at {time_str}...")
    try:
        conn = _pymysql_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM workspace_sync_schedules WHERE is_active = 1 ORDER BY id ASC")
                rows = cur.fetchall()
            for r in rows:
                ws_name, _ = _get_workspace_info(conn, r["session_id"])
                conns = _get_target_connections(conn, int(r["user_id"]), r["session_id"], r.get("connection_id"))
                conn_labels = ", ".join(
                    f"{c.get('connection_name') or c['connection_id']} ({c.get('db_type')})" for c in conns
                ) or "none"
                times = _parse_times_field(r.get("schedule_times"))
                print(
                    f"[SyncScheduler]   -> Schedule #{r['id']} | Workspace: '{ws_name}' | "
                    f"Connectors: [{conn_labels}] | Times: {times} | Next: {r.get('next_run_at')}"
                )
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT id, status, rows_synced, metadata_changed, finished_at
                        FROM workspace_sync_logs
                        WHERE schedule_id = %s
                        ORDER BY id DESC LIMIT 1
                        """,
                        (r["id"],),
                    )
                    last_log = cur.fetchone()
                    if not last_log:
                        print("[SyncScheduler]      Last Run: Not run yet")
                    else:
                        print(
                            f"[SyncScheduler]      Last Run: {last_log.get('finished_at')} | "
                            f"Status: {last_log.get('status')} | Rows synced: {last_log.get('rows_synced', 0)}"
                        )
                        cur.execute(
                            """
                            SELECT table_name, change_type, before_row_count, after_row_count,
                                   rows_added, rows_updated, rows_removed
                            FROM workspace_sync_snapshots
                            WHERE log_id = %s
                            ORDER BY id ASC
                            """,
                            (last_log["id"],),
                        )
                        snaps = cur.fetchall()
                        if snaps:
                            for s in snaps:
                                print(
                                    f"[SyncScheduler]      Table '{s['table_name']}' ({s['change_type']}): "
                                    f"+{s['rows_added']} added, ~{s['rows_updated']} updated, -{s['rows_removed']} removed "
                                    f"(before: {s['before_row_count']} -> after: {s['after_row_count']})"
                                )
                        else:
                            print("[SyncScheduler]      Tables: No row or schema changes in last run")
        finally:
            conn.close()
    except Exception as e:
        print(f"[SyncScheduler] Heartbeat log error: {e}")


def init_sync_scheduler(scheduler):
    """
    Initialize tables and load all active workspace sync schedules into APScheduler.
    Safe to call once at Flask startup.
    """
    global _scheduler_ref
    _scheduler_ref = scheduler

    try:
        conn = _pymysql_conn()
        ensure_sync_schedule_tables(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM workspace_sync_schedules WHERE is_active = 1")
            rows = cur.fetchall()
            for row in rows:
                next_run = register_schedule_jobs(row)
                if next_run:
                    cur.execute(
                        "UPDATE workspace_sync_schedules SET next_run_at=%s WHERE id=%s",
                        (next_run, row["id"]),
                    )
        conn.commit()
        conn.close()
        scheduler.add_job(
            func=check_and_log_sync_schedules,
            trigger="interval",
            minutes=15,
            id="ws_sync_heartbeat",
            replace_existing=True,
            max_instances=1,
        )
        print(f"[SyncScheduler] Loaded {len(rows)} active workspace sync schedule(s).")
    except Exception as e:
        print(f"[SyncScheduler] Startup load failed: {e}")


def _update_vector_store_metadata(session_id: str, workspace_db: str):
    """
    Upsert schema & table metadata for `workspace_db` into ChromaDB (`./chroma_store`)
    so semantic search reflects any newly synced tables or columns.
    """
    if not workspace_db:
        return
    try:
        import chromadb
        from sentence_transformers import SentenceTransformer

        conn = _pymysql_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE
                    FROM information_schema.columns
                    WHERE TABLE_SCHEMA = %s
                    ORDER BY TABLE_NAME, ORDINAL_POSITION
                    """,
                    (workspace_db,),
                )
                cols = cur.fetchall()
        finally:
            conn.close()

        if not cols:
            return

        tables_map: dict[str, list[str]] = {}
        for r in cols:
            tname = r["TABLE_NAME"]
            cname = r["COLUMN_NAME"]
            dtype = r["DATA_TYPE"]
            tables_map.setdefault(tname, []).append(f"{cname} ({dtype})")

        docs, ids, metas = [], [], []
        for tname, col_list in tables_map.items():
            docs.append(f"Table `{tname}` in database `{workspace_db}` has columns: {', '.join(col_list)}")
            ids.append(f"{session_id}__{tname}")
            metas.append({"session_id": session_id, "workspace_db": workspace_db, "table": tname})

        client = chromadb.PersistentClient(path="./chroma_store")
        model = SentenceTransformer("all-MiniLM-L6-v2")
        collection = client.get_or_create_collection(name="workspace_schema_metadata")
        embeddings = model.encode(docs).tolist()
        collection.upsert(ids=ids, documents=docs, embeddings=embeddings, metadatas=metas)
        print(f"[SyncScheduler] Vector store updated for session={session_id} ({len(docs)} tables)")
    except Exception as vec_err:
        print(f"[SyncScheduler] Vector store update skipped ({session_id}): {vec_err}")


def _invalidate_summary_cache(session_id: str):
    """Mark/remove stale summary cache so next summary fetch reflects updated data."""
    try:
        conn = _pymysql_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM session_analysis_cache WHERE session_id=%s", (session_id,))
            conn.commit()
        finally:
            conn.close()
    except Exception as sum_err:
        print(f"[SyncScheduler] Summary cache invalidation skipped ({session_id}): {sum_err}")


def _get_target_connections(conn, user_id: int, session_id: str, connection_id: int | None) -> list[dict]:
    """Return active DB connections for the workspace/session."""
    with conn.cursor() as cur:
        if connection_id:
            cur.execute(
                """
                SELECT ch.id AS connection_id, ch.db_type, ch.connection_name
                FROM connection_history ch
                INNER JOIN database_credential dc ON dc.connection_id = ch.id
                WHERE ch.id = %s AND ch.user_id = %s AND ch.session_id = %s
                  AND ch.status = 'success'
                LIMIT 1
                """,
                (connection_id, user_id, session_id),
            )
            rows = cur.fetchall()
        else:
            cur.execute(
                """
                SELECT ch.id AS connection_id, ch.db_type, ch.connection_name
                FROM connection_history ch
                INNER JOIN database_credential dc ON dc.connection_id = ch.id
                WHERE ch.user_id = %s AND ch.session_id = %s
                  AND ch.status = 'success'
                ORDER BY ch.id ASC
                """,
                (user_id, session_id),
            )
            rows = cur.fetchall()

    return [
        r for r in rows
        if (r.get("db_type") or "").strip().lower() not in _NON_DB_TYPES
    ]


def _normalize_cell_for_diff(val):
    if val is None:
        return None
    if isinstance(val, (bytes, bytearray)):
        return val.decode("utf-8", errors="ignore")
    if isinstance(val, (datetime,)):
        return val.isoformat()
    if hasattr(val, "isoformat"):
        return val.isoformat()
    if isinstance(val, float):
        return round(val, 6)
    return str(val)


def _row_to_key_tuple(row) -> tuple:
    return tuple(_normalize_cell_for_diff(v) for v in row)


def _key_tuple_to_dict(key_tuple: tuple, cols: list[str]) -> dict:
    return {cols[i]: key_tuple[i] for i in range(min(len(cols), len(key_tuple)))}


def _row_to_key_and_dict(row, cols: list[str]) -> tuple[str, dict]:
    norm_vals = [_normalize_cell_for_diff(v) for v in row]
    key = json.dumps(norm_vals, ensure_ascii=False)
    row_dict = {cols[i]: norm_vals[i] for i in range(min(len(cols), len(norm_vals)))}
    return key, row_dict


def _build_create_table_sql(source_cursor, table_name: str, target_table_name: str, db_type: str, active_schema: str | None) -> str:
    from database.external_sync_service import postgres_to_mysql_type, mssql_to_mysql_type

    if db_type in ("postgresql", "postgres"):
        source_cursor.execute(
            """
            SELECT column_name, data_type, is_nullable, character_maximum_length
            FROM information_schema.columns
            WHERE table_name = %s AND table_schema = %s
            ORDER BY ordinal_position
            """,
            (table_name, active_schema),
        )
        col_defs = []
        for col_name, data_type, is_nullable, char_len in source_cursor.fetchall():
            mysql_type = postgres_to_mysql_type(data_type, char_len)
            null_def = "NULL" if is_nullable == "YES" else "NOT NULL"
            col_defs.append(f"`{col_name}` {mysql_type} {null_def}")
        return f"CREATE TABLE `{target_table_name}` (\n  " + ",\n  ".join(col_defs) + "\n)"

    if db_type == "mssql":
        source_cursor.execute(
            """
            SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, CHARACTER_MAXIMUM_LENGTH
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_NAME = ? AND TABLE_SCHEMA = ?
            ORDER BY ORDINAL_POSITION
            """,
            (table_name, active_schema if active_schema else "dbo"),
        )
        col_defs = []
        for col_name, data_type, is_nullable, char_len in source_cursor.fetchall():
            mysql_type = mssql_to_mysql_type(data_type, char_len)
            null_def = "NULL" if is_nullable == "YES" else "NOT NULL"
            col_defs.append(f"`{col_name}` {mysql_type} {null_def}")
        return f"CREATE TABLE `{target_table_name}` (\n  " + ",\n  ".join(col_defs) + "\n)"

    source_cursor.execute(f"SHOW CREATE TABLE `{table_name}`")
    create_query = source_cursor.fetchone()[1]
    return create_query.replace(f"CREATE TABLE `{table_name}`", f"CREATE TABLE `{target_table_name}`")


def _batch_insert_rows(target_cursor, table_name: str, target_col_str: str, cleaned_rows: list, batch_size: int = 1000):
    if not cleaned_rows:
        return
    placeholders = ", ".join(["%s"] * len(cleaned_rows[0]))
    insert_query = f"INSERT INTO `{table_name}` ({target_col_str}) VALUES ({placeholders})"
    for i in range(0, len(cleaned_rows), batch_size):
        target_cursor.executemany(insert_query, cleaned_rows[i : i + batch_size])


def _sync_connection_with_diff_and_snapshots(user_id: int, connection_id: int, session_id: str, workspace_db: str) -> dict:
    """
    Connect to an external DB (`mssql`, `postgresql`, `mysql`), compare every table
    against `workspace_db` (detecting new tables, schema changes, new rows, AND
    in-place updated/removed rows), apply updates to `workspace_db`, log to
    `external_db_sync_log`, and return before/after snapshot diffs.
    """
    import pymysql
    from collections import Counter
    from database.external_sync_service import (
        clean_row,
        get_source_column_types,
        get_source_columns_list,
        get_quoted_columns,
        get_target_quoted_columns,
        get_source_table_select_name,
        _connect_mssql_pyodbc,
    )

    if not workspace_db:
        raise ValueError(f"No workspace_db allocated for session '{session_id}'")

    meta_conn = _pymysql_conn()
    try:
        with meta_conn.cursor() as cur:
            cur.execute(
                "SELECT db_type, credential FROM database_credential WHERE connection_id=%s AND user_id=%s LIMIT 1",
                (connection_id, user_id),
            )
            cred_row = cur.fetchone()
            if not cred_row:
                raise ValueError(f"Database credentials not found for connection_id={connection_id}")
            db_type = (cred_row["db_type"] or "").strip().lower()
            external_db = json.loads(cred_row["credential"])
            cur.execute("SELECT email FROM users WHERE id=%s LIMIT 1", (user_id,))
            u_row = cur.fetchone()
            username = (u_row["email"].split("@")[0]) if (u_row and u_row.get("email")) else "unknown"
    finally:
        meta_conn.close()

    if db_type == "tally":
        from database.tally_connector import sync_tally_database
        tally_res = sync_tally_database(user_id, connection_id, session_id, external_db, workspace_db, username)
        return {
            "tables_checked": 0,
            "total_existing_rows": 0,
            "rows_added": 0,
            "rows_updated": 0,
            "rows_removed": 0,
            "metadata_changed": False,
            "tables_updated": [],
            "snapshots": [],
            "tally_res": tally_res,
        }

    tunnel = None
    source_conn = None
    if db_type in ("postgresql", "postgres"):
        import psycopg2
        db_host = external_db["host"]
        db_port = external_db.get("port", 5432)
        if external_db.get("ssh_host"):
            from sshtunnel import SSHTunnelForwarder
            tunnel = SSHTunnelForwarder(
                (external_db["ssh_host"], int(external_db.get("ssh_port", 22))),
                ssh_username=external_db.get("ssh_username"),
                ssh_password=external_db.get("ssh_password"),
                ssh_pkey=external_db.get("ssh_key_file"),
                remote_bind_address=(external_db.get("remote_mysql_host", external_db["host"]), int(external_db.get("remote_mysql_port", db_port))),
            )
            tunnel.start()
            db_host = "127.0.0.1"
            db_port = tunnel.local_bind_port
        source_conn = psycopg2.connect(
            host=db_host, port=db_port, user=external_db["username"],
            password=external_db["password"], database=external_db["database"],
        )
        source_conn.autocommit = True
    elif db_type == "mssql":
        source_conn, tunnel = _connect_mssql_pyodbc(external_db)
        try:
            source_conn.timeout = 120
        except Exception:
            pass
    else:
        db_host = external_db["host"]
        db_port = int(external_db.get("port") or 3306)
        if external_db.get("ssh_host"):
            from sshtunnel import SSHTunnelForwarder
            tunnel = SSHTunnelForwarder(
                (external_db["ssh_host"], int(external_db.get("ssh_port", 22))),
                ssh_username=external_db.get("ssh_username"),
                ssh_password=external_db.get("ssh_password"),
                ssh_pkey=external_db.get("ssh_key_file"),
                remote_bind_address=(external_db.get("remote_mysql_host", external_db["host"]), int(external_db.get("remote_mysql_port", db_port))),
            )
            tunnel.start()
            db_host = "127.0.0.1"
            db_port = tunnel.local_bind_port
        source_conn = pymysql.connect(
            host=db_host, port=db_port, user=external_db["username"],
            password=external_db["password"], database=external_db["database"], autocommit=True,
        )

    target_conn = pymysql.connect(
        host=MYSQL_CONFIG["host"],
        port=int(MYSQL_CONFIG.get("port", 3306)),
        user=MYSQL_CONFIG["user"],
        password=MYSQL_CONFIG["password"],
        database=workspace_db,
        autocommit=True,
    )

    tables_checked = 0
    total_existing_rows = 0
    total_added = 0
    total_updated = 0
    total_removed = 0
    metadata_changed = False
    tables_updated = []
    snapshots = []

    try:
        with source_conn.cursor() as source_cursor, target_conn.cursor() as target_cursor:
            schema_name = external_db.get("schema")
            if db_type in ("postgresql", "postgres"):
                if schema_name:
                    source_cursor.execute(f"SET search_path TO {schema_name}")
                    source_cursor.execute(
                        "SELECT table_name, %s::varchar FROM information_schema.tables WHERE table_schema=%s AND table_type='BASE TABLE'",
                        (schema_name, schema_name),
                    )
                else:
                    source_cursor.execute(
                        "SELECT table_name, table_schema FROM information_schema.tables WHERE table_schema NOT IN ('pg_catalog','information_schema','pg_toast') AND table_type='BASE TABLE'"
                    )
                source_tables = [(r[0], r[1]) for r in source_cursor.fetchall()]
            elif db_type == "mssql":
                source_cursor.execute("SELECT TABLE_NAME, TABLE_SCHEMA FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_TYPE='BASE TABLE'")
                source_tables = [(r[0], r[1]) for r in source_cursor.fetchall()]
            else:
                source_cursor.execute("SHOW FULL TABLES WHERE Table_type='BASE TABLE'")
                source_tables = [(r[0], None) for r in source_cursor.fetchall()]

            target_cursor.execute("SHOW TABLES")
            existing_target_tables = {t[0] for t in target_cursor.fetchall()}
            target_cursor.execute("SET FOREIGN_KEY_CHECKS=0")
            try:
                target_cursor.execute("SET SESSION lock_wait_timeout = 30")
            except Exception:
                pass

            log_query = f"""
                INSERT INTO `{MYSQL_CONFIG["database"]}`.external_db_sync_log
                (user_id, new_user_db, username, external_database, table_name, action_type, rows_affected, session_id, data_size_mb, exact_size_mb, total_rows, total_columns, sync_time)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, CURRENT_TIMESTAMP)
            """

            for table_name, schema_from_db in source_tables:
                tables_checked += 1
                active_schema = schema_from_db or schema_name
                if db_type in ("postgresql", "postgres") and not schema_name:
                    target_table = f"{external_db['database']}_{active_schema}_{table_name}"
                else:
                    target_table = table_name

                col_list = get_source_columns_list(source_cursor, table_name, db_type, active_schema)
                col_types = get_source_column_types(source_cursor, table_name, db_type, active_schema)
                source_col_str = get_quoted_columns(col_list, db_type)
                target_col_str = get_target_quoted_columns(col_list)

                print(f"[Step 3/4] Checking table '{target_table}' (streaming source)...", flush=True)
                select_table_expr = get_source_table_select_name(table_name, db_type)
                if db_type == "mssql":
                    select_table_expr = f"{select_table_expr} WITH (NOLOCK)"
                source_select_sql = f"SELECT {source_col_str} FROM {select_table_expr}"

                if target_table not in existing_target_tables:
                    create_sql = _build_create_table_sql(source_cursor, table_name, target_table, db_type, active_schema)
                    target_cursor.execute(create_sql)
                    source_cursor.execute(source_select_sql)
                    source_row_count = 0
                    after_sample = []
                    while True:
                        chunk = source_cursor.fetchmany(5000)
                        if not chunk:
                            break
                        source_row_count += len(chunk)
                        if len(after_sample) < 25:
                            for r in chunk[: 25 - len(after_sample)]:
                                after_sample.append(_key_tuple_to_dict(_row_to_key_tuple(r), col_list))
                        cleaned_chunk = [clean_row(r, col_types) for r in chunk]
                        _batch_insert_rows(target_cursor, target_table, target_col_str, cleaned_chunk)

                    total_existing_rows += source_row_count
                    metadata_changed = True
                    total_added += source_row_count
                    tables_updated.append(target_table)

                    snapshots.append({
                        "table_name": target_table,
                        "change_type": "NEW_TABLE",
                        "before_row_count": 0,
                        "after_row_count": source_row_count,
                        "rows_added": source_row_count,
                        "rows_updated": 0,
                        "rows_removed": 0,
                        "before_sample": [],
                        "after_sample": after_sample,
                    })
                    target_cursor.execute(
                        log_query,
                        (user_id, workspace_db, username, external_db["database"], target_table,
                         "NEW_TABLE", source_row_count, session_id, 0.0, 0.0, source_row_count, len(col_list)),
                    )
                    print(f"[Step 3/4] Table '{target_table}' NEW_TABLE (+{source_row_count} rows)", flush=True)
                    continue

                # Stream source rows in chunks using 64-bit hashes to keep memory low
                source_cursor.execute(source_select_sql)
                source_counter = Counter()
                source_row_count = 0
                while True:
                    chunk = source_cursor.fetchmany(10000)
                    if not chunk:
                        break
                    source_row_count += len(chunk)
                    source_counter.update(hash(_row_to_key_tuple(r)) for r in chunk)

                total_existing_rows += source_row_count
                print(f"[Step 3/4] Table '{target_table}': streamed {source_row_count} source rows, diffing...", flush=True)

                # Table exists — inspect columns & stream target rows for diff
                target_cursor.execute(f"SHOW COLUMNS FROM `{target_table}`")
                target_cols = [c[0] for c in target_cursor.fetchall()]
                schema_changed = (target_cols != col_list)

                target_col_select = get_target_quoted_columns(target_cols)
                target_select_sql = f"SELECT {target_col_select} FROM `{target_table}`"
                target_cursor.execute(target_select_sql)
                target_counter = Counter()
                target_row_count = 0
                while True:
                    chunk = target_cursor.fetchmany(10000)
                    if not chunk:
                        break
                    target_row_count += len(chunk)
                    target_counter.update(hash(_row_to_key_tuple(r)) for r in chunk)

                removed_hashes = target_counter - source_counter
                added_hashes = source_counter - target_counter
                del source_counter, target_counter

                if not schema_changed and not removed_hashes and not added_hashes:
                    print(f"[Step 3/4] Table '{target_table}' up to date ({source_row_count} rows)", flush=True)
                    if source_row_count > 50000:
                        gc.collect()
                    continue

                removed_count = sum(removed_hashes.values())
                added_count = sum(added_hashes.values())
                rows_updated = min(removed_count, added_count)
                rows_added = max(0, added_count - removed_count)
                rows_removed = max(0, removed_count - added_count)

                total_added += rows_added
                total_updated += rows_updated
                total_removed += rows_removed
                if schema_changed:
                    metadata_changed = True
                tables_updated.append(target_table)

                change_type = "SCHEMA_CHANGE" if schema_changed else "DATA_UPDATE"

                before_sample = []
                if removed_hashes:
                    removed_set = set(removed_hashes.keys())
                    target_cursor.execute(target_select_sql)
                    while len(before_sample) < 25:
                        chunk = target_cursor.fetchmany(10000)
                        if not chunk:
                            break
                        for r in chunk:
                            kt = _row_to_key_tuple(r)
                            if hash(kt) in removed_set:
                                before_sample.append(_key_tuple_to_dict(kt, target_cols))
                                if len(before_sample) >= 25:
                                    break

                if schema_changed:
                    target_cursor.execute(f"DROP TABLE IF EXISTS `{target_table}`")
                    create_sql = _build_create_table_sql(source_cursor, table_name, target_table, db_type, active_schema)
                    target_cursor.execute(create_sql)
                else:
                    target_cursor.execute(f"TRUNCATE TABLE `{target_table}`")

                after_sample = []
                added_set = set(added_hashes.keys()) if added_hashes else set()
                source_cursor.execute(source_select_sql)
                while True:
                    chunk = source_cursor.fetchmany(5000)
                    if not chunk:
                        break
                    if added_set and len(after_sample) < 25:
                        for r in chunk:
                            kt = _row_to_key_tuple(r)
                            if hash(kt) in added_set:
                                after_sample.append(_key_tuple_to_dict(kt, col_list))
                                if len(after_sample) >= 25:
                                    break
                    cleaned_chunk = [clean_row(r, col_types) for r in chunk]
                    _batch_insert_rows(target_cursor, target_table, target_col_str, cleaned_chunk)

                if source_row_count > 50000:
                    gc.collect()

                snapshots.append({
                    "table_name": target_table,
                    "change_type": change_type,
                    "before_row_count": target_row_count,
                    "after_row_count": source_row_count,
                    "rows_added": rows_added,
                    "rows_updated": rows_updated,
                    "rows_removed": rows_removed,
                    "before_sample": before_sample,
                    "after_sample": after_sample,
                })
                target_cursor.execute(
                    log_query,
                    (user_id, workspace_db, username, external_db["database"], target_table,
                     change_type, rows_added + rows_updated, session_id, 0.0, 0.0, source_row_count, len(col_list)),
                )
                print(
                    f"[Step 3/4] Table '{target_table}' {change_type} "
                    f"(+{rows_added} added, ~{rows_updated} updated, -{rows_removed} removed)",
                    flush=True,
                )

            target_cursor.execute("SET FOREIGN_KEY_CHECKS=1")
    finally:
        if source_conn:
            try:
                source_conn.close()
            except Exception:
                pass
        if target_conn:
            try:
                target_conn.close()
            except Exception:
                pass
        if tunnel:
            try:
                tunnel.stop()
            except Exception:
                pass

    return {
        "tables_checked": tables_checked,
        "total_existing_rows": total_existing_rows,
        "rows_added": total_added,
        "rows_updated": total_updated,
        "rows_removed": total_removed,
        "metadata_changed": metadata_changed,
        "tables_updated": tables_updated,
        "snapshots": snapshots,
    }


def _record_snapshots(schedule_id, log_id, user_id, session_id, connection_id, workspace_db, snapshots: list[dict]):
    if not snapshots:
        return
    try:
        conn = _pymysql_conn()
        try:
            with conn.cursor() as cur:
                for snap in snapshots:
                    cur.execute(
                        """
                        INSERT INTO workspace_sync_snapshots
                        (schedule_id, log_id, user_id, session_id, connection_id, workspace_db,
                         table_name, change_type, before_row_count, after_row_count,
                         rows_added, rows_updated, rows_removed, before_sample, after_sample)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            schedule_id, log_id, user_id, session_id, connection_id, workspace_db,
                            snap["table_name"], snap["change_type"],
                            snap["before_row_count"], snap["after_row_count"],
                            snap["rows_added"], snap["rows_updated"], snap["rows_removed"],
                            json.dumps(snap.get("before_sample") or [], default=str),
                            json.dumps(snap.get("after_sample") or [], default=str),
                        ),
                    )
            conn.commit()
        finally:
            conn.close()
    except Exception as snap_err:
        print(f"[SyncScheduler] Failed saving snapshots: {snap_err}")


def _sync_default_chat_history_summary(conn, session_id: str, user_id: int | None, report: str) -> None:
    """
    Update (or create) the `default_DD_MM_YYYY` summary entry in `session_chat_history`
    so the dashboard summary and latest default date stay current after scheduled syncs.
    """
    if not report or not user_id:
        return
    from controllers.session_chat_history_controller import _ensure_table

    default_name = f"default_{datetime.now().strftime('%d_%m_%Y')}"
    default_follow_ups = json.dumps([
        "What are the key takeaways?",
        "Can we dive deeper into the anomalies?",
        "What actions should we take next?",
    ])
    empty_viz = json.dumps([])

    cur = conn.cursor(dictionary=True)
    try:
        _ensure_table(cur)
        cur.execute(
            """
            SELECT visit_number
            FROM session_chat_history
            WHERE session_id = %s AND user_id = %s AND LEFT(question, 8) = 'default_'
            ORDER BY visit_number DESC, turn_index ASC
            LIMIT 1
            """,
            (session_id, int(user_id)),
        )
        existing = cur.fetchone()

        if existing:
            visit_number = int(existing["visit_number"])
            cur.execute(
                """
                UPDATE session_chat_history
                SET question=%s, answer=%s, follow_up_questions=%s, visualizations=%s, mode='answer'
                WHERE session_id=%s AND user_id=%s AND visit_number=%s AND turn_index=0
                """,
                (default_name, report, default_follow_ups, empty_viz, session_id, int(user_id), visit_number),
            )
            if cur.rowcount == 0:
                cur.execute(
                    """
                    INSERT INTO session_chat_history
                        (session_id, user_id, turn_index, visit_number, question, answer,
                         follow_up_questions, visualizations, intent, mode)
                    VALUES (%s, %s, 0, %s, %s, %s, %s, %s, NULL, 'answer')
                    """,
                    (session_id, int(user_id), visit_number, default_name, report, default_follow_ups, empty_viz),
                )
        else:
            cur.execute(
                """
                SELECT COALESCE(MAX(visit_number), 0) AS max_v
                FROM session_chat_history
                WHERE session_id = %s AND user_id = %s
                """,
                (session_id, int(user_id)),
            )
            max_row = cur.fetchone()
            visit_number = (int(max_row["max_v"]) + 1) if max_row else 1
            cur.execute(
                """
                INSERT INTO session_chat_history
                    (session_id, user_id, turn_index, visit_number, question, answer,
                     follow_up_questions, visualizations, intent, mode)
                VALUES (%s, %s, 0, %s, %s, %s, %s, %s, NULL, 'answer')
                """,
                (session_id, int(user_id), visit_number, default_name, report, default_follow_ups, empty_viz),
            )

        conn.commit()
        print(f"[Process] Updated default chat summary '{default_name}' for session={session_id}, user_id={user_id}")
    except Exception as chat_err:
        print(f"[Process] Default chat summary update skipped ({session_id}): {chat_err}")
    finally:
        cur.close()


def _auto_regenerate_session_analysis(session_id: str, workspace_db: str, user_id: int | None = None) -> dict:
    """
    Automatically run the Process step (regenerate Analysis Summary + Charts
    and save to `session_analysis_cache`) after data/schema changes.
    """
    import mysql.connector
    from database.prompt_loader import get_prompt
    from controllers.session_analysis_controller import (
        _fetch_web_data,
        _fetch_db_data,
        _build_context,
        _hash_context,
        _call_mistral,
        generate_session_graph,
        _save_cache,
    )

    conn = mysql.connector.connect(**MYSQL_CONFIG)
    try:
        topics: list[str] = []
        databases: list[str] = []
        workspace_id = None
        target_arango_db = None

        cur = conn.cursor(dictionary=True)
        try:
            cur.execute(
                "SELECT `topics`, `databases` FROM `session_analysis_cache` WHERE `session_id` = %s LIMIT 1",
                (session_id,),
            )
            cache_row = cur.fetchone()
            if cache_row:
                try:
                    topics = json.loads(cache_row.get("topics") or "[]")
                except Exception:
                    topics = []
                try:
                    databases = json.loads(cache_row.get("databases") or "[]")
                except Exception:
                    databases = []

            if not databases:
                cur.execute(
                    """
                    SELECT DISTINCT external_database
                    FROM external_db_sync_log
                    WHERE session_id = %s
                      AND external_database IS NOT NULL
                      AND external_database != ''
                    """,
                    (session_id,),
                )
                databases = [r["external_database"] for r in cur.fetchall() if r.get("external_database")]

            if not databases and workspace_db:
                databases = [workspace_db]

            cur.execute(
                "SELECT id AS workspace_id, workspace_arango_db FROM workspaces WHERE session_id = %s LIMIT 1",
                (session_id,),
            )
            ws_row = cur.fetchone()
            if ws_row:
                workspace_id = ws_row.get("workspace_id")
                target_arango_db = ws_row.get("workspace_arango_db")

            # Invalidate old cache before regenerating
            cur.execute("DELETE FROM session_analysis_cache WHERE session_id = %s", (session_id,))
            conn.commit()
        finally:
            cur.close()

        if not topics and not databases:
            return {"status": "skipped", "reason": "No topics or databases found for session"}

        # Prefer the workspace's dynamic session_analysis_controller_code so charts & KPIs (report_content) are generated
        if workspace_id is not None:
            try:
                import sys
                from controllers.session_analysis_controller import session_analysis_controller

                app_mod = sys.modules.get("app") or sys.modules.get("__main__")
                if app_mod and hasattr(app_mod, "execute_dynamic_controller") and hasattr(app_mod, "app"):
                    flask_app = app_mod.app
                    exec_dyn = app_mod.execute_dynamic_controller
                    get_conn_fn = getattr(app_mod, "get_db_connection", _pymysql_conn)

                    payload = {
                        "session_id": session_id,
                        "topics": topics,
                        "databases": databases,
                        "workspace_id": workspace_id,
                    }
                    with flask_app.test_request_context("/session-analysis", method="POST", json=payload):
                        dyn_res = exec_dyn(
                            workspace_id,
                            "session_analysis_controller_code",
                            session_analysis_controller,
                            get_conn_fn,
                        )
                    resp_obj = dyn_res[0] if isinstance(dyn_res, tuple) else dyn_res
                    resp_json = resp_obj.get_json(silent=True) if hasattr(resp_obj, "get_json") else None
                    if isinstance(resp_json, dict) and resp_json.get("status") == "success":
                        answer_payload = resp_json.get("report_content") or resp_json.get("report") or ""
                        if isinstance(answer_payload, dict):
                            answer_payload = json.dumps(answer_payload, ensure_ascii=False, default=str)
                        elif not isinstance(answer_payload, str):
                            answer_payload = str(answer_payload)
                        if answer_payload:
                            _sync_default_chat_history_summary(conn, session_id, user_id, answer_payload)
                        print(f"[Process] Regenerated dynamic summary & charts for session={session_id}")
                        return {
                            "status": "success",
                            "graph_url": resp_json.get("graph_url"),
                            "databases": databases,
                            "topics": topics,
                            "dynamic": True,
                        }
            except Exception as dyn_err:
                print(f"[Process] Dynamic session_analysis failed, falling back to static ({session_id}): {dyn_err}")

        web_data = _fetch_web_data(session_id, topics, conn)
        db_data = _fetch_db_data(session_id, databases, conn)
        if not web_data and not any(len(d.get("tables", [])) > 0 for d in db_data):
            return {"status": "skipped", "reason": "No tables or web data available to analyze"}

        system_prompt = get_prompt(workspace_id, "session_analysis_controller_code") or ""
        if not system_prompt.strip():
            return {"status": "failed", "error": "Analysis prompt 'session_analysis_controller_code' not configured"}

        context = _build_context(web_data, db_data)
        data_hash = _hash_context(context)

        analysis = _call_mistral(context, topics, databases, system_prompt)
        graph_url = generate_session_graph(session_id, web_data, db_data, target_arango_db, workspace_id)

        if not analysis:
            return {"status": "failed", "error": "LLM analysis returned empty response", "graph_url": graph_url}

        report = analysis.get("report", "")
        if isinstance(report, dict):
            report = json.dumps(report, ensure_ascii=False, default=str)
        elif not isinstance(report, str):
            report = str(report)

        _save_cache(session_id, data_hash, report, graph_url, topics, databases, conn)
        _sync_default_chat_history_summary(conn, session_id, user_id, report)
        print(f"[Process] Regenerated summary & charts for session={session_id} (graph_url={graph_url})")
        return {"status": "success", "graph_url": graph_url, "databases": databases, "topics": topics}
    finally:
        if conn and conn.is_connected():
            conn.close()


def _make_step_entry(step_name: str, status: str, step_start: datetime, summary: dict | None = None, error: str | None = None) -> dict:
    step_end = datetime.now()
    entry = {
        "step": step_name,
        "status": status,
        "started_at": step_start.isoformat(),
        "finished_at": step_end.isoformat(),
        "duration_ms": int((step_end - step_start).total_seconds() * 1000),
    }
    if summary is not None:
        entry["summary"] = summary
    if error is not None:
        entry["error"] = error
    return entry


def run_workspace_sync_job(schedule_id: int) -> dict:
    """
    Execute an incremental + update-aware sync for a scheduled workspace configuration:
      1. Acquire per-workspace/connection lock
      2. DB Connect: resolve & connect to each active DB in the workspace
      3. Diff & Import: detect new tables, schema changes, new/updated/removed rows, update workspace_db & snapshots
      4. Knowledge Graph & Vector Store update (ArangoDB + ChromaDB)
      5. Process: invalidate cache & automatically regenerate Summary + Charts
      6. Persist structured per-step audit log + snapshots and update schedule status
    """
    from controllers.external_db import _rebuild_kgraph_for_session

    started_at = datetime.now()
    conn = _pymysql_conn()
    try:
        ensure_sync_schedule_tables(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM workspace_sync_schedules WHERE id=%s", (schedule_id,))
            sched = cur.fetchone()
    finally:
        conn.close()

    if not sched:
        return {"status": "failed", "error": f"Schedule {schedule_id} not found"}

    user_id = int(sched["user_id"])
    workspace_id = sched.get("workspace_id")
    session_id = sched["session_id"]
    connection_id = sched.get("connection_id")

    lock = _get_lock(session_id, connection_id)
    if not lock.acquire(blocking=False):
        _record_log(
            schedule_id, user_id, workspace_id, session_id, connection_id,
            started_at, datetime.now(), "skipped", 0, False,
            {"reason": "Previous sync is still running", "steps": []}, None,
        )
        return {"status": "skipped", "message": "Previous sync still running"}

    rows_synced = 0
    metadata_changed = False
    steps_log: list[dict] = []
    details: dict = {"connections": [], "steps": steps_log}
    final_status = "success"
    error_message = None
    workspace_name = session_id
    workspace_db = ""
    all_snapshots = []

    try:
        # ── Step 1: Check workspace & workspace_db FIRST ──
        step1_start = datetime.now()
        print(f"[Step 1/4] Checking workspace for session={session_id}...")
        conn = _pymysql_conn()
        try:
            workspace_name, workspace_db = _get_workspace_info(conn, session_id)
            if not is_workspace_sync_enabled(conn, session_id=session_id):
                print(f"[Step 1/4] SKIPPED: Sync Schedule is disabled by Admin for workspace '{workspace_name}'")
                steps_log.append(_make_step_entry(
                    "workspace_check", "skipped", step1_start,
                    {"workspace": workspace_name, "reason": "Disabled by Admin"},
                ))
                _record_log(
                    schedule_id, user_id, workspace_id, session_id, connection_id,
                    started_at, datetime.now(), "skipped", 0, False,
                    {"reason": "Sync Schedule is disabled for this workspace by Admin", "steps": steps_log}, None,
                )
                return {"status": "skipped", "message": "Sync Schedule is disabled for this workspace by Admin"}
            if not workspace_db:
                err_msg = f"Workspace or workspace_db not found for session '{session_id}'"
                print(f"[Step 1/4] FAILED: {err_msg}")
                steps_log.append(_make_step_entry("workspace_check", "failed", step1_start, error=err_msg))
                raise ValueError(err_msg)
            print(f"[Step 1/4] Workspace found: '{workspace_name}' (workspace_db='{workspace_db}')")
            steps_log.append(_make_step_entry(
                "workspace_check", "success", step1_start,
                {"workspace": workspace_name, "workspace_db": workspace_db},
            ))

            # ── Step 2: Check active external DB connectors ──
            step2_check_start = datetime.now()
            print(f"[Step 2/4] Checking active external DB connectors for workspace '{workspace_name}'...")
            connections = _get_target_connections(conn, user_id, session_id, connection_id)
        finally:
            conn.close()

        conn_labels = ", ".join(
            f"{c.get('connection_name') or c['connection_id']} ({c.get('db_type')})" for c in connections
        ) or "none"
        print(
            f"[SyncScheduler] Running schedule #{schedule_id} for {started_at.strftime('%A')} at "
            f"{started_at.strftime('%H:%M:%S')} | Workspace: '{workspace_name}' | Connectors: [{conn_labels}]"
        )

        if not connections:
            details["note"] = "No active database connections found in workspace"
            print("[Step 2/4] SKIPPED: No active external DB connectors found in workspace")
            steps_log.append(_make_step_entry("db_connect", "skipped", step2_check_start, {"reason": "No active connections"}))
            steps_log.append(_make_step_entry("diff_and_import", "skipped", step2_check_start, {"reason": "No active connections"}))
            steps_log.append(_make_step_entry("kgraph_and_vector_update", "skipped", step2_check_start, {"reason": "No active connections"}))
            steps_log.append(_make_step_entry("process_summary_and_charts", "skipped", step2_check_start, {"reason": "No active connections"}))
        else:
            print(f"[Step 2/4] Found {len(connections)} active connector(s): [{conn_labels}]")
            steps_log.append(_make_step_entry(
                "db_connect", "success", step2_check_start,
                {"workspace": workspace_name, "workspace_db": workspace_db, "connectors": conn_labels},
            ))

            # ── Step 3: Connect, Diff (inserts/updates/deletes/mixed) & Import ──
            step3_import_start = datetime.now()
            total_checked = 0
            total_added_all = 0
            total_updated_all = 0
            total_removed_all = 0
            all_updated_tables: list[str] = []

            for c in connections:
                cid = int(c["connection_id"])
                cname = c.get("connection_name") or cid
                ctype = (c.get("db_type") or "").strip().lower()

                print(f"[Step 3/4] Connecting to {cname} ({ctype}) and comparing row counts & contents...")
                res = _sync_connection_with_diff_and_snapshots(user_id, cid, session_id, workspace_db)
                print(f"[Step 3/4] Connection & diff complete for {cname} ({ctype})")

                conn_changed = res["rows_added"] + res["rows_updated"]
                rows_synced += conn_changed
                total_checked += res["tables_checked"]
                total_added_all += res["rows_added"]
                total_updated_all += res["rows_updated"]
                total_removed_all += res["rows_removed"]
                all_updated_tables.extend(res["tables_updated"])
                if res["metadata_changed"]:
                    metadata_changed = True

                print(
                    f"[Step 3/4] Checked {res['tables_checked']} table(s) | Existing records: {res['total_existing_rows']} | "
                    f"Added: {res['rows_added']} | Updated: {res['rows_updated']} | Removed: {res['rows_removed']}"
                )
                if res["tables_updated"]:
                    print(f"[Step 3/4] Imported changes into '{workspace_db}' (tables: {', '.join(res['tables_updated'])})")
                else:
                    print("[Step 3/4] No new, updated, removed, or schema changes detected — workspace_db already up to date")

                for snap in res["snapshots"]:
                    all_snapshots.append((cid, snap))

                details["connections"].append({
                    "connection_id": cid,
                    "db_type": ctype,
                    "tables_updated": res["tables_updated"],
                    "rows_added": res["rows_added"],
                    "rows_updated": res["rows_updated"],
                    "rows_removed": res["rows_removed"],
                    "snapshots": [
                        {
                            "table": s["table_name"],
                            "change_type": s["change_type"],
                            "before_row_count": s["before_row_count"],
                            "after_row_count": s["after_row_count"],
                            "before_sample": s["before_sample"][:5],
                            "after_sample": s["after_sample"][:5],
                        }
                        for s in res["snapshots"]
                    ],
                })

            steps_log.append(_make_step_entry(
                "diff_and_import", "success", step3_import_start,
                {
                    "tables_checked": total_checked,
                    "rows_added": total_added_all,
                    "rows_updated": total_updated_all,
                    "rows_removed": total_removed_all,
                    "metadata_changed": metadata_changed,
                    "tables_updated": all_updated_tables,
                },
            ))

            # ── Step 4: Process Pipeline (Knowledge Graph, Vector Store, Summary & Charts) ──
            any_changes = metadata_changed or rows_synced > 0 or bool(all_snapshots)
            if any_changes:
                step4_kg_start = datetime.now()
                try:
                    print("[Step 4/4] Updating Knowledge Graph (ArangoDB) & Vector Store (ChromaDB)...")
                    _rebuild_kgraph_for_session(session_id, trigger_source="scheduled_incremental_sync")
                    _update_vector_store_metadata(session_id, workspace_db)
                    print("[Step 4/4] Knowledge Graph & Vector Store updated")
                    steps_log.append(_make_step_entry(
                        "kgraph_and_vector_update", "success", step4_kg_start,
                        {"kgraph_updated": True, "vector_store_updated": True},
                    ))
                except Exception as step4_kg_err:
                    steps_log.append(_make_step_entry(
                        "kgraph_and_vector_update", "failed", step4_kg_start, error=str(step4_kg_err),
                    ))
                    print(f"[Step 4/4] KGraph/Vector update FAILED: {step4_kg_err}")

                step4_proc_start = datetime.now()
                try:
                    print("[Step 4/4] Regenerating Analysis Summary & Charts (session_analysis_cache)...")
                    proc_res = _auto_regenerate_session_analysis(session_id, workspace_db, user_id=user_id)
                    proc_status = proc_res.get("status", "success")
                    print(f"[Step 4/4] Analysis Summary & Charts finished (status={proc_status})")
                    steps_log.append(_make_step_entry(
                        "process_summary_and_charts",
                        proc_status if proc_status in ("success", "skipped", "failed") else "success",
                        step4_proc_start,
                        summary=proc_res if proc_status != "failed" else None,
                        error=proc_res.get("error") if proc_status == "failed" else None,
                    ))
                except Exception as step4_err:
                    _invalidate_summary_cache(session_id)
                    steps_log.append(_make_step_entry(
                        "process_summary_and_charts", "failed", step4_proc_start,
                        summary={"cache_invalidated": True}, error=str(step4_err),
                    ))
                    print(f"[Step 4/4] Analysis Summary & Charts FAILED (cache invalidated): {step4_err}")

                details["post_sync"] = ["kgraph_updated", "vector_store_updated", "summary_and_charts_processed"]
            else:
                now_dt = datetime.now()
                print("[Step 4/4] SKIPPED Knowledge Graph, Vector Store, and Summary/Charts (no data or schema changes)")
                steps_log.append(_make_step_entry("kgraph_and_vector_update", "skipped", now_dt, {"reason": "No data or schema changes"}))
                steps_log.append(_make_step_entry("process_summary_and_charts", "skipped", now_dt, {"reason": "No data or schema changes"}))

            print("[Sync] Completed successfully")

    except Exception as e:
        final_status = "failed"
        error_message = str(e)
        steps_log.append(_make_step_entry("pipeline_error", "failed", started_at, error=error_message))
        print(f"[Sync] Failed: {e}")
        print(f"[SyncScheduler] Run failed for schedule_id={schedule_id}: {e}")
    finally:
        lock.release()

    finished_at = datetime.now()
    print(
        f"[SyncScheduler] Finished schedule #{schedule_id} | Workspace: '{workspace_name}' | "
        f"Status: {final_status} | Rows synced: {rows_synced} | Metadata changed: {metadata_changed}"
    )
    log_id = _record_log(
        schedule_id, user_id, workspace_id, session_id, connection_id,
        started_at, finished_at, final_status, rows_synced, metadata_changed,
        details, error_message,
    )
    for cid, snap in all_snapshots:
        _record_snapshots(schedule_id, log_id, user_id, session_id, cid, workspace_db, [snap])

    # Update schedule status & next_run_at
    try:
        conn = _pymysql_conn()
        try:
            next_run = _compute_next_run_for_schedule(schedule_id)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE workspace_sync_schedules
                    SET last_run_at=%s, next_run_at=%s, last_status=%s, last_error=%s
                    WHERE id=%s
                    """,
                    (finished_at, next_run, final_status, error_message, schedule_id),
                )
            conn.commit()
        finally:
            conn.close()
    except Exception as upd_err:
        print(f"[SyncScheduler] Failed updating schedule status: {upd_err}")

    return {
        "status": final_status,
        "schedule_id": schedule_id,
        "rows_synced": rows_synced,
        "metadata_changed": metadata_changed,
        "details": details,
        "error": error_message,
    }


def _compute_next_run_for_schedule(schedule_id: int) -> datetime | None:
    if _scheduler_ref is None:
        return None
    prefix = f"ws_sync_{schedule_id}_"
    times = []
    for job in _scheduler_ref.get_jobs():
        if job.id.startswith(prefix) and job.next_run_time:
            times.append(job.next_run_time.replace(tzinfo=None))
    return min(times) if times else None


def _record_log(
    schedule_id, user_id, workspace_id, session_id, connection_id,
    started_at, finished_at, status, rows_synced, metadata_changed,
    details, error_message,
):
    try:
        conn = _pymysql_conn()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO workspace_sync_logs
                    (schedule_id, user_id, workspace_id, session_id, connection_id,
                     started_at, finished_at, status, rows_synced, metadata_changed,
                     details, error_message)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        schedule_id, user_id, workspace_id, session_id, connection_id,
                        started_at, finished_at, status, int(rows_synced or 0),
                        1 if metadata_changed else 0,
                        json.dumps(details) if details is not None else None,
                        error_message,
                    ),
                )
                log_id = cur.lastrowid
            conn.commit()
            return log_id
        finally:
            conn.close()
    except Exception as log_err:
        print(f"[SyncScheduler] Failed writing sync log: {log_err}")
        return None

