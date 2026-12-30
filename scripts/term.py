"""全屏界面的终端层：按键、鼠标、窗口大小直接读 Windows 控制台事件，画面用终端控制序列输出。

不用 curses：Windows 上的 curses 按一个字占一格算，中文界面会错位。这里每格的宽度由 StyledGrid 算好，每段文字都先定位再写。"""
import contextlib
import ctypes
import ctypes.wintypes as wt
import os
import sys
import unicodedata

import palette

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.GetStdHandle.restype = wt.HANDLE
_k32.GetStdHandle.argtypes = [wt.DWORD]
_k32.GetConsoleMode.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
_k32.SetConsoleMode.argtypes = [wt.HANDLE, wt.DWORD]
_k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
_k32.ReadConsoleInputW.argtypes = [wt.HANDLE, wt.LPVOID, wt.DWORD, ctypes.POINTER(wt.DWORD)]
_k32.GetConsoleScreenBufferInfo.argtypes = [wt.HANDLE, wt.LPVOID]

_IN, _OUT = -10 & 0xFFFFFFFF, -11 & 0xFFFFFFFF
_VT_OUTPUT = 0x0004
_WINDOW_INPUT, _MOUSE_INPUT, _EXTENDED_FLAGS = 0x0008, 0x0010, 0x0080


class _Key(ctypes.Structure):
    _fields_ = [("down", wt.BOOL), ("repeat", wt.WORD), ("vk", wt.WORD), ("scan", wt.WORD), ("char", wt.WCHAR), ("ctrl", wt.DWORD)]


class _Mouse(ctypes.Structure):
    _fields_ = [("x", ctypes.c_short), ("y", ctypes.c_short), ("buttons", wt.DWORD), ("ctrl", wt.DWORD), ("flags", wt.DWORD)]


class _Event(ctypes.Union):
    _fields_ = [("key", _Key), ("mouse", _Mouse)]


class _Record(ctypes.Structure):
    _fields_ = [("type", wt.WORD), ("event", _Event)]


class _BufferInfo(ctypes.Structure):
    _fields_ = [("size", ctypes.c_short * 2), ("cursor", ctypes.c_short * 2), ("attr", wt.WORD), ("window", ctypes.c_short * 4), ("max", ctypes.c_short * 2)]


_VK = {
    0x26: "UP", 0x28: "DOWN", 0x25: "LEFT", 0x27: "RIGHT", 0x21: "PGUP", 0x22: "PGDN", 0x24: "HOME", 0x23: "END",
    0x2E: "DELETE", 0x08: "BACKSPACE", 0x0D: "ENTER", 0x1B: "ESC",
}
_CHARS = {"\r": "ENTER", "\n": "ENTER", "\t": "TAB", "\x1b": "ESC", "\x08": "BACKSPACE", "\x7f": "BACKSPACE", "\x03": "CTRL_C", " ": "SPACE"}


def enable_colors():
    """让老的控制台窗口也认颜色控制序列；输出不是控制台时什么也不做。"""
    h, mode = _k32.GetStdHandle(_OUT), wt.DWORD()
    if _k32.GetConsoleMode(h, ctypes.byref(mode)):
        _k32.SetConsoleMode(h, mode.value | _VT_OUTPUT)


def key_name(k):
    """按键事件 → 界面用的名字；不管的键返回 None。松开的不算，只有 Alt 加数字键盘输入的字是在松开时给的。"""
    if not k.down and not (k.vk == 0x12 and k.char != "\0"):
        return None
    if k.vk == 0x09:
        return "BTAB" if k.ctrl & 0x0010 else "TAB"
    if k.vk in _VK:
        return _VK[k.vk]
    if k.char in _CHARS:
        return _CHARS[k.char]
    return k.char if k.char >= " " else None


def mouse_name(m):
    if m.flags == 0x0004:
        return "wheel_up" if ctypes.c_short(m.buttons >> 16).value > 0 else "wheel_down"
    return "click" if m.flags in (0, 0x0002) and m.buttons & 1 else None


class Terminal:
    """进入时切到备用屏幕、逐键读入，退出时恢复原样。full=False 只改按键方式，不动画面。"""

    def __init__(self, full=True, mouse=True):
        self.full, self.mouse = full, mouse
        self.half = ""  # 表情等四字节的字分两次到，先存前一半

    def __enter__(self):
        self.hin, self.hout = _k32.GetStdHandle(_IN), _k32.GetStdHandle(_OUT)
        self.old_in, self.old_out = wt.DWORD(), wt.DWORD()
        if not _k32.GetConsoleMode(self.hin, ctypes.byref(self.old_in)) or not _k32.GetConsoleMode(self.hout, ctypes.byref(self.old_out)):
            raise OSError("不是 Windows 控制台，打不开界面")
        # 去掉整行输入、回显、Ctrl+C 处理和快速编辑（它会让点击变成选文字，还会卡住输出）
        _k32.SetConsoleMode(self.hin, _EXTENDED_FLAGS | _WINDOW_INPUT | (_MOUSE_INPUT if self.mouse else 0))
        _k32.SetConsoleMode(self.hout, self.old_out.value | _VT_OUTPUT)
        if self.full:
            self.write("\x1b[?1049h\x1b[?25l\x1b[?7l\x1b[2J")
        return self

    def __exit__(self, *_):
        with contextlib.suppress(OSError):
            if self.full:
                self.write("\x1b[0m\x1b[?7h\x1b[?25h\x1b[?1049l")
        _k32.SetConsoleMode(self.hin, self.old_in.value | _EXTENDED_FLAGS)
        _k32.SetConsoleMode(self.hout, self.old_out.value)

    @staticmethod
    def write(text):
        sys.stdout.write(text)
        sys.stdout.flush()

    @staticmethod
    def size():
        sz = os.get_terminal_size(sys.stdout.fileno())
        return max(1, sz.lines), max(1, sz.columns)

    def _top(self):
        info = _BufferInfo()
        return info.window[1] if _k32.GetConsoleScreenBufferInfo(self.hout, ctypes.byref(info)) else 0

    def read(self, timeout=0.1):
        """等一个事件：("key", 名字)、("mouse", x, y, 按钮)、("resize",)；没有就返回 None。"""
        if _k32.WaitForSingleObject(self.hin, int(timeout * 1000)) != 0:
            return None
        rec, n = _Record(), wt.DWORD()
        if not _k32.ReadConsoleInputW(self.hin, ctypes.byref(rec), 1, ctypes.byref(n)) or not n.value:
            return None
        if rec.type == 0x0001:
            ch = rec.event.key.char
            if "\ud800" <= ch <= "\udbff":
                self.half = ch if rec.event.key.down else self.half
                return None
            if "\udc00" <= ch <= "\udfff":
                if not self.half or not rec.event.key.down:
                    return None
                whole, self.half = (self.half + ch).encode("utf-16-le", "surrogatepass").decode("utf-16-le"), ""
                return "key", whole
            name = key_name(rec.event.key)
            return ("key", name) if name else None
        if rec.type == 0x0002:
            name = mouse_name(rec.event.mouse)
            return ("mouse", rec.event.mouse.x, rec.event.mouse.y - self._top(), name) if name else None
        return ("resize",) if rec.type == 0x0004 else None


def style_codes(light=False, color=True):
    """样式名 → 控制序列。Windows 的终端都支持真彩色，直接用设计稿的颜色。"""
    out = {}
    for name, code in palette.colors_256("light" if light else "dark").items():
        parts = []
        if not color:
            if name in ("dim", "bold_dim", "line"):
                parts.append("2")
            if name not in ("normal", "white", "dim", "line"):
                parts.append("1")
        elif name in palette.BOLD_STYLES:
            parts.append("1")
        if name in palette.UNDERLINE_STYLES:
            parts.append("4")
        if color and code is not None:
            h = palette.style_hex(name, "light" if light else "dark").lstrip("#")
            parts.append("38;2;" + ";".join(str(int(h[i:i + 2], 16)) for i in (0, 2, 4)))
        out[name] = f"\x1b[{';'.join(parts)}m" if parts else ""
    return out


def row_text(cells, codes):
    """一行的格子 → 控制序列加文字。中文 Windows 的老控制台把「…」「─」这类字按两格显示，它们后面重新定位一次。"""
    out, style, jump = [], None, False
    for x, (ch, name) in enumerate(cells):
        if ch == "":
            continue
        if name != style:
            out.append("\x1b[0m" + codes.get(name, ""))
            style = name
        if jump:
            out.append(f"\x1b[{x + 1}G")
        out.append(ch)
        jump = unicodedata.east_asian_width(ch[0]) == "A" or len(ch) > 1
    return "".join(out) + "\x1b[0m"
