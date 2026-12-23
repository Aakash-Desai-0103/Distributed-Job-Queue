#!/usr/bin/env python3
"""Automated tests for the dashboard and the messages it relies on.

Each test starts its own queue server and dashboard on free ports.
Needs the certificate created by: bash server/generate_cert.sh
"""

import http.client
import json
import os
import shutil
import sys
import time
import unittest
from threading import Thread


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [
    os.path.join(ROOT, "tests"),
    os.path.join(ROOT, "dashboard")
]

from test_security import CERT, TOKENS, ServerTestCase

from dashboard import DashboardServer, QueueClient
from jobs import JOB_TYPES, run_job


TOKENS.setdefault("monitor", "m" * 64)


class MonitorTests(ServerTestCase):
    def test_monitor_can_only_read(self):
        server = self.start_server()
        monitor = self.connect(server, "monitor")

        for message_type in (
            "SUBMIT_JOB", "GETRESULT", "REQUEST_JOB", "COMPLETE", "FAIL",
            "HEARTBEAT"
        ):
            reply = monitor.ask(type=message_type, worker_id="w", job_id="j")
            self.assertIn("not allowed", reply["message"])

        for role in ("client", "worker"):
            for message_type in ("STATS", "LIST_JOBS", "GET_JOB"):
                reply = self.connect(server, role).ask(
                    type=message_type, worker_id="w", job_id="j"
                )
                self.assertIn("not allowed", reply["message"])

    def test_server_starts_without_a_monitor_token(self):
        folder = os.path.join(self.folder, "server")
        os.mkdir(folder)

        for role in ("client", "worker"):
            with open(os.path.join(folder, f"{role}.token"), "w") as f:
                f.write(TOKENS[role])

        module = sys.modules["server"]
        original = module.SERVER_DIR
        module.SERVER_DIR = folder
        self.addCleanup(setattr, module, "SERVER_DIR", original)

        self.assertEqual(
            set(module.JobQueueServer.load_tokens()), {"client", "worker"}
        )

    def test_stats_follow_a_job(self):
        server = self.start_server()
        monitor = self.connect(server, "monitor")
        before = monitor.ask(type="STATS")
        self.assertEqual(before["revision"], monitor.ask(type="STATS")["revision"])

        job_id = self.submit(self.connect(server, "client"))
        waiting = monitor.ask(type="STATS")
        self.assertNotEqual(before["revision"], waiting["revision"])
        self.assertEqual(waiting["counts"]["pending"], 1)

        worker = self.connect(server, "worker")
        worker.ask(type="REQUEST_JOB", worker_id="w")
        running = monitor.ask(type="STATS")
        self.assertNotEqual(waiting["revision"], running["revision"])
        self.assertEqual(running["workers"][0]["worker_id"], "w")
        self.assertEqual(running["runs"][0]["outcome"], "in_progress")
        self.assertIsNone(running["runs"][0]["end"])

        worker.ask(type="COMPLETE", worker_id="w", job_id=job_id, result=6)
        done = monitor.ask(type="STATS")
        self.assertEqual(done["runs"][0]["outcome"], "completed")
        self.assertEqual(done["counts"]["completed"], 1)

    def test_lost_worker_and_its_job_are_reported(self):
        server = self.start_server(heartbeat_timeout=0.3)
        job_id = self.submit(self.connect(server, "client"))
        self.connect(server, "worker").ask(
            type="REQUEST_JOB", worker_id="doomed"
        )
        monitor = self.connect(server, "monitor")
        deadline = time.monotonic() + 5

        while time.monotonic() < deadline:
            stats = monitor.ask(type="STATS")
            if stats["workers"] and "lost_ago" in stats["workers"][0]:
                break
            time.sleep(0.05)

        self.assertEqual(stats["workers"][0]["worker_id"], "doomed")
        self.assertEqual(
            [(run["job_id"], run["outcome"]) for run in stats["runs"]],
            [(job_id, "lost")]
        )
        self.assertEqual(stats["counts"]["pending"], 1)

        # A worker that comes back is no longer listed as lost.
        self.connect(server, "worker").ask(
            type="HEARTBEAT", worker_id="doomed"
        )
        workers = monitor.ask(type="STATS")["workers"]
        self.assertEqual(len(workers), 1)
        self.assertIn("seen_ago", workers[0])

    def test_list_order_filter_and_paging(self):
        server = self.start_server()
        client = self.connect(server, "client")

        for priority in (1, 5, 3, 5):
            client.ask(type="SUBMIT_JOB", job_type="gcd", priority=priority)

        monitor = self.connect(server, "monitor")

        def ids(**query):
            reply = monitor.ask(type="LIST_JOBS", **query)
            return [job["job_id"] for job in reply["jobs"]], reply["total"]

        self.assertEqual(ids(), (["job_4", "job_3", "job_2", "job_1"], 4))
        self.assertEqual(ids(limit=2, offset=1), (["job_3", "job_2"], 4))
        # Waiting jobs are listed in the order workers will take them.
        self.assertEqual(
            ids(status="pending"), (["job_2", "job_4", "job_3", "job_1"], 4)
        )
        self.assertEqual(ids(status="failed"), ([], 0))

        for query in (
            {"status": "nope"}, {"status": ["pending"]}, {"limit": 0},
            {"limit": 101}, {"limit": True}, {"offset": -1},
            {"offset": 2**63}, {"offset": "1"}
        ):
            reply = monitor.ask(type="LIST_JOBS", **query)
            self.assertEqual(reply["type"], "ERROR", query)
            self.assertNotIn("Internal", reply["message"])

    def test_long_values_are_cut_in_lists_only(self):
        server = self.start_server()
        client = self.connect(server, "client")
        job_id = self.submit(client, text="x" * 5000)
        worker = self.connect(server, "worker")
        worker.ask(type="REQUEST_JOB", worker_id="w")
        worker.ask(
            type="COMPLETE", worker_id="w", job_id=job_id, result="y" * 5000
        )
        monitor = self.connect(server, "monitor")

        listed = monitor.ask(type="LIST_JOBS")["jobs"][0]
        self.assertEqual(len(listed["parameters"]), 200)
        self.assertEqual(listed["result"], "y" * 200)

        full = monitor.ask(type="GET_JOB", job_id=job_id)["job"]
        self.assertEqual(full["parameters"], f'text = "{"x" * 5000}"')
        self.assertEqual(full["result"], "y" * 5000)


class DashboardTestCase(ServerTestCase):
    def start_dashboard(self, queue_port, roles=("client", "monitor")):
        folder = os.path.join(self.folder, "dashboard")
        os.mkdir(folder)
        shutil.copy(CERT, folder)

        for role in roles:
            with open(os.path.join(folder, f"{role}.token"), "w") as f:
                f.write(TOKENS[role])

        dashboard = DashboardServer(
            0, QueueClient("127.0.0.1", queue_port, folder)
        )
        Thread(target=dashboard.serve_forever, daemon=True).start()
        self.addCleanup(dashboard.server_close)
        self.addCleanup(dashboard.shutdown)
        self.port = dashboard.server_address[1]

    def request(self, method, path, body=None, **headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, 10)
        self.addCleanup(connection.close)
        headers = {
            name.replace("_", "-"): value for name, value in headers.items()
        }
        connection.request(method, path, body, headers)
        return connection.getresponse()

    def get_json(self, path):
        response = self.request("GET", path)
        return response.status, json.loads(response.read())

    def add(self, body, **headers):
        headers = {"Content_Type": "application/json", **headers}
        response = self.request("POST", "/api/jobs", body, **headers)
        return response.status, json.loads(response.read())


class DashboardTests(DashboardTestCase):
    def test_add_a_job_and_read_its_exact_result(self):
        server = self.start_server()
        self.start_dashboard(server.port)
        self.start_worker(server)

        status, reply = self.add(json.dumps({
            "job_type": "factorial", "priority": 5, "parameters": {"n": 30}
        }))
        self.assertEqual(status, 201)
        client = self.connect(server, "client")
        self.wait_for(client, reply["job_id"], "completed")

        status, detail = self.get_json(f"/api/jobs/{reply['job_id']}")
        self.assertEqual(status, 200)
        # Text, because a browser would round this number.
        self.assertEqual(
            detail["job"]["result"], "265252859812191058636308480000000"
        )
        self.assertEqual(detail["job"]["parameters"], "n = 30")
        self.assertEqual(self.get_json("/api/jobs?status=completed")[1]["total"], 1)

    def test_other_websites_are_refused(self):
        server = self.start_server()
        self.start_dashboard(server.port)
        job = json.dumps({"job_type": "gcd"})
        own = f"127.0.0.1:{self.port}"

        for headers in (
            {"Origin": "https://evil.example"},
            {"Origin": "null"},
            {"Origin": "http://127.0.0.1:1"},
            {"Host": "evil.example"},
            {"Host": f"evil.example:{self.port}"},
            {"Host": "localhost.evil.example"},
            {"Host": "[bad"}
        ):
            self.assertEqual(self.add(job, **headers)[0], 403, headers)

        for path in ("/", "/api/jobs", "/api/live", "/api/config"):
            response = self.request("GET", path, Host="evil.example")
            self.assertEqual(response.status, 403, path)

        for content_type in ("text/plain", "application/x-www-form-urlencoded"):
            self.assertEqual(self.add(job, Content_Type=content_type)[0], 415)

        self.assertEqual(server.db.get_statistics(), {})
        self.assertEqual(self.add(job, Origin=f"http://{own}")[0], 201)
        self.assertEqual(
            self.add(job, Host="localhost:1", Origin="http://localhost:1")[0],
            201
        )

    def test_bad_requests_are_explained(self):
        server = self.start_server()
        self.start_dashboard(server.port)

        for body in ("", "{", "[]", "[" * 50000, "\xff"):
            self.assertEqual(self.add(body.encode("latin-1"))[0], 400)

        self.assertEqual(self.add("x" * 70000)[0], 413)
        self.assertEqual(self.add('{"job_type": "a b"}')[0], 400)
        self.assertEqual(self.add('{"job_type": "gcd", "type": "STATS"}')[0], 201)
        self.assertEqual(self.get_json("/api/jobs?limit=x")[0], 400)
        self.assertEqual(self.get_json("/api/jobs?limit=" + "9" * 5000)[0], 400)
        self.assertEqual(self.get_json("/api/jobs?status=nope")[0], 400)
        self.assertEqual(self.get_json("/api/jobs/job_404")[0], 404)

    def test_only_listed_files_are_served(self):
        self.start_dashboard(1)

        for path in (
            "/monitor.token", "/client.token", "/../dashboard.py",
            "/static/index.html", "/%2e%2e/client.token"
        ):
            self.assertEqual(self.request("GET", path).status, 404, path)

        for path in ("/", "/app.js", "/app.css", "/figtree.woff2"):
            response = self.request("GET", path)
            self.assertEqual(response.status, 200)
            self.assertIn(
                "default-src 'none'",
                response.headers["Content-Security-Policy"]
            )

    def test_live_updates_survive_a_server_restart(self):
        server = self.start_server()
        self.start_dashboard(server.port)
        stream = self.request("GET", "/api/live")
        self.assertEqual(stream.headers.get_content_type(), "text/event-stream")

        def wait_until(accept):
            deadline = time.monotonic() + 15

            while time.monotonic() < deadline:
                line = stream.readline().decode()

                if line.startswith("data: "):
                    update = json.loads(line.removeprefix("data: "))

                    if accept(update):
                        return update

            self.fail("the expected update never came")

        wait_until(lambda update: update["connected"])
        self.submit(self.connect(server, "client"))
        wait_until(lambda update: update["counts"]["pending"] == 1)

        port = server.port
        self.stop_server(server, server.thread)
        # Open connections end with a real server process; do the same here.
        server.IDLE_TIMEOUT = 0
        server.process_line = lambda *_: (_ for _ in ()).throw(OSError())
        down = wait_until(lambda update: not update["connected"])
        self.assertTrue(down["reason"])

        self.start_server(port=port)
        wait_until(
            lambda update: update["connected"]
            and update["counts"]["pending"] == 1
        )

    def test_queue_server_down(self):
        self.start_dashboard(1)
        status, reply = self.get_json("/api/jobs")
        self.assertEqual(status, 503)
        status, reply = self.add('{"job_type": "gcd"}')
        self.assertEqual(status, 503)
        self.assertIn("not added", reply["error"])

    def test_without_a_client_token_it_only_watches(self):
        server = self.start_server()
        self.start_dashboard(server.port, roles=("monitor",))
        self.assertFalse(self.get_json("/api/config")[1]["can_submit"])
        self.assertEqual(self.get_json("/api/jobs")[0], 200)
        self.assertEqual(self.add('{"job_type": "gcd"}')[0], 400)


class FormTests(unittest.TestCase):
    def test_forms_match_the_jobs_workers_can_run(self):
        path = os.path.join(ROOT, "dashboard", "static", "job_forms.json")

        with open(path, encoding="utf-8") as f:
            forms = {form["type"]: form["fields"] for form in json.load(f)}

        self.assertEqual(set(forms), set(JOB_TYPES))
        forms.pop("sleep")  # Its longest job takes an hour.

        for job_type, fields in forms.items():
            run_job(job_type, {f["name"]: f["value"] for f in fields})

            for field in fields:
                for limit in ("min", "max"):
                    values = {f["name"]: f["value"] for f in fields}
                    values[field["name"]] = field[limit]

                    # power also limits the size of its result.
                    if job_type == "power" and field["name"] == "y":
                        values["x"] = 1

                    with self.subTest(job_type=job_type, values=values):
                        run_job(job_type, values)


if __name__ == "__main__":
    unittest.main()
