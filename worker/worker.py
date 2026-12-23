import json
import os
import secrets
import socket
import ssl
import sys
import threading

from jobs import JOB_TYPES, JobError, run_job


WORKER_DIR = os.path.dirname(os.path.abspath(__file__))


class FatalError(Exception):
    """Retrying will not help (wrong certificate or token)"""


class Worker:
    HEARTBEAT_INTERVAL = 10
    SOCKET_TIMEOUT = 15
    MAX_RETRY_DELAY = 30

    def __init__(
        self,
        name,
        server_host,
        server_port=9999,
        cert_path=None,
        token_path=None
    ):
        # The random part makes every worker process distinct, so two workers
        # with one name, or a restarted worker, cannot hide a dead one.
        self.worker_id = f"{name}-{secrets.token_hex(4)}"
        self.server_host = server_host
        self.server_port = server_port
        self.cert_path = cert_path or os.path.join(WORKER_DIR, "cert.pem")
        self.token_path = token_path or os.path.join(
            WORKER_DIR, "worker.token"
        )
        self.socket = None
        self.socket_lock = threading.Lock()
        self.receive_buffer = b""
        self.stopped = threading.Event()

    # ---------- Connection ----------

    def open_connection(self):
        """Connect and authenticate. Call with socket_lock held."""
        for path in (self.cert_path, self.token_path):
            if not os.path.exists(path):
                raise FatalError(
                    f"Missing {path} (run server/generate_cert.sh, "
                    "then copy it to this machine)"
                )

        # Trust only our server's own certificate, not the system CAs. That
        # pins the server, so the address it is reached by does not matter.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.load_verify_locations(self.cert_path)

        with open(self.token_path, encoding="utf-8") as f:
            token = f.read().strip()

        self.receive_buffer = b""
        sock = socket.create_connection(
            (self.server_host, self.server_port),
            timeout=self.SOCKET_TIMEOUT
        )

        try:
            self.socket = context.wrap_socket(
                sock,
                server_hostname=self.server_host
            )
        except ssl.SSLCertVerificationError as e:
            sock.close()
            raise FatalError(f"Server certificate rejected: {e}") from e
        except Exception:
            sock.close()
            raise

        response = self.exchange({"type": "AUTH", "token": token})

        if response.get("type") != "OK":
            raise FatalError(f"Server refused us: {response.get('message')}")

        print(
            f"[🔒] {self.worker_id} connected to "
            f"{self.server_host}:{self.server_port} "
            f"({self.socket.version()})"
        )

    def close_connection(self):
        if self.socket:
            self.socket.close()
            self.socket = None

    def exchange(self, message):
        """Send one message and read one reply on the open connection"""
        self.socket.sendall((json.dumps(message) + "\n").encode("utf-8"))

        while b"\n" not in self.receive_buffer:
            chunk = self.socket.recv(4096)

            if not chunk:
                raise ConnectionError("Server closed connection")

            self.receive_buffer += chunk

        line, self.receive_buffer = self.receive_buffer.split(b"\n", 1)
        return json.loads(line)

    def send_message(self, message):
        """Send a message, reconnecting until the server answers"""
        delay = 1

        while not self.stopped.is_set():
            with self.socket_lock:
                try:
                    if self.socket is None:
                        self.open_connection()

                    return self.exchange(message)

                except FatalError:
                    self.close_connection()
                    self.stopped.set()
                    raise

                except (OSError, ValueError) as e:
                    self.close_connection()
                    error = e

            print(f"[!] Connection problem: {error}. Retrying in {delay}s")
            self.stopped.wait(delay)
            delay = min(delay * 2, self.MAX_RETRY_DELAY)

        raise FatalError("Worker stopped")

    # ---------- Work ----------

    def send_heartbeats(self):
        while not self.stopped.wait(self.HEARTBEAT_INTERVAL):
            try:
                self.send_message({
                    "type": "HEARTBEAT",
                    "worker_id": self.worker_id
                })
            except FatalError as e:
                print(f"[💓] Heartbeat stopped: {e}")

    def execute_job(self, job):
        """Run a job and return the message that reports its outcome"""
        job_id = job["job_id"]
        print(f"[EXEC] {job_id} ({job['job_type']}: {job['parameters']})")

        report = {
            "job_id": job_id,
            "worker_id": self.worker_id
        }

        try:
            result = run_job(job["job_type"], job["parameters"])
        except JobError as e:
            error = str(e)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
        else:
            print(f"[RESULT] {job_id} = {result}")
            return {"type": "COMPLETE", "result": result, **report}

        print(f"[FAILED] {job_id}: {error}")
        return {"type": "FAIL", "error": error, **report}

    def work(self):
        """Main worker loop"""
        print(f"[*] Worker {self.worker_id} starting")
        print(f"[*] Job types: {', '.join(JOB_TYPES)}")

        threading.Thread(target=self.send_heartbeats, daemon=True).start()

        try:
            while not self.stopped.is_set():
                response = self.send_message({
                    "type": "REQUEST_JOB",
                    "worker_id": self.worker_id
                })

                if response.get("type") == "JOB":
                    reply = self.send_message(self.execute_job(response))

                    if reply.get("type") != "OK":
                        print(f"[✗] Report not accepted: {reply}")

                elif response.get("type") == "NOJOBS":
                    self.stopped.wait(2)

                else:
                    print(f"[ERROR] Unexpected response: {response}")
                    self.stopped.wait(5)

        except KeyboardInterrupt:
            print(f"\n[!] Worker {self.worker_id} shutting down...")

        except FatalError as e:
            print(f"[❌] {e}")
            return 1

        finally:
            self.stopped.set()
            self.close_connection()

        return 0


def main(worker_class=Worker, default_name="worker"):
    # Redirected output on Windows cannot encode the log symbols otherwise.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    worker = worker_class(
        sys.argv[1] if len(sys.argv) > 1 else default_name,
        os.environ.get("JOBQUEUE_SERVER", "127.0.0.1"),
        int(os.environ.get("JOBQUEUE_PORT", "9999"))
    )
    sys.exit(worker.work())


if __name__ == "__main__":
    main()
