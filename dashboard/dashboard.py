#!/usr/bin/env python3
"""Web dashboard for the job queue.

Browsers cannot speak the queue server's protocol, so this small web service
sits between them. It keeps the access tokens to itself: the browser only ever
sees job data. It has no login, so it only accepts connections from this
machine. See the README for viewing it from another one.
"""

import json
import os
import socket
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


DASHBOARD_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(DASHBOARD_DIR, "static")

# Only these files are ever served.
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/figtree.woff2": ("figtree.woff2", "font/woff2"),
    "/job_forms.json": ("job_forms.json", "application/json")
}

LOCAL_NAMES = ("localhost", "127.0.0.1", "::1")


class QueueError(Exception):
    """The queue server could not be reached, or refused the request"""

    def __init__(self, message, unreachable=False):
        super().__init__(message)
        self.unreachable = unreachable


class QueueConnection:
    """One authenticated connection to the queue server"""

    TIMEOUT = 10

    def __init__(self, host, port, role, folder):
        cert_path = os.path.join(folder, "cert.pem")
        token_path = os.path.join(folder, f"{role}.token")

        for path in (cert_path, token_path):
            if not os.path.exists(path):
                raise QueueError(
                    f"{os.path.basename(path)} is missing from dashboard/. "
                    "Create it with: bash server/generate_cert.sh"
                )

        with open(token_path, encoding="utf-8") as f:
            token = f.read().strip()

        # Trust only our server's own certificate, not the system CAs.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.load_verify_locations(cert_path)

        try:
            sock = socket.create_connection((host, port), self.TIMEOUT)

            try:
                self.socket = context.wrap_socket(sock, server_hostname=host)
            except Exception:
                sock.close()
                raise

        except ssl.SSLCertVerificationError as e:
            raise QueueError(
                "The queue server has a different certificate. "
                "Copy its current cert.pem into dashboard/."
            ) from e
        except OSError as e:
            raise QueueError(
                f"No answer from the queue server at {host}:{port}.",
                unreachable=True
            ) from e

        self.reader = self.socket.makefile("rb")

        try:
            self.ask({"type": "AUTH", "token": token})
        except QueueError as e:
            self.close()

            if e.unreachable:
                raise

            raise QueueError(
                f"The queue server refused {role}.token. "
                f"Copy its current one into dashboard/, then restart the "
                "queue server if the file is new."
            ) from e

    def ask(self, message):
        try:
            self.socket.sendall((json.dumps(message) + "\n").encode("utf-8"))
            line = self.reader.readline()

            if not line:
                raise ConnectionError("connection closed")

            reply = json.loads(line)

        except (OSError, ValueError) as e:
            raise QueueError(
                "The queue server stopped answering.",
                unreachable=True
            ) from e

        if reply.get("type") == "ERROR":
            raise QueueError(reply.get("message", "Request refused"))

        return reply

    def close(self):
        self.reader.close()
        self.socket.close()


class QueueClient:
    """Asks the queue server on behalf of the browser"""

    def __init__(self, host, port, folder=DASHBOARD_DIR):
        self.host = host
        self.port = port
        self.folder = folder
        self.lock = threading.Lock()
        self.monitor = None

    def connect(self, role):
        return QueueConnection(self.host, self.port, role, self.folder)

    def can_submit(self):
        return os.path.exists(os.path.join(self.folder, "client.token"))

    def read(self, message):
        """Ask for data over a shared connection, reopening it if needed"""
        with self.lock:
            reused = self.monitor is not None

            while True:
                if self.monitor is None:
                    self.monitor = self.connect("monitor")

                try:
                    return self.monitor.ask(message)
                except QueueError as e:
                    if not e.unreachable:
                        raise

                    self.monitor.close()
                    self.monitor = None

                    # An idle connection may simply have been closed.
                    if not reused:
                        raise

                    reused = False

    def submit(self, job):
        """Add a job. Never retried, because that could add it twice."""
        try:
            connection = self.connect("client")
        except QueueError as e:
            raise QueueError(
                f"{e} The job was not added.", e.unreachable
            ) from e

        try:
            return connection.ask({"type": "SUBMIT_JOB", **job})
        except QueueError as e:
            if not e.unreachable:
                raise

            raise QueueError(
                "The queue server stopped answering, so the job may or may "
                "not have been added. Check the job list before adding it "
                "again.",
                unreachable=True
            ) from e
        finally:
            connection.close()


class LiveFeed:
    """Reads the queue once a second, however many pages are watching"""

    INTERVAL = 1
    MAX_WATCHERS = 50

    def __init__(self, queue):
        self.queue = queue
        self.changed = threading.Condition()
        self.watchers = 0
        self.version = 0
        self.latest = None

    def run(self):
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.watchers)

            try:
                update = {"connected": True, **self.queue.read({"type": "STATS"})}
            except QueueError as e:
                update = {"connected": False, "reason": str(e)}

            with self.changed:
                self.version += 1
                self.latest = json.dumps(update)
                self.changed.notify_all()

            time.sleep(self.INTERVAL)

    def watch(self):
        """Yield each new update as JSON text"""
        with self.changed:
            if self.watchers >= self.MAX_WATCHERS:
                raise QueueError("Too many dashboard pages are open.")

            self.watchers += 1
            self.changed.notify_all()
            seen = self.version

        try:
            while True:
                with self.changed:
                    self.changed.wait_for(lambda: self.version != seen)
                    seen = self.version
                    latest = self.latest

                yield latest
        finally:
            with self.changed:
                self.watchers -= 1


class DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30
    MAX_BODY = 64 * 1024
    MAX_DISCARD = 1024 * 1024
    body_read = 0

    def log_message(self, format, *args):
        pass  # One line per request would bury anything useful.

    # ---------- Replies ----------

    def start_reply(self, status, content_type, length=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; "
            "font-src 'self'; img-src 'self' data:; connect-src 'self'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        )

        if length is None:
            self.send_header("Connection", "close")
            self.close_connection = True
        else:
            self.send_header("Content-Length", str(length))

        self.end_headers()

    def reply_json(self, status, body):
        data = json.dumps(body).encode("utf-8")
        self.start_reply(status, "application/json", len(data))
        self.wfile.write(data)

    def reply_error(self, status, message):
        self.close_connection = True
        self.discard_body()
        self.reply_json(status, {"error": message})

    def discard_body(self):
        """Read what is left of the request before refusing it.

        Closing a connection with unread data can destroy the reply too.
        """
        length = self.headers.get("Content-Length", "")
        left = int(length[:20]) if length.isdecimal() else 0
        left = min(left, self.MAX_DISCARD) - self.body_read

        while left > 0:
            data = self.rfile.read(min(left, 64 * 1024))

            if not data:
                return

            left -= len(data)

    # ---------- Requests ----------

    def is_local_request(self):
        """Refuse other websites that try to reach us through the browser.

        Checking the Host header stops a hostile site that points its own
        domain name at this machine. Checking Origin stops one that posts to
        localhost directly.
        """
        host = self.headers.get("Host", "")

        try:
            name = urlsplit(f"//{host}").hostname
        except ValueError:
            return False

        if name not in LOCAL_NAMES:
            return False

        origin = self.headers.get("Origin")
        return origin is None or origin == f"http://{host}"

    def do_GET(self):
        if not self.is_local_request():
            self.reply_error(403, "Open the dashboard through localhost.")
            return

        url = urlsplit(self.path)

        if url.path in STATIC_FILES:
            self.reply_file(*STATIC_FILES[url.path])
        elif url.path == "/api/config":
            self.reply_json(200, {
                "can_submit": self.server.queue.can_submit(),
                "python": os.path.splitext(
                    os.path.basename(sys.executable or "python3")
                )[0]
            })
        elif url.path == "/api/live":
            self.stream_updates()
        elif url.path == "/api/jobs":
            self.reply_jobs(parse_qs(url.query))
        elif url.path.startswith("/api/jobs/"):
            self.reply_from_queue({
                "type": "GET_JOB",
                "job_id": url.path.removeprefix("/api/jobs/")
            })
        else:
            self.reply_error(404, "Not found")

    def do_POST(self):
        self.body_read = 0

        if not self.is_local_request():
            self.reply_error(403, "Open the dashboard through localhost.")
            return

        if self.path != "/api/jobs":
            self.reply_error(404, "Not found")
            return

        # Browsers never send this type to another site without asking first.
        if self.headers.get_content_type() != "application/json":
            self.reply_error(415, "Send the job as JSON.")
            return

        length = self.headers.get("Content-Length", "")

        if not length.isdecimal() or int(length[:20]) > self.MAX_BODY:
            self.reply_error(413, "The job is too large.")
            return

        body = self.rfile.read(int(length))
        self.body_read = len(body)

        try:
            job = json.loads(body)
        except (ValueError, RecursionError):
            job = None

        if not isinstance(job, dict):
            self.reply_error(400, "The job is not valid JSON.")
            return

        try:
            reply = self.server.queue.submit({
                key: job[key]
                for key in ("job_type", "parameters", "priority")
                if key in job
            })
        except QueueError as e:
            self.reply_error(503 if e.unreachable else 400, str(e))
            return

        self.reply_json(201, {"job_id": reply["job_id"]})

    def reply_file(self, name, content_type):
        with open(os.path.join(STATIC_DIR, name), "rb") as f:
            data = f.read()

        self.start_reply(200, content_type, len(data))
        self.wfile.write(data)

    def reply_jobs(self, query):
        message = {"type": "LIST_JOBS"}

        if "status" in query:
            message["status"] = query["status"][0]

        for name in ("limit", "offset"):
            if name in query:
                if not query[name][0].isdecimal():
                    self.reply_error(400, f"{name} must be a number")
                    return

                message[name] = int(query[name][0][:20])

        self.reply_from_queue(message)

    def reply_from_queue(self, message):
        try:
            reply = self.server.queue.read(message)
        except QueueError as e:
            missing = message["type"] == "GET_JOB" and not e.unreachable
            self.reply_error(
                503 if e.unreachable else 404 if missing else 400,
                str(e)
            )
            return

        reply.pop("type")
        self.reply_json(200, reply)

    def stream_updates(self):
        """Push every update to the page as a server-sent event"""
        updates = self.server.feed.watch()

        try:
            first = next(updates)
        except QueueError as e:
            self.reply_error(503, str(e))
            return

        try:
            self.start_reply(200, "text/event-stream")
            self.wfile.write(f"retry: 2000\ndata: {first}\n\n".encode())

            for update in updates:
                self.wfile.write(f"data: {update}\n\n".encode())
        except OSError:
            pass  # The page was closed.
        finally:
            updates.close()


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows, address reuse would let another process take over the port.
    allow_reuse_address = os.name != "nt"

    def __init__(self, port, queue):
        super().__init__(("127.0.0.1", port), DashboardHandler)
        self.queue = queue
        self.feed = LiveFeed(queue)
        threading.Thread(target=self.feed.run, daemon=True).start()

    def handle_error(self, request, client_address):
        # A browser that goes away mid-request is not worth a stack trace.
        if not isinstance(sys.exc_info()[1], OSError):
            super().handle_error(request, client_address)


def main():
    port = int(os.environ.get("JOBQUEUE_DASHBOARD_PORT", "8080"))
    queue = QueueClient(
        os.environ.get("JOBQUEUE_SERVER", "127.0.0.1"),
        int(os.environ.get("JOBQUEUE_PORT", "9999"))
    )

    try:
        server = DashboardServer(port, queue)
    except OSError as e:
        sys.exit(
            f"[ERROR] Cannot use port {port}: {e}\n"
            "[INFO] Set JOBQUEUE_DASHBOARD_PORT to another number"
        )

    print(f"[*] Dashboard: http://localhost:{port}")
    print(f"[*] Watching the queue server at {queue.host}:{queue.port}")
    print("[*] Press Ctrl+C to stop", flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[!] Dashboard stopped")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
