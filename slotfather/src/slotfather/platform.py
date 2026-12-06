"""macOS and Linux host inspection: process identity comparison, memory pressure, swap, PSI, load, and cgroup limits."""
from __future__ import annotations

import contextlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, NamedTuple, cast

from . import config as _config


def physical_cores() -> int | None:
    """Logical host CPU count, without execution-budget environment overrides."""
    return os.cpu_count()


def physical_memory_gib() -> float | None:
    """Physical host memory, not cgroup capacity; None when unavailable (the lifetime policy applies its fallback)."""
    with contextlib.suppress(ValueError, OSError, AttributeError):
        value = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / (1 << 30)
        return value if math.isfinite(value) and value >= 0 else None
    return None


def physical_load15() -> float:
    """Unrounded host load15, without execution-budget environment overrides."""
    value = os.getloadavg()[2]
    if not math.isfinite(value) or value < 0:
        raise OSError("load15 unavailable")
    return value


def memory_gib(group: str | None = None) -> float | None:
    """The memory the queue's leases share, in GiB (SLOTFATHER_MEMORY_GIB replaces it), or None where unknown: on
    Linux the limit of `group` (else of the queue's cgroup, memory_cgroup(); "" for none) where it has one, else the
    machine's."""
    value = _config.setting("MEMORY_GIB") or ""
    with contextlib.suppress(ValueError):
        if float(value) > 0:
            return float(value)
    if linux():
        # A cgroup's limit alone where there is one: MemTotal moves with a VM's balloon, and stays in the guard.
        limit = cgroup_limit(memory_cgroup() if group is None else group)
        if limit is not None:
            return limit / (1 << 30)
        found = meminfo().get("MemTotal")
        return found / (1 << 20) if found else None
    if macos():
        found = sysctl("hw.memsize")
        return int(found) / (1 << 30) if found and found.isdigit() else None
    with contextlib.suppress(ValueError, OSError, AttributeError):
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / (1 << 30)
    return None


def loads() -> tuple[float, float, float]:
    """The 1, 5 and 15-minute load averages."""
    value = (_config.setting("LOADAVG") or "").split()
    with contextlib.suppress(ValueError):
        if len(value) == 1:
            one = float(value[0])
            return (one, one, one)
        if len(value) == 3:
            return (float(value[0]), float(value[1]), float(value[2]))
    return os.getloadavg()


def load_averages() -> tuple[float, float, float] | None:
    """loads(), or None where the host gives none (os.getloadavg() raises OSError): no load, no load gate."""
    with contextlib.suppress(OSError):
        return loads()
    return None


def c_locale() -> dict[str, str]:
    """This process's environment in the C locale, for a command whose output is parsed."""
    return {**os.environ, "LC_ALL": "C"}


def alive(entry: dict[str, Any], table: dict[int, tuple[int, str]]) -> bool:
    """Whether the holder an entry names is the live process `table` shows at its pid (same_holder())."""
    pid = entry.get("pid")
    process = table.get(pid) if isinstance(pid, int) else None
    return process is not None and same_holder(entry.get("start"), entry.get("started"), cast(int, pid), process[1])


def start_epoch(pid: int) -> int | None:
    """The second a live process started, as epoch seconds, independent of locale and time zone; None where it
    cannot be read (another user's process on macOS, a /proc without the fields, other systems). macOS: libproc's
    start time; Linux: /proc/PID/stat's starttime after /proc/stat's btime."""
    if linux():
        from fathers_common.proc import proc_start_epoch
        return proc_start_epoch(pid, str(proc_path()))
    if macos():
        from . import macos_process
        return macos_process.start_seconds(pid)
    return None


EPOCH_SLACK = 1  # seconds: Linux derives btime from the uptime and may round it either way between two reads
# (fathers_common.proc.EPOCH_SLACK; repeated so that importing this module stays free of the shared reader)


def same_holder(start: object, started: object, pid: int, observed: str) -> bool:
    """The one comparison of a holder's identity (fathers#122): whether the process with `start` (lstart as its
    writer's ps printed it) and `started` (epoch seconds, written by current clients) is the one live at `pid`, whose
    lstart `observed` is as this client's ps (or native table) prints it.
    - Where the writer gave `started` and this client can read the pid's start: those two decide, within
      EPOCH_SLACK, whatever locale or time zone either client runs in.
    - Else `start`: "" matches any; the same text (spaces aside) matches; else same_start() compares the dates."""
    if type(started) is int:
        epoch = start_epoch(pid)
        if epoch is not None:
            return abs(started - epoch) <= EPOCH_SLACK
    if not isinstance(start, str):
        return False
    written, shown = " ".join(start.split()), " ".join(observed.split())
    if not written or written == shown:
        return True
    return same_start(written, shown, start_epoch(pid))


CLOCK = re.compile(r"(?<!\d)(\d{1,2}):(\d{2}):(\d{2})(?!\d)")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def c_start(text: str) -> tuple[int, int, int, tuple[int, int, int]] | None:
    """A `ps -o lstart` time in the C locale ("Fri Nov 13 15:50:34 2026") as (year, month, day, clock), else None."""
    words = text.split()
    clock = CLOCK.fullmatch(words[3]) if len(words) == 5 else None
    if clock is None or words[1] not in MONTHS or not words[2].isdigit() or not words[4].isdigit():
        return None
    return int(words[4]), MONTHS.index(words[1]) + 1, int(words[2]), (int(clock[1]), int(clock[2]), int(clock[3]))


def same_start(written: str, observed: str, epoch: int | None = None) -> bool:
    """Whether lstart text written in some locale ("пятница, 13 ноября 2026 г. 15:50:34", "Fr. 13 Nov. 15:50:34
    2026", "金 11/13 15:50:34 2026") names the moment a process started: the one in local time of `epoch` where
    given, else `observed` read as C-locale lstart. Compared: the clock time (exactly one, to the second); the year
    and the day, each as a whole number; every other number must be the month; a C-locale month ("Nov") must be the
    month. Not compared: a month written in another locale's words ("ноября", "Okt.", "nov.") or the weekday,
    and in an all-number date ("11/13") which number is the day and which the month, so a pid recycled
    at the same second of the same day and year in another month (or with day and month swapped) can match; the
    time zone the writer's ps ran in must be this client's."""
    if epoch is not None:
        local = time.localtime(epoch)
        year, month, day = local.tm_year, local.tm_mon, local.tm_mday
        clock = (local.tm_hour, local.tm_min, local.tm_sec)
    else:
        moment = c_start(observed)
        if moment is None:
            return False
        year, month, day, clock = moment
    if [tuple(int(part) for part in found) for found in CLOCK.findall(written)] != [clock]:
        return False
    words = [word for word in re.split(r"[\s,./]+", CLOCK.sub(" ", written)) if word]
    numbers: list[int] = []
    for word in words:
        if re.search(r"\d", word):
            if not re.fullmatch(r"[0-9]+", word):
                return False  # a number run into letters ("2026x") is no date this matches
            numbers.append(int(word))
        elif word in MONTHS and MONTHS.index(word) + 1 != month:  # C, en_US, en_GB: "Nov"
            return False
    for known in (year, day):
        if known not in numbers:
            return False
        numbers.remove(known)
    return all(number == month for number in numbers)


def verified_holder(start: object, started: object, pid: int, observed: str) -> bool | None:
    """Compare a recorded process identity, leaving unavailable or invalid evidence unknown."""
    epoch = start_epoch(pid)
    if type(started) is int and epoch is not None:
        return abs(started - epoch) <= EPOCH_SLACK
    if not isinstance(start, str):
        return None
    written, shown = c_start(start), c_start(observed)
    if written is not None and shown is not None:
        return written == shown
    return True if same_start(start, observed, epoch) else None


def macos_pressure_active(level: float | None) -> bool:
    """Whether macOS's live memory-pressure level replaces the vm.swapusage free-swap floor: vm.swapusage reports the
    currently allocated swap file, not macOS's expandable swap ceiling."""
    return not _config.setting("MEMORY_FILE") and macos() and level is not None and level >= 1


def memory_short() -> str | None:
    """Why new leases should wait for memory, or None: memory_level()'s reason, at warning or above."""
    return memory_level()[1]


def _parse_memory_file(seam: str) -> tuple[float, float, int | None, float | None, float | None] | None:
    """Parse SLOTFATHER_MEMORY_FILE: `<free_swap_mb> <pressure_level> [free_pct] [swap_used_mb] [total_ram_mb]`."""
    try:
        tokens = Path(seam).read_text().split()
        if len(tokens) < 2:
            return None
        free = float(tokens[0])
        level = float(tokens[1])
        free_pct = int(float(tokens[2])) if len(tokens) >= 3 else None
        swap_used = float(tokens[3]) if len(tokens) >= 4 else None
        total_ram = float(tokens[4]) if len(tokens) >= 5 else None
        return free, level, free_pct, swap_used, total_ram
    except (OSError, ValueError):
        return None


def read_memory_hold(directory: Path | None = None, *, now: float | None = None) -> dict[str, Any] | None:
    """Read the persisted memory-pressure hysteresis latch (`memory_hold.json`), or None if absent/invalid/stale."""
    path = (directory or _config.state_dir()) / "memory_hold.json"
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    data = cast(dict[str, Any], raw)
    level = data.get("level")
    updated_at = data.get("updated_at")
    if (
        level not in ("short", "warning")
        or not isinstance(updated_at, (int, float))
        or isinstance(updated_at, bool)
        or not math.isfinite(updated_at)
    ):
        return None
    current = time.time() if now is None else now
    age = current - float(updated_at)
    if age > _config.MEMORY_HOLD_STALE_SECONDS or age < -60.0:
        return None
    reason = data.get("reason")
    return {"level": level, "reason": reason if isinstance(reason, str) else None, "updated_at": float(updated_at)}


def classify_macos_memory(
    *,
    level: float | None,
    free_pct: int | None = None,
    swap_free: float | None = None,
    swap_used: float | None = None,
    total_ram_mb: float | None = None,
    from_seam: bool = False,
    latched_level: str | None = None,
) -> tuple[str, str | None]:
    """Classify macOS (or memory-file seam) memory pressure with hysteresis deadbands (fathers#277)."""
    warn_free_pct = _config.number_setting("MIN_FREE_MEM_PCT", _config.MIN_FREE_MEM_PCT)
    short_free_pct = _config.number_setting("SHORT_FREE_MEM_PCT", _config.SHORT_FREE_MEM_PCT)
    clear_free_pct = warn_free_pct + _config.FREE_MEM_HYSTERESIS_PCT
    stepdown_free_pct = short_free_pct + _config.FREE_MEM_HYSTERESIS_PCT
    warn_swap_pct = _config.number_setting("WARN_SWAP_USED_PCT", _config.WARN_SWAP_USED_PCT)
    short_swap_pct = _config.number_setting("SHORT_SWAP_USED_PCT", _config.SHORT_SWAP_USED_PCT)
    clear_swap_pct = max(0.0, warn_swap_pct - _config.SWAP_HYSTERESIS_PCT)
    stepdown_swap_pct = max(0.0, short_swap_pct - _config.SWAP_HYSTERESIS_PCT)
    swap_used_pct = (
        (swap_used / total_ram_mb * 100.0)
        if (swap_used is not None and total_ram_mb is not None and total_ram_mb > 0)
        else None
    )

    raw_kind = "normal"
    raw_reason: str | None = None
    if level is not None and level >= _config.CRITICAL_PRESSURE_LEVEL:
        raw_kind, raw_reason = "short", f"memory pressure level {level:.0f} (critical)"
    elif free_pct is not None and free_pct < short_free_pct:
        raw_kind, raw_reason = "short", f"free memory {free_pct}% is below {short_free_pct:g}% floor"
    elif swap_used_pct is not None and swap_used_pct >= short_swap_pct and swap_used is not None and total_ram_mb:
        limit_gb = total_ram_mb * short_swap_pct / 100.0 / 1024.0
        raw_kind = "short"
        raw_reason = (
            f"swap used {swap_used / 1024.0:.1f} GB is at or above {limit_gb:.1f} GB "
            f"({short_swap_pct:g}% of {total_ram_mb / 1024.0:.1f} GB RAM)"
        )
    elif (
        level is not None
        and level > _config.MAX_PRESSURE_LEVEL
        and swap_used_pct is not None
        and swap_used_pct >= warn_swap_pct
        and swap_used is not None
        and total_ram_mb
    ):
        raw_kind = "short"
        raw_reason = (
            f"memory pressure level {level:.0f} with swap used {swap_used / 1024.0:.1f} GB "
            f"({swap_used_pct:.0f}% of {total_ram_mb / 1024.0:.1f} GB RAM)"
        )
    elif from_seam or not macos_pressure_active(level):
        floor = _config.number_setting("MIN_FREE_SWAP_MB", _config.MIN_FREE_SWAP_MB)
        if swap_free is not None and swap_free < floor:
            raw_kind, raw_reason = "short", f"free swap {swap_free:.0f} MB is under {floor:.0f} MB"

    if raw_kind == "normal":
        if level is not None and level > _config.MAX_PRESSURE_LEVEL:
            raw_kind, raw_reason = "warning", f"memory pressure level {level:.0f} (warning)"
        elif free_pct is not None and free_pct < warn_free_pct:
            raw_kind, raw_reason = "warning", f"free memory {free_pct}% is below {warn_free_pct:g}% warning threshold"
        elif swap_used_pct is not None and swap_used_pct >= warn_swap_pct and swap_used is not None and total_ram_mb:
            limit_gb = total_ram_mb * warn_swap_pct / 100.0 / 1024.0
            raw_kind = "warning"
            raw_reason = (
                f"swap used {swap_used / 1024.0:.1f} GB is at or above {limit_gb:.1f} GB "
                f"({warn_swap_pct:g}% of {total_ram_mb / 1024.0:.1f} GB RAM)"
            )

    if raw_kind == "short":
        return raw_kind, raw_reason

    if latched_level == "short":
        if free_pct is not None and free_pct < stepdown_free_pct:
            return "short", (
                f"memory pressure holding (short) until free memory >= {stepdown_free_pct:g}% (currently {free_pct}%)"
            )
        if swap_used_pct is not None and swap_used_pct >= stepdown_swap_pct:
            return "short", (
                f"memory pressure holding (short) until swap used < {stepdown_swap_pct:g}% of RAM "
                f"(currently {swap_used_pct:.0f}%)"
            )
        if (
            level is not None
            and level > _config.MAX_PRESSURE_LEVEL
            and swap_used_pct is not None
            and swap_used_pct >= clear_swap_pct
        ):
            return "short", (
                f"memory pressure holding (short) at level {level:.0f} until swap used < {clear_swap_pct:g}% of RAM "
                f"(currently {swap_used_pct:.0f}%)"
            )

    if raw_kind == "warning":
        return raw_kind, raw_reason

    if latched_level in ("short", "warning"):
        if free_pct is not None and free_pct < clear_free_pct:
            return "warning", (
                f"memory pressure holding until free memory >= {clear_free_pct:g}% (currently {free_pct}%)"
            )
        if swap_used_pct is not None and swap_used_pct >= clear_swap_pct:
            return "warning", (
                f"memory pressure holding until swap used < {clear_swap_pct:g}% of RAM "
                f"(currently {swap_used_pct:.0f}%)"
            )

    return "normal", None


def memory_level(*, directory: Path | None = None, now: float | None = None) -> tuple[str, str | None]:
    """How tight memory is for new leases: ("normal", None), ("warning", why) or ("short", why). macOS: the kernel's
    memory-pressure level, free-memory percentage (`kern.memorystatus_level`), and swap usage relative to physical RAM
    with hysteresis deadbands (and free-swap fallback when pressure is unavailable); Linux: linux_level()."""
    seam = _config.setting("MEMORY_FILE")
    if seam:
        parsed = _parse_memory_file(seam)
        if parsed is None:
            return "normal", None
        free, level, free_pct, swap_used, total_ram = parsed
        latched = read_memory_hold(directory, now=now)
        return classify_macos_memory(
            level=level,
            free_pct=free_pct,
            swap_free=free,
            swap_used=swap_used,
            total_ram_mb=total_ram,
            from_seam=True,
            latched_level=latched["level"] if latched is not None else None,
        )
    if linux():
        return linux_level(linux_memory())
    usage = swap_usage_detail()
    swap_free = usage[2] if usage and usage[0] > 0 else None
    swap_used = usage[1] if usage and usage[0] > 0 else None
    level = pressure_level()
    free_pct = macos_free_memory_pct()
    total_ram = total_memory_mb()
    latched = read_memory_hold(directory, now=now)
    return classify_macos_memory(
        level=level,
        free_pct=free_pct,
        swap_free=swap_free,
        swap_used=swap_used,
        total_ram_mb=total_ram,
        from_seam=False,
        latched_level=latched["level"] if latched is not None else None,
    )


def linux() -> bool:
    """Whether memory and processes are read from /proc: on Linux, or wherever SLOTFATHER_PROC names a /proc."""
    return sys.platform.startswith("linux") or bool(_config.setting("PROC"))


def macos() -> bool:
    """Whether host inspection targets macOS native adapters (False when SLOTFATHER_PROC overrides to /proc)."""
    return sys.platform == "darwin" and not linux()


def ru_maxrss_kb(ru_maxrss: int) -> int:
    """Convert rusage.ru_maxrss to KiB (macOS reports bytes; Linux reports KiB)."""
    return ru_maxrss // 1024 if sys.platform == "darwin" else ru_maxrss


def proc_path(*parts: str) -> Path:
    return Path(_config.setting("PROC") or "/proc", *parts)


def is_systemd_user(pid: int) -> bool | None:
    """Whether `pid` is a Linux `systemd --user` manager (which acts as a subreaper for detached children);
    None when `/proc/PID/comm` cannot be read."""
    if not linux():
        return False
    try:
        return proc_path(str(pid), "comm").read_text(errors="replace").strip() == "systemd"
    except OSError:
        return None


def proc_swap_kb(pid: int) -> int | None:
    """Linux VmSwap of `pid` in KiB from /proc/PID/status, or None where unavailable."""
    with contextlib.suppress(OSError, ValueError):
        for line in proc_path(str(pid), "status").read_text().splitlines():
            if line.startswith("VmSwap:"):
                return int(line.split()[1])
    return None


def service_of(cgroup_lines: list[str]) -> tuple[bool, str] | None:
    """(in a user's manager, unit) of a process's cgroup v2 path when it is a .service, else None."""
    path = next((line.split(":", 2)[2].strip() for line in cgroup_lines if line.startswith("0::")), "")
    unit = path.rstrip("/").rsplit("/", 1)[-1]
    if not unit.endswith(".service"):
        return None
    return ("/user@" in path, unit)


def main_pid(user: bool, unit: str, run: Any = subprocess.run, timeout: float = 10) -> int:
    """The unit's MainPID from its manager (`systemctl --user` for a user's), or -1 when it cannot be asked."""
    try:
        result = run(["systemctl", *(["--user"] if user else []), "show", "--property", "MainPID", "--value", unit],
                     capture_output=True, text=True, timeout=timeout)
        if result.returncode == 0:
            return int(result.stdout.strip() or 0)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return -1


def meminfo(text: str | None = None) -> dict[str, int]:
    """/proc/meminfo as name -> kB (counts without a unit as they are); {} where it cannot be read."""
    if text is None:
        try:
            text = proc_path("meminfo").read_text()
        except OSError:
            return {}
    found: dict[str, int] = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        value = rest.split()
        if value and value[0].isdigit():
            found[name.strip()] = int(value[0])
    return found


def psi(text: str | None = None) -> dict[str, float] | None:
    """avg10 of /proc/pressure/memory's "some" and "full" lines, in percent: {"some": x, "full": y}; None where the
    kernel does not expose PSI (built without it, booted with psi=0, or a container that hides it)."""
    if text is None:
        try:
            text = proc_path("pressure", "memory").read_text()
        except OSError:
            return None
    found: dict[str, float] = {}
    for line in text.splitlines():
        kind, *fields = line.split()
        for field in fields:
            name, _, value = field.partition("=")
            if name == "avg10" and kind in ("some", "full"):
                with contextlib.suppress(ValueError):
                    found[kind] = float(value)
    return found or None


def cgroup_path(group: str) -> Path:
    """A cgroup v2 path ("/ci.slice/ci-runners.slice") in the mounted hierarchy (SLOTFATHER_CGROUP_ROOT replaces
    /sys/fs/cgroup, a test seam)."""
    return Path(_config.setting("CGROUP_ROOT") or "/sys/fs/cgroup", group.strip("/"))


def cgroup_value(group: str | None, name: str) -> int | None:
    """A cgroup's memory.max or memory.current in bytes; None for no group, "max" (no limit) or a file not there."""
    if not group:
        return None
    try:
        value = (cgroup_path(group) / name).read_text().strip()
    except OSError:
        return None
    return int(value) if value.isdigit() else None


def cgroup_limit(group: str | None) -> int | None:
    """A cgroup's effective memory limit in bytes: the smallest memory.max on its path from the root; None for none."""
    if not group:
        return None
    parts = [p for p in group.strip("/").split("/") if p]
    limits = [cgroup_value("/" + "/".join(parts[:n]), "memory.max") for n in range(len(parts) + 1)]
    return min((v for v in limits if v is not None), default=None)


def own_cgroup() -> str | None:
    """This process's cgroup v2 path, from /proc/self/cgroup's "0::" line; None on cgroup v1 or off Linux."""
    with contextlib.suppress(OSError):
        for line in proc_path("self", "cgroup").read_text().splitlines():
            if line.startswith("0::"):
                return line[3:].strip() or "/"
    return None


def limited_cgroup(group: str | None = None) -> str | None:
    """The outermost cgroup at or above `group` (default this process's) with a memory limit: on a CI VM whose
    runner services each have a MemoryMax inside a slice with a MemoryMax of its own, the slice all of them share."""
    group = own_cgroup() if group is None else group
    if not group:
        return None
    parts, found = [p for p in group.strip("/").split("/") if p], None
    for n in range(len(parts), -1, -1):  # "/" last: a host's root has no memory.max, a container's namespace may
        candidate = "/" + "/".join(parts[:n])
        if cgroup_value(candidate, "memory.max") is not None:
            found = candidate
    return found


def memory_cgroup() -> str | None:
    """The cgroup whose memory the queue's leases share: SLOTFATHER_CGROUP, else the one install.py --cgroup wrote
    in (DEFAULT_CGROUP), else the one saved with the capacity
    (`slots memory|lower` saves the saver's), else this process's limited_cgroup(); None off Linux or without a
    limit. Every client of a queue should name the same one: the capacity and the guard read its limit and pressure."""
    if not linux():
        return None
    named = _config.setting("CGROUP") or _config.DEFAULT_CGROUP
    if named:
        return named
    with contextlib.suppress(OSError, ValueError, AttributeError):
        saved = json.loads((_config.state_dir() / "capacity.json").read_text()).get("cgroup")
        if isinstance(saved, str) and saved.startswith("/"):
            return saved
    return limited_cgroup()


def linux_memory(info: dict[str, int] | None = None, pressure: dict[str, float] | None = None,
                 group: str | None = None) -> dict[str, Any]:
    """The Linux memory facts in MB and percent: total, available, swap_total, swap_free, psi_some, psi_full, and
    for the queue's cgroup (memory_cgroup(), or `group`) cgroup, cgroup_max and cgroup_available (None where not
    reported). PSI is the cgroup's memory.pressure where there is one, else /proc/pressure/memory's."""
    info = meminfo() if info is None else info
    group = memory_cgroup() if group is None else group
    limit = cgroup_limit(group)
    if pressure is None and group:
        with contextlib.suppress(OSError):
            pressure = psi((cgroup_path(group) / "memory.pressure").read_text())
    pressure = psi() if pressure is None else pressure
    megabytes: dict[str, float | None] = {
        key: (info[name] / 1024 if name in info else None)
        for key, name in (("total", "MemTotal"), ("available", "MemAvailable"),
                          ("swap_total", "SwapTotal"), ("swap_free", "SwapFree"))
    }
    if megabytes["available"] is None and "MemFree" in info:  # kernels before 3.14 have no MemAvailable
        megabytes["available"] = (info["MemFree"] + info.get("Cached", 0) + info.get("Buffers", 0)) / 1024
    used = cgroup_value(group, "memory.current") if limit is not None else None
    # The working set: the cgroup's page cache it can drop at once does not count.
    if used is not None and group is not None:
        with contextlib.suppress(OSError, ValueError):
            for line in (cgroup_path(group) / "memory.stat").read_text().splitlines():
                if line.startswith("inactive_file "):
                    used = max(0, used - int(line.split()[1]))
    psi_map: dict[str, float] = pressure or {}
    return {**megabytes, "psi_some": psi_map.get("some"), "psi_full": psi_map.get("full"),
            "cgroup": group if limit is not None else None, "cgroup_max": None if limit is None else limit / (1 << 20),
            "cgroup_available": None if (used is None or limit is None) else max(0, limit - used) / (1 << 20)}


def linux_short(facts: dict[str, Any]) -> str | None:
    """Why new leases should wait, from linux_memory(), at warning or above (linux_level())."""
    return linux_level(facts)[1]


def linux_level(facts: dict[str, Any]) -> tuple[str, str | None]:
    """memory_level() from linux_memory(): short for free swap under its floor (where swap is on), MemAvailable (or
    the cgroup's headroom) under SLOTFATHER_MIN_AVAILABLE_MB, or PSI full avg10 at SLOTFATHER_MAX_PSI_FULL percent
    or above; warning for PSI some avg10 at SLOTFATHER_MAX_PSI_SOME or above."""
    floor = _config.number_setting("MIN_FREE_SWAP_MB", _config.MIN_FREE_SWAP_MB)
    if facts["swap_total"] and facts["swap_free"] is not None and facts["swap_free"] < floor:
        return "short", f"free swap {facts['swap_free']:.0f} MB is under {floor:.0f} MB"
    least = _config.number_setting("MIN_AVAILABLE_MB", _config.MIN_AVAILABLE_MB)
    if facts["available"] is not None and facts["available"] < least:
        return "short", f"available memory {facts['available']:.0f} MB is under {least:.0f} MB"
    if facts.get("cgroup_available") is not None and facts["cgroup_available"] < least:
        return "short", (f"memory left under {facts['cgroup']}'s limit, {facts['cgroup_available']:.0f} MB, is under "
                         f"{least:.0f} MB")
    found: tuple[str, str | None] = ("normal", None)
    for kind, name, default, level in (("full", "MAX_PSI_FULL", _config.MAX_PSI_FULL, "short"),
                                       ("some", "MAX_PSI_SOME", _config.MAX_PSI_SOME, "warning")):
        value, limit = facts["psi_" + kind], _config.number_setting(name, default)
        if value is not None and limit > 0 and value >= limit:
            if level == "short":
                return level, f"memory pressure: PSI {kind} avg10 {value:g}% (limit {limit:g}%)"
            found = (level, f"memory pressure: PSI {kind} avg10 {value:g}% (limit {limit:g}%)")
    return found


_SYSCTL_UNAVAILABLE = object()


def _sysctlbyname(name: str) -> str | object:
    """Zero-subprocess macOS sysctlbyname reader for hot memory/swap scalars, or _SYSCTL_UNAVAILABLE on fallback."""
    if sys.platform != "darwin":
        return _SYSCTL_UNAVAILABLE
    if name not in (
        "kern.memorystatus_vm_pressure_level",
        "kern.memorystatus_level",
        "hw.memsize",
        "vm.swapusage",
    ):
        return _SYSCTL_UNAVAILABLE
    try:
        import ctypes

        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        if name in ("kern.memorystatus_vm_pressure_level", "kern.memorystatus_level"):
            val = ctypes.c_int32()
            size = ctypes.c_size_t(ctypes.sizeof(val))
            if libc.sysctlbyname(name.encode(), ctypes.byref(val), ctypes.byref(size), None, 0) == 0:
                return str(val.value)
            return _SYSCTL_UNAVAILABLE
        if name == "hw.memsize":
            val64 = ctypes.c_uint64()
            size = ctypes.c_size_t(ctypes.sizeof(val64))
            if libc.sysctlbyname(b"hw.memsize", ctypes.byref(val64), ctypes.byref(size), None, 0) == 0:
                return str(val64.value)
            return _SYSCTL_UNAVAILABLE

        class _XswUsage(ctypes.Structure):
            _fields_ = (
                ("xsu_total", ctypes.c_uint64),
                ("xsu_avail", ctypes.c_uint64),
                ("xsu_used", ctypes.c_uint64),
                ("xsu_pagesize", ctypes.c_uint32),
                ("xsu_encrypted", ctypes.c_int32),
            )

        xsw = _XswUsage()
        size = ctypes.c_size_t(ctypes.sizeof(xsw))
        if libc.sysctlbyname(b"vm.swapusage", ctypes.byref(xsw), ctypes.byref(size), None, 0) == 0:
            mib = 1024 * 1024
            enc = "  (encrypted)" if xsw.xsu_encrypted else ""
            return (
                f"total = {xsw.xsu_total / mib:.2f}M  "
                f"used = {xsw.xsu_used / mib:.2f}M  "
                f"free = {xsw.xsu_avail / mib:.2f}M{enc}"
            )
    except (OSError, AttributeError, TypeError, ValueError):
        return _SYSCTL_UNAVAILABLE
    return _SYSCTL_UNAVAILABLE


def sysctl(name: str) -> str | None:
    fast = _sysctlbyname(name)
    if isinstance(fast, str):
        return fast
    try:
        result = subprocess.run(["sysctl", "-n", name], capture_output=True, text=True, timeout=_config.PS_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def total_memory_mb() -> float | None:
    """Physical host memory in MB (macOS hw.memsize; Linux MemTotal), or None where unavailable."""
    if linux():
        found = meminfo().get("MemTotal")
        return found / 1024.0 if found else None
    if macos():
        raw = sysctl("hw.memsize")
        return int(raw) / (1024.0 * 1024.0) if raw and raw.isdigit() else None
    return None


def swap_usage_detail(report: str | None = None) -> tuple[float, float, float] | None:
    """(total, used, free) swap in MB from `vm.swapusage` (Linux: /proc/meminfo), or None where unavailable."""
    if report is None and linux():
        facts = linux_memory(pressure={})
        if facts["swap_total"] is None:
            return None
        total_mb = float(facts["swap_total"])
        free_mb = float(facts["swap_free"] or 0.0)
        return (total_mb, max(0.0, total_mb - free_mb), free_mb)
    text = (sysctl("vm.swapusage") or "") if report is None else report
    found = re.search(r"total = ([\d.]+)([MG]).*?free = ([\d.]+)([MG])", text)
    if not found:
        return None
    total_mb = float(found[1]) * (1024 if found[2] == "G" else 1)
    free_mb = float(found[3]) * (1024 if found[4] == "G" else 1)
    used_match = re.search(r"used = ([\d.]+)([MG])", text)
    used_mb = (
        float(used_match[1]) * (1024 if used_match[2] == "G" else 1)
        if used_match
        else max(0.0, total_mb - free_mb)
    )
    return (total_mb, used_mb, free_mb)


def swap_usage(report: str | None = None) -> tuple[float, float] | None:
    """(total, free) swap in MB from `sysctl vm.swapusage` (Linux: /proc/meminfo), or None where the host does not
    report it."""
    detail = swap_usage_detail(report)
    return (detail[0], detail[2]) if detail is not None else None


def swap_used_mb(report: str | None = None) -> float | None:
    """Used swap in MB, or None where unavailable."""
    detail = swap_usage_detail(report)
    return detail[1] if detail is not None else None


def swap_free_mb(report: str | None = None) -> float | None:
    """Free swap in MB, or None when there is no swap to run short of: with swap turned off the kernel reports
    0 MB free at all times, and the floor would hold every lease behind the one running."""
    usage = swap_usage(report)
    return usage[1] if usage and usage[0] > 0 else None


def pressure_level() -> float | None:
    """macOS's memory-pressure level (1 normal, 2 warning, 4 critical); None elsewhere."""
    if linux():
        return None
    value = sysctl("kern.memorystatus_vm_pressure_level")
    return float(value) if value and value.isdigit() else None


def vm_stat(timeout: float = 2) -> str | None:
    """Output of macOS `vm_stat`, or None where unavailable."""
    try:
        result = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def macos_used_memory(text: str) -> float | None:
    """Physical MB in active, wired and compressor pages; inactive cache is excluded."""
    page = re.search(r"page size of (\d+) bytes", text)
    fields = dict(re.findall(r"^(Pages [^:]+):\s+(\d+)\.", text, re.MULTILINE))
    names = ("Pages active", "Pages wired down", "Pages occupied by compressor")
    if not page or any(name not in fields for name in names):
        return None
    return sum(int(fields[name]) for name in names) * int(page[1]) / (1024 * 1024)


def macos_free_memory_pct() -> int | None:
    """macOS `kern.memorystatus_level` free memory percentage, or None where unavailable."""
    raw = sysctl("kern.memorystatus_level")
    return int(raw) if raw and raw.isdigit() else None


class MemorySnapshot(NamedTuple):
    """Unified host memory, swap, pressure, PSI, and cgroup facts across macOS and Linux."""
    total_mb: float | None = None
    available_mb: float | None = None
    used_mb: float | None = None
    free_pct: int | None = None
    swap_total_mb: float | None = None
    swap_used_mb: float | None = None
    swap_free_mb: float | None = None
    pressure_level: float | None = None
    psi_some: float | None = None
    psi_full: float | None = None
    cgroup: str | None = None
    cgroup_max_mb: float | None = None
    cgroup_available_mb: float | None = None
    from_seam: bool = False


def memory_snapshot(
    *,
    include_vm_stat: bool = False,
    include_free_pct: bool = False,
    include_pressure: bool = True,
    honor_memory_file: bool = True,
) -> MemorySnapshot:
    """Read host memory/swap/pressure/PSI/cgroup facts in one place for board, usage, and sweep."""
    seam = _config.setting("MEMORY_FILE") if honor_memory_file else None
    if seam:
        parsed = _parse_memory_file(seam)
        if parsed is not None:
            free, level, free_pct, swap_used, total_ram = parsed
            return MemorySnapshot(
                total_mb=total_ram,
                free_pct=free_pct,
                swap_used_mb=swap_used,
                swap_free_mb=free,
                pressure_level=level,
                from_seam=True,
            )
        return MemorySnapshot(from_seam=True)
    if linux():
        facts = linux_memory()
        avail = facts["available"]
        total = facts["total"]
        free_pct = (
            round(100 * float(avail) / float(total)) if include_free_pct and avail is not None and total else None
        )
        swap_total = facts["swap_total"]
        swap_free = facts["swap_free"]
        swap_used = (
            max(0.0, float(swap_total) - float(swap_free))
            if swap_total is not None and swap_free is not None
            else None
        )
        return MemorySnapshot(
            total_mb=total,
            available_mb=avail,
            free_pct=free_pct,
            swap_total_mb=swap_total,
            swap_used_mb=swap_used,
            swap_free_mb=swap_free,
            psi_some=facts["psi_some"],
            psi_full=facts["psi_full"],
            cgroup=facts.get("cgroup"),
            cgroup_max_mb=facts.get("cgroup_max"),
            cgroup_available_mb=facts.get("cgroup_available"),
        )
    usage = swap_usage_detail()
    swap_total, swap_used, swap_free = usage if usage is not None else (None, None, None)
    level = pressure_level() if include_pressure else None
    total_mb: float | None = None
    used_mb: float | None = None
    if include_vm_stat:
        with contextlib.suppress(OSError, ValueError):
            physical = sysctl("hw.memsize")
            if physical is not None:
                stats = vm_stat()
                total_mb = int(physical) / (1024 * 1024)
                used_mb = macos_used_memory(stats) if stats is not None else None
    free_pct = macos_free_memory_pct() if include_free_pct else None
    return MemorySnapshot(
        total_mb=total_mb,
        used_mb=used_mb,
        free_pct=free_pct,
        swap_total_mb=swap_total,
        swap_used_mb=swap_used,
        swap_free_mb=swap_free,
        pressure_level=level,
    )


def cpu_seconds(text: str) -> float | None:
    """ps `time` ([days-][hours:]minutes:seconds.fraction) as seconds, or None."""
    days, _, rest = text.strip().rpartition("-")
    try:
        value = 0.0
        for part in rest.split(":"):
            value = value * 60 + float(part)
        return value + (int(days) * 86400 if days else 0)
    except ValueError:
        return None


def started_at(lstart: str) -> float | None:
    """A `ps -o lstart` time (C locale, local time) as epoch seconds, or None; in the hour the clocks repeat, the
    earlier reading (fathers_common.proc: no `time.mktime`, whose choice there is the C library's)."""
    from fathers_common.proc import parse_lstart
    found = parse_lstart(lstart, "local")
    return None if found is None else float(found)


def proc_cpu_seconds(pid: int, text: str | None = None) -> float | None:
    """utime + stime of /proc/PID/stat in seconds, or None. procps' `time` counts whole seconds, which loses the
    short processes a lease's tree is full of; /proc counts clock ticks (10 ms)."""
    if text is None:
        try:
            text = proc_path(str(pid), "stat").read_text()
        except OSError:
            return None
    fields = text.rpartition(")")[2].split()  # after the command name, which may hold spaces and parentheses
    try:
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    except (IndexError, ValueError, OSError):
        return None


def children_cpu(pid: int) -> float | None:
    """CPU seconds of the children `pid` has waited for (Linux cutime + cstime; macOS proc_pid_rusage), or None
    where it cannot be read. A process's own CPU leaves them out: a busy worker started and reaped between two
    samples shows only here."""
    if linux():
        try:
            fields = proc_path(str(pid), "stat").read_text().rpartition(")")[2].split()
            return (int(fields[13]) + int(fields[14])) / os.sysconf("SC_CLK_TCK")
        except (OSError, IndexError, ValueError):
            return None
    from . import macos_process
    return macos_process.children_cpu_seconds(pid)


_host_port: int | None = None  # the Mach host port cpu_ticks() asks, looked up once


def cpu_ticks() -> list[int] | None:
    """Cumulative CPU ticks of the whole machine: [user, system, idle, nice], or None where unavailable."""
    global _host_port
    if sys.platform == "darwin":
        try:
            import ctypes
            libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            if _host_port is None:
                libc.mach_host_self.restype = ctypes.c_uint
                _host_port = libc.mach_host_self()
            counts, size = (ctypes.c_uint * 4)(), ctypes.c_uint(4)
            if libc.host_statistics(_host_port, 3, counts, ctypes.byref(size)) == 0:  # HOST_CPU_LOAD_INFO
                return list(counts)
        except (OSError, AttributeError):
            return None
        return None
    with contextlib.suppress(OSError, ValueError):
        fields = Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:]
        user, nice, system, idle = (int(v) for v in fields[:4])
        return [user, system, idle + sum(int(v) for v in fields[4:5]), nice]  # iowait counts as idle
    return None


def process_group(pid: object) -> int | None:
    if not isinstance(pid, int):
        return None  # what os.getpgid() refuses with TypeError
    try:
        return os.getpgid(pid)
    except (OSError, TypeError):
        return None
