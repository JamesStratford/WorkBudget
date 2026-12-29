"""Windows process identity, host load and Job Object accounting (64-bit)."""

import ctypes as C
import sys
from ctypes import wintypes as W

if sys.platform != "win32" or C.sizeof(C.c_void_p) != 8:
    raise SystemExit("WorkBudget requires 64-bit Python on Windows.")

K = C.WinDLL("kernel32", use_last_error=True)
K.OpenProcess.restype = W.HANDLE
K.CloseHandle.argtypes = [W.HANDLE]
K.GetProcessTimes.argtypes = [W.HANDLE] + [C.POINTER(C.c_uint64)] * 4
K.SetProcessAffinityMask.argtypes = [W.HANDLE, C.c_size_t]
K.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
K.GetCurrentProcess.restype = W.HANDLE
K.CreateJobObjectW.restype = W.HANDLE
K.SetInformationJobObject.argtypes = [W.HANDLE, W.DWORD, C.c_void_p, W.DWORD]
K.AssignProcessToJobObject.argtypes = [W.HANDLE, W.HANDLE]
K.QueryInformationJobObject.argtypes = [W.HANDLE, W.DWORD, C.c_void_p, W.DWORD, C.c_void_p]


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


def confine(mask=None, background=False):
    # With KILL_ON_JOB_CLOSE the launcher must own the handle until it exits.
    # A nested launcher needs its own lifetime, but inherits the outer slot's limits.
    job = K.CreateJobObjectW(None, None)
    if not job:
        raise C.WinError(C.get_last_error())
    limits = Limits(flags=0x2000)
    if mask is not None:
        limits.flags |= 0x20 | 0x10
        limits.priority = 0x40 if background else 0x4000
        limits.mask = mask
    if not K.SetInformationJobObject(
        job, 9, C.byref(limits), C.sizeof(limits)
    ) or not K.AssignProcessToJobObject(job, K.GetCurrentProcess()):
        error = C.get_last_error()
        K.CloseHandle(job)
        raise C.WinError(error)
    return job


def usage(job):
    limits = Limits()
    acct = (C.c_uint64 * 12)()
    if not K.QueryInformationJobObject(
        job, 9, C.byref(limits), C.sizeof(limits), None
    ) or not K.QueryInformationJobObject(job, 8, C.byref(acct), C.sizeof(acct), None):
        return (0, 0, 0, 0)
    return (limits.peak >> 20, (acct[0] + acct[1]) / 1e7, acct[9] >> 20, acct[10] >> 20)
