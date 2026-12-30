"""一批任务现在真正在跑的程序：进程、CPU、内存、开了多久、监听端口和所在目录。只看不动。"""
import os
import re
import time

import psutil

import activity
import plat


# agy-heavy 自己的两层（启动器和 Python），列出来只是噪音
_WRAPPER = re.compile(r'^"?(?:[^"]*/)?(?:agy-heavy\.exe|python[\w.]*"? -X utf8 -I "?(?:[^"]*/)?(?:agy-heavy\.exe|heavy\.py))"?(?=\s|$)', re.I)
_SHELL_SCRIPT = re.compile(r'^(?:"[^"]*/|\S*/)?(?:zsh|bash|sh|pwsh|powershell)(?:\.exe)?"?\s+(?:-File\s+)?(?!-)(\S*/)([^\s/]+)(?=\s|$)', re.I)


def tree(rows, root):
    """root 下面的进程，按父子顺序排好并带上层级；常驻插件（连同它的子进程）不算。rows 是 {进程号: {...}}。"""
    kids = {}
    for r in rows.values():
        kids.setdefault(r["ppid"], []).append(r["pid"])
    if root not in rows:
        return []
    out, seen = [], {root}

    def walk(pid, depth):
        for k in sorted(kids.get(pid, [])):
            if k in seen:
                continue
            seen.add(k)
            if activity.is_resident_plugin(rows[k]["cmd"]) or rows[k]["cmd"].lower().rstrip('"').endswith("conhost.exe") or "conhost.exe 0x" in rows[k]["cmd"]:
                continue
            if _WRAPPER.search(rows[k]["cmd"]):
                walk(k, depth)
                continue
            out.append(dict(rows[k], depth=depth))
            walk(k, depth + 1)

    walk(root, 0)
    # 父进程已经退出的（放到后台的服务）也算这批的
    for pid in sorted(rows):
        if pid not in seen and rows[pid]["ppid"] not in rows:
            seen.add(pid)
            if not activity.is_resident_plugin(rows[pid]["cmd"]):
                out.append(dict(rows[pid], depth=0))
                walk(pid, 1)
    return out


def _row(pid, now):
    try:
        p = psutil.Process(pid)
        with p.oneshot():
            t = p.cpu_times()
            return {"pid": pid, "ppid": p.ppid(), "rss": p.memory_info().rss, "sec": max(0, int(now - p.create_time())),
                    "cmd": plat.cmdline(pid), "used": t.user + t.system, "at": now}
    except psutil.Error:
        return None


def _cwd(pid):
    try:
        return plat.slash(psutil.Process(pid).cwd()).rstrip("/")
    except (psutil.Error, OSError):
        return ""


def _listening(pids):
    """{进程号: [监听地址]}；查不到返回 None。"""
    try:
        conns = psutil.net_connections("tcp")
    except (psutil.Error, OSError):
        return None
    ports = {}
    for c in conns:
        if c.status != psutil.CONN_LISTEN or c.pid not in pids:
            continue
        host = {"127.0.0.1": "localhost", "::1": "localhost", "0.0.0.0": "*", "::": "*"}.get(c.laddr.ip, c.laddr.ip)
        got = ports.setdefault(c.pid, [])
        if str(c.laddr.port) not in [a.rsplit(":", 1)[-1] for a in got]:
            got.append(f"{host}:{c.laddr.port}")
    return ports


def snapshot(rec, prev=()):
    """一批的进程列表；已经结束或看不到进程表时返回空列表。prev 是上一次的结果：算这段时间的 CPU，查不到端口时沿用它的。"""
    root = str(rec.get("agy_pid") or "")
    if not root.isdigit():
        root = str(rec.get("pid") or "")
    if not root.isdigit():
        return []
    now = time.time()
    rows = {p: row for p in plat.tree(root) if (row := _row(p, now))}
    out = tree(rows, int(root))
    old = {r["pid"]: r for r in prev or ()}
    ports = _listening({r["pid"] for r in out}) if out else {}
    for r in out:
        was = old.get(r["pid"]) or {}
        since, used = (was["at"], was["used"]) if was.get("at", now) < now else (now - max(1, r["sec"]), 0.0)
        r["cpu"] = max(0.0, r["used"] - used) / (now - since) * 100
        r["cwd"] = _cwd(r["pid"]) or was.get("cwd", "")
        r["ports"] = was.get("ports", []) if ports is None else ports.get(r["pid"], [])
    return out


def mem_text(n):
    mb = n / 1048576.0
    if mb >= 1024:
        return f"{mb / 1024:.1f} GB"
    return f"{mb:.0f} MB" if mb >= 1 else "<1 MB"


def tidy(cmd, cwd=""):
    """命令写短一点：程序只留名字，所在目录下的路径写相对的，别处的长路径只留文件名。"""
    s = plat.slash(cmd)
    m = _SHELL_SCRIPT.match(s)
    if m:
        s = m.group(2) + s[m.end():]
    else:
        m = re.match(r'"([^"]*)"|(\S+)', s)
        if m:
            head = m.group(1) or m.group(2) or ""
            s = re.sub(r"\.exe$", "", os.path.basename(head) or head, flags=re.I) + s[m.end():]
    if len(cwd) > 1:
        s = re.sub(re.escape(cwd.rstrip("/") + "/"), "", s, flags=re.I)
    home = plat.slash(os.path.expanduser("~")) + "/"
    s = re.sub(r'(?<=[\s"])(?:~|[A-Za-z]:|/[^\s/"]+)/(?:[^\s/"]+/)+(?=[^\s/"]+)', "…/", s)
    return s.replace(home, "~/")
