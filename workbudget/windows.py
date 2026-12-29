"""Windows process identity, host load and Job Object accounting (64-bit)."""

import ctypes as C
import math
import subprocess
import sys
import time
from contextlib import contextmanager
from ctypes import wintypes as W
from collections.abc import Callable
from dataclasses import dataclass

if sys.platform != "win32" or C.sizeof(C.c_void_p) != 8:
    raise SystemExit("WorkBudget requires 64-bit Python on Windows.")

import _winapi

K = C.WinDLL("kernel32", use_last_error=True)
K.OpenProcess.restype = W.HANDLE
K.CloseHandle.argtypes = [W.HANDLE]
K.GetProcessTimes.argtypes = [W.HANDLE] + [C.POINTER(C.c_uint64)] * 4
K.SetProcessAffinityMask.argtypes = [W.HANDLE, C.c_size_t]
K.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
K.GetCurrentProcess.restype = W.HANDLE
K.CreateJobObjectW.restype = W.HANDLE
K.CreateEventW.argtypes = [W.LPVOID, W.BOOL, W.BOOL, W.LPCWSTR]
K.CreateEventW.restype = W.HANDLE
K.SetEvent.argtypes = [W.HANDLE]
K.SetInformationJobObject.argtypes = [W.HANDLE, W.DWORD, C.c_void_p, W.DWORD]
K.TerminateJobObject.argtypes = [W.HANDLE, W.UINT]
K.GetSystemTimePreciseAsFileTime.argtypes = [C.POINTER(C.c_uint64)]
K.GetSystemTimePreciseAsFileTime.restype = None
K.QueryInformationJobObject.argtypes = [W.HANDLE, W.DWORD, C.c_void_p, W.DWORD, C.c_void_p]


def timestamp():
    """Return Windows FILETIME ticks, comparable with GetProcessTimes."""
    t = C.c_uint64()
    K.GetSystemTimePreciseAsFileTime(t)
    return t.value


def birth(pid):
    h = K.OpenProcess(0x101000, False, pid)
    if not h:
        return -1 if C.get_last_error() == 5 else 0
    try:
        t, a, b, c = (C.c_uint64() for _ in range(4))
        if K.WaitForSingleObject(h, 0) != 258:
            return 0
        return t.value if K.GetProcessTimes(h, t, a, b, c) else -1
    finally:
        K.CloseHandle(h)


def available():
    m = (C.c_uint64 * 8)()
    m[0] = 64
    if not K.GlobalMemoryStatusEx(C.byref(m)):
        raise C.WinError(C.get_last_error())
    return min(m[2], m[4]) // 1048576


def system():
    idle, kernel, user = (C.c_uint64() for _ in range(3))
    if not K.GetSystemTimes(C.byref(idle), C.byref(kernel), C.byref(user)):
        raise C.WinError()
    return idle.value, kernel.value + user.value


def busy(before):
    idle, total = system()
    return max(0, round(100 * (1 - (idle - before[0]) / max(total - before[1], 1))))


K.GetProcessAffinityMask.argtypes = [W.HANDLE, C.POINTER(C.c_size_t), C.POINTER(C.c_size_t)]


def affinity():
    allowed, system_mask = C.c_size_t(), C.c_size_t()
    if not K.GetProcessAffinityMask(K.GetCurrentProcess(), C.byref(allowed), C.byref(system_mask)):
        raise C.WinError(C.get_last_error())
    if not allowed.value:
        raise RuntimeError("No available CPUs in the current processor group")
    return allowed.value


def partitions(mask, slots, threads):
    bits = [1 << i for i in range(mask.bit_length()) if mask & (1 << i)]
    count = min(slots, len(bits))
    width = min(threads, len(bits) // count)
    return [sum(bits[i * width : (i + 1) * width]) for i in range(count)]


def shared_pool(mask, desktop_threads):
    """Leave the highest processors free for the desktop, if there are any to spare."""
    bits = [1 << i for i in range(mask.bit_length()) if mask & (1 << i)]
    return sum(bits[: max(1, len(bits) - desktop_threads)])


def physical_mib():
    memory = (C.c_uint64 * 8)()
    memory[0] = 64
    if not K.GlobalMemoryStatusEx(C.byref(memory)):
        raise C.WinError(C.get_last_error())
    return memory[1] // 1048576


class Limits(C.Structure):
    _fields_ = [
        ("times", C.c_int64 * 2),
        ("flags", W.DWORD),
        ("min", C.c_size_t),
        ("max", C.c_size_t),
        ("count", W.DWORD),
        ("mask", C.c_size_t),
        ("priority", W.DWORD),
        ("scheduling", W.DWORD),
        ("io", C.c_uint64 * 6),
        ("proc", C.c_size_t),
        ("total", C.c_size_t),
        ("peakproc", C.c_size_t),
        ("peak", C.c_size_t),
    ]


@dataclass(frozen=True)
class Sample:
    """What a job uses now (resident MiB) and has used so far."""

    time: float
    resident: int
    cpu: float  # Seconds.
    transferred: int  # Bytes read and written, including those served from the file cache.


@dataclass
class Job:
    handle: int
    finished: int | None = None
    cancel: int | None = None
    on_sample: Callable[[Sample], None] | None = None

    def check_cancelled(self):
        if self.cancel and K.WaitForSingleObject(self.cancel, 0) == 0:
            raise KeyboardInterrupt


class MemoryCounters(C.Structure):
    """PROCESS_MEMORY_COUNTERS_EX2. Windows versions before 22H2 reject its size."""

    _fields_ = [
        ("cb", W.DWORD), ("faults", W.DWORD), ("peak_resident", C.c_size_t),
        ("resident", C.c_size_t), ("other", C.c_size_t * 7),
        ("private_resident", C.c_size_t), ("shared_commit", C.c_uint64),
    ]


MAX_JOB_PROCESSES = 1024


class ProcessIds(C.Structure):
    _fields_ = [
        ("assigned", W.DWORD), ("listed", W.DWORD), ("ids", C.c_size_t * MAX_JOB_PROCESSES),
    ]


K.K32GetProcessMemoryInfo.argtypes = [W.HANDLE, C.c_void_p, W.DWORD]


def resident_bytes(pid):
    process = K.OpenProcess(0x1000, False, pid)
    if not process:
        return 0
    try:
        # Private pages alone avoid counting shared libraries once per process.
        counters = MemoryCounters()
        for size in (C.sizeof(MemoryCounters), MemoryCounters.private_resident.offset):
            counters.cb = size
            if K.K32GetProcessMemoryInfo(process, C.byref(counters), size):
                return counters.private_resident or counters.resident
        return 0
    finally:
        K.CloseHandle(process)


def resident_mib(job):
    """Physical memory in use. A job's peak commit can be several times larger."""
    processes = ProcessIds()
    if not K.QueryInformationJobObject(
        job, 3, C.byref(processes), C.sizeof(processes), None
    ) and C.get_last_error() != 234:  # ERROR_MORE_DATA still fills the list.
        return 0
    return sum(resident_bytes(pid) for pid in processes.ids[:processes.listed]) >> 20


@contextmanager
def cancellation(token):
    # The dispatcher and the task interpreter share a manual-reset event even
    # when Python inserts a venv redirector. Closing it does not signal a crash.
    if not token:
        yield None
        return
    event = K.CreateEventW(None, True, False, "Local\\WorkBudget-" + token)
    if not event:
        raise C.WinError(C.get_last_error())
    try:
        yield event
    finally:
        K.CloseHandle(event)


def cancel(event):
    if not K.SetEvent(event):
        raise C.WinError(C.get_last_error())


@contextmanager
def confine(mask=None, background=False, *, cancel=None):
    # Keep the launcher outside the job so it can terminate the entire command
    # tree before doing any potentially blocking accounting.
    job = K.CreateJobObjectW(None, None)
    if not job:
        raise C.WinError(C.get_last_error())
    limits = Limits(flags=0x2000)
    if mask is not None:
        limits.flags |= 0x20 | 0x10
        limits.priority = 0x40 if background else 0x4000
        limits.mask = mask
    try:
        if not K.SetInformationJobObject(job, 9, C.byref(limits), C.sizeof(limits)):
            raise C.WinError(C.get_last_error())
        yield Job(job, cancel=cancel)
    finally:
        K.CloseHandle(job)


class StartupInfoEx(C.Structure):
    _fields_ = [
        ("cb", W.DWORD), ("reserved", W.LPWSTR), ("desktop", W.LPWSTR), ("title", W.LPWSTR),
        ("position_size_and_flags", W.DWORD * 8), ("show", W.WORD), ("size", W.WORD),
        ("reserved2", W.LPVOID), ("streams", W.HANDLE * 3), ("attributes", W.LPVOID),
    ]


class ProcessInfo(C.Structure):
    _fields_ = [
        ("hProcess", W.HANDLE), ("hThread", W.HANDLE), ("pid", W.DWORD), ("tid", W.DWORD),
    ]


K.InitializeProcThreadAttributeList.argtypes = [W.LPVOID, W.DWORD, W.DWORD, C.POINTER(C.c_size_t)]
K.UpdateProcThreadAttribute.argtypes = [
    W.LPVOID, W.DWORD, C.c_size_t, W.LPVOID, C.c_size_t, W.LPVOID, W.LPVOID,
]
K.DeleteProcThreadAttributeList.argtypes = [W.LPVOID]
K.DeleteProcThreadAttributeList.restype = None
K.CreateProcessW.argtypes = [
    W.LPCWSTR, W.LPWSTR, W.LPVOID, W.LPVOID, W.BOOL, W.DWORD, W.LPVOID, W.LPCWSTR,
    C.POINTER(StartupInfoEx), C.POINTER(ProcessInfo),
]
PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x2000D
EXTENDED_STARTUPINFO_PRESENT = 0x80000
CREATE_UNICODE_ENVIRONMENT = 0x400
FIRST_SAMPLE_SECONDS = 0.3
SAMPLE_SECONDS = 2


@contextmanager
def startup_info(job):
    # Assign the job inside CreateProcessW. Even a launcher killed immediately
    # after creation cannot strand a suspended child outside the kill-on-close job.
    size = C.c_size_t()
    K.InitializeProcThreadAttributeList(None, 1, 0, C.byref(size))
    attrs = C.create_string_buffer(size.value)
    if not K.InitializeProcThreadAttributeList(attrs, 1, 0, C.byref(size)):
        raise C.WinError(C.get_last_error())
    try:
        handle = W.HANDLE(job.handle)
        if not K.UpdateProcThreadAttribute(
            attrs, 0, PROC_THREAD_ATTRIBUTE_JOB_LIST, C.byref(handle), C.sizeof(handle), None, None
        ):
            raise C.WinError(C.get_last_error())
        yield StartupInfoEx(cb=C.sizeof(StartupInfoEx), attributes=C.addressof(attrs))
    finally:
        K.DeleteProcThreadAttributeList(attrs)


def command_line(cmd):
    line = subprocess.list2cmdline(cmd)
    if "\0" in line or len(line.encode("utf-16-le", "surrogatepass")) > 32766 * 2:
        raise ValueError("Windows commands must fit in 32766 UTF-16 units and contain no NUL")
    return line


def execute(job, cmd, env, cwd, timeout):
    line = C.create_unicode_buffer(command_line(cmd))
    variables = (f"{k}={env[k]}" for k in sorted(env, key=str.upper))
    block = C.create_unicode_buffer("\0".join(variables) + "\0")
    process = ProcessInfo()
    try:
        with startup_info(job) as info:
            job.check_cancelled()
            if not K.CreateProcessW(
                None, line, None, None, False,
                EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT,
                block, str(cwd) if cwd is not None else None, C.byref(info), C.byref(process),
            ):
                raise C.WinError(C.get_last_error())
        # Return to Python regularly to deliver Ctrl+C even if the child ignores it.
        deadline = time.monotonic() + timeout
        next_sample = time.monotonic() + FIRST_SAMPLE_SECONDS
        while True:
            job.check_cancelled()
            if job.on_sample and time.monotonic() >= next_sample:
                job.on_sample(sample(job.handle))
                next_sample = time.monotonic() + SAMPLE_SECONDS
            remaining = max(0, math.ceil((deadline - time.monotonic()) * 1000))
            status = _winapi.WaitForSingleObject(process.hProcess, min(100, remaining))
            if status != _winapi.WAIT_TIMEOUT:
                break
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(cmd, timeout)
        created, ended, kernel, user = (C.c_uint64() for _ in range(4))
        if K.GetProcessTimes(process.hProcess, created, ended, kernel, user):
            job.finished = ended.value
        return _winapi.GetExitCodeProcess(process.hProcess)
    finally:
        if process.hProcess:
            try:
                if not K.TerminateJobObject(job.handle, 1):
                    raise C.WinError(C.get_last_error())
            finally:
                K.CloseHandle(process.hThread)
                K.CloseHandle(process.hProcess)


def accounting(job):
    """CPU seconds, bytes read and bytes written by every process the job has had."""
    acct = (C.c_uint64 * 12)()
    if not K.QueryInformationJobObject(job, 8, C.byref(acct), C.sizeof(acct), None):
        return None
    return (acct[0] + acct[1]) / 1e7, acct[9], acct[10]


def sample(job):
    cpu, read, written = accounting(job) or (0, 0, 0)
    return Sample(time.monotonic(), resident_mib(job), cpu, read + written)


def usage(job):
    limits = Limits()
    used = accounting(job)
    if not used or not K.QueryInformationJobObject(
        job, 9, C.byref(limits), C.sizeof(limits), None
    ):
        return (0, 0, 0, 0)
    cpu, read, written = used
    return (limits.peak >> 20, cpu, read >> 20, written >> 20)


class DiskPerformance(C.Structure):
    _fields_ = [
        ("read", C.c_int64), ("written", C.c_int64), ("read_time", C.c_int64),
        ("write_time", C.c_int64), ("idle_time", C.c_int64), ("reads", W.DWORD),
        ("writes", W.DWORD), ("depth", W.DWORD), ("splits", W.DWORD), ("time", C.c_int64),
        ("device", W.DWORD), ("manager", C.c_wchar * 8),
    ]


K.CreateFileW.argtypes = [
    W.LPCWSTR, W.DWORD, W.DWORD, W.LPVOID, W.DWORD, W.DWORD, W.HANDLE,
]
K.CreateFileW.restype = W.HANDLE
K.DeviceIoControl.argtypes = [
    W.HANDLE, W.DWORD, W.LPVOID, W.DWORD, W.LPVOID, W.DWORD, C.POINTER(W.DWORD), W.LPVOID,
]
IOCTL_DISK_PERFORMANCE = 0x70020


def drive_times(volume):
    """Cumulative idle time and clock of a drive letter, or None where Windows has no counters."""
    if not volume:
        return None
    # Requesting no access needs no administrator rights.
    handle = K.CreateFileW(f"\\\\.\\{volume}:", 0, 3, None, 3, 0, None)
    if handle == W.HANDLE(-1).value:
        return None
    try:
        disk, size = DiskPerformance(), W.DWORD()
        if not K.DeviceIoControl(handle, IOCTL_DISK_PERFORMANCE, None, 0, C.byref(disk),
                                 C.sizeof(disk), C.byref(size), None):
            return None
        return disk.idle_time, disk.time
    finally:
        K.CloseHandle(handle)
