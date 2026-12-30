"""重活全机排队（agy 里叫 agy-heavy）：经 gate.py 按本机余量排队放行，能并行就并行，内存紧时先等；gate.py 出意外时退回一次只跑一个。
--solo 表示独占全机（在跑为 0 才放，它跑的时候不放别的）。
退出码就是命令自己的退出码；只有一种例外：干活的有还没看过的插话，先把插话给它看，命令不跑，退出码 75。
用法：agy-heavy [--solo] <命令> [参数…]"""
import os
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gate  # noqa: E402
import plat  # noqa: E402
import session  # noqa: E402

USAGE = "用法：agy-heavy [--solo] <命令> [参数…]  按本机余量排队放行，能并行就并行；--solo 表示独占全机。退出码是命令自己的。"


def note_wait(what):
    """记进这一批的登记：在等重活队列还是内存，空的表示不等了。等它的脚本靠这个分清「在等别的任务」和「没动静」。"""
    code = os.environ.get("AGY_CODE")
    path = os.path.join(session.HOME, "runs", f"{code}.rec")
    if code and os.path.isfile(path):
        plat.append(path, f"wait={what}\n")


def inbox():
    """干活的插话文件。标准错误进了文件或 NUL 的（外层脚本收走的），打印了它也看不到：插话留着不动，也不提醒。"""
    state, batch = os.environ.get("AGY_STATE_DIR"), os.environ.get("AGY_BATCH")
    if os.environ.get("AGY_HEAVY_HELD") == "1" or not state or not batch or not plat.stderr_seen():
        return ""
    return f"{state}/{batch}.inbox.md"


def hand_notes(path):
    """跑重活前，先看有没有没看过的插话：等它自己想起来看，常常已经白跑了一大轮。
    先挪走再打印，同一段只拦一次；挪不动就照常跑，不会卡死。写到标准错误：标准输出常被收走。"""
    if not path or not os.path.isfile(path) or not os.path.getsize(path):
        return
    got = f"{path}.{os.getpid()}"
    try:
        plat.replace(path, got)
    except OSError:
        return
    with open(got, encoding="utf-8", errors="replace") as f:
        text = f.read()
    print(text, file=sys.stderr)
    plat.append(path + ".seen", text)
    plat.remove(got)
    print(f"这条命令没有执行（退出码 75）：上面是刚到的插话，先照做；做完还需要跑，再跑一次同样的命令。原文在 {path}.seen，不用改名。", file=sys.stderr)
    sys.exit(75)


def start(argv):
    """按命令名找程序；.ps1 和 .sh 各自找解释器，和在终端里直接敲它一样能跑。"""
    head = plat.tool(argv[0])
    if head is None and os.path.isfile(argv[0]):
        head = [os.path.abspath(argv[0])]
    if head is None:
        print(f"agy-heavy: 找不到命令：{argv[0]}", file=sys.stderr)
        sys.exit(127)
    ext = os.path.splitext(head[0])[1].lower()
    if ext == ".ps1":
        head = [plat.tool("pwsh")[0] if plat.tool("pwsh") else "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", head[0]]
    elif ext == ".sh":
        head = [(plat.tool("bash") or ["bash"])[0], plat.slash(head[0])]
    return plat.spawn_group([*head, *argv[1:]], stdin=subprocess.DEVNULL if sys.stdin is None or sys.stdin.isatty() else None)


def main(argv):
    if argv[:1] in (["-h"], ["--help"]):  # 只看用法不排队
        print(USAGE)
        return 0
    solo = argv[:1] == ["--solo"]
    argv = argv[1:] if solo else argv
    if not argv:
        print(USAGE)
        return 2
    notes = inbox()
    if os.environ.get("AGY_HEAVY_HELD") == "1":  # 已经在别的 agy-heavy 里面就直接跑
        return start(argv).wait()
    hand_notes(notes)
    me, root, old_lock = os.getpid(), os.environ.get("AGY_ROOT") or plat.slash(os.getcwd()), ""
    try:
        note_wait(f"mem:{me}")
        try:
            rc = gate.main(["gate.py", "enter", str(me), *(["--solo"] if solo else []), "--root", root, "--", *argv])
        except Exception as e:
            print(f"agy-heavy: 排队出错，改成一次只跑一个：{type(e).__name__}: {e}", file=sys.stderr)
            rc = 1
        if rc >= 128:
            return rc
        if rc:
            import lib
            note_wait(f"heavy:{me}")
            lib.take_lock(f"{lib.HOME}/heavy.lock", f"{os.environ.get('AGY_CODE') or session.caller_label()}：{' '.join(argv)[:80]}（{time.strftime('%H:%M')} 开始）")
            old_lock = f"{lib.HOME}/heavy.lock"
        note_wait("")
        hand_notes(notes)  # 排队的时候也可能来了插话
        os.environ["AGY_HEAVY_HELD"] = "1"
        begin = time.monotonic()
        p = start(argv)
        signal.signal(signal.SIGINT, signal.SIG_IGN)  # 命令和我们在同一个控制台，Ctrl+C 由它自己处理，等它退
        rc = p.wait()
        used = plat.group_usage(p)
        if used and 0 <= rc < 127:
            gate.record_cost(root, argv, {**used, "wall": time.monotonic() - begin})
        if notes and os.path.isfile(notes) and os.path.getsize(notes):  # 跑的时候来的只提醒，不改命令自己的退出码
            print(f"来了新插话，接着做之前先看：{notes}", file=sys.stderr)
        return rc
    finally:
        gate.leave(me)
        if old_lock:
            lib.drop_lock(old_lock)


if __name__ == "__main__":
    plat.setup()
    sys.exit(main(sys.argv[1:]))
