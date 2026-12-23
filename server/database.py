import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager


JOBS_TABLE = """
    CREATE TABLE IF NOT EXISTS jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id TEXT UNIQUE,
        job_type TEXT NOT NULL,
        parameters TEXT NOT NULL,

        priority INTEGER NOT NULL DEFAULT 3
            CHECK (priority BETWEEN 1 AND 5),

        status TEXT NOT NULL DEFAULT 'pending'
            CHECK (
                status IN (
                    'pending',
                    'in_progress',
                    'completed',
                    'failed'
                )
            ),

        worker_id TEXT,
        result TEXT,
        error TEXT,

        submit_time REAL NOT NULL,
        assign_time REAL,
        complete_time REAL,

        retry_count INTEGER NOT NULL DEFAULT 0
    )
"""


INDEXED_COLUMNS = ("status", "worker_id", "priority", "complete_time")


class JobDatabase:
    # A job whose worker dies this many times after the first attempt is
    # marked failed, so one bad job cannot take down workers forever.
    MAX_RETRIES = 3

    def __init__(self, db_path="jobs.db"):
        # An absolute db_path is used as is.
        self.db_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            db_path
        )
        self.lock = threading.Lock()
        # Goes up after every committed change, so a viewer can tell whether
        # anything is new without reading the jobs again.
        self.revision = 0
        self.initialize()

    @contextmanager
    def connect(self):
        """Open a connection, commit on success, and always close it"""
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row

        try:
            with conn:
                yield conn

            if conn.total_changes:
                self.revision += 1
        finally:
            conn.close()

    def initialize(self):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.migrate(conn)
            conn.execute(JOBS_TABLE)

            for column in INDEXED_COLUMNS:
                conn.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_jobs_{column} "
                    f"ON jobs({column})"
                )

    def migrate(self, conn):
        """Rebuild a table created before the 'failed' status existed.

        SQLite cannot alter a CHECK constraint, so rows are copied over.
        """
        existing = conn.execute("""
            SELECT sql FROM sqlite_master
            WHERE type = 'table' AND name = 'jobs'
        """).fetchone()

        if existing is None or "'failed'" in existing["sql"]:
            return

        conn.execute("ALTER TABLE jobs RENAME TO jobs_old")

        for column in INDEXED_COLUMNS:
            conn.execute(f"DROP INDEX IF EXISTS idx_jobs_{column}")

        conn.execute(JOBS_TABLE)

        columns = ", ".join(
            row["name"]
            for row in conn.execute("PRAGMA table_info(jobs_old)")
        )

        conn.execute(
            f"INSERT INTO jobs ({columns}) SELECT {columns} FROM jobs_old"
        )
        conn.execute("DROP TABLE jobs_old")

    def create_job(self, job_type, parameters, priority=3):
        with self.lock, self.connect() as conn:
            cursor = conn.execute("""
                INSERT INTO jobs (
                    job_type,
                    parameters,
                    priority,
                    status,
                    submit_time
                )
                VALUES (?, ?, ?, 'pending', ?)
            """, (
                job_type,
                json.dumps(parameters),
                priority,
                time.time()
            ))

            row_id = cursor.lastrowid
            job_id = f"job_{row_id}"

            conn.execute(
                "UPDATE jobs SET job_id = ? WHERE id = ?",
                (job_id, row_id)
            )

            return job_id

    def assign_next_job(self, worker_id):
        with self.lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")

            row = conn.execute("""
                SELECT *
                FROM jobs
                WHERE status = 'pending'
                ORDER BY priority DESC,
                         id ASC
                LIMIT 1
            """).fetchone()

            if row is None:
                return None

            conn.execute("""
                UPDATE jobs
                SET status = 'in_progress',
                    worker_id = ?,
                    assign_time = ?
                WHERE job_id = ?
            """, (
                worker_id,
                time.time(),
                row["job_id"]
            ))

            return {
                "job_id": row["job_id"],
                "job_type": row["job_type"],
                "parameters": json.loads(row["parameters"]),
                "priority": row["priority"]
            }

    def finish_job(self, job_id, worker_id, result=None, error=None):
        """Record a result, or a failure when error is given"""
        with self.lock, self.connect() as conn:
            cursor = conn.execute("""
                UPDATE jobs
                SET status = ?,
                    result = ?,
                    error = ?,
                    complete_time = ?
                WHERE job_id = ?
                  AND worker_id = ?
                  AND status = 'in_progress'
            """, (
                "completed" if error is None else "failed",
                json.dumps(result) if error is None else None,
                error,
                time.time(),
                job_id,
                worker_id
            ))

            return cursor.rowcount > 0

    def get_job(self, job_id):
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?",
                (job_id,)
            ).fetchone()

        if row is None:
            return None

        job = dict(row)
        job["parameters"] = json.loads(job["parameters"])

        if job["result"] is not None:
            job["result"] = json.loads(job["result"])

        return job

    def requeue_worker_jobs(self, worker_id):
        """Take back a worker's unfinished jobs.

        Returns (requeued, failed) lists of jobs. Jobs that have used up
        their retries are failed instead of being queued again.
        """
        with self.lock, self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")

            rows = conn.execute("""
                SELECT job_id, job_type, assign_time, retry_count
                FROM jobs
                WHERE worker_id = ?
                  AND status = 'in_progress'
            """, (worker_id,)).fetchall()

            requeued = []
            failed = []

            for row in rows:
                if row["retry_count"] >= self.MAX_RETRIES:
                    conn.execute("""
                        UPDATE jobs
                        SET status = 'failed',
                            error = ?,
                            complete_time = ?
                        WHERE job_id = ?
                    """, (
                        "Worker lost while running this job "
                        f"{self.MAX_RETRIES + 1} times",
                        time.time(),
                        row["job_id"]
                    ))
                    failed.append(dict(row))
                else:
                    conn.execute("""
                        UPDATE jobs
                        SET status = 'pending',
                            worker_id = NULL,
                            assign_time = NULL,
                            retry_count = retry_count + 1
                        WHERE job_id = ?
                    """, (row["job_id"],))
                    requeued.append(dict(row))

            return requeued, failed

    def recover_in_progress_jobs(self):
        """Re-queue unfinished jobs after a server restart.

        A restart is not the job's fault, so it does not use up a retry.
        """
        with self.lock, self.connect() as conn:
            return conn.execute("""
                UPDATE jobs
                SET status = 'pending',
                    worker_id = NULL,
                    assign_time = NULL
                WHERE status = 'in_progress'
            """).rowcount

    def list_jobs(self, status=None, limit=50, offset=0):
        """Newest jobs first, or waiting jobs in the order they will run"""
        where = "WHERE status = ?" if status else ""
        order = "priority DESC, id ASC" if status == "pending" else "id DESC"
        values = (status,) if status else ()

        with self.connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM jobs {where}", values
            ).fetchone()[0]

            rows = conn.execute(
                f"SELECT * FROM jobs {where} ORDER BY {order} "
                "LIMIT ? OFFSET ?",
                (*values, limit, offset)
            ).fetchall()

        return [dict(row) for row in rows], total

    def get_recent_runs(self, since, limit):
        """Jobs running now, then the latest to finish after a given time"""
        with self.connect() as conn:
            rows = conn.execute("""
                SELECT job_id, job_type, worker_id, status,
                       assign_time, complete_time
                FROM jobs
                WHERE status = 'in_progress' OR complete_time > ?
                ORDER BY status = 'in_progress' DESC, complete_time DESC
                LIMIT ?
            """, (since, limit)).fetchall()

        return [dict(row) for row in rows]

    def get_statistics(self):
        with self.connect() as conn:
            rows = conn.execute("""
                SELECT status, COUNT(*) AS count
                FROM jobs
                GROUP BY status
            """).fetchall()

        return {row["status"]: row["count"] for row in rows}
