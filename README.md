# 🚀 Secure Distributed Job Queue System

A secure, fault-tolerant distributed job processing system built using **Python**, **TCP Sockets**, **SSL/TLS**, **SQLite**, and **JSON**. The system supports persistent job storage, priority scheduling, concurrent workers, automatic failure recovery, heartbeat monitoring, performance analytics, and scalability testing.

---

## ✨ Key Features

- 🔒 SSL/TLS encrypted communication with a pinned server certificate
- 🔑 Token authentication with separate client and worker roles
- 📦 Newline-delimited JSON messaging protocol
- 💾 SQLite-backed persistent job storage
- ⭐ Priority-based job scheduling (1–5)
- 🧵 Multi-threaded coordination server
- 👷 Distributed worker pool
- ❤️ Heartbeat-based worker monitoring
- 🔄 Automatic job re-scheduling on worker failure
- 🔁 Server restart recovery, with automatic worker reconnection
- 📺 Live web dashboard
- 📊 Performance logging & analytics
- 📈 Concurrency and scalability testing
- 🛡️ Robust malformed request handling

---

## 🏗️ System Architecture

```text
                    SUBMIT_JOB (JSON)
                           │
                           ▼
                    ┌──────────────────┐
                    │      Client      │
                    └────────┬─────────┘
                             │
                             ▼
        ┌──────────────────────────────────────┐
        │     Coordination Server (SSL/TLS)    │
        │      Multi-threaded Scheduler        │
        └────────────────┬─────────────────────┘
                         │
                         ▼
              ┌──────────────────────┐
              │ SQLite Job Database  │
              │                      │
              │ Pending              │
              │ In Progress          │
              │ Completed / Failed   │
              └──────────┬───────────┘
                         │
                  REQUEST_JOB
                         │
                         ▼
              ┌──────────────────────┐
              │     Worker Pool      │
              │                      │
              │ Worker 1             │
              │ Worker 2             │
              │ Worker N             │
              └──────────┬───────────┘
                         │
                    COMPLETE (JSON)
                         │
                         ▼
                    SQLite Update
                         │
                         ▼
                    GETRESULT
                         │
                         ▼
                       Client
```

---

## 📺 Dashboard

A web page that shows the queue live. With the server running:

```bash
python3 dashboard/dashboard.py
```

Then open <http://localhost:8080>.

- **Workers:** what each one ran in the last 3 minutes. Point at a job to see how long it took, or click it for details. When a worker dies, its job turns amber and moves to another worker.
- **Jobs:** filter by status, and open a job to see its full input, result or error.
- **Add a Job:** submits any of the supported job types.
- **Pause Updates:** freezes the page so you can read it.

The dashboard is a separate program, so stopping it does not affect the queue. It has no login, so it only accepts connections from its own machine. To view it from another one, use an SSH tunnel and open <http://localhost:8080> there:

```bash
ssh -L 8080:localhost:8080 <dashboard machine>
```

`JOBQUEUE_DASHBOARD_PORT` changes its port. Without `client.token` in `dashboard/`, it can watch but not add jobs.

If you set the project up before the dashboard existed, run `generate_cert.sh` again to create `monitor.token`, hand out the new files, and restart the server.

---

## 🧠 Distributed Systems Concepts

This project demonstrates:

- Client-Server Architecture
- Pull-Based Scheduling
- Distributed Worker Pool
- Persistent Job Queue
- Priority Scheduling
- Thread-Safe Scheduling
- Heartbeat Monitoring
- Failure Detection
- Automatic Job Recovery
- Concurrent Processing
- Secure Communication
- Performance Monitoring
- Scalability Testing
- Defensive Programming

---

## 💾 Persistent Job Storage

Unlike an in-memory queue, all jobs are stored inside a SQLite database.

Each job stores:

- Job ID
- Job Type
- Parameters (JSON)
- Priority
- Status
- Assigned Worker
- Result
- Submit Time
- Assign Time
- Completion Time
- Error (for failed jobs)
- Retry Count

The database enables:

- Server restart recovery
- Worker failure recovery
- Persistent job history
- Reliable scheduling

---

## ⭐ Priority Scheduling

The scheduler supports priorities from **1–5**.

| Priority | Description |
|----------|-------------|
| 5 | Critical |
| 4 | High |
| 3 | Normal (Default) |
| 2 | Low |
| 1 | Background |

Scheduling policy:

1. Higher priority jobs execute first.
2. Jobs with equal priority follow FIFO ordering.

---

## 🔄 Fault Tolerance Workflow

```text
Worker Failure
      │
      ▼
Heartbeat Stops
      │
      ▼
Dead Worker Detection
      │
      ▼
Identify Assigned Jobs
      │
      ▼
Re-Queue Jobs
      │
      ▼
Healthy Workers Pick Up Jobs
      │
      ▼
Successful Completion
```

The server also automatically restores unfinished jobs after a restart, and workers reconnect on their own.

- A job that cannot run (unknown type, invalid or oversized parameters) is marked `failed` with an error message.
- A job whose worker dies is retried up to 3 times, then marked `failed`.
- A job can run more than once, for example when a worker finishes it but dies before reporting. Job types should be safe to repeat.

---

## 🔒 Security

All communication between clients, workers, and the server uses TLS.

- **Server identity:** clients and workers trust only the exact `cert.pem` they were given, not public certificate authorities.
- **Authentication:** the first message on every connection must be `AUTH` with a token. `client.token` allows submitting jobs and reading results; `worker.token` allows taking and reporting jobs; `monitor.token` allows reading jobs and workers, for the dashboard.
- **Limits:** message size, connection count, login time, idle time and job parameters are all capped.
- **Network exposure:** the server listens on `127.0.0.1` unless you set `JOBQUEUE_BIND`.

`key.pem`, `cert.pem` and the `*.token` files are created per deployment and ignored by git. Never commit them. If one leaks, run `generate_cert.sh` again and hand out the new files.

Everyone holding `client.token` or `monitor.token`, and anyone using the dashboard's machine, can read every job's result; there are no per-user permissions.

---

## ⚙️ Supported Job Types

| Job Type | Description |
|----------|-------------|
| Factorial | Compute n! |
| Fibonacci | Compute nth Fibonacci number |
| Sum | Summation workload |
| Prime | Prime number verification |
| Power | Exponentiation |
| GCD | Greatest Common Divisor |
| Sort | Sorting workload |
| Matrix | Matrix computation workload |
| Sleep | Long-running task simulation |

---

## 📡 JSON Communication Protocol

### Authenticate (first message on every connection)

```json
{
  "type": "AUTH",
  "token": "<contents of client.token or worker.token>"
}
```

### Submit Job

```json
{
  "type": "SUBMIT_JOB",
  "job_type": "factorial",
  "priority": 5,
  "parameters": {
    "n": 10
  }
}
```

### Request Job

```json
{
  "type": "REQUEST_JOB",
  "worker_id": "worker_1-9f3a01bc"
}
```

### Complete Job

```json
{
  "type": "COMPLETE",
  "job_id": "job_15",
  "worker_id": "worker_1-9f3a01bc",
  "result": 3628800
}
```

### Report a Failed Job

```json
{
  "type": "FAIL",
  "job_id": "job_15",
  "worker_id": "worker_1-9f3a01bc",
  "error": "n must be an integer"
}
```

### Get Result

```json
{
  "type": "GETRESULT",
  "job_id": "job_15"
}
```

### Monitor (used by the dashboard, read only)

```json
{ "type": "STATS" }
{ "type": "LIST_JOBS", "status": "failed", "limit": 50, "offset": 0 }
{ "type": "GET_JOB", "job_id": "job_15" }
```

### Heartbeat

```json
{
  "type": "HEARTBEAT",
  "worker_id": "worker_1-9f3a01bc"
}
```

---

## 📊 Performance Metrics

The server automatically records:

- Queue Wait Time
- Execution Time
- End-to-End Response Time
- Worker Utilization
- Throughput
- Job Distribution
- Completion Statistics

Performance data is exported to CSV and visualized using Matplotlib.

---

## 🧪 Testing Suite

### Automated Tests

```bash
python3 tests/test_security.py
```

Starts its own temporary servers, so nothing else needs to be running. Covers authentication, roles, limits, crash recovery, reconnection, retries and database migration. The tests below need a running server and workers.

```bash
python3 tests/test_dashboard.py
```

Covers the dashboard in the same way: read-only access, live updates, exact results, and refusing requests from other websites.

---

### Client Integration Test

```bash
cd client
python3 client.py
```

Runs all supported job types through the complete system.

---

### Performance Benchmark

```bash
python3 tests/performance_test.py
```

Measures throughput under different workloads.

---

### Performance Analysis

```bash
python3 tests/analyze_performance.py
```

Generates graphs and performance statistics.

---

### Concurrent Submission Test

```bash
python3 tests/test_concurrency.py
```

Verifies thread-safe concurrent job submissions.

---

### Scalability Test

```bash
python3 tests/test_scalability.py
```

Stress-tests concurrent SSL/TLS connections.

---

### Priority Scheduling Test

```bash
python3 tests/test_priority.py
```

Verifies:

- Priority ordering
- FIFO within equal priorities
- Scheduler correctness

---

### Error Handling Test

```bash
python3 tests/test_malformed.py
```

Validates robustness against malformed requests.

---

### Fault Tolerance Demo

```bash
python3 client/demo_rescheduling.py
```

Demonstrates automatic worker failure detection and job recovery.

---

## 🚀 Getting Started

### Generate Certificates and Tokens

```bash
bash server/generate_cert.sh
```

This is required once before the first start. On Windows, run it in Git Bash. If `python3` is not found on Windows, use `python` in the commands below.

---

### Start Server

```bash
python3 server/server.py
```

---

### Start Worker(s)

```bash
python3 worker/worker.py worker_1
```

Start multiple workers by opening multiple terminals. Each process adds a random suffix to its name, so names may repeat.

---

### Start Dashboard (optional)

```bash
python3 dashboard/dashboard.py
```

---

### Run Across Several Machines

1. On the server, allow outside connections: `JOBQUEUE_BIND=0.0.0.0 python3 server/server.py`
2. Copy `cert.pem` and `worker.token` into `worker/` on worker machines, and `cert.pem` and `client.token` into `client/` on client machines, over a secure channel such as `scp`.
3. Point them at the server: `JOBQUEUE_SERVER=<server address> python3 worker/worker.py`

`JOBQUEUE_PORT` changes the queue's port (default 9999) for every program. In PowerShell, set variables first: `$env:JOBQUEUE_BIND = "0.0.0.0"`.

---

### Start Client

```bash
cd client
python3 client.py
```

---

## 🛠️ Technologies Used

- Python 3
- SQLite
- TCP Sockets
- SSL/TLS
- JSON
- HTML, CSS and JavaScript (no framework or build step)
- Threading
- OpenSSL
- Pandas
- Matplotlib

---

## 📈 Future Improvements

- ⚖️ Dynamic Load Balancing
- 🌍 Distributed Coordinator Replication
- 🐳 Docker Containerization
- ☸️ Kubernetes Deployment
- 🔌 REST API Gateway

---

## 🎯 Project Highlights

- Secure distributed job processing
- Persistent SQLite-backed scheduling
- Priority-aware execution
- Automatic worker failure recovery
- Server restart recovery
- Concurrent multi-worker architecture
- Thread-safe job assignment
- Performance analytics and visualization
- Scalability validated with **1000 concurrent SSL/TLS connections**
- Comprehensive automated testing

---

## 👥 Team

- **Aakash Desai**
- **Aarush Muralidhara**
- **Abhay DB**
