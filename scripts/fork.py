"""负责人 agy 把大活拆给分身并行（agy 里叫 agy-fork）。每个分身有自己的工作目录和分支，互不干扰；
分身是新开的 agy 会话，登记在同一组里，/agy status 能看到。
用法（只能在 agy 运行中由负责人调用）：
  agy-fork start <名> [<名>…]   按 <状态目录>/<本批>-<名>.md 开分身，从当前提交开始（同时最多按 AGY_MAX_WORKERS 与档位计算）
  agy-fork wait                 等本批的分身都结束，列出每个的结果、分支和汇报
  agy-fork clean                收掉已合并的分身（删工作目录和分支）；没合并的、有未提交改动的留着"""
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402
import gate  # noqa: E402
import plat  # noqa: E402
import settings  # noqa: E402
from lib import die, rec, say  # noqa: E402

USAGE = "用法：agy-fork start <名>… | wait | clean"


def running(r):
    """分身还在跑：没写结束，进程还在；刚开还没登记进程的，1 分钟内也算。"""
    if "end" in r:
        return False
    if not r.get("pid"):
        return time.time() - os.path.getmtime(lib.rec_path(r["code"])) < 60
    return plat.alive(r["pid"])


def took(a, b):
    d = int(b) - int(a)
    return f"{d} 秒" if d < 60 else f"{d // 60} 分钟"


class Forks:
    def __init__(self):
        e = os.environ
        if not all(e.get(k) for k in ("AGY_CODE", "AGY_STATE_DIR", "AGY_BATCH", "AGY_ROOT")):
            die("agy-fork 只能在 agy 运行中由负责人调用")
        if e.get("AGY_ROLE") == "worker":
            die("分身不能再拆；把这一块自己做完")
        self.lead, self.state, self.batch, self.root = e["AGY_CODE"], e["AGY_STATE_DIR"], e["AGY_BATCH"], e["AGY_ROOT"]

    def mine(self):
        rs = [r for r in lib.activity.load_runs() if r.get("parent") == self.lead and r.get("name")]
        return sorted(rs, key=lambda r: int(r["code"][1:]))

    def has_branch(self, br):
        return lib.git_ok(self.root, "show-ref", "-q", "--verify", f"refs/heads/{br}")

    def start(self, names):
        if not names:
            die("用法：agy-fork start <名> [<名>…]")
        project, _ = settings.load_project_config(self.state, self.root)
        want = settings.get_value("AGY_MAX_WORKERS", project_values=project)
        try:
            most, why = gate.forks(want)
        except (OSError, ValueError):  # 机器状态读不出来
            most, why = int(want) if want.isdigit() else 3, ""
        busy = sum(running(r) for r in self.mine())
        if busy + len(names) > most:
            die(f"同时最多 {most} 个分身（现在有 {busy} 个在跑{'，' + why if why else ''}）")
        if lib.git(self.root, "status", "--porcelain", "--untracked-files=no"):
            die("当前目录有未提交的改动。先提交（只提交本任务的），分身从当前提交开始")
        for n in names:
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", n):
                die(f"名字只用小写字母、数字和横杠：{n}")
            if not lib.size(f"{self.state}/{self.batch}-{n}.md"):
                die(f"缺少分身说明：{self.state}/{self.batch}-{n}.md")
            if os.path.exists(f"{self.state}/{self.batch}-{n}.json"):
                die(f"名字 {n} 这一批已经用过，换一个")
            if self.has_branch(f"agy/{self.batch}-{n}"):
                die(f"分支 agy/{self.batch}-{n} 已经存在，换个名字")
        os.makedirs(f"{lib.HOME}/wt", exist_ok=True)
        for n in names:
            wt, br = f"{lib.HOME}/wt/{self.lead}-{n}", f"agy/{self.batch}-{n}"
            if not lib.git_ok(self.root, "worktree", "add", "-q", "-b", br, wt, "HEAD"):
                die(f"开工作目录失败：{n}", code=1)
            code = lib.new_code("a")
            rec(code, name=n, branch=br, wt=wt, parent=self.lead)
            env = {k: v for k, v in os.environ.items() if k != "AGY_CODE"}
            env.update(AGY_NEW_CODE=code, AGY_ROLE="worker", AGY_PARENT=self.lead, AGY_STATE=self.state)
            # 单独运行：负责人的命令被收掉时，分身照样跑完
            plat.spawn_detached(plat.py("agy_run.py", f"{self.batch}-{n}"), out=f"{self.state}/{self.batch}-{n}.run.txt", env=env, cwd=wt)
            say(f"{n}：分身 {code}，分支 {br}，工作目录 {wt}")
        say(f"都从 {lib.git(self.root, 'rev-parse', '--short', 'HEAD')} 开始。你可以自己做其中一块，做完运行 agy-fork wait 等它们。")

    def wait(self):
        if not self.mine():
            die("这一批没有分身", code=0)
        while any(running(r) for r in self.mine()):
            time.sleep(lib.env_float("AGY_FORK_POLL", 5))
        for r in self.mine():
            n, br, wt = r["name"], r.get("branch", ""), r.get("wt", "")
            line = f"{n}（{r['code']}）：exit={r.get('rc') or '没启动'}"
            if r.get("run") and r.get("end"):
                line += f"，用时 {took(r['run'], r['end'])}"
            line += f"，token {r.get('tokens', '')}"
            if self.has_branch(br):
                line += f"，分支 {br} 比当前多 {lib.git(self.root, 'rev-list', '--count', f'HEAD..{br}')} 个提交"
            if os.path.isdir(wt):
                left = len(lib.git(wt, "status", "--porcelain").splitlines())
                if left:
                    line += f"，工作目录还有 {left} 个未提交改动（{wt}）"
            say(line)
            path = f"{self.state}/{self.batch}-{n}"
            if lib.size(path + ".out.md"):
                say(f"  汇报：{path}.out.md")
            if lib.size(path + ".ask.md"):
                say(f"  它有问题：{path}.ask.md")
            if not r.get("rc"):
                say(f"  没启动成功，看 {path}.run.txt")
        say("下一步：看汇报和 git log / git diff，没问题就逐个 git merge --no-ff <分支>，解决冲突；合并完运行 agy-fork clean。")

    def clean(self):
        for r in self.mine():
            n, br, wt = r["name"], r.get("branch", ""), r.get("wt", "")
            if running(r):
                say(f"{n}：还在跑，先不收")
            elif self.has_branch(br) and not lib.git_ok(self.root, "merge-base", "--is-ancestor", br, "HEAD"):
                say(f"{n}：分支 {br} 还没合并，留着")
            elif os.path.isdir(wt) and not lib.git_ok(self.root, "worktree", "remove", wt):
                say(f"{n}：工作目录有未提交改动，留着：{wt}")
            else:
                lib.git_ok(self.root, "branch", "-q", "-d", br)
                say(f"{n}：已收掉")
        lib.git_ok(self.root, "worktree", "prune")


def main(argv):
    f = Forks()
    if argv[:1] == ["start"]:
        f.start(argv[1:])
    elif argv == ["wait"]:
        f.wait()
    elif argv == ["clean"]:
        f.clean()
    else:
        die(USAGE)


if __name__ == "__main__":
    plat.setup()
    main(sys.argv[1:])
