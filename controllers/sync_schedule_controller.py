"""
sync_schedule_controller.py — Dynamic user/workspace-scoped CRUD APIs for scheduled incremental syncs.
"""

import json
import threading
from flask import request, jsonify

from database.db_connection import get_db_connection as _pymysql_conn
from database.sync_schedule_service import (
    ensure_sync_schedule_tables,
    validate_schedule_times,
    register_schedule_jobs,
    remove_schedule_jobs,
    run_workspace_sync_job,
    is_workspace_sync_enabled,
)


def _resolve_workspace_and_session(conn, workspace_id, session_id):
    """Resolve missing `workspace_id` or `session_id` from the `workspaces` table."""
    with conn.cursor() as cur:
        if session_id and not workspace_id:
            cur.execute("SELECT id FROM workspaces WHERE session_id=%s LIMIT 1", (session_id,))
            row = cur.fetchone()
            workspace_id = row["id"] if row else None
        elif workspace_id and not session_id:
            cur.execute("SELECT session_id FROM workspaces WHERE id=%s LIMIT 1", (workspace_id,))
            row = cur.fetchone()
            session_id = row["session_id"] if row else None
    return workspace_id, session_id


def _serialize_row(row: dict) -> dict:
    out = dict(row)
    if isinstance(out.get("schedule_times"), str):
        try:
            out["schedule_times"] = json.loads(out["schedule_times"])
        except Exception:
            out["schedule_times"] = []
    if isinstance(out.get("details"), str):
        try:
            out["details"] = json.loads(out["details"])
        except Exception:
            pass
    for dt_col in ("last_run_at", "next_run_at", "created_at", "updated_at", "started_at", "finished_at"):
        val = out.get(dt_col)
        if hasattr(val, "isoformat"):
            out[dt_col] = val.isoformat()
    if "is_active" in out:
        out["is_active"] = bool(out["is_active"])
    if "metadata_changed" in out:
        out["metadata_changed"] = bool(out["metadata_changed"])
    return out


def create_sync_schedule_controller():
    data = request.get_json(silent=True) or {}
    user_id = data.get("user_id")
    workspace_id = data.get("workspace_id")
    session_id = data.get("session_id")
    connection_id = data.get("connection_id")
    schedule_times = data.get("schedule_times")
    timezone = (data.get("timezone") or "Asia/Kolkata").strip()
    is_active = 1 if data.get("is_active", True) else 0

    if not user_id or (not workspace_id and not session_id):
        return jsonify({
            "status": "error",
            "message": "user_id and either workspace_id or session_id are required",
        }), 400

    try:
        cleaned_times = validate_schedule_times(schedule_times)
    except ValueError as ve:
        return jsonify({"status": "error", "message": str(ve)}), 400

    conn = None
    try:
        conn = _pymysql_conn()
        ensure_sync_schedule_tables(conn)
        workspace_id, session_id = _resolve_workspace_and_session(conn, workspace_id, session_id)
        if not session_id:
            return jsonify({"status": "error", "message": "Could not resolve workspace session_id"}), 404
        if not is_workspace_sync_enabled(conn, workspace_id=workspace_id, session_id=session_id):
            return jsonify({"status": "error", "message": "Sync Schedule is disabled for this workspace by Admin"}), 403

        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO workspace_sync_schedules
                (user_id, workspace_id, session_id, connection_id, schedule_times, timezone, is_active)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    int(user_id),
                    int(workspace_id) if workspace_id else None,
                    session_id,
                    int(connection_id) if connection_id else None,
                    json.dumps(cleaned_times),
                    timezone,
                    is_active,
                ),
            )
            schedule_id = cur.lastrowid
            cur.execute("SELECT * FROM workspace_sync_schedules WHERE id=%s", (schedule_id,))
            sched_row = cur.fetchone()

            next_run = register_schedule_jobs(sched_row)
            if next_run:
                cur.execute(
                    "UPDATE workspace_sync_schedules SET next_run_at=%s WHERE id=%s",
                    (next_run, schedule_id),
                )
                sched_row["next_run_at"] = next_run

        conn.commit()
        return jsonify({
            "status": "success",
            "message": "Sync schedule created",
            "data": _serialize_row(sched_row),
        }), 201
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        if conn:
            conn.close()


def get_sync_schedules_controller():
    user_id = request.args.get("user_id")
    workspace_id = request.args.get("workspace_id")
    session_id = request.args.get("session_id")
    log_limit = int(request.args.get("log_limit", 10))

    conn = None
    try:
        conn = _pymysql_conn()
        ensure_sync_schedule_tables(conn)

        clauses = []
        params = []
        if user_id:
            clauses.append("user_id = %s")
            params.append(int(user_id))
        if workspace_id:
            clauses.append("workspace_id = %s")
            params.append(int(workspace_id))
        if session_id:
            clauses.append("session_id = %s")
            params.append(session_id)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT * FROM workspace_sync_schedules {where_sql} ORDER BY id DESC",
                tuple(params),
            )
            schedules = [_serialize_row(r) for r in cur.fetchall()]

            for s in schedules:
                cur.execute(
                    """
                    SELECT * FROM workspace_sync_logs
                    WHERE schedule_id = %s
                    ORDER BY id DESC LIMIT %s
                    """,
                    (s["id"], log_limit),
                )
                s["recent_logs"] = [_serialize_row(l) for l in cur.fetchall()]

        return jsonify({"status": "success", "data": schedules}), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        if conn:
            conn.close()


def update_sync_schedule_controller(schedule_id: int):
    data = request.get_json(silent=True) or {}

    conn = None
    try:
        conn = _pymysql_conn()
        ensure_sync_schedule_tables(conn)

        with conn.cursor() as cur:
            cur.execute("SELECT * FROM workspace_sync_schedules WHERE id=%s", (schedule_id,))
            existing = cur.fetchone()
            if not existing:
                return jsonify({"status": "error", "message": "Schedule not found"}), 404
            if not is_workspace_sync_enabled(conn, workspace_id=existing.get("workspace_id"), session_id=existing.get("session_id")):
                return jsonify({"status": "error", "message": "Sync Schedule is disabled for this workspace by Admin"}), 403

            new_times = existing["schedule_times"]
            if "schedule_times" in data:
                try:
                    new_times = json.dumps(validate_schedule_times(data["schedule_times"]))
                except ValueError as ve:
                    return jsonify({"status": "error", "message": str(ve)}), 400

            new_tz = (data.get("timezone") or existing["timezone"] or "Asia/Kolkata").strip()
            new_conn_id = data["connection_id"] if "connection_id" in data else existing["connection_id"]
            if new_conn_id is not None:
                new_conn_id = int(new_conn_id)
            new_active = (
                (1 if data["is_active"] else 0)
                if "is_active" in data
                else int(existing["is_active"])
            )

            cur.execute(
                """
                UPDATE workspace_sync_schedules
                SET connection_id=%s, schedule_times=%s, timezone=%s, is_active=%s
                WHERE id=%s
                """,
                (new_conn_id, new_times, new_tz, new_active, schedule_id),
            )
            cur.execute("SELECT * FROM workspace_sync_schedules WHERE id=%s", (schedule_id,))
            updated = cur.fetchone()

            next_run = register_schedule_jobs(updated)
            cur.execute(
                "UPDATE workspace_sync_schedules SET next_run_at=%s WHERE id=%s",
                (next_run, schedule_id),
            )
            updated["next_run_at"] = next_run

        conn.commit()
        return jsonify({
            "status": "success",
            "message": "Sync schedule updated",
            "data": _serialize_row(updated),
        }), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        if conn:
            conn.close()


def delete_sync_schedule_controller(schedule_id: int):
    conn = None
    try:
        conn = _pymysql_conn()
        ensure_sync_schedule_tables(conn)

        remove_schedule_jobs(schedule_id)
        with conn.cursor() as cur:
            cur.execute("DELETE FROM workspace_sync_schedules WHERE id=%s", (schedule_id,))
            if cur.rowcount == 0:
                return jsonify({"status": "error", "message": "Schedule not found"}), 404
        conn.commit()
        return jsonify({"status": "success", "message": "Sync schedule deleted"}), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        if conn:
            conn.close()


def run_sync_schedule_now_controller(schedule_id: int):
    data = request.get_json(silent=True) or {}
    run_async = bool(data.get("async", False))

    if run_async:
        t = threading.Thread(target=run_workspace_sync_job, args=(schedule_id,), daemon=True)
        t.start()
        return jsonify({
            "status": "success",
            "message": f"Incremental sync triggered in background for schedule {schedule_id}",
        }), 202

    result = run_workspace_sync_job(schedule_id)
    code = 200 if result.get("status") in ("success", "skipped") else 500
    return jsonify(result), code


def get_sync_snapshots_controller(schedule_id: int):
    """Return before/after diff snapshots (`workspace_sync_snapshots`) for a schedule."""
    limit = int(request.args.get("limit", 50))
    conn = None
    try:
        conn = _pymysql_conn()
        ensure_sync_schedule_tables(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM workspace_sync_snapshots
                WHERE schedule_id = %s
                ORDER BY id DESC LIMIT %s
                """,
                (schedule_id, limit),
            )
            rows = cur.fetchall()
        for r in rows:
            for col in ("before_sample", "after_sample"):
                if isinstance(r.get(col), str):
                    try:
                        r[col] = json.loads(r[col])
                    except Exception:
                        pass
            if hasattr(r.get("created_at"), "isoformat"):
                r["created_at"] = r["created_at"].isoformat()
        return jsonify({"status": "success", "data": rows}), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        if conn:
            conn.close()


def get_sync_schedule_access_controller():
    """Return whether Admin has enabled Sync Schedule for the given workspace/session."""
    session_id = request.args.get("session_id")
    workspace_id = request.args.get("workspace_id")
    if not session_id and not workspace_id:
        return jsonify({"status": "error", "message": "session_id or workspace_id is required"}), 400

    conn = None
    try:
        conn = _pymysql_conn()
        enabled = is_workspace_sync_enabled(
            conn,
            workspace_id=int(workspace_id) if workspace_id else None,
            session_id=session_id,
        )
        return jsonify({"status": "success", "enabled": enabled}), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        if conn:
            conn.close()


def admin_toggle_workspace_sync_schedule_controller(workspace_id: int):
    """Admin-only endpoint to enable or disable Sync Schedule for a workspace."""
    data = request.get_json(silent=True) or {}
    if "enabled" not in data:
        return jsonify({"status": "error", "message": "'enabled' boolean is required"}), 400
    enabled = 1 if bool(data.get("enabled")) else 0

    conn = None
    try:
        conn = _pymysql_conn()
        with conn.cursor() as cur:
            try:
                cur.execute(
                    "UPDATE workspaces SET sync_schedule_enabled = %s WHERE id = %s",
                    (enabled, int(workspace_id)),
                )
            except Exception as col_err:
                if "Unknown column" in str(col_err):
                    return jsonify({
                        "status": "error",
                        "message": "Database column 'workspaces.sync_schedule_enabled' is missing. Run: ALTER TABLE workspaces ADD COLUMN sync_schedule_enabled TINYINT(1) NOT NULL DEFAULT 0;",
                    }), 400
                raise
            if cur.rowcount == 0:
                return jsonify({"status": "error", "message": "Workspace not found"}), 404
        conn.commit()
        return jsonify({
            "status": "success",
            "message": f"Sync Schedule {'enabled' if enabled else 'disabled'} for workspace",
            "workspace_id": int(workspace_id),
            "sync_schedule_enabled": bool(enabled),
        }), 200
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        if conn:
            conn.close()

