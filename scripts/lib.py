"""派活、审核、出方案、提问、分身、重活几个入口共用的：状态目录、设置、全机登记、锁、记账、拦推送、脱离运行。

全机登记放在 AGY_HOME（默认 ~/.local/state/agy）：runs/ 每次运行一份登记，locks/ 同目录锁，wt/ 分身的工作目录。"""
import contextlib
import hashlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import plat  # noqa: E402

HOME = plat.slash(os.environ.get("AGY_HOME") or os.path.expanduser("~/.local/state/agy"))
os.environ["AGY_HOME"] = HOME
import activity  # noqa: E402
import rework  # noqa: E402
import session  # noqa: E402
import settings  # noqa: E402
import watch  # noqa: E402

RUNS = HOME + "/runs"
SCRIPTS = plat.SCRIPTS
SKILL = os.path.dirname(SCRIPTS)


def say(*lines):
    for x in lines:
        print(x, flush=True)


def die(*lines, code=2):
    say(*lines)
    sys.exit(code)


def read(path):
    try:
        return plat.read_text(path)
    except OSError:
        return ""


def load_json(path):
    try:
        d = json.loads(plat.read_text(path))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def call(main, *args):
    """在本进程里跑别的模块的命令入口，返回 (退出码, 打印的内容)。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = main([str(a) for a in args])
    return rc, buf.getvalue().rstrip("\n")


def now():
    return int(time.time())


def stamp(fmt="%Y-%m-%d %H:%M:%S"):
    return time.strftime(fmt)


# ---- 登记 ----

def rec_path(code):
    return f"{RUNS}/{code}.rec"


def rec(code, *pairs, **kv):
    """往登记里追加 键=值（同一个键以最后一行为准）。"""
    plat.append(rec_path(code), "".join(f"{k}={v}\n" for k, v in [*pairs, *kv.items()]))


def get(code, key=None):
    d = session.load(rec_path(code))
    return d if key is None else d.get(key, "")


def has(code, key):
    return key in session.load(rec_path(code))


def new_code(prefix):
    """新编号：前缀（a 是 agy，c 是 codex，q 是提问）加全机递增的数字；同时建好空的登记文件。"""
    os.makedirs(RUNS, exist_ok=True)
    with plat.locked(f"{HOME}/seq.lck"):
        n = int(read(f"{HOME}/seq").strip() or 0) + 1
        while os.path.exists(rec_path(f"{prefix}{n}")):
            n += 1
        plat.write_text(f"{HOME}/seq", f"{n}\n")
        open(rec_path(f"{prefix}{n}"), "w").close()
    return f"{prefix}{n}"


def rec_me(code):
    """登记本进程是跑这个编号的。"""
    rec(code, born=plat.born(os.getpid()), pid=os.getpid())


def who_am_i():
    """当前会话和分组，规则见 session.py。note 是并进别的组时的说明，如「，侧边聊天派的」。"""
    me = session.who()
    group = me["group"] or "terminal"
    note = {"side": "，侧边聊天派的", "child": "，子会话派的"}.get(me["kind"], "") if me["sid"] and group != me["sid"] else ""
    return {"group": group, "by": me["sid"], "via": me["kind"], "host": me["host"],
            "client": me["client"] or ("terminal" if group == "terminal" else ""), "label": session.label(group, client=me["client"]), "note": note}


# --no-optional-locks：git status 会顺手刷新索引、占住 index.lock，正好撞上干活的 git add，它的提交就会失败
def git(root, *args):
    p = subprocess.run(["git", "--no-optional-locks", "-C", root, *args], capture_output=True, text=True, errors="replace")
    return p.stdout.strip() if p.returncode == 0 else ""


def git_ok(root, *args):
    return subprocess.run(["git", "--no-optional-locks", "-C", root, *args], capture_output=True).returncode == 0


def project_name(root):
    """项目名；在别的工作目录（git worktree）里时写成「仓库/目录」。"""
    here = os.path.basename(root)
    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    repo = os.path.basename(os.path.dirname(common))
    return here if repo in ("", here) else f"{repo}/{here}"


def title_of(path):
    """批次说明的标题：第一个 # 开头的行，去掉「本批任务：」。"""
    for m in re.finditer(r"(?m)^\s*#+\s*(.+?)\s*$", read(path)):
        t = re.sub(r"^本批任务[：:]\s*", "", m.group(1)).strip()
        if t:
            return t
    return ""


def ledger(state, kind, name, rc, tokens, note):
    rework.log(state, kind, name, str(rc), str(tokens), note)


# ---- 状态目录和设置 ----

def resolve_state():
    """返回 (仓库根, 状态目录, 设置)。设置按 项目 > 环境变量 > 全机 > 默认 算好；项目 config.zsh 里的其他项放进环境变量，后面的进程都看得到。"""
    if not os.environ.get("AGY_STATE") and os.environ.get("AGY_STATE_DIR"):
        os.environ["AGY_STATE"] = os.environ["AGY_STATE_DIR"]
    root, state = settings.find_project_state()
    if not root:
        die("请在 git 仓库里运行")
    root, state = plat.slash(root), plat.slash(state)
    os.makedirs(state, exist_ok=True)
    if state == f"{root}/.agy" and not os.path.exists(f"{state}/.gitignore"):
        plat.write_text(f"{state}/.gitignore", "*\n")
    extra, err = settings.read_config(state, root)
    if err:
        die(f"读取项目设置失败：{err}")
    for k, v in extra.items():
        if k not in settings.SPEC_BY_KEY and k != "AGY_HOME" and isinstance(v, str):
            os.environ[k] = v
    project, _ = settings.load_project_config(state, root)
    conf = dict(x.split("=", 1) for x in settings._env_lines(project_values=project) if "=" in x)
    conf["AGY_ADD_DIRS"] = extra.get("AGY_ADD_DIRS") or []
    return root, state, conf


def role(name, state, root, env=None, drop=()):
    project, _ = settings.load_project_config(state, root)
    project = {k: v for k, v in project.items() if k not in drop}
    info = settings.resolve_review_fast(project_values=project) if name == "reviewer-fast" else settings.resolve_role(name, env=env, project_values=project)
    return (info.get("tool") or "").lower(), info.get("model") or "", info.get("effort") or ""


def env_int(key, default):
    v = os.environ.get(key, "")
    return int(v) if v.isdigit() else default


def env_float(key, default):
    try:
        return float(os.environ.get(key, ""))
    except ValueError:
        return default


# ---- 给 agy 的环境 ----

def block_push():
    """agy 运行期间拦住 git push：推送地址一律改写到假的远程助手 agy-no-push，它只回一句「推送已被拦截」。
    只改当前进程的环境变量（agy 和它跑的命令都会继承），不动任何 git 配置；AGY_ALLOW_PUSH=1 时放行。"""
    if os.environ.get("AGY_ALLOW_PUSH") == "1":
        return
    n = env_int("GIT_CONFIG_COUNT", 0)
    for p in ("https://", "http://", "ssh://", "git@", "git://"):
        os.environ[f"GIT_CONFIG_KEY_{n}"] = "url.agy-no-push://.pushInsteadOf"
        os.environ[f"GIT_CONFIG_VALUE_{n}"] = p
        n += 1
    os.environ["GIT_CONFIG_COUNT"] = str(n)
    os.environ["PATH"] = os.path.join(SCRIPTS, "guard") + os.pathsep + os.environ.get("PATH", "")


def use_bin():
    """让 agy 找得到 agy-heavy 和 agy-fork。"""
    plat.ensure_launchers()
    os.environ["PATH"] = os.path.join(SCRIPTS, "bin") + os.pathsep + os.environ.get("PATH", "")


def reader_env():
    """审核、出方案、提问用的只读会话：不算在干活的那次运行里。"""
    return {k: v for k, v in os.environ.items() if k not in ("AGY_CODE", "AGY_ROLE", "AGY_BATCH")}


def agy_args(model, effort, conv="", timeout="0s", more=()):
    a = ["agy"]
    if model:
        a += ["--model", model]
    if effort:
        a += ["--effort", effort]
    a += ["--mode", "auto", "--dangerously-skip-permissions", "--print-timeout", timeout, "--output-format", "stream-json"]
    if conv:
        a += ["--conversation", conv]
    return [*a, *more]


def conv_from(json_path, code, fallback=""):
    """这次运行的会话：先看结果文件，没有就看登记。"""
    conv = str(load_json(json_path).get("conversation_id") or "").strip() or get(code, "conv")
    return conv if conv and conv != "?" else fallback


def token_text(usage, prev=None):
    tok = (usage or {}).get("total_tokens")
    return str(int(tok)) if isinstance(tok, (int, float)) and not isinstance(tok, bool) else "?"


def repo_snapshot(root, state):
    """仓库现在的样子（提交、改动，不含状态目录）压成一串，只读的会话前后各取一次来比；另返回有没有未提交的改动。"""
    top, st = os.path.realpath(root), os.path.realpath(state)
    try:
        rel = os.path.relpath(st, top)
    except ValueError:
        rel = ".."
    rel = "" if rel.startswith("..") else plat.slash(rel)

    def out(*args):
        p = subprocess.run(["git", "--no-optional-locks", "-C", root, *args], capture_output=True)
        return p.stdout if p.returncode == 0 else b""

    kept = []
    for line in out("status", "--porcelain=v1", "-uall").decode("utf-8", "replace").splitlines():
        path = line[3:].split(" -> ", 1)[-1].strip('"')
        if not (rel and (path == rel or path.startswith(rel + "/"))):
            kept.append(line)
    h = hashlib.sha256()
    h.update(b"HEAD\0" + out("rev-parse", "HEAD") + b"\0")
    h.update(b"ST\0" + "\n".join(sorted(kept)).encode("utf-8") + b"\0")
    h.update(b"DIFF\0" + out("diff") + b"\0")
    h.update(b"CACHED\0" + out("diff", "--cached") + b"\0")
    return h.hexdigest()


def run_claude(prompt, log, code, model, effort, out, sid="", resume="", web=False):
    """用只读的 claude 会话跑，返回 (退出码, token, 会话, 缓存读, 费用, 请求次数)。"""
    args = ["--out", out, "--log", log, "--beat", f"{RUNS}/{code}.beat", "--model", model, "--effort", effort]
    args += ["--resume", resume] if resume else ["--session-id", sid]
    p = child(plat.py("claude_ro.py", *args, *(["--web"] if web else [])), input=prompt)
    cells = (p.stdout.rstrip("\n").split("\t") + [""] * 5)[:5]
    return (p.returncode, *cells)


def run_codex(prompt, log, args, env=None):
    """跑一次 codex，说明从标准输入给；返回 (退出码, token, 会话)。"""
    head = plat.tool("codex")
    if head is None:
        plat.append(log, "codex not found\n")
        return 127, "?", ""
    with open(log, "ab") as f:
        rc = child([*head, *args, "-"], input=prompt, stdout=f, stderr=subprocess.STDOUT, env=env).returncode
    lines = read(log).splitlines()
    used = [lines[i + 1] for i, x in enumerate(lines[:-1]) if "tokens used" in x]
    conv = [x.split(":", 1)[1].strip() for x in lines if x.startswith("session id:")]
    return rc, (re.sub(r"\D", "", used[-1]) if used else "") or "?", conv[-1] if conv else ""


def child(argv, input=None, stdout=subprocess.PIPE, stderr=None, env=None):
    """跑一个子进程并等它，被停时连同它派生的一起停掉。"""
    p = plat.spawn_group(argv, stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                         env=env, text=True, encoding="utf-8", errors="replace")
    try:
        out, _ = p.communicate(input)
    finally:
        if p.poll() is None:
            plat.kill_group(p.pid)
            p.wait()
    return subprocess.CompletedProcess(argv, p.returncode, out or "")


def usage_note(code, cache_read, cost, calls):
    """记下 claude 报的缓存读和费用（别的工具没有），返回摘要里用的那句。"""
    if cache_read.isdigit():
        rec(code, cache_read=cache_read)
    if not re.fullmatch(r"\d+\.\d+", cost or ""):
        return ""
    rec(code, cost=cost)
    return f"（缓存读 {cache_read}，请求 {calls} 次，约 ${cost}）"


# ---- 锁 ----

def _lock_stale(d):
    """锁的主人不在了就算失效：进程没了；进程号已经是别的程序（强行结束或重启留下的锁）；建了目录却超过 1 分钟没写进程号。"""
    pid = read(d + "/pid").strip()
    if not pid:
        try:
            return time.time() - os.path.getmtime(d) > 60
        except OSError:
            return True
    return not plat.same_proc(pid, read(d + "/born").strip())


def try_lock(d, who):
    os.makedirs(os.path.dirname(d), exist_ok=True)
    with plat.locked(d + ".lck"):
        if os.path.isdir(d):
            if not _lock_stale(d):
                return False
            plat.rmtree(d)
        os.makedirs(d, exist_ok=True)
        for name, text in (("who", who), ("born", plat.born(os.getpid())), ("pid", os.getpid())):
            plat.write_text(f"{d}/{name}", f"{text}\n")
        return True


def take_lock(d, who):
    """拿不到就排队等，持有的进程不在了就清掉旧锁。who 是写给排队的人看的。"""
    told = False
    while not try_lock(d, who):
        if not told:
            say(f"排队：{read(d + '/who').strip()} 还在跑")
            told = True
        time.sleep(2)


def drop_lock(d):
    if read(d + "/pid").strip() == str(os.getpid()):
        plat.rmtree(d)


def root_lock_dir(root):
    """同一个目录同一时间只跑一个 agy；不同目录互不等待。"""
    return f"{HOME}/locks/root-{hashlib.sha1(root.encode()).hexdigest()[:16]}"


# ---- 脱离运行 ----

def hand_off(script, code, data):
    """把后一半交给脱离出去的进程跑，自己转去等它（转发输出、以它的退出码结束，长时间没动静先请人确认）。
    会话关掉、等它的进程整棵被停，都不影响它。脚本开头用 adopted() 拿回 data。"""
    given, out = f"{RUNS}/{code}.vars", f"{RUNS}/{code}.out"
    rec(code, out=out)
    plat.write_text(given, json.dumps(data, ensure_ascii=False))
    plat.spawn_detached(plat.py(script), out=out, env={**os.environ, "AGY_INNER": given}, cwd=os.getcwd())
    end = time.time() + 30
    while not get(code, "pid"):
        if time.time() > end:
            rec(code, end=now(), rc=1)
            die(f"没能启动（{code}），看 {out}", code=1)
        time.sleep(0.1)
    activity.IDLE = activity._idle_minutes() * 60
    sys.exit(watch.wait_run(code))


def adopted():
    """脱离出去的后一半在这里拿回前一半准备好的数据；不是后一半返回 None。"""
    given = os.environ.pop("AGY_INNER", "")
    if not given:
        return None
    with open(given, encoding="utf-8") as f:
        data = json.load(f)
    plat.remove(given)
    return data


def on_stop(codes):
    """agyctl stop 在登记里写 stopped=，这里看到就结束，收尾交给各自的 finally。codes 是返回编号列表的函数。"""
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(130))
    plat.watch_stop(lambda: [rec_path(c) for c in codes()])


def check_stopped(codes):
    if any(has(c, "stopped") for c in codes):
        sys.exit(130)


def guarded(work, finish):
    """跑 work()，不管怎么结束都用真正的退出码调一次 finish(退出码)，再退出。"""
    code = 1
    try:
        code = work() or 0
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 0 if e.code is None else 1
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        finish(code)
    sys.exit(code)


def power_hint():
    """没插电时提醒一行：防睡眠只防闲置，没电、合盖照样会睡。写上几点：放后台跑的，老板常常做完才看到这一行。"""
    left = plat.on_battery()
    if left is not None:
        say(f"电脑没插电（{stamp('%H:%M')} 剩 {left}%）：没电或合上盖子电脑会睡，所有批次都停。请转告用户插上电源、别合盖。")
