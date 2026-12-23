"""The job types a worker can run, with limits on their inputs.

Limits stop one job from exhausting a worker's CPU or memory. Results are
also kept under 4300 digits, the most Python will convert to text by default.
"""

import math
import random
import time


MAX_DIGITS = 4300


class JobError(Exception):
    """The job cannot be run; the message is reported to the client"""


def integer(params, name, default, low, high):
    value = params.get(name, default)

    if type(value) is not int:
        raise JobError(f"{name} must be an integer")

    if not low <= value <= high:
        raise JobError(f"{name} must be between {low} and {high}")

    return value


def factorial(params):
    return math.factorial(integer(params, "n", 0, 0, 1500))


def fibonacci(params):
    a, b = 0, 1

    for _ in range(integer(params, "n", 0, 0, 20000)):
        a, b = b, a + b

    return a


def sleep(params):
    duration = params.get("duration", 2)

    # The comparison also rejects NaN.
    if type(duration) not in (int, float) or not 0 <= duration <= 3600:
        raise JobError("duration must be a number between 0 and 3600")

    time.sleep(duration)
    return f"Slept_{duration}s"


def sum_to(params):
    limit = integer(params, "limit", 100, 0, 10**7)
    return sum(range(1, limit + 1))


def prime(params):
    n = integer(params, "n", 2, -10**12, 10**12)

    if n < 2:
        return 0

    if n % 2 == 0:
        return int(n == 2)

    return int(all(n % i for i in range(3, math.isqrt(n) + 1, 2)))


def power(params):
    x = integer(params, "x", 2, -10**6, 10**6)
    y = integer(params, "y", 10, -10**5, 10**5)

    if x == 0 and y < 0:
        raise JobError("0 cannot be raised to a negative power")

    if abs(x) > 1 and abs(y) * math.log10(abs(x)) >= MAX_DIGITS:
        raise JobError("result is too large")

    return x ** y


def gcd(params):
    limit = 10**1000
    return math.gcd(
        integer(params, "a", 48, -limit, limit),
        integer(params, "b", 18, -limit, limit)
    )


def sort(params):
    size = integer(params, "size", 1000, 0, 10**6)
    generator = random.Random(size)
    return len(sorted(generator.randint(1, 10000) for _ in range(size)))


def matrix(params):
    size = integer(params, "size", 10, 0, 1000)
    return sum((i + j) * (i * j) for i in range(size) for j in range(size))


JOB_TYPES = {
    "factorial": factorial,
    "fibonacci": fibonacci,
    "sum": sum_to,
    "sleep": sleep,
    "prime": prime,
    "power": power,
    "gcd": gcd,
    "sort": sort,
    "matrix": matrix
}


def run_job(job_type, params):
    if job_type not in JOB_TYPES:
        raise JobError(f"Unknown job type: {job_type}")

    return JOB_TYPES[job_type](params)
