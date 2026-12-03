"""Pure-stdlib long-run soak test runner and leak/stall slope analyzer."""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from collections import deque
from pathlib import Path


def linear_slope(xs: list[float], ys: list[float]) -> float:
    """Compute ordinary-least-squares linear slope of ``ys`` over ``xs``."""
    if len(xs) != len(ys):
        raise ValueError(f"xs and ys length mismatch: {len(xs)} != {len(ys)}")
    if len(xs) < 2:
        return 0.0
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom == 0.0:
        return 0.0
    numer = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    return numer / denom


def analyze_soak_samples(
    samples: list[dict],
    *,
    warmup_frac: float = 0.2,
    max_rss_slope_mb_per_min: float = 1.0,
    max_fd_growth: int = 0,
    max_fps_drop_pct: float = 10.0,
) -> dict:
    """Analyze soak-test samples after discarding initial warmup samples."""
    if not samples:
        return {
            "ok": False,
            "reasons": ["no soak samples collected"],
            "sample_count": 0,
            "post_warmup_count": 0,
            "rss_slope_mb_per_min": 0.0,
            "start_rss_mb": 0.0,
            "end_rss_mb": 0.0,
            "peak_rss_mb": 0.0,
            "fd_growth": 0,
            "start_fd": 0,
            "end_fd": 0,
            "max_fd": 0,
            "peak_swap_mb": 0.0,
            "fps_drop_pct": 0.0,
            "samples": [],
        }

    n = len(samples)
    frac = max(0.0, min(1.0, float(warmup_frac)))
    drop = min(int(n * frac), n - 2) if n >= 2 else 0
    post = samples[drop:]

    times_min = [float(s.get("elapsed_s", 0.0)) / 60.0 for s in post]
    rss_vals = [float(s.get("rss_mb", 0.0)) for s in post]
    rss_slope = round(linear_slope(times_min, rss_vals), 4)

    fd_vals = [int(s["fd_count"]) for s in post if s.get("fd_count") is not None]
    start_fd = fd_vals[0] if fd_vals else 0
    end_fd = fd_vals[-1] if fd_vals else 0
    max_fd = max(fd_vals, default=0)
    fd_growth = end_fd - start_fd

    peak_swap = max((float(s.get("swap_mb") or 0.0) for s in post), default=0.0)

    fps_vals = [float(s["fps"]) for s in post if s.get("fps") is not None]
    if len(fps_vals) >= 2:
        mid = len(fps_vals) // 2
        first_half = sum(fps_vals[:mid]) / mid
        second_half = sum(fps_vals[mid:]) / (len(fps_vals) - mid)
        if first_half > 0.0:
            fps_drop_pct = max(
                0.0, round((first_half - second_half) / first_half * 100.0, 2)
            )
        else:
            fps_drop_pct = 0.0
    else:
        fps_drop_pct = 0.0

    reasons: list[str] = []
    if rss_slope > max_rss_slope_mb_per_min:
        reasons.append(
            f"RSS slope {rss_slope:.3f} MB/min exceeds max {max_rss_slope_mb_per_min:.3f} MB/min"
        )
    if fd_growth > max_fd_growth:
        reasons.append(
            f"FD growth {fd_growth} ({start_fd} -> {end_fd}) exceeds max {max_fd_growth}"
        )
    if fps_drop_pct > max_fps_drop_pct:
        reasons.append(
            f"FPS drop {fps_drop_pct:.2f}% exceeds max {max_fps_drop_pct:.2f}%"
        )

    return {
        "ok": len(reasons) == 0,
        "reasons": reasons,
        "sample_count": n,
        "post_warmup_count": len(post),
        "rss_slope_mb_per_min": rss_slope,
        "start_rss_mb": round(rss_vals[0], 3),
        "end_rss_mb": round(rss_vals[-1], 3),
        "peak_rss_mb": round(max(rss_vals), 3),
        "fd_growth": fd_growth,
        "start_fd": start_fd,
        "end_fd": end_fd,
        "max_fd": max_fd,
        "peak_swap_mb": round(peak_swap, 3),
        "fps_drop_pct": fps_drop_pct,
        "samples": list(samples),
    }


def _read_proc_metrics(pid: int) -> tuple[float, float, int] | None:
    """Return ``(rss_mb, swap_mb, fd_count)`` from ``/proc/<pid>``, or None."""
    status_path = Path(f"/proc/{pid}/status")
    fd_path = Path(f"/proc/{pid}/fd")
    try:
        status_text = status_path.read_text(encoding="utf-8", errors="replace")
        fd_count = len(os.listdir(fd_path))
    except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
        return None

    rss_kb = 0.0
    swap_kb = 0.0
    for line in status_text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2:
                rss_kb = float(parts[1])
        elif line.startswith("VmSwap:"):
            parts = line.split()
            if len(parts) >= 2:
                swap_kb = float(parts[1])
    return round(rss_kb / 1024.0, 3), round(swap_kb / 1024.0, 3), fd_count


def _stop_process(proc: subprocess.Popen[str]) -> int:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)
    return proc.returncode if proc.returncode is not None else -1


def run_local_soak(
    cmd: list[str],
    *,
    duration_s: float = 15.0,
    interval_s: float = 1.0,
    stall_timeout_s: float = 8.0,
    fps_regex: str = r"fps[=:\s]+([0-9]+(?:\.[0-9]+)?)",
    max_rss_slope: float = 1.0,
    max_fd_growth: int = 0,
    max_fps_drop: float = 10.0,
    warmup_frac: float = 0.2,
    cwd: str | Path | None = None,
) -> dict:
    """Run ``cmd`` locally for ``duration_s``, sampling RSS/FDs/FPS via ``/proc``."""
    fps_pattern = re.compile(fps_regex, re.IGNORECASE)
    start_time = time.monotonic()
    state_lock = threading.Lock()
    state: dict = {
        "last_output_at": start_time,
        "latest_fps": None,
        "output_tail": deque(maxlen=50),
    }

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        cwd=str(cwd) if cwd is not None else None,
    )

    def reader_loop() -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                now = time.monotonic()
                stripped = line.rstrip("\r\n")
                m_fps = fps_pattern.search(stripped)
                with state_lock:
                    state["last_output_at"] = now
                    state["output_tail"].append(stripped)
                    if m_fps:
                        state["latest_fps"] = float(m_fps.group(1))
        except ValueError:
            pass

    reader = threading.Thread(target=reader_loop, daemon=True)
    reader.start()

    samples: list[dict] = []
    stalled = False
    premature_exit = False
    exit_code: int | None = None
    extra_reasons: list[str] = []

    sample_interval = max(0.05, float(interval_s))
    next_sample_at = start_time
    tick_sleep = min(0.05, sample_interval / 2.0, max(0.01, stall_timeout_s / 4.0))

    try:
        while True:
            now = time.monotonic()
            elapsed = now - start_time

            if now >= next_sample_at:
                metrics = _read_proc_metrics(proc.pid)
                if metrics is not None:
                    rss_mb, swap_mb, fd_count = metrics
                    with state_lock:
                        latest_fps = state["latest_fps"]
                    samples.append(
                        {
                            "elapsed_s": round(elapsed, 3),
                            "rss_mb": rss_mb,
                            "swap_mb": swap_mb,
                            "fd_count": fd_count,
                            "fps": latest_fps,
                        }
                    )
                next_sample_at = now + sample_interval

            polled = proc.poll()
            if polled is not None:
                exit_code = polled
                if polled != 0:
                    premature_exit = True
                    extra_reasons.append(
                        f"process exited prematurely with code {polled}"
                    )
                break

            with state_lock:
                since_output = now - state["last_output_at"]
            if stall_timeout_s > 0 and since_output > stall_timeout_s:
                stalled = True
                extra_reasons.append(
                    f"output stalled for {since_output:.2f}s (timeout {stall_timeout_s:.2f}s)"
                )
                break

            if elapsed >= duration_s:
                break

            time.sleep(tick_sleep)
    finally:
        final_code = _stop_process(proc)
        if exit_code is None:
            exit_code = final_code
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
        reader.join(timeout=1.0)

    analysis = analyze_soak_samples(
        samples,
        warmup_frac=warmup_frac,
        max_rss_slope_mb_per_min=max_rss_slope,
        max_fd_growth=max_fd_growth,
        max_fps_drop_pct=max_fps_drop,
    )
    reasons = [*extra_reasons, *analysis["reasons"]]
    ok = analysis["ok"] and not stalled and not premature_exit

    with state_lock:
        tail = list(state["output_tail"])

    return {
        **analysis,
        "ok": ok,
        "reasons": reasons,
        "stalled": stalled,
        "premature_exit": premature_exit,
        "exit_code": exit_code,
        "cmd": list(cmd),
        "duration_s": duration_s,
        "output_tail": tail,
    }


__all__ = [
    "analyze_soak_samples",
    "linear_slope",
    "run_local_soak",
]
