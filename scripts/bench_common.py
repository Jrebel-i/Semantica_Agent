"""One warm-up, per-operation milliseconds and deterministic output checks."""

import json
from hashlib import sha256
from statistics import median
from time import perf_counter


def measure(name, action, *, samples=5, batch=1, prepare=None, result=None):
    """Exclude setup and result projection from timing. Return the final projected value."""
    if samples < 1 or batch < 1:
        raise ValueError("samples and batch must be positive")
    timings, checksums = [], set()
    for iteration in range(samples + 1):
        if prepare is not None:
            prepare()
        count = batch if iteration else 1
        start = perf_counter()
        for _ in range(count):
            value = action()
        elapsed = (perf_counter() - start) * 1000 / count
        timings.append(round(elapsed, 6))
        if result is not None:
            value = result(value)
        # Some transactions check varying IDs or versions internally and return
        # None. A hash of null would give no evidence of result equivalence.
        if value is None:
            checksums.add(None)
        else:
            raw = value if isinstance(value, bytes) else json.dumps(value, sort_keys=True).encode()
            checksums.add(sha256(raw).hexdigest())
    if len(checksums) != 1:
        raise AssertionError(f"Inconsistent output for {name}")
    warmup = timings.pop(0)
    row = dict(action=name, batch=batch, warmup_ms=warmup, median_ms=median(timings), ms=timings)
    digest = checksums.pop()
    if digest is not None:
        row["digest"] = digest
    print(json.dumps(row), flush=True)
    return value
