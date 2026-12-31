"""CPU, memory, network and storage for the edge heartbeat, read from /proc and cgroups (no psutil).

In a container the cgroup limits are what matter (a pod limited to 6 cores on an 8-core node is full at
600%), so those are reported beside the host figures. Anything that can't be read (macOS, Windows) is
left out rather than guessed.
"""

from __future__ import annotations

import os
import shutil
import time


def _read(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def cpu_times(proc: str = "/proc") -> tuple[float, float] | None:
    """(busy, total) jiffies for the whole machine from /proc/stat."""
    t = _read(f"{proc}/stat")
    if not t or not t.startswith("cpu "):
        return None
    v = [float(x) for x in t.split("\n", 1)[0].split()[1:]]
    idle = v[3] + (v[4] if len(v) > 4 else 0)   # idle + iowait
    return sum(v) - idle, sum(v)


def net_bytes(proc: str = "/proc") -> tuple[int, int] | None:
    """(rx, tx) bytes over every interface but loopback."""
    t = _read(f"{proc}/net/dev")
    if not t:
        return None
    rx = tx = 0
    for line in t.splitlines()[2:]:
        name, _, rest = line.partition(":")
        if name.strip() in ("", "lo"):
            continue
        f = rest.split()
        if len(f) >= 9:
            rx += int(f[0])
            tx += int(f[8])
    return rx, tx


def meminfo(proc: str = "/proc") -> dict:
    t = _read(f"{proc}/meminfo") or ""
    kv = {}
    for line in t.splitlines():
        k, _, v = line.partition(":")
        if v.strip():
            kv[k] = int(v.split()[0]) * 1024
    return kv


def rss_bytes(proc: str = "/proc") -> int | None:
    for line in (_read(f"{proc}/self/status") or "").splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
    return None


def cgroup_limits(root: str = "/sys/fs/cgroup") -> dict:
    """cgroup v2 CPU (cores) and memory (bytes) limits and memory in use; {} outside a limited cgroup."""
    out = {}
    cpu = (_read(f"{root}/cpu.max") or "").split()
    if len(cpu) == 2 and cpu[0] != "max":
        out["cpu_limit_cores"] = round(int(cpu[0]) / int(cpu[1]), 2)
    mem = (_read(f"{root}/memory.max") or "").strip()
    if mem and mem != "max":
        out["mem_limit"] = int(mem)
    cur = (_read(f"{root}/memory.current") or "").strip()
    if cur.isdigit():
        out["mem_current"] = int(cur)
    return out


def dir_bytes(path: str) -> int:
    n = 0
    for d, _, names in os.walk(path):
        for x in names:
            try:
                n += os.stat(os.path.join(d, x)).st_size
            except OSError:
                pass
    return n


class SysSampler:
    """Rates since the last sample (CPU %, network kbit/s) plus gauges (memory, disk, clips)."""

    def __init__(self, clips_dir: str | None = None, proc: str = "/proc", cgroup: str = "/sys/fs/cgroup",
                 clips_every: int = 10):
        self.clips_dir, self.proc, self.cgroup, self.clips_every = clips_dir, proc, cgroup, clips_every
        self._cpu, self._net, self._proc_cpu = cpu_times(proc), net_bytes(proc), self._own_cpu()
        self._t, self._n, self._clips = time.monotonic(), 0, None

    @staticmethod
    def _own_cpu() -> float:
        t = os.times()
        return t.user + t.system

    def sample(self) -> dict:
        now = time.monotonic()
        dt = max(now - self._t, 1e-6)
        out: dict = {"cores": os.cpu_count() or 1}
        own = self._own_cpu()
        out["cpu_proc_pct"] = round((own - self._proc_cpu) / dt * 100, 1)   # 100 = one core
        cpu = cpu_times(self.proc)
        if cpu and self._cpu and cpu[1] > self._cpu[1]:
            out["cpu_host_pct"] = round((cpu[0] - self._cpu[0]) / (cpu[1] - self._cpu[1]) * 100, 1)
        try:
            out["load1"] = round(os.getloadavg()[0], 2)
        except OSError:
            pass
        net = net_bytes(self.proc)
        if net and self._net:
            out["net_rx_kbps"] = round(max(0, net[0] - self._net[0]) * 8 / dt / 1000, 1)
            out["net_tx_kbps"] = round(max(0, net[1] - self._net[1]) * 8 / dt / 1000, 1)
        m = meminfo(self.proc)
        if m.get("MemTotal"):
            out["mem_host_pct"] = round((1 - m.get("MemAvailable", 0) / m["MemTotal"]) * 100, 1)
        rss = rss_bytes(self.proc)
        if rss:
            out["rss_mb"] = round(rss / 1e6, 1)
        cg = cgroup_limits(self.cgroup)
        if "cpu_limit_cores" in cg:
            out["cpu_limit_cores"] = cg["cpu_limit_cores"]
        if "mem_limit" in cg and "mem_current" in cg:
            out["mem_limit_mb"] = round(cg["mem_limit"] / 1e6)
            out["mem_cg_pct"] = round(cg["mem_current"] / cg["mem_limit"] * 100, 1)
        if self.clips_dir and os.path.isdir(self.clips_dir):
            du = shutil.disk_usage(self.clips_dir)
            out["disk_pct"] = round(du.used / du.total * 100, 1)
            if self._clips is None or self._n % self.clips_every == 0:   # walking the folder costs: not every beat
                self._clips = dir_bytes(self.clips_dir)
            out["clips_mb"] = round(self._clips / 1e6)
        self._cpu, self._net, self._proc_cpu, self._t = cpu or self._cpu, net or self._net, own, now
        self._n += 1
        return out
