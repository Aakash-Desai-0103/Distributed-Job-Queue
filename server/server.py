#!/usr/bin/env python3

import csv
import hmac
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
from collections import deque
from datetime import datetime

from database import JobDatabase


SERVER_DIR = os.path.dirname(os.path.abspath(__file__))

NAME_PATTERN = re.compile(r"[A-Za-z0-9_]{1,50}")
WORKER_ID_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,100}")

# Which message types each role may send once authenticated.
ROLE_MESSAGES = {
    "client": {"SUBMIT_JOB", "GETRESULT"},
    "worker": {"REQUEST_JOB", "COMPLETE", "FAIL", "HEARTBEAT"},
    "monitor": {"STATS", "LIST_JOBS", "GET_JOB"}
}

# The queue works without these; only the dashboard needs them.
OPTIONAL_ROLES = {"monitor"}

STATUSES = ("pending", "in_progress", "completed", "failed")


class JobQueueServer:
    MAX_CONNECTIONS = 1100
    MAX_MESSAGE_BYTES = 1024 * 1024
    MAX_AUTH_BYTES = 4096
    AUTH_TIMEOUT = 10
    IDLE_TIMEOUT = 600

    # What STATS reports about recent activity.
    TIMELINE_SECONDS = 180
    TIMELINE_MAX_RUNS = 600
    MAX_LISTED_JOBS = 100
    MAX_LISTED_TEXT = 200

    def __init__(
        self,
        host="127.0.0.1",
        port=9999,
        db_path="jobs.db",
        log_dir=SERVER_DIR,
        tokens=None,
        heartbeat_timeout=30,
        heartbeat_check_interval=5
    ):
        self.host = host
        self.port = port
        self.tokens = tokens or self.load_tokens()

        self.db = JobDatabase(db_path)
        self.lock = threading.Lock()
        self.connection_slots = threading.BoundedSemaphore(
            self.MAX_CONNECTIONS
        )
        self.stopping = threading.Event()
        self.ready = threading.Event()

        self.worker_heartbeats = {}
        self.lost_workers = deque(maxlen=100)
        self.lost_runs = deque(maxlen=self.TIMELINE_MAX_RUNS)
        self.started_at = time.time()
        self.heartbeat_timeout = heartbeat_timeout
        self.heartbeat_check_interval = heartbeat_check_interval

        self.log_file = os.path.join(
            log_dir,
            f"performance_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        )

        recovered = self.db.recover_in_progress_jobs()

        if recovered:
            print(
                f"[RECOVERY] Re-queued {recovered} "
                "in-progress jobs from previous server run"
            )

    @staticmethod
    def load_tokens():
        tokens = {}

        for role in ROLE_MESSAGES:
            path = os.path.join(SERVER_DIR, f"{role}.token")

            try:
                with open(path, encoding="utf-8") as f:
                    tokens[role] = f.read().strip()
            except FileNotFoundError:
                if role in OPTIONAL_ROLES:
                    print(f"[INFO] No {role}.token, so no {role} can connect")
                    continue

                sys.exit(
                    f"[ERROR] Missing {path}\n"
                    "[INFO] Run: bash server/generate_cert.sh"
                )

            if len(tokens[role]) < 32:
                sys.exit(f"[ERROR] Token in {path} is too short")

        return tokens

    # ---------- Connections ----------

    def handle_secure_connection(self, client_sock, address, context):
        try:
            # Applies to the TLS handshake; an idle peer cannot hold a slot.
            client_sock.settimeout(self.AUTH_TIMEOUT)

            with context.wrap_socket(
                client_sock,
                server_side=True
            ) as secure_sock:
                self.handle_client(secure_sock, address)

        except (OSError, ValueError) as e:
            print(f"[-] Connection error with {address}: {e}")

        finally:
            client_sock.close()
            self.connection_slots.release()
            print(f"[-] Disconnected: {address}")

    def handle_client(self, client_socket, address):
        print(f"[+] Connected: {address}")

        buffer = b""
        role = None
        auth_deadline = time.monotonic() + self.AUTH_TIMEOUT

        while True:
            if role is None:
                # A total deadline, so trickling bytes does not extend it.
                remaining = auth_deadline - time.monotonic()

                if remaining <= 0:
                    raise TimeoutError("authentication timed out")

                client_socket.settimeout(remaining)

            data = client_socket.recv(4096)

            if not data:
                return

            buffer += data

            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)

                if not line.strip():
                    continue

                if role is None:
                    role = self.authenticate(line)

                    if role is None:
                        print(f"[AUTH] Rejected {address}")
                        self.send(
                            client_socket,
                            self.error_response("Authentication failed")
                        )
                        return

                    client_socket.settimeout(self.IDLE_TIMEOUT)
                    response = self.ok_response("Authenticated")
                else:
                    response = self.process_line(line, role, address)

                self.send(client_socket, response)

            limit = (
                self.MAX_AUTH_BYTES if role is None
                else self.MAX_MESSAGE_BYTES
            )

            if len(buffer) > limit:
                self.send(
                    client_socket,
                    self.error_response("Message too large")
                )
                return

    @staticmethod
    def send(client_socket, response):
        client_socket.sendall(
            (json.dumps(response) + "\n").encode("utf-8")
        )

    def authenticate(self, line):
        """Return the role whose token was presented, or None"""
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            return None

        if not isinstance(message, dict) or message.get("type") != "AUTH":
            return None

        token = message.get("token")

        if not isinstance(token, str):
            return None

        for role, expected in self.tokens.items():
            if hmac.compare_digest(
                token.encode("utf-8", "replace"),
                expected.encode("utf-8")
            ):
                return role

        return None

    def process_line(self, line, role, address):
        try:
            message = json.loads(line)
        except json.JSONDecodeError as e:
            return self.error_response(f"Invalid JSON: {e.msg}")
        except (ValueError, RecursionError):
            return self.error_response("Invalid JSON")

        if not isinstance(message, dict):
            return self.error_response("Message must be a JSON object")

        try:
            return self.route_message(message, role)
        except Exception as e:
            # Details stay in the server log, not in the reply.
            print(f"[ERROR] Processing message from {address}: {e!r}")
            return self.error_response("Internal server error")

    # ---------- Messages ----------

    def error_response(self, message):
        return {
            "type": "ERROR",
            "message": message
        }

    def ok_response(self, message, job_id=None):
        response = {
            "type": "OK",
            "message": message
        }

        if job_id is not None:
            response["job_id"] = job_id

        return response

    def route_message(self, message, role):
        message_type = message.get("type")

        if not message_type:
            return self.error_response("Missing required field: type")

        handlers = {
            "SUBMIT_JOB": self.handle_submit_job,
            "REQUEST_JOB": self.handle_request_job,
            "COMPLETE": self.handle_job_complete,
            "FAIL": self.handle_job_failed,
            "GETRESULT": self.handle_get_result,
            "HEARTBEAT": self.handle_heartbeat,
            "STATS": self.handle_stats,
            "LIST_JOBS": self.handle_list_jobs,
            "GET_JOB": self.handle_get_job
        }

        if not isinstance(message_type, str) or message_type not in handlers:
            return self.error_response("Unknown message type")

        if message_type not in ROLE_MESSAGES[role]:
            return self.error_response(
                f"{message_type} is not allowed for role: {role}"
            )

        if role == "worker":
            worker_id = message.get("worker_id")

            if not worker_id:
                return self.error_response(
                    "Missing required field: worker_id"
                )

            if (
                not isinstance(worker_id, str)
                or not WORKER_ID_PATTERN.fullmatch(worker_id)
            ):
                return self.error_response("Invalid worker_id")

        if message_type in ("COMPLETE", "FAIL", "GETRESULT", "GET_JOB"):
            job_id = message.get("job_id")

            if not job_id:
                return self.error_response("Missing required field: job_id")

            if not isinstance(job_id, str):
                return self.error_response("job_id must be a string")

        return handlers[message_type](message)

    def handle_submit_job(self, message):
        job_type = message.get("job_type")
        parameters = message.get("parameters", {})
        priority = message.get("priority", 3)

        if not job_type:
            return self.error_response("Missing required field: job_type")

        if (
            not isinstance(job_type, str)
            or not NAME_PATTERN.fullmatch(job_type)
        ):
            return self.error_response(
                "Invalid job_type (up to 50 letters, digits, underscores)"
            )

        if not isinstance(parameters, dict):
            return self.error_response("parameters must be a JSON object")

        # bool is a subclass of int, so check the exact type.
        if type(priority) is not int:
            return self.error_response("priority must be an integer")

        if priority < 1 or priority > 5:
            return self.error_response("priority must be between 1 and 5")

        job_id = self.db.create_job(job_type, parameters, priority)

        print(
            f"[QUEUE] Job {job_id} (Priority {priority}) "
            f"added (type: {job_type})"
        )

        return self.ok_response("Job submitted successfully", job_id)

    def handle_request_job(self, message):
        worker_id = message["worker_id"]

        # Track the worker before assigning, so a crash before its first
        # heartbeat is still detected and the job is re-queued.
        self.record_heartbeat(worker_id)

        # Workers run one job at a time. If this one asks for work while it
        # still owns a job, it never received that job (the connection
        # dropped during assignment), so put it back in the queue.
        self.requeue_jobs(worker_id)

        job = self.db.assign_next_job(worker_id)

        if job is None:
            return {
                "type": "NOJOBS",
                "message": "No jobs currently available"
            }

        print(
            f"[ASSIGN] Job {job['job_id']} "
            f"(Priority {job['priority']}) → Worker {worker_id}"
        )

        return {"type": "JOB", **job}

    def handle_job_complete(self, message):
        if "result" not in message:
            return self.error_response("Missing required field: result")

        return self.finish_job(message, result=message["result"])

    def handle_job_failed(self, message):
        error = message.get("error")

        if not isinstance(error, str) or not error:
            return self.error_response("Missing required field: error")

        return self.finish_job(message, error=error[:500])

    def finish_job(self, message, result=None, error=None):
        job_id = message["job_id"]
        worker_id = message["worker_id"]

        finished = self.db.finish_job(job_id, worker_id, result, error)
        job = self.db.get_job(job_id)

        if job is None:
            return self.error_response(f"Job {job_id} not found")

        if not finished:
            # The worker resends when it did not get our reply.
            if (
                job["status"] in ("completed", "failed")
                and job["worker_id"] == worker_id
            ):
                return self.ok_response("Job already recorded", job_id)

            return self.error_response(
                f"Job {job_id} is not in progress on this worker"
            )

        if job["status"] == "failed":
            print(f"[FAILED] Job {job_id} by {worker_id}: {error!r}")
            return self.ok_response("Job failure recorded", job_id)

        self.save_performance_metric(job)

        return self.ok_response("Job completion recorded", job_id)

    def save_performance_metric(self, job):
        metrics = {
            "job_id": job["job_id"],
            "job_type": job["job_type"],
            "worker_id": job["worker_id"],
            "submit_time": job["submit_time"],
            "assign_time": job["assign_time"],
            "complete_time": job["complete_time"],
            "queue_wait": job["assign_time"] - job["submit_time"],
            "execution_time": job["complete_time"] - job["assign_time"],
            "total_time": job["complete_time"] - job["submit_time"],
            # JSON quoting stops spreadsheets running a result as a formula.
            "result": json.dumps(job["result"])
        }

        try:
            with self.lock:
                file_exists = os.path.isfile(self.log_file)

                with open(
                    self.log_file, "a", newline="", encoding="utf-8"
                ) as f:
                    writer = csv.DictWriter(f, fieldnames=list(metrics))

                    if not file_exists:
                        writer.writeheader()

                    writer.writerow(metrics)
        except OSError as e:
            # The job itself is already saved.
            print(f"[WARN] Could not write performance log: {e}")

        print(
            f"[COMPLETE] Job {job['job_id']} by {job['worker_id']} | "
            f"Queue: {metrics['queue_wait']:.3f}s | "
            f"Exec: {metrics['execution_time']:.3f}s | "
            f"Total: {metrics['total_time']:.3f}s"
        )

    def handle_get_result(self, message):
        job_id = message["job_id"]
        job = self.db.get_job(job_id)

        response = {
            "type": "RESULT",
            "job_id": job_id,
            "status": job["status"] if job else "not_found"
        }

        if response["status"] == "completed":
            response["result"] = job["result"]
        elif response["status"] == "failed":
            response["error"] = job["error"]

        return response

    def handle_heartbeat(self, message):
        self.record_heartbeat(message["worker_id"])
        print(f"[💓] Heartbeat from {message['worker_id']}")

        return self.ok_response("Heartbeat acknowledged")

    # ---------- Monitoring (read only) ----------

    def handle_stats(self, message):
        # Read first: if a job changes while the rest is collected, the
        # viewer sees another new revision and asks again.
        revision = f"{self.started_at}.{self.db.revision}"

        now = time.time()
        clock = time.monotonic()
        since = now - self.TIMELINE_SECONDS

        with self.lock:
            workers = [
                {"worker_id": worker_id, "seen_ago": clock - last}
                for worker_id, last in self.worker_heartbeats.items()
            ]
            workers += [
                {"worker_id": worker_id, "lost_ago": now - lost_at}
                for worker_id, lost_at in self.lost_workers
                if lost_at > since
                and worker_id not in self.worker_heartbeats
            ]
            lost_runs = [
                run for run in self.lost_runs if run["end"] > since
            ]

        runs = [
            {
                "job_id": job["job_id"],
                "job_type": job["job_type"],
                "worker_id": job["worker_id"],
                "start": job["assign_time"],
                "end": job["complete_time"],
                "outcome": job["status"]
            }
            for job in self.db.get_recent_runs(since, self.TIMELINE_MAX_RUNS)
        ]
        counts = self.db.get_statistics()

        return {
            "type": "STATS",
            "now": now,
            "revision": revision,
            "counts": {status: counts.get(status, 0) for status in STATUSES},
            "workers": workers,
            "runs": runs + lost_runs,
            "runs_truncated": len(runs) == self.TIMELINE_MAX_RUNS,
            "timeline_seconds": self.TIMELINE_SECONDS,
            "heartbeat_timeout": self.heartbeat_timeout
        }

    def handle_list_jobs(self, message):
        status = message.get("status")
        limit = message.get("limit", 50)
        offset = message.get("offset", 0)

        if status is not None and status not in STATUSES:
            return self.error_response("Unknown status")

        if type(limit) is not int or not 1 <= limit <= self.MAX_LISTED_JOBS:
            return self.error_response(
                f"limit must be between 1 and {self.MAX_LISTED_JOBS}"
            )

        if type(offset) is not int or not 0 <= offset < 2**63:
            return self.error_response("offset must be 0 or more")

        jobs, total = self.db.list_jobs(status, limit, offset)

        return {
            "type": "JOBS",
            "total": total,
            "jobs": [
                self.describe_job(job, self.MAX_LISTED_TEXT) for job in jobs
            ]
        }

    def handle_get_job(self, message):
        job = self.db.get_job(message["job_id"])

        if job is None:
            return self.error_response(f"Job {message['job_id']} not found")

        return {
            "type": "JOB_DETAIL",
            "job": self.describe_job({
                **job,
                "parameters": json.dumps(job["parameters"]),
                "result": (
                    json.dumps(job["result"])
                    if job["status"] == "completed" else None
                )
            })
        }

    @staticmethod
    def describe_job(job, max_text=None):
        """A job as a viewer sees it.

        Parameters and results are sent as text: browsers would silently
        round large integers if they were sent as numbers.
        """
        parameters = ", ".join(
            f"{name} = {json.dumps(value, ensure_ascii=False)}"
            for name, value in json.loads(job["parameters"]).items()
        )
        result = job["result"]

        # Text results read better without their JSON quotes.
        if result is not None and result.startswith('"'):
            result = json.loads(result)

        return {
            "job_id": job["job_id"],
            "job_type": job["job_type"],
            "priority": job["priority"],
            "status": job["status"],
            "worker_id": job["worker_id"],
            "parameters": parameters[:max_text],
            "result": result[:max_text] if result is not None else None,
            "error": job["error"],
            "retry_count": job["retry_count"],
            "submit_time": job["submit_time"],
            "assign_time": job["assign_time"],
            "complete_time": job["complete_time"]
        }

    # ---------- Worker health ----------

    def record_heartbeat(self, worker_id):
        with self.lock:
            self.worker_heartbeats[worker_id] = time.monotonic()

    def monitor_worker_health(self):
        print("[MONITOR] Worker health monitoring started")

        while not self.stopping.wait(self.heartbeat_check_interval):
            try:
                self.check_workers()
            except Exception as e:
                # The monitor must survive, or dead workers go unnoticed.
                print(f"[ERROR] Health check failed: {e!r}")

    def check_workers(self):
        now = time.monotonic()

        with self.lock:
            silent = {
                worker_id: now - last
                for worker_id, last in self.worker_heartbeats.items()
                if now - last > self.heartbeat_timeout
            }

        for worker_id, elapsed in silent.items():
            print(
                f"[💀] Worker {worker_id} DEAD "
                f"(no heartbeat for {elapsed:.1f}s)"
            )

            # Forget the worker only after its jobs are safely re-queued, so
            # a database error is retried on the next check.
            self.requeue_jobs(worker_id)

            with self.lock:
                last = self.worker_heartbeats.get(worker_id)

                if (
                    last is not None
                    and time.monotonic() - last > self.heartbeat_timeout
                ):
                    del self.worker_heartbeats[worker_id]
                    self.lost_workers.append((worker_id, time.time()))

    def requeue_jobs(self, worker_id):
        requeued, failed = self.db.requeue_worker_jobs(worker_id)

        for job in requeued:
            print(f"[RE-QUEUE] ✓ Job {job['job_id']} back in queue")

            # The database forgets this attempt, so keep it for the timeline.
            with self.lock:
                self.lost_runs.append({
                    "job_id": job["job_id"],
                    "job_type": job["job_type"],
                    "worker_id": worker_id,
                    "start": job["assign_time"],
                    "end": time.time(),
                    "outcome": "lost"
                })

        for job in failed:
            print(f"[FAILED] Job {job['job_id']} ran out of retries")

    # ---------- Lifecycle ----------

    def start(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(
            os.path.join(SERVER_DIR, "cert.pem"),
            os.path.join(SERVER_DIR, "key.pem")
        )

        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

        # On Windows SO_REUSEADDR lets another process hijack the port.
        if os.name == "nt":
            server.setsockopt(
                socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1
            )
        else:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        server.bind((self.host, self.port))
        server.listen(512)
        server.settimeout(1)  # Lets the loop notice Ctrl+C and stop()
        self.port = server.getsockname()[1]

        threading.Thread(
            target=self.monitor_worker_health,
            daemon=True
        ).start()

        print(f"\n{'='*60}")
        print("[*] SECURE DISTRIBUTED JOB QUEUE SERVER")
        print("="*60)
        print(f"[*] Listening on {self.host}:{self.port} with SSL/TLS")
        print("[*] Token authentication: ENABLED")
        print("[*] Protocol: Newline-delimited JSON")
        print("[*] Persistent storage: SQLite")
        print(
            f"[*] Heartbeat monitoring: ENABLED "
            f"(timeout: {self.heartbeat_timeout}s)"
        )
        print(f"[*] Performance logging: {self.log_file}")
        print("[*] Press Ctrl+C to stop")
        print("="*60 + "\n")

        self.ready.set()

        try:
            while not self.stopping.is_set():
                try:
                    client_sock, address = server.accept()
                except TimeoutError:
                    continue
                except OSError as e:
                    print(f"[-] Accept failed: {e}")
                    time.sleep(0.1)
                    continue

                if not self.connection_slots.acquire(blocking=False):
                    print(f"[-] Connection limit reached, refusing {address}")
                    client_sock.close()
                    continue

                threading.Thread(
                    target=self.handle_secure_connection,
                    args=(client_sock, address, context),
                    daemon=True
                ).start()

        except KeyboardInterrupt:
            print("\n[!] Server shutting down...")
            print(f"[!] Performance log: {self.log_file}")
            print(f"[!] Database statistics: {self.db.get_statistics()}")

        finally:
            self.stopping.set()
            server.close()

    def stop(self):
        self.stopping.set()


if __name__ == "__main__":
    # Redirected output on Windows cannot encode the log symbols otherwise.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    JobQueueServer(
        host=os.environ.get("JOBQUEUE_BIND", "127.0.0.1"),
        port=int(os.environ.get("JOBQUEUE_PORT", "9999"))
    ).start()
