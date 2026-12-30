"""agy、codex 有没有在干活。watch.py（等它跑完）和 status.py（查状态）共用。

动静：登记、步骤、心跳、日志、输出这些文件的最后修改时间（负责人还算上正在跑的分身）；
watch.py 每轮另外采样进程组的 CPU，安静了一阵再看网络收到的字节，在涨也算动静。
在等别的任务：同一目录有别的 agy 在跑、重活队列有别人在跑、内存紧在等，这时不算没动静。
AGY_IDLE：连续多少分钟没动静、又不在等别的任务，就算疑似卡住（默认 30）。"""
import glob
import hashlib
import json
import math
import os
import re
import shlex
import time

import gate
import plat
import session
import settings

RUNS = plat.join(session.HOME, "runs")


def _idle_minutes():
    val = settings.get_value("AGY_IDLE")
    try:
        m = float(val)
        return m if math.isfinite(m) and m > 0 else float(settings.SPEC_BY_KEY["AGY_IDLE"]["default"])
    except (TypeError, ValueError):
        return float(settings.SPEC_BY_KEY["AGY_IDLE"]["default"])


IDLE = _idle_minutes() * 60
HINT = IDLE / 3  # 安静超过它，状态里提示「可能在长时间思考」


def command(name):
    """给人照抄的脚本路径，用正斜杠，Git Bash 和 PowerShell 都能跑。项目路径带空格时改用技能目录里的链接，免得还要加引号。"""
    here = os.path.dirname(os.path.realpath(__file__))
    if " " in here:
        for host in (".claude", ".codex", ".gemini"):
            link = plat.join(os.path.expanduser("~"), host, "skills", "agy", "scripts")
            if os.path.realpath(link) == here and " " not in link:
                here = link
                break
    path = plat.slash(plat.join(here, name + ".exe"))
    return f'"{path}"' if " " in path else path


def read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def dur(sec):
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec}s"
    m = sec // 60
    if m < 60:
        return f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h {m}m" if m else f"{h}h"


def rec_path(code):
    return plat.join(RUNS, code + ".rec")


def load_runs():
    out = []
    for p in glob.glob(plat.join(RUNS, "*.rec")):
        r = session.load(p)
        r["code"] = os.path.basename(p)[:-4]
        out.append(r)
    return out


def steps(code):
    """agy 的步骤记录（stream.py 写的），同一步的开始、结束合成一条。"""
    items, order = {}, []
    try:
        with open(plat.join(RUNS, code + ".steps"), encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                i = e.get("i")
                if i not in items:
                    items[i] = {}
                    order.append(i)
                items[i].update(e)
    except OSError:
        pass
    return [items[i] for i in order]


def log_path(r):
    st, b = r.get("state", ""), r.get("batch", "")
    if not st or not b:
        return ""
    if r.get("kind") == "ask":
        return plat.join(st, "ask", f"{r.get('code') or b}.log")
    return plat.join(st, b + (".codex.log" if r.get("kind") == "codex" else ".log"))


def files(r):
    fs = [plat.join(RUNS, r.get("code", "") + ext) for ext in (".rec", ".steps", ".beat")]
    return fs + [p for p in (log_path(r), r.get("out", "")) if p]


def mtime(paths):
    t = 0.0
    for p in paths:
        try:
            t = max(t, os.path.getmtime(p))
        except OSError:
            pass
    return t


def live_workers(r, runs):
    return [k for k in runs if k.get("parent") == r.get("code") and "end" not in k
            and session.alive(k.get("pid", ""))]


def last_activity(r, runs):
    """文件层面的最后一次动静（负责人算上正在跑的分身）。"""
    t = mtime(files(r))
    for k in live_workers(r, runs):
        t = max(t, mtime(files(k)))
    return t


def holder(lock):
    """锁现在谁拿着：(pid, 说明)；没人拿、或拿着的进程已经不在，返回两个空串。"""
    pid = read_text(plat.join(lock, "pid"))
    if pid and plat.same_proc(pid, read_text(plat.join(lock, "born"))):
        return pid, read_text(plat.join(lock, "who"))
    return "", ""


def waiting_for(r):
    """在等别的任务就返回说明（限流、排队、重活、内存），否则返回空串。"""
    pid = r.get("pid", "")
    if "end" in r or not session.alive(pid):
        return ""
    kind, _, wpid = r.get("wait", "").partition(":")
    if kind == "quota" and session.alive(wpid):
        qs = gate.quota_state(home=os.path.dirname(RUNS))
        if qs and qs["phase"] == "wait":
            return f"quota backoff, resuming at {time.strftime('%H:%M', time.localtime(qs['until']))}"
        return ""
    if kind == "net" and session.alive(wpid):
        return "waiting for network"
    if r.get("kind") == "ask" and "run" not in r:
        return "queued: waiting for ask slot"
    if r.get("kind") not in ("codex", "ask") and "run" not in r:
        lock = plat.join(session.HOME, "locks",
                            "root-" + hashlib.sha1(r.get("root", "").encode()).hexdigest()[:16])
        hp, who = holder(lock)
        return f"queued: {who} running in same directory" if hp and hp != pid else ""
    if kind and session.alive(wpid):
        tk = gate.ticket(wpid, home=os.path.dirname(RUNS))
        if tk and tk.get("state") == "w":
            return f"waiting for heavy queue: {tk.get('why') or 'queued'}"
        if kind == "heavy":
            hp, who = holder(plat.join(session.HOME, "heavy.lock"))
            if hp and hp != wpid:
                return f"waiting for heavy queue: {who}"
        elif kind == "mem":
            return "waiting for memory"
    return ""


def procs(roots):
    """这些进程和它们的所有子孙：[(pid, CPU 秒, 名字)]。"""
    table = plat.proc_table()
    pids = set()
    for p in roots:
        if str(p).isdigit():
            pids |= plat.tree(p, table)
    return [(p, plat.cpu_time(p), plat.proc_name(p)) for p in sorted(pids)]


running = plat.alive


def net_in(pids):
    """这些进程累计的读入和其他 I/O 字节。Windows 查不到单个进程的网络流量，但收发网络数据都算在里面；看不到返回 None。"""
    return plat.io_bytes(pids)


_AGY_FAST_MCP_RE = re.compile(r"/agy-fast/(?:[^/]+/)*mcp-server\.mjs$")


def is_resident_plugin(args):
    """仅对明确识别的 agy 常驻 MCP 插件返回 True；分不清一律返回 False。"""
    if not args or not args.strip():
        return False
    s = args.strip().replace("\\", "/")
    try:
        toks = shlex.split(s)
    except ValueError:
        return False
    if not toks:
        return False
    exe = os.path.basename(toks[0]).lower().removesuffix(".exe")
    if exe == "magpie" and len(toks) >= 2 and toks[1] == "mcp":
        return True
    if exe == "node" and len(toks) == 2 and ".." not in toks[1].split("/") and _AGY_FAST_MCP_RE.search(toks[1]):
        return True
    return False


def _live_under(table, root):
    """root 的子孙里除常驻插件外还活着的进程号集合；root 不在进程表里返回 None。conhost 是系统给控制台程序配的，不算。"""
    pids = plat.tree(root, table)
    if not pids:
        return None
    return {p for p in pids if p != root and plat.proc_name(p) not in ("", "conhost") and not is_resident_plugin(plat.cmdline(p))}


def has_bg_descendants(root_pid):
    """检查 agy 的子孙（及同进程组）进程里除常驻插件外是否还有活进程。

    返回 True（仍有活任务或分不清是否常驻）、False（仅剩常驻插件或无活进程）、None（无法查看进程表）。
    """
    if not str(root_pid).isdigit():
        return None
    live = _live_under(plat.proc_table(), int(root_pid))
    return None if live is None else bool(live)


def _log_waiting_bg_tasks(log_path, step_mtime=0.0):
    """日志尾部是否显示 agy 正在等后台任务结束（且晚于最近一步变更）。"""
    if not log_path or not os.path.exists(log_path):
        return False
    try:
        log_mt = os.path.getmtime(log_path)
        if step_mtime and log_mt + 1.0 < step_mtime:
            return False
        with open(log_path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 4096))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return False
    for raw in reversed(lines[-20:]):
        st = raw.strip()
        if not st:
            continue
        m = re.search(r"waiting for (\d+) background task\(s\) to finish", st, re.I)
        if m:
            return int(m.group(1)) > 0
        if st.startswith("end "):
            return False
    return False


def _waiting_bg(r, log_file="", runs_dir=None):
    """agy 的日志是否已声明只在等后台任务（且之后没有新步骤）。"""
    try:
        step_mt = os.path.getmtime(plat.join(runs_dir or RUNS, (r.get("code") or "?") + ".steps"))
    except OSError:
        step_mt = 0.0
    return _log_waiting_bg_tasks(log_file or log_path(r), step_mtime=step_mt)


def _has_open_step(step_list):
    return any("t" in s and "e" not in s and "x" not in s for s in step_list)


TIMER_SLACK = 60.0  # 闹钟过了点，再给 agy 这么多秒醒过来


def _timer_on(step_list, since):
    """这次 agy 启动后（since）定的闹钟还没到点。它在 agy 里面，没有命令进程，到点会自己把 agy 叫醒；
    上一次 agy 留下的已经跟着进程没了。日志里那行「waiting for…」每次启动只写一回，不能拿来当条件。"""
    now = time.time()
    return any("e" not in s and s.get("timer") and int(since) <= (s.get("t") or 0)
               and now < s["t"] + s["timer"] + TIMER_SLACK for s in step_list)


def has_active_work(r, runs=None, step_list=None, log_file="", agy_pid=None, runs_dir=None, since=None):
    """6 分钟守护用：在排队、等重活、等内存、等限流，有活着的分身，自己定的闹钟没到点，
    或没结束的步骤、后台任务确有命令进程在跑。since 是这次 agy 启动的时间，不给就不看闹钟。"""
    if waiting_for(r):
        return True
    if runs and live_workers(r, runs):
        return True
    step_list = steps(r.get("code", "")) if step_list is None else step_list
    if since is not None and _timer_on(step_list, since):
        return True
    if not _has_open_step(step_list) and not _waiting_bg(r, log_file, runs_dir):
        return False
    # 步骤没有结束标记不等于在忙：标记会丢，工具也会挂在 agy 里，都以真实的命令进程为准。
    # 除了闹钟，不带命令进程的工具步骤实测最长 3 分钟，够不着守护的 6 分钟。
    return has_bg_descendants(agy_pid if agy_pid is not None else r.get("pid")) is not False


def command_pids(rs):
    """30 分钟提醒用：这些 agy 运行里，没结束的步骤还有哪些命令进程活着（没有就是空集）。

    日志已声明只在等后台任务的不算，照样到点提醒。看不到进程表、或老登记没写 agy_pid 时返回 None，按还在忙处理。
    """
    live, table = set(), None
    for r in rs:
        if not _has_open_step(steps(r.get("code", ""))) or _waiting_bg(r):
            continue
        table = table or plat.proc_table()
        if not r.get("agy_pid", "").isdigit():
            return None
        live |= _live_under(table, int(r["agy_pid"])) or set()
    return live


def resume_hint(r):
    if r.get("kind") == "ask":
        return f"{command('ask')} --resume {r.get('code', '<id>')} '<follow-up>'"
    if r.get("kind") == "codex":
        return f"{command('plan')} {r.get('batch', '<name>')} --resume"
    return f"{command('agy-run')} <new-batch> --resume {r.get('batch', '<batch>')}"
