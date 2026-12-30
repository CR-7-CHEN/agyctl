"""Windows 平台层：文件锁、原子追加、进程树、作业对象、脱离运行、内存和处理器采样、防睡眠、命令入口。

别的模块只调这里，不直接碰系统接口。几条和 Unix 不一样、改之前要知道的：
- os.kill(pid, 0) 在 Windows 上不是「看看在不在」，而是发 Ctrl+C，查进程一律用 alive()。
- 进程号用过很快就会分给别的程序，记进程号的地方都连启动时间一起记，用 same_proc() 核对。
- 没有进程组和 SIGTERM。每次启动 agy 都放进一个作业对象（spawn_group），它派生的进程全在里面，父进程退了也找得到、停得掉。
- 停一次运行靠登记里的 stopped=：运行进程自己盯着（watch_stop），看到就在主线程里触发 SIGTERM 处理函数，和 Unix 上收到信号一样收尾。
- 别的进程正开着的文件不能被改名覆盖，replace()、remove() 会重试一小会儿。"""
import _thread
import contextlib
import ctypes
import ctypes.wintypes as wt
import io
import json
import msvcrt
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import zipfile

import psutil

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
CREATE_SUSPENDED = 0x00000004
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_ntdll = ctypes.WinDLL("ntdll")
_k32.CreateFileW.restype = wt.HANDLE
_k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
_k32.WriteFile.argtypes = [wt.HANDLE, wt.LPCVOID, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.LPVOID]
_k32.CloseHandle.argtypes = [wt.HANDLE]
_k32.CreateJobObjectW.restype = wt.HANDLE
_k32.CreateJobObjectW.argtypes = [wt.LPVOID, wt.LPCWSTR]
_k32.OpenJobObjectW.restype = wt.HANDLE
_k32.OpenJobObjectW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
_k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
_k32.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
_k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD]
_k32.QueryInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD, wt.LPVOID]
_k32.GetFileType.argtypes = [wt.HANDLE]
_k32.GetConsoleMode.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
_ntdll.NtResumeProcess.argtypes = [wt.HANDLE]


# ---- 输入输出 ----

def setup():
    """每个入口最先调：输出固定用 UTF-8 和 \\n；没开 UTF-8 模式（直接 python 某个脚本）的，带上开关重跑一遍。
    中文 Windows 默认是 GBK，不开的话读写文件、收子进程输出都会按 GBK 来。"""
    if not sys.flags.utf8_mode:
        try:
            sys.exit(subprocess.call([sys.executable, "-X", "utf8", "-I", os.path.abspath(sys.argv[0]), *sys.argv[1:]]))
        except KeyboardInterrupt:
            sys.exit(130)
    for s in (sys.stdout, sys.stderr):
        if s is not None:
            s.reconfigure(encoding="utf-8", errors="replace", newline="\n")
    if sys.stdout is not None and sys.stdout.isatty():
        import term
        term.enable_colors()


def py(script, *args):
    """跑同目录脚本的命令。"""
    path = script if os.path.isabs(script) else os.path.join(SCRIPTS, script)
    return [sys.executable, "-X", "utf8", "-I", path, *[str(a) for a in args]]


def slash(path):
    """给人和各种 shell 看的路径都用正斜杠：反斜杠在 Git Bash 里会被当成转义。"""
    return str(path or "").replace("\\", "/")


def stderr_seen():
    """标准错误是不是有人在看：进了文件或 NUL 的不算。"""
    try:
        h = msvcrt.get_osfhandle(2)
    except OSError:
        return False
    kind = _k32.GetFileType(h)
    return kind == 3 or (kind == 2 and bool(_k32.GetConsoleMode(h, ctypes.byref(wt.DWORD()))))


# ---- 文件 ----

def append(path, text):
    """整段追加到文件末尾。用系统的「只追加」方式打开，几个进程同时写也不会互相盖掉。"""
    data = text.encode("utf-8")
    h = _k32.CreateFileW(os.path.abspath(path), 0x0004 | 0x00100000, 7, None, 4, 0x80, None)
    if h == wt.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        n = wt.DWORD()
        if not _k32.WriteFile(h, data, len(data), ctypes.byref(n), None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        _k32.CloseHandle(h)


def _retry(fn, *args, sec=3.0):
    end = time.monotonic() + sec
    while True:
        try:
            return fn(*args)
        except PermissionError:
            if time.monotonic() >= end:
                raise
            time.sleep(0.02)


def join(*parts):
    """拼给人看、写进说明的路径。"""
    return slash(os.path.join(*parts))


def replace(src, dst):
    _retry(os.replace, src, dst)


def read_text(path):
    """读整个文件。正好碰上别人在改名覆盖时，Windows 会说没权限，等一下就好。"""
    def read():
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    return _retry(read, sec=0.5)


def remove(path):
    try:
        _retry(os.remove, path)
    except FileNotFoundError:
        pass


def rmtree(path):
    shutil.rmtree(path, ignore_errors=True)


def write_text(path, text):
    """先写临时文件再改名，读的人不会看到半截。"""
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    replace(tmp, path)


@contextlib.contextmanager
def locked(path):
    """独占文件锁，拿不到就一直等；进程没了系统会自动放开。"""
    with open(path, "a+") as f:
        fd = f.fileno()
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                time.sleep(0.02)
        try:
            yield f
        finally:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


# ---- 进程 ----

def alive(pid):
    try:
        return int(pid) > 0 and psutil.pid_exists(int(pid))
    except (TypeError, ValueError, OverflowError):
        return False


def born(pid):
    """进程的启动时间，用来认出「进程号还在、但已经是别的程序」；查不到返回空串。"""
    try:
        return f"{psutil.Process(int(pid)).create_time():.3f}"
    except (psutil.Error, TypeError, ValueError):
        return ""


def same_proc(pid, birth):
    """进程还在，而且就是当初那个。Windows 很快会把用过的进程号分给别的程序，只看进程号会认错人；没记启动时间的只好信进程号。"""
    return alive(pid) and (not birth or born(pid) in ("", str(birth).strip()))


def proc_table():
    """全部进程：(进程号 -> 父进程号, 父 -> 子)。父进程号被别的程序重新用上的，不算它的孩子。"""
    pmap = psutil._psplatform.ppid_map()
    kids = {}
    for pid, ppid in pmap.items():
        if pid != ppid:
            kids.setdefault(ppid, []).append(pid)
    return pmap, kids


def _older(a, b):
    """a 比 b 先启动（查不到的当是）。"""
    x, y = born(a), born(b)
    return not x or not y or float(x) <= float(y)


def tree(root, table=None):
    """root 和它所有子孙的进程号，加上同一个作业里父进程已经退了的；root 不在返回空集。"""
    root = int(root)
    pmap, kids = table or proc_table()
    if root <= 0 or root not in pmap:  # 0 是系统自己的，登记里写 0 表示已经不在了
        return set()
    seen, todo = set(), [root, *group_pids(root)]
    while todo:
        p = todo.pop()
        if p in seen or p not in pmap:
            continue
        seen.add(p)
        todo.extend(k for k in kids.get(p, ()) if k not in seen and _older(p, k))
    return seen


def proc_name(pid):
    """程序名，去掉 .exe；进程没了返回空串。"""
    try:
        return re.sub(r"\.exe$", "", psutil.Process(pid).name(), flags=re.I)
    except psutil.Error:
        return ""


def cmdline(pid):
    """完整命令，路径换成正斜杠；没权限看的只有程序名。"""
    try:
        argv = psutil.Process(pid).cmdline()
    except psutil.Error:
        argv = []
    return " ".join(f'"{a}"' if " " in a or not a else a for a in map(slash, argv)) or proc_name(pid)


def io_bytes(pids):
    total, seen = 0, False
    for p in pids:
        with contextlib.suppress(psutil.Error):
            c = psutil.Process(int(p)).io_counters()
            total, seen = total + c.read_bytes + c.other_bytes, True
    return total if seen else None


def cpu_time(pid):
    try:
        t = psutil.Process(pid).cpu_times()
        return t.user + t.system
    except psutil.Error:
        return 0.0


# ---- 作业对象：代替进程组 ----

class _BasicLimit(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wt.DWORD), ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD)]


class _ExtLimit(ctypes.Structure):
    _fields_ = [("Basic", _BasicLimit), ("Io", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


class _Accounting(ctypes.Structure):
    _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64), ("ThisPeriodTotalUserTime", ctypes.c_int64),
                ("ThisPeriodTotalKernelTime", ctypes.c_int64), ("TotalPageFaultCount", wt.DWORD), ("TotalProcesses", wt.DWORD),
                ("ActiveProcesses", wt.DWORD), ("TotalTerminatedProcesses", wt.DWORD)]


class _PidList(ctypes.Structure):
    _fields_ = [("Assigned", wt.DWORD), ("Count", wt.DWORD), ("Pids", ctypes.c_size_t * 4096)]


_started = []  # 本进程用 spawn_group 启动过的，被停时一起停


def _job_name(pid):
    return f"Local\\agyctl-{int(pid)}"


def _open_job(pid, access):
    return _k32.OpenJobObjectW(access, False, _job_name(pid))


def spawn_group(argv, **kw):
    """启动命令并放进自己的作业对象；返回的 Popen 上带 .job。先挂起再放进去，免得它抢先生出作业外的子进程。
    允许明确要求脱离的子进程出去：分身要在负责人结束后接着跑。"""
    flags = kw.pop("creationflags", 0) | CREATE_SUSPENDED
    proc = subprocess.Popen(argv, creationflags=flags, **kw)
    job = _k32.CreateJobObjectW(None, _job_name(proc.pid))
    info = _ExtLimit()
    info.Basic.LimitFlags = 0x0800  # JOB_OBJECT_LIMIT_BREAKAWAY_OK
    _k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
    _k32.AssignProcessToJobObject(job, int(proc._handle))
    _ntdll.NtResumeProcess(int(proc._handle))
    proc.job = job
    _started.append(proc)
    return proc


def group_pids(pid):
    """作业里还活着的进程号；没有这个作业（不是 spawn_group 启动的，或管它的进程已经退了）返回空列表。"""
    job = _open_job(pid, 0x0004)
    if not job:
        return []
    try:
        lst = _PidList()
        if not _k32.QueryInformationJobObject(job, 3, ctypes.byref(lst), ctypes.sizeof(lst), None):
            return []
        return [int(lst.Pids[i]) for i in range(lst.Count)]
    finally:
        _k32.CloseHandle(job)


def kill_group(pid):
    """连同派生的进程一起结束。"""
    try:
        pids = tree(pid)
    except (TypeError, ValueError):
        return
    job = _open_job(pid, 0x0008)
    if job:
        _k32.TerminateJobObject(job, 1)
        _k32.CloseHandle(job)
    for p in pids:
        with contextlib.suppress(psutil.Error):
            psutil.Process(p).kill()


def group_usage(proc):
    """spawn_group 启动的命令一共用了多少：{'mem': 峰值字节, 'cpu': 秒}。"""
    ext, acc = _ExtLimit(), _Accounting()
    if not (_k32.QueryInformationJobObject(proc.job, 9, ctypes.byref(ext), ctypes.sizeof(ext), None)
            and _k32.QueryInformationJobObject(proc.job, 1, ctypes.byref(acc), ctypes.sizeof(acc), None)):
        return None
    return {"mem": int(ext.PeakJobMemoryUsed), "cpu": (acc.TotalUserTime + acc.TotalKernelTime) / 1e7}


# ---- 脱离运行 ----

def _popen_free(argv, **kw):
    """不弹窗口，能脱离当前作业就脱离（宿主把命令放在作业里时，不脱离会跟着一起被停）。"""
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        return subprocess.Popen(argv, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **kw)
    except PermissionError:
        return subprocess.Popen(argv, creationflags=flags, **kw)


def spawn_detached(argv, out=None, env=None, cwd=None):
    """在后台单独运行：中间隔一个马上退出的进程，这样宿主按父子关系整棵停的时候，停不到它。"""
    spec = json.dumps({"argv": argv, "out": out, "cwd": cwd})
    _popen_free(py("plat.py", "--spawn", spec), env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait()


def _spawn_main(spec):
    d = json.loads(spec)
    out = open(d["out"], "wb") if d["out"] else subprocess.DEVNULL
    _popen_free(d["argv"], cwd=d["cwd"], stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)


def watch_stop(paths, poll=0.4):
    """盯着登记文件（paths 是返回路径列表的函数），出现 stopped= 就在主线程触发 SIGTERM 处理函数，只触发一次。"""
    def loop():
        sizes = {}
        while True:
            for p in paths():
                try:
                    size = os.path.getsize(p)
                    if sizes.get(p) == size:
                        continue
                    with open(p, encoding="utf-8", errors="replace") as f:
                        if re.search(r"^stopped=", f.read(), re.M):
                            _thread.interrupt_main(signal.SIGTERM)
                            for proc in list(_started):  # 主线程多半正堵在等它们结束，停掉才轮得到处理函数
                                if proc.poll() is None:
                                    kill_group(proc.pid)
                            return
                    sizes[p] = size
                except OSError:
                    continue
            time.sleep(poll)

    threading.Thread(target=loop, daemon=True).start()


# ---- 外部命令 ----

_SHIM_RE = re.compile(r'"%(?:~dp0|dp0%)\\?([^"%]+\.(?:js|mjs|cjs|py|exe))"\s+%\*', re.I)


def tool(name, path=None):
    """外部命令的完整启动写法（列表）；没装返回 None。
    npm 装的命令是 .cmd 包装，经 cmd.exe 转一道会把引号、竖线、换行弄坏，这里直接找到它背后的程序。"""
    full = shutil.which(name, path=path)
    if not full:
        return None
    if full.lower().endswith((".cmd", ".bat")):
        try:
            with open(full, encoding="utf-8", errors="replace") as f:
                m = _SHIM_RE.search(f.read())
        except OSError:
            m = None
        real = os.path.normpath(os.path.join(os.path.dirname(full), m.group(1))) if m else ""
        if os.path.isfile(real):
            if real.lower().endswith(".exe"):
                return [real]
            if real.lower().endswith(".py"):
                return [sys.executable, "-X", "utf8", real]
            node = shutil.which("node", path=path)
            if node:
                return [node, real]
    return [full]


def run_tool(argv, **kw):
    """subprocess.run 的替身：第一个参数是命令名，没装时和找不到程序一样抛 FileNotFoundError。"""
    env = kw.get("env")
    head = tool(argv[0], path=(env or os.environ).get("PATH"))
    if head is None:
        raise FileNotFoundError(argv[0])
    kw.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    return subprocess.run([*head, *argv[1:]], **kw)


# ---- 机器状态 ----

class _MemStatus(ctypes.Structure):
    _fields_ = [("dwLength", wt.DWORD), ("dwMemoryLoad", wt.DWORD)] + [
        (n, ctypes.c_uint64) for n in ("TotalPhys", "AvailPhys", "TotalPageFile", "AvailPageFile", "TotalVirtual", "AvailVirtual", "AvailExt")]


def _mem():
    m = _MemStatus()
    m.dwLength = ctypes.sizeof(m)
    if not _k32.GlobalMemoryStatusEx(ctypes.byref(m)):
        raise ctypes.WinError(ctypes.get_last_error())
    return m


def mem_gb():
    return _mem().TotalPhys / 1024.0 ** 3


def mem_state():
    """(压力级别 1/2/4, 余量 0..1)，口径对齐 gate.py 原来用的 macOS 信号。
    余量：可用内存占四分之一以上算 1，往下按比例减；默认档位要求 0.5，也就是还有八分之一可用。
    级别：可用内存或还能提交的内存（物理内存加页面文件）快没了才升，后者见底时程序会直接申请不到内存。
    4 级一个重活都不放，线定得低：Windows 可用内存剩百分之几还能正常干活，别让活一直等着。"""
    m = _mem()
    avail, commit = m.AvailPhys / m.TotalPhys, m.AvailPageFile / m.TotalPageFile
    level = 4 if avail < 0.02 or commit < 0.03 else 2 if avail < 0.06 or commit < 0.08 else 1
    return level, min(1.0, avail / 0.25)


def pages_out():
    """开机以来写进页面文件的页数。内存宽裕时系统也会提前写一些，要不要当回事由调用方结合余量判断。"""
    buf = ctypes.create_string_buffer(1024)
    if _ntdll.NtQuerySystemInformation(2, buf, len(buf), None) != 0:
        return 0
    return int.from_bytes(buf.raw[96:100], "little")


def cpu_ticks():
    """累计 (用户, 系统, 空闲, 0) 毫秒。"""
    t = psutil.cpu_times()
    return (int(t.user * 1000), int(t.system * 1000), int(t.idle * 1000), 0)


def cpu_load():
    """当前忙的比例 0..1，取样要 0.2 秒。"""
    return psutil.cpu_percent(interval=0.2) / 100.0


def peak_mem(pids):
    """这些进程各自用过的内存峰值之和；没权限看的跳过。"""
    total = 0
    for p in pids:
        with contextlib.suppress(psutil.Error):
            total += psutil.Process(p).memory_info().peak_pagefile
    return total


def keep_awake():
    """当前线程活着的时候不让电脑因闲置睡眠。没电、合盖照样会睡。"""
    _k32.SetThreadExecutionState(0x80000001)


def on_battery():
    """没插电时返回剩余百分比；插着电、没有电池返回 None。"""
    b = psutil.sensors_battery()
    return None if b is None or b.power_plugged is not False else int(b.percent)


# ---- 命令入口 ----

# 给老板用的放在 scripts/，给干活的 agy 用的放在 scripts/bin/（派活时只把 bin 加进 PATH）
LAUNCHERS = {
    "agyctl": ("agyctl",), "agy-run": ("agy_run.py",), "review": ("review.py",), "plan": ("plan.py",), "ask": ("ask.py",),
    "status": ("status.py",), "tell": ("tell.py",), "agy-stop": ("stop.py",), "agy-wait": ("watch.py", "--again"),
    "bin/agy-heavy": ("heavy.py",), "bin/agy-fork": ("fork.py",),
}
_MAIN = """import os, runpy, sys
d = {scripts}
sys.argv = [os.path.join(d, {script!r}), *{extra!r}, *sys.argv[1:]]
sys.path.insert(0, d)
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def _launcher_stub():
    from pip._vendor import distlib
    arm = "ARM64" in os.environ.get("PROCESSOR_ARCHITECTURE", "").upper()
    with open(os.path.join(os.path.dirname(distlib.__file__), "t64-arm.exe" if arm else "t64.exe"), "rb") as f:
        return f.read()


def launcher_bytes(script, extra=(), scripts=None):
    """一个能直接运行的 .exe：pip 自带的启动器 + 用哪个 Python + 要跑的脚本。
    不用 .cmd，是因为参数经过 cmd.exe 会被改：问题里的引号、百分号、换行，重活命令里的竖线都保不住。
    scripts 不给时按 .exe 自己的位置找脚本，项目挪了地方也能用。"""
    here = "os.path.dirname(os.path.abspath(sys.argv[0]))"
    where = repr(scripts) if scripts else here
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("__main__.py", _MAIN.format(scripts=where, script=script, extra=list(extra)))
    return _launcher_stub() + f'#!"{sys.executable}" -X utf8 -I\n'.encode("utf-8") + buf.getvalue()


def is_launcher(path):
    """是不是我们放的 .exe。"""
    try:
        with open(path, "rb") as f:
            return b"runpy.run_path" in (_zip_main(f.read()) or b"")
    except OSError:
        return False


def write_launcher(dest, script, extra=(), scripts=None):
    """内容一样就不动；正在运行、换不掉的旧文件先挪开。返回写没写。"""
    data = launcher_bytes(script, extra, scripts)
    try:
        with open(dest, "rb") as f:
            old = f.read()
    except OSError:
        old = b""
    # zip 里带时间，只比启动器、解释器那一行和脚本内容
    if old and old.split(b"PK\x03\x04")[0] == data.split(b"PK\x03\x04")[0] and _zip_main(old) == _zip_main(data):
        return False
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = f"{dest}.{os.getpid()}.new"
    with open(tmp, "wb") as f:
        f.write(data)
    if old:
        with contextlib.suppress(OSError):
            os.replace(dest, f"{dest}.{time.time_ns()}.old")
    replace(tmp, dest)
    return True


def _zip_main(data):
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return z.read("__main__.py")
    except (zipfile.BadZipFile, KeyError):
        return None


def ensure_launchers(scripts=SCRIPTS):
    """补齐 scripts/ 和 scripts/bin/ 里的 .exe（不进 git，换了 Python 会重写）。"""
    for name, (script, *extra) in LAUNCHERS.items():
        dest = os.path.join(scripts, *name.split("/")) + ".exe"
        write_launcher(dest, os.path.join("..", script) if "/" in name else script, extra)
    for d in (scripts, os.path.join(scripts, "bin")):
        for f in os.scandir(d):
            if f.name.endswith(".old"):
                with contextlib.suppress(OSError):
                    os.remove(f.path)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--spawn"]:
        _spawn_main(sys.argv[2])
    elif sys.argv[1:] == ["--launchers"]:
        ensure_launchers()
