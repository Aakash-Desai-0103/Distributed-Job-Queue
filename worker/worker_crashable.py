#!/usr/bin/env python3
# worker/worker_crashable.py - Worker that crashes for testing

import os

from worker import Worker, main


CRASH_AFTER_JOBS = 2


class CrashableWorker(Worker):
    jobs_run = 0

    def execute_job(self, job):
        report = super().execute_job(job)
        self.jobs_run += 1

        if self.jobs_run >= CRASH_AFTER_JOBS:
            print(
                f"[💥] SIMULATED CRASH before reporting {job['job_id']}. "
                "The server should re-queue it.",
                flush=True
            )
            os._exit(1)

        return report


if __name__ == "__main__":
    main(CrashableWorker, "worker_crashable")
