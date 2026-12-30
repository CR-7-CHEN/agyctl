"""出方案（只读）：按 planner 设置解析工具（agy / codex / claude），
读 <状态目录>/<名>.md，方案写到 <名>.plan.md，解析 <!-- BATCH: ... --> 存成 <批次名>.md。
登记一个 c 开头的编号，/agy status 里能看到；摘要严格不超过 15 行。
用法：
  plan.exe <名>            出方案
  plan.exe <名> --resume   接着上次中断的会话做完（会话 ID 从 <名>.codex.log 里取）
  plan.exe <名> --inline --parent-code <编号>   返工换方案时 agy-run 用：在当前进程里跑完，登记在那个编号下面"""
import os
import re
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402
import boss_info  # noqa: E402
import plat  # noqa: E402
import watch  # noqa: E402
from lib import die, now, rec, say, stamp  # noqa: E402


def front(argv):
    root, state, _ = lib.resolve_state()
    if not argv:
        die("用法：plan.exe <名> [--resume]", code=1)
    name, rest = argv[0], list(argv[1:])
    ask, log = f"{state}/{name}.md", f"{state}/{name}.codex.log"
    if not lib.size(ask):
        die(f"缺少问题说明：{ask}")
    resume, sid, force, inline, parent = False, "", "", False, ""
    while rest:
        a = rest.pop(0)
        if a == "--resume":
            resume, text = True, lib.read(log)
            force = (re.findall(r"planner=([a-z]*)", text) or [""])[-1]
            sid = (re.findall(r"(?m)^session id: *(\S+)", text) or [""])[-1]
            if not sid:
                die(f"找不到上次的 {force or 'planner'} 会话：{log} 里没有 session id")
        elif a == "--inline":
            inline = True
        elif a == "--parent-code":
            if not rest:
                die("--parent-code 缺少参数")
            parent = rest.pop(0)
        else:
            die(f"不认识的参数：{a}")
    env = {**os.environ, "AGY_PLANNER": force} if force else None  # 续接的照上次用的工具，不管现在设的是什么
    planner, model, effort = lib.role("planner", state, root, env=env, drop=("AGY_PLANNER",) if force else ())
    if planner == "boss":
        die("编排设为跟随老板（boss），由当前老板会话自己出方案")
    if planner not in ("agy", "codex", "claude"):
        die(f"planner 必须是 boss、agy、codex 或 claude（当前：{planner}）")

    split = ("方案最后，请把能直接派发的批次说明用标记包裹（可多段；若几块可以同时做，请在各段说明的「并行」里写明）：\n"
             f"<!-- BATCH: {name}-1 -->\n...批次说明...\n<!-- END BATCH -->")
    if resume:
        prompt = f"上次的方案没出完就停了。接着做完：按原来的要求和格式，给出完整的方案。\n\n{split}"
    else:
        prompt = lib.read(f"{lib.SKILL}/references/codex-rules.md").rstrip("\n") + "\n\n"
        if not inline:  # 返工换方案只要方案本身，返工说明由 agy-run 写，不用再拆批次
            prompt += split + "\n\n"
            goal = lib.read(f"{state}/goal.md").rstrip("\n")
            if goal:  # 有总清单时，每批说明都要写对应哪几条，不写派不出去
                prompt += ("整件事的总清单在下面。每批说明第二行写「对应总清单：<做完这批就能打勾的序号>」，只做了一部分的写「3（部分）」，都不相关写「无」；"
                           "没打勾的都要有批次管到。先逐句核对「用户原话」：清单漏了、理解偏了的，写在方案最前面。总验收由脚本最后自动派，不用给它拆批。"
                           f"\n\n{goal}\n\n---\n\n")
        prompt += lib.read(ask).rstrip("\n")
    new_sid = ""
    if planner == "claude":
        prompt += "\n\n只能读文件和查资料，不能运行命令。"
        new_sid = "" if resume else str(uuid.uuid4())
    elif planner == "agy":
        prompt += "\n\n严格只读：不要修改、创建或删除任何文件，不要运行会改动仓库的命令，不要执行提交、推送、切分支或清理操作。"

    me, code, t = lib.who_am_i(), lib.new_code("c"), now()
    rec(code, kind="codex", role="codex", planner=planner, client=me["client"], group=me["group"], by=me["by"], via=me["via"], host=me["host"],
        batch=name, proj=os.path.basename(root), root=root, state=state, start=t, run=t, model=model, effort=effort, resume=sid)
    if sid or new_sid:
        rec(code, conv=sid or new_sid)
    if parent:
        rec(code, parent=parent)
        rec(parent, plan_code=code)
    boss_info.main(["record", lib.rec_path(code)])
    d = {"root": root, "state": state, "name": name, "planner": planner, "model": model, "effort": effort, "log": log, "sid": sid,
         "new_sid": new_sid, "resume": resume, "inline": inline, "prompt": prompt, "code": code}
    if not inline:
        say(f"{planner} 编号 {code}（组 {me['label']}{me['note']}）")
        lib.hand_off("plan.py", code, d)
    return d


def summary(planner, name, code, rc, sid, tok, state, plan_path, log_path, dirty):
    """把方案里的批次说明存成文件，返回不超过 15 行的摘要。"""
    valid_name = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
    batch_re = re.compile(r"<!--\s*BATCH:\s*([^\s>]+?)\s*-->[ \t]*\r?\n?(.*?)\r?\n?[ \t]*<!--\s*END BATCH\s*-->", re.DOTALL)

    created, skipped = [], []
    plan_text = ""
    if os.path.exists(plan_path):
        try:
            with open(plan_path, encoding="utf-8", errors="replace") as f:
                plan_text = f.read()
        except OSError:
            plan_text = ""

    if rc == 0 and plan_text:
        for m in batch_re.finditer(plan_text):
            bname = m.group(1).strip()
            body = m.group(2).strip() + "\n"
            if not valid_name.fullmatch(bname):
                skipped.append(f"{bname}(名非法)")
                continue
            if os.path.exists(os.path.join(state, f"{bname}.json")):
                skipped.append(f"{bname}(已有旧批次)")
                continue
            dst = os.path.join(state, f"{bname}.md")
            tmp = f"{dst}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(body)
            os.replace(tmp, dst)
            created.append(f"{bname}.md")

    lines = [
        f"{planner} {name}（{code}）exit={rc}{'（续接）' if sid else ''} 合计 token={tok or '?'}",
        f"方案：{plan_path}",
    ]
    if dirty:
        lines.append("警告：编排（agy）运行期间仓库被修改，已停止生成批次文件，请检查 git status。")
    if created:
        lines.append("批次：" + ", ".join(created))
    if skipped:
        lines.append("跳过：" + ", ".join(skipped))

    if rc != 0:
        if not dirty:
            try:
                with open(log_path, encoding="utf-8", errors="replace") as f:
                    tail = [x.rstrip("\n") for x in f.read().splitlines() if x.strip()][-3:]
                lines.extend(x[:160] for x in tail)
            except OSError:
                pass
        lines.append(f"没正常结束：用 plan.exe {name} --resume 接着那个会话做完。")
    elif plan_text:
        body_no_batch = batch_re.sub("", plan_text)
        excerpt = []
        in_conclusion = False
        for raw in body_no_batch.splitlines():
            s = raw.strip()
            if not s or s.startswith("<!--"):
                continue
            if re.match(r"^#{1,3}\s*1[\.、]?\s*结论", s) or re.match(r"^1[\.、]\s*结论", s):
                in_conclusion = True
                continue
            if in_conclusion and re.match(r"^(#{1,3}\s*)?[2-9][\.、]", s):
                break
            if s.startswith("#"):
                if in_conclusion:
                    break
                continue
            if in_conclusion or len(excerpt) < 5:
                excerpt.append(s[:160])
            if len(excerpt) >= 5:
                break
        if excerpt:
            lines.append("核心结论：")
            budget = max(0, 15 - len(lines))
            lines.extend(excerpt[:budget])

    return "\n".join(lines[:15])


class Plan:
    def __init__(self, d):
        self.__dict__.update(d)

    def finish(self, code):
        plat.remove(f"{self.state}/.{self.name}.agy-plan.json.tmp.{os.getpid()}")
        if not lib.has(self.code, "end"):
            rec(self.code, end=now(), rc=code)

    def run_agy(self, plan_file):
        """返回 (退出码, token, 会话, 仓库被改没有)。"""
        out_json = f"{self.state}/.{self.name}.agy-plan.json.tmp.{os.getpid()}"
        before = lib.repo_snapshot(self.root, self.state)
        lib.use_bin()
        rc = watch.exec_with_guard(out_json, lib.RUNS, self.code, self.log, lib.agy_args(self.model, self.effort, self.sid),
                                   stall_sec=float("inf"), prompt=self.prompt, env=lib.reader_env())
        lib.check_stopped([self.code])
        dirty = lib.repo_snapshot(self.root, self.state) != before
        if dirty:
            plat.append(self.log, "WARN repo modified during read-only agy planner run\n")
            rec(self.code, dirty_repo=1)
            rc = rc or 3
        d = lib.load_json(out_json)
        if not d:
            return rc, "?", self.sid, dirty
        conv = str(d.get("conversation_id") or "").strip()
        if conv:
            plat.append(self.log, f"session id: {conv}\n")
        if rc == 0:
            resp, last = d.get("response") or "", (d.get("last_response") or "").strip()
            plat.write_text(plan_file, last if len(last) >= 80 else resp if resp.strip() else last)
        return rc, lib.token_text(d.get("usage")), conv, dirty

    def work(self):
        state, code, log = self.state, self.code, self.log
        if not self.inline:
            plat.keep_awake()
        os.chdir(self.root)
        lib.block_push()
        plan_file, dirty, cache_read, cost, calls = f"{state}/{self.name}.plan.md", False, "", "", ""
        line = f"{stamp()} code={code} planner={self.planner} model={self.model} effort={self.effort}"
        if self.resume:
            plat.append(log, f"resume {line} session={self.sid}\n")
        else:
            plat.write_text(log, f"start {line}\n")
        if self.planner != "codex" and (self.sid or self.new_sid):
            plat.append(log, f"session id: {self.sid or self.new_sid}\n")
        if self.planner == "claude":
            rc, tok, conv, cache_read, cost, calls = lib.run_claude(self.prompt, log, code, self.model, self.effort, plan_file,
                                                                    sid=self.new_sid, resume=self.sid, web=True)
        elif self.planner == "agy":
            rc, tok, conv, dirty = self.run_agy(plan_file)
        else:
            how = [*(["-m", self.model] if self.model else []), *(["-c", f'model_reasoning_effort="{self.effort}"'] if self.effort else [])]
            if self.resume:
                args = ["exec", "resume", self.sid, *how, "-c", 'sandbox_mode="read-only"', "-o", plan_file]
            else:
                args = ["exec", *how, "-s", "read-only", "-C", self.root, "-o", plan_file]
            rc, tok, conv = lib.run_codex(self.prompt, log, args)
        lib.check_stopped([code])
        tok = tok or "?"
        plat.append(log, f"end {stamp()} exit={rc}\n")
        rec(code, end=now(), rc=rc, tokens=tok)
        use = lib.usage_note(code, cache_read, cost, calls)
        if conv:
            rec(code, conv=conv)
        lib.ledger(state, self.planner, self.name, rc, tok, f"{code}{' 续接' if self.sid else ''}{' 仓库被改' if dirty else ''}{use}")
        say(summary(self.planner, self.name, code, rc, self.sid, tok + use, state, plan_file, log, dirty))
        return rc


def main():
    p = Plan(lib.adopted() or front(sys.argv[1:]))
    lib.rec_me(p.code)
    lib.on_stop(lambda: [p.code])
    lib.guarded(p.work, p.finish)


if __name__ == "__main__":
    plat.setup()
    main()
