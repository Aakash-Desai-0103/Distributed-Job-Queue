#!/usr/bin/env python3
"""Automated security and recovery tests.

Each test starts its own server on a free port with a temporary database.
Needs the certificate created by: bash server/generate_cert.sh
"""

import contextlib
import io
import json
import os
import socket
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
import unittest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "server"), os.path.join(ROOT, "worker")]

from database import JobDatabase
from jobs import JobError, run_job
from server import JobQueueServer
from worker import FatalError, Worker


CERT = os.path.join(ROOT, "server", "cert.pem")
TOKENS = {"client": "c" * 64, "worker": "w" * 64}


class Connection:
    def __init__(self, port, token=None):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.load_verify_locations(CERT)
        self.sock = context.wrap_socket(
            socket.create_connection(("127.0.0.1", port), timeout=10)
        )
        self.file = self.sock.makefile("rb")

        if token:
            assert self.ask(type="AUTH", token=token)["type"] == "OK"

    def raw(self, data):
        self.sock.sendall(data)
        return self.read()

    def read(self):
        line = self.file.readline()
        return json.loads(line) if line else None

    def ask(self, **message):
        return self.raw(json.dumps(message).encode() + b"\n")

    def close(self):
        self.file.close()
        self.sock.close()


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        self.output = io.StringIO()
        redirect = contextlib.redirect_stdout(self.output)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.db_path = os.path.join(self.folder, "jobs.db")

    def start_server(self, port=0, **options):
        options = {
            "heartbeat_timeout": 1,
            "heartbeat_check_interval": 0.1,
            **options
        }
        server = JobQueueServer(
            port=port,
            db_path=self.db_path,
            log_dir=self.folder,
            tokens=TOKENS,
            **options
        )
        thread = threading.Thread(target=server.start, daemon=True)
        thread.start()
        self.assertTrue(server.ready.wait(5), "server did not start")
        self.addCleanup(self.stop_server, server, thread)
        server.thread = thread
        return server

    @staticmethod
    def stop_server(server, thread):
        server.stop()
        thread.join(5)

    def connect(self, server, role=None):
        connection = Connection(server.port, TOKENS.get(role))
        self.addCleanup(connection.close)
        return connection

    def start_worker(self, server, **attributes):
        token_path = os.path.join(self.folder, "worker.token")

        with open(token_path, "w", encoding="utf-8") as f:
            f.write(TOKENS["worker"])

        worker = Worker("w", "127.0.0.1", server.port, CERT, token_path)
        worker.HEARTBEAT_INTERVAL = 0.2

        for name, value in attributes.items():
            setattr(worker, name, value)

        threading.Thread(target=worker.work, daemon=True).start()
        self.addCleanup(worker.stopped.set)
        return worker

    def wait_for(self, client, job_id, status, timeout=15):
        deadline = time.monotonic() + timeout

        while time.monotonic() < deadline:
            reply = client.ask(type="GETRESULT", job_id=job_id)

            if reply["status"] == status:
                return reply

            time.sleep(0.05)

        self.fail(f"{job_id} never became {status}; last reply: {reply}")

    def submit(self, client, job_type="gcd", **parameters):
        reply = client.ask(
            type="SUBMIT_JOB", job_type=job_type, parameters=parameters
        )
        self.assertEqual(reply["type"], "OK")
        return reply["job_id"]


class AccessTests(ServerTestCase):
    def test_commands_need_authentication(self):
        server = self.start_server()

        for message in (
            {"type": "SUBMIT_JOB", "job_type": "gcd"},
            {"type": "AUTH", "token": "wrong"},
            {"type": "AUTH", "token": "\ud800"},
            {"type": "AUTH"},
            ["AUTH"]
        ):
            connection = self.connect(server)
            reply = connection.raw(json.dumps(message).encode() + b"\n")
            self.assertEqual(reply["message"], "Authentication failed")
            self.assertIsNone(connection.read(), "connection stayed open")

        self.assertEqual(server.db.get_statistics(), {})

    def test_roles_are_separate(self):
        server = self.start_server()

        for role, message_type in (
            ("client", "REQUEST_JOB"), ("client", "COMPLETE"),
            ("client", "FAIL"), ("client", "HEARTBEAT"),
            ("worker", "SUBMIT_JOB"), ("worker", "GETRESULT")
        ):
            reply = self.connect(server, role).ask(
                type=message_type, worker_id="w", job_id="job_1"
            )
            self.assertIn("not allowed", reply["message"])

    def test_silent_connection_is_dropped(self):
        server = self.start_server()
        server.AUTH_TIMEOUT = 0.5
        self.assertIsNone(self.connect(server).read())

    def test_oversized_messages_are_refused(self):
        server = self.start_server()
        server.MAX_MESSAGE_BYTES = 8192

        for role, size in ((None, 5000), ("client", 9000)):
            reply = self.connect(server, role).raw(b"x" * size)
            self.assertEqual(reply["message"], "Message too large")

    def test_connection_limit_recovers(self):
        server = self.start_server()
        server.connection_slots = threading.BoundedSemaphore(1)
        first = self.connect(server, "client")

        with self.assertRaises((OSError, AssertionError, TypeError)):
            self.connect(server, "client")

        first.close()
        deadline = time.monotonic() + 5

        while time.monotonic() < deadline:
            try:
                self.connect(server, "client")
                return
            except (OSError, AssertionError, TypeError):
                time.sleep(0.05)

        self.fail("slot was not released")

    def test_bad_fields_are_rejected_without_details(self):
        client = self.connect(self.start_server(), "client")

        for message in (
            {"type": ["SUBMIT_JOB"]},
            {"type": "GETRESULT", "job_id": ["x"]},
            {"type": "SUBMIT_JOB", "job_type": "gcd", "priority": True},
            {"type": "SUBMIT_JOB", "job_type": "a\nb"}
        ):
            reply = client.ask(**message)
            self.assertEqual(reply["type"], "ERROR")
            self.assertNotIn("Internal", reply["message"])

        self.assertEqual(
            client.raw(b"[" * 100000 + b"\n")["type"], "ERROR"
        )
        self.assertEqual(client.raw(b"\xff\xfe\n")["type"], "ERROR")
        self.submit(client)

    def test_worker_trusts_only_the_given_certificate(self):
        server = self.start_server()
        worker = self.start_worker(server)
        contexts = []
        original = ssl.SSLContext.wrap_socket

        def capture(context, *args, **kwargs):
            if not kwargs.get("server_side"):
                contexts.append(context)
            return original(context, *args, **kwargs)

        ssl.SSLContext.wrap_socket = capture
        self.addCleanup(setattr, ssl.SSLContext, "wrap_socket", original)

        with worker.socket_lock:
            worker.close_connection()
            worker.open_connection()

        self.assertEqual(contexts[0].verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(contexts[0].cert_store_stats()["x509"], 1)

    def test_worker_with_wrong_token_stops(self):
        server = self.start_server()
        path = os.path.join(self.folder, "bad.token")

        with open(path, "w", encoding="utf-8") as f:
            f.write("wrong")

        worker = Worker("w", "127.0.0.1", server.port, CERT, path)

        with self.assertRaises(FatalError):
            worker.send_message({"type": "HEARTBEAT"})


class RecoveryTests(ServerTestCase):
    def test_crash_before_first_heartbeat(self):
        server = self.start_server()
        client = self.connect(server, "client")
        job_id = self.submit(client, a=48, b=18)

        doomed = self.connect(server, "worker")
        reply = doomed.ask(type="REQUEST_JOB", worker_id="doomed")
        self.assertEqual(reply["job_id"], job_id)
        doomed.close()

        self.start_worker(server)
        self.assertEqual(
            self.wait_for(client, job_id, "completed")["result"], 6
        )

    def test_long_job_is_not_requeued(self):
        server = self.start_server()
        client = self.connect(server, "client")
        self.start_worker(server)
        job_id = self.submit(client, "sleep", duration=2.5)
        self.wait_for(client, job_id, "completed")
        self.assertEqual(server.db.get_job(job_id)["retry_count"], 0)

    def test_workers_with_one_name_are_distinct(self):
        self.assertNotEqual(
            Worker("same", "x").worker_id, Worker("same", "x").worker_id
        )

    def test_worker_survives_server_restart(self):
        server = self.start_server()
        worker = self.start_worker(server)
        client = self.connect(server, "client")
        self.wait_for(client, self.submit(client), "completed")

        self.stop_server(server, server.thread)

        # Open connections end with a real server process; do the same here.
        with worker.socket_lock:
            worker.close_connection()

        server = self.start_server(port=server.port)
        client = self.connect(server, "client")
        self.wait_for(client, self.submit(client), "completed")

    def test_lost_assignment_is_given_out_again(self):
        server = self.start_server(heartbeat_timeout=60)
        job_id = self.submit(self.connect(server, "client"))
        worker = self.connect(server, "worker")

        for _ in range(2):
            reply = worker.ask(type="REQUEST_JOB", worker_id="w")
            self.assertEqual(reply["job_id"], job_id)

    def test_only_the_owner_can_finish_a_job(self):
        server = self.start_server()
        client = self.connect(server, "client")
        job_id = self.submit(client)
        worker = self.connect(server, "worker")
        worker.ask(type="REQUEST_JOB", worker_id="owner")

        def complete(worker_id, result):
            return worker.ask(
                type="COMPLETE", job_id=job_id,
                worker_id=worker_id, result=result
            )["type"]

        self.assertEqual(complete("other", 1), "ERROR")
        self.assertEqual(complete("owner", 2), "OK")
        # A resend is acknowledged but changes nothing.
        self.assertEqual(complete("owner", 3), "OK")
        self.assertEqual(
            client.ask(type="GETRESULT", job_id=job_id)["result"], 2
        )

    def test_job_that_kills_workers_fails_eventually(self):
        db = JobDatabase(self.db_path)
        job_id = db.create_job("gcd", {})

        for _ in range(db.MAX_RETRIES + 1):
            self.assertEqual(db.get_job(job_id)["status"], "pending")
            db.assign_next_job("w")
            db.requeue_worker_jobs("w")

        self.assertEqual(db.get_job(job_id)["status"], "failed")
        self.assertIsNone(db.assign_next_job("w"))

    def test_bad_jobs_are_reported_as_failed(self):
        server = self.start_server()
        client = self.connect(server, "client")
        self.start_worker(server)

        for job_type, parameters in (
            ("no_such_type", {}),
            ("factorial", {"n": 10**9}),
            ("factorial", {"n": "5"})
        ):
            job_id = self.submit(client, job_type, **parameters)
            self.assertTrue(self.wait_for(client, job_id, "failed")["error"])

        self.wait_for(client, self.submit(client), "completed")


class JobTests(unittest.TestCase):
    def test_results(self):
        for job_type, params, expected in (
            ("factorial", {"n": 10}, 3628800),
            ("fibonacci", {"n": 10}, 55),
            ("sum", {"limit": 100}, 5050),
            ("power", {"x": 2, "y": 10}, 1024),
            ("gcd", {"a": 48, "b": 18}, 6),
            ("sort", {"size": 1000}, 1000),
            ("matrix", {"size": 10}, 25650),
            ("sleep", {"duration": 0}, "Slept_0s")
        ):
            self.assertEqual(run_job(job_type, params), expected)

        primes = [n for n in range(-2, 30) if run_job("prime", {"n": n})]
        self.assertEqual(primes, [2, 3, 5, 7, 11, 13, 17, 19, 23, 29])

    def test_largest_results_can_be_sent(self):
        for job_type, params in (
            ("factorial", {"n": 1500}),
            ("fibonacci", {"n": 20000}),
            ("power", {"x": 10, "y": 4299})
        ):
            result = run_job(job_type, params)
            self.assertEqual(json.loads(json.dumps(result)), result)

    def test_limits(self):
        for job_type, params in (
            ("factorial", {"n": -1}), ("factorial", {"n": True}),
            ("fibonacci", {"n": 10**9}), ("sum", {"limit": 10**12}),
            ("sleep", {"duration": float("nan")}),
            ("sleep", {"duration": 10**9}), ("prime", {"n": 10**20}),
            ("power", {"x": 10, "y": 4300}), ("power", {"x": 0, "y": -1}),
            ("sort", {"size": 10**9}), ("matrix", {"size": 10**6})
        ):
            with self.subTest(job_type=job_type, params=params):
                with self.assertRaises(JobError):
                    run_job(job_type, params)


class MigrationTests(ServerTestCase):
    def test_old_database_is_upgraded(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript("""
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT UNIQUE,
                job_type TEXT NOT NULL, parameters TEXT NOT NULL,
                priority INTEGER NOT NULL DEFAULT 3,
                status TEXT NOT NULL DEFAULT 'pending' CHECK (
                    status IN ('pending', 'in_progress', 'completed')),
                worker_id TEXT, result TEXT, submit_time REAL NOT NULL,
                assign_time REAL, complete_time REAL,
                retry_count INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX idx_jobs_status ON jobs(status);
            INSERT INTO jobs (job_id, job_type, parameters, status, result,
                              submit_time)
            VALUES ('job_1', 'gcd', '{}', 'completed', '6', 1.0),
                   ('job_2', 'gcd', '{}', 'pending', NULL, 2.0);
        """)
        conn.close()

        for _ in range(2):
            db = JobDatabase(self.db_path)
            self.assertEqual(db.get_job("job_1")["result"], 6)

        self.assertEqual(db.assign_next_job("w")["job_id"], "job_2")
        self.assertTrue(db.finish_job("job_2", "w", error="boom"))
        self.assertEqual(db.get_job("job_2")["error"], "boom")
        self.assertEqual(db.create_job("gcd", {}), "job_3")


if __name__ == "__main__":
    unittest.main()
