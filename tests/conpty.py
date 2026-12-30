"""用 Windows 伪终端（ConPTY）跑一个命令，代替 Unix 的 pty：能按键、改窗口大小、收它画的内容。"""
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import threading
import time

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)


class _StartupInfo(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("r1", wt.LPWSTR), ("desktop", wt.LPWSTR), ("title", wt.LPWSTR)] + [
        (n, wt.DWORD) for n in ("x", "y", "xs", "ys", "xc", "yc", "fill", "flags")] + [
        ("show", wt.WORD), ("r2", wt.WORD), ("r3", ctypes.c_void_p), ("hin", wt.HANDLE), ("hout", wt.HANDLE), ("herr", wt.HANDLE), ("attrs", ctypes.c_void_p)]


class _ProcessInfo(ctypes.Structure):
    _fields_ = [("process", wt.HANDLE), ("thread", wt.HANDLE), ("pid", wt.DWORD), ("tid", wt.DWORD)]


for _name, _args in {
    "CreatePipe": [ctypes.POINTER(wt.HANDLE), ctypes.POINTER(wt.HANDLE), wt.LPVOID, wt.DWORD],
    "InitializeProcThreadAttributeList": [ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.c_size_t)],
    "UpdateProcThreadAttribute": [ctypes.c_void_p, wt.DWORD, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p],
    "CreateProcessW": [wt.LPCWSTR, wt.LPWSTR, wt.LPVOID, wt.LPVOID, wt.BOOL, wt.DWORD, wt.LPVOID, wt.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p],
    "ReadFile": [wt.HANDLE, wt.LPVOID, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.LPVOID],
    "WriteFile": [wt.HANDLE, wt.LPCVOID, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.LPVOID],
    "WaitForSingleObject": [wt.HANDLE, wt.DWORD],
    "GetExitCodeProcess": [wt.HANDLE, ctypes.POINTER(wt.DWORD)],
    "TerminateProcess": [wt.HANDLE, wt.UINT],
    "CloseHandle": [wt.HANDLE],
    "ClosePseudoConsole": [wt.HANDLE],
}.items():
    getattr(_k32, _name).argtypes = _args
_k32.CreatePseudoConsole.argtypes = [wt.DWORD, wt.HANDLE, wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
_k32.ResizePseudoConsole.argtypes = [wt.HANDLE, wt.DWORD]


def _check(ok):
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())


class Pty:
    def __init__(self, argv, env=None, cwd=None, rows=24, cols=80):
        in_r, self._in, self._out, out_w = wt.HANDLE(), wt.HANDLE(), wt.HANDLE(), wt.HANDLE()
        _check(_k32.CreatePipe(ctypes.byref(in_r), ctypes.byref(self._in), None, 0))
        _check(_k32.CreatePipe(ctypes.byref(self._out), ctypes.byref(out_w), None, 0))
        self._pc = wt.HANDLE()
        if _k32.CreatePseudoConsole(rows << 16 | cols, in_r, out_w, 0, ctypes.byref(self._pc)):
            raise OSError("CreatePseudoConsole")
        size = ctypes.c_size_t()
        _k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        attrs = ctypes.create_string_buffer(size.value)
        _check(_k32.InitializeProcThreadAttributeList(attrs, 1, 0, ctypes.byref(size)))
        _check(_k32.UpdateProcThreadAttribute(attrs, 0, 0x00020016, self._pc, ctypes.sizeof(wt.HANDLE), None, None))
        si, pi = _StartupInfo(), _ProcessInfo()
        si.cb, si.attrs, si.flags = ctypes.sizeof(si), ctypes.cast(attrs, ctypes.c_void_p), 0x100
        _k32.SetConsoleCtrlHandler(None, False)  # 测试本身可能是「忽略 Ctrl+C」启动的，这个会传给子进程
        block = "".join(f"{k}={v}\0" for k, v in sorted((os.environ if env is None else env).items())) + "\0"
        _check(_k32.CreateProcessW(None, ctypes.create_unicode_buffer(subprocess.list2cmdline(argv)), None, None, False, 0x00080400,
                                   ctypes.create_unicode_buffer(block, len(block) + 1), cwd, ctypes.byref(si), ctypes.byref(pi)))
        for h in (in_r, out_w, pi.thread):
            _k32.CloseHandle(h)
        self._proc, self.pid, self._raw = pi.process, pi.pid, bytearray()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        buf, n = ctypes.create_string_buffer(65536), wt.DWORD()
        while _k32.ReadFile(self._out, buf, len(buf), ctypes.byref(n), None) and n.value:
            self._raw += buf.raw[:n.value]

    @property
    def text(self):
        return bytes(self._raw).decode("utf-8", "replace")

    def write(self, data):
        data = data.encode("utf-8") if isinstance(data, str) else data
        _check(_k32.WriteFile(self._in, data, len(data), ctypes.byref(wt.DWORD()), None))

    def resize(self, rows, cols):
        _k32.ResizePseudoConsole(self._pc, rows << 16 | cols)

    def until(self, ok, timeout=60.0):
        """等到 ok（一段文字，或拿全部输出去判断的函数）出现；等不到就报错并带上收到的内容。"""
        test = ok if callable(ok) else (lambda t: ok in t)
        end = time.time() + timeout
        while not test(self.text):
            if time.time() > end or self.poll() is not None and not test(self.text):
                time.sleep(0.2)
                if test(self.text):
                    break
                raise AssertionError(f"等不到 {ok!r}，退出码 {self.poll()}，收到：{self.text[-3000:]!r}")
            time.sleep(0.03)
        return self.text

    def poll(self):
        code = wt.DWORD()
        if _k32.WaitForSingleObject(self._proc, 0):
            return None
        _k32.GetExitCodeProcess(self._proc, ctypes.byref(code))
        return code.value

    def wait(self, timeout=60.0):
        if _k32.WaitForSingleObject(self._proc, int(timeout * 1000)):
            raise AssertionError(f"没有退出，收到：{self.text[-3000:]!r}")
        time.sleep(0.2)  # 退出前最后画的内容可能还在路上
        return self.poll()

    def close(self):
        if self.poll() is None:
            _k32.TerminateProcess(self._proc, 1)
        _k32.ClosePseudoConsole(self._pc)
        for h in (self._in, self._proc):
            _k32.CloseHandle(h)
