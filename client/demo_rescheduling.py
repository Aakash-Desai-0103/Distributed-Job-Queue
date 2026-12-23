#!/usr/bin/env python3
# client/demo_rescheduling.py

import sys
import time

from client import JobSubmitter


class ReschedulingDemo(JobSubmitter):
    def submit_job(self, job_type, **kwargs):
        """Submit a job"""
        message = {
            "type": "SUBMIT_JOB",
            "job_type": job_type,
            "parameters": kwargs
        }

        response = self.send_message(message)

        if response.get("type") == "OK":
            return response.get("job_id")

        print(f"[ERROR] Job submission failed: {response}")
        return None

    def get_result(self, job_id, timeout=120):
        """Get result with timeout"""
        start = time.time()

        while time.time() - start < timeout:
            message = {
                "type": "GETRESULT",
                "job_id": job_id
            }

            response = self.send_message(message)

            if response.get("type") == "RESULT":
                status = response.get("status")

                if status == "completed":
                    return response.get("result")

                if status in ("not_found", "failed"):
                    return None

            time.sleep(2)

        return None

    def run_demo(self):
        """Run the re-scheduling demonstration"""
        print("\n" + "="*70)
        print("FAULT TOLERANCE DEMONSTRATION - JOB RE-SCHEDULING")
        print("="*70)
        print("\nThis demo will:")
        print("  1. Submit 10 long-running jobs (sleep jobs)")
        print("  2. Wait for workers to start processing")
        print("  3. YOU will kill a worker (Ctrl+C in worker terminal)")
        print("  4. Server will detect dead worker (30s timeout)")
        print("  5. Server will re-queue the worker's jobs")
        print("  6. Remaining workers will complete all jobs")
        print("\n" + "="*70)

        input("\nPress Enter to start demo...")

        print("\n[PHASE 1] Submitting 10 long-running jobs...")
        jobs = []

        for i in range(1, 11):
            job_id = self.submit_job('sleep', duration=20)

            if job_id:
                jobs.append(job_id)
                print(f"  ✓ Submitted {job_id} (sleep 20s)")

        print(f"\n[INFO] {len(jobs)} jobs submitted")

        print("\n[PHASE 2] Waiting for workers to pick up jobs (10 seconds)...")
        time.sleep(10)

        print("\n[PHASE 3] Jobs are now running on workers")
        print("\n" + "="*70)
        print("NOW KILL ONE WORKER:")
        print("  1. Go to one of your worker terminals")
        print("  2. Press Ctrl+C to kill the worker")
        print("  3. Come back here and continue the demo")
        print("="*70)

        input("\nPress Enter after you've killed a worker...")

        print("\n[PHASE 4] Waiting for server to detect dead worker...")
        print("  (Server checks every 5s, timeout is 30s)")
        print("  Watch server terminal for:")
        print("    - Worker DEAD message")
        print("    - Job re-queue messages")
        print("\n  Waiting 35 seconds...")

        for i in range(35, 0, -5):
            print(f"  ... {i} seconds remaining")
            time.sleep(5)

        print("\n[PHASE 5] Checking job completion...")
        print("  (Jobs may take up to 2 minutes due to re-queueing)")

        completed = 0
        failed = 0

        for job_id in jobs:
            print(f"\n  Checking {job_id}...", end=" ")

            result = self.get_result(job_id, timeout=120)

            if result is not None:
                print(f"✓ COMPLETED (result: {result})")
                completed += 1
            else:
                print("✗ FAILED or TIMEOUT")
                failed += 1

        print("\n" + "="*70)
        print("DEMONSTRATION COMPLETE!")
        print("="*70)
        print(f"\n  Total jobs: {len(jobs)}")
        print(f"  Completed: {completed}")
        print(f"  Failed: {failed}")

        if completed == len(jobs):
            print("\n  ✅ SUCCESS! All jobs completed despite worker failure!")
            print("  🎯 Fault tolerance and job re-scheduling verified!")
        else:
            print("\n  ⚠️ Some jobs didn't complete - check server logs")

        print("\n" + "="*70)
        print("\nKEY OBSERVATIONS:")
        print("  1. Server detected dead worker after 30s of no heartbeat")
        print("  2. Jobs from dead worker were re-queued automatically")
        print("  3. Remaining workers picked up re-queued jobs")
        print("  4. Jobs completed successfully despite worker failure")
        print("\nThis demonstrates:")
        print("  ✓ Heartbeat monitoring")
        print("  ✓ Dead worker detection")
        print("  ✓ Automatic job re-scheduling")
        print("  ✓ Fault tolerance")
        print("  ✓ System resilience")
        print("="*70 + "\n")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    demo = ReschedulingDemo()
    demo.connect()

    try:
        demo.run_demo()

    except KeyboardInterrupt:
        print("\n\n[!] Demo interrupted by user")

    except Exception as e:
        print(f"\n[ERROR] Demo failed: {e}")

    finally:
        demo.close()
