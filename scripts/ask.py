"""只读查询：把问题交给干活角色的工具和模型（默认强度 high，可由 ask-effort 设置）去读代码和日志，
老板只看不超过 15 行的短结论；全文存 <状态目录>/ask/<编号>.md。
不占目录锁（同目录有别的 agy 在干活时也能查）；全机同时最多 3 个查询，多的排队。
用法：
  ask.exe '<问题>' ['<问题2>' …]
  ask.exe -f <文件> [-f <文件2> …]
  ask.exe --resume <编号> '<追问>'
  ask.exe --resume <编号> -f <文件>"""
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402
import boss_info  # noqa: E402
import gate  # noqa: E402
import plat  # noqa: E402
import settings  # noqa: E402
import watch  # noqa: E402
from lib import die, get, now, rec, say, stamp  # noqa: E402

USAGE = "用法：ask.exe '<问题>' ['<问题2>' …] | ask.exe -f <文件> | ask.exe --resume <编号> '<追问>'"
MAX_SLOTS = 3
MODELS_FRESH = 3600


def _dur(sec):
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m{s}s" if s else f"{m}m"
    h, m = divmod(m, 60)
    return f"{h}h{m}m"


def _reason(log_text, answer):
    candidates = []
    for ln in reversed(log_text.splitlines()):
        s = ln.strip()
        if not s:
            continue
        if re.match(r"^(start|end)\s+\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\b", s):
            continue
        if s.startswith(("INFO ", "WARN repo modified")):
            continue
        candidates.append(s)
    if candidates:
        return re.sub(r"\s+", " ", candidates[0])[:160]
    if answer:
        first = next((x.strip() for x in answer.splitlines() if x.strip()), "")
        if first:
            return re.sub(r"\s+", " ", first)[:160]
    return "未返回具体报错"


def answer_of(raw, prev, log_file, q_file, md_file, summary_file, code, tool_rc, dirty, elapsed, quota_hhmm, resume_from, model_warn):
    """整理答案：全文存 md_file，给老板看的短结论存 summary_file。返回 (token, 会话, 退出码)。"""
    q_text, log_text = lib.read(q_file).strip(), lib.read(log_file)
    conv = str(raw.get("conversation_id") or "").strip()
    u = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
    prev_u = prev.get("usage") if prev.get("conversation_id") == conv and isinstance(prev.get("usage"), dict) else {}
    tot = u.get("total_tokens")
    if isinstance(tot, (int, float)) and not isinstance(tot, bool):
        ptot = prev_u.get("total_tokens")
        if isinstance(ptot, (int, float)) and not isinstance(ptot, bool) and tot >= ptot:
            tok_s = str(int(tot - ptot))
        else:
            tok_s = str(int(tot))
    else:
        tok_s = "?"

    last_resp = str(raw.get("last_response") or "").strip()
    resp = str(raw.get("response") or "").strip()
    answer = last_resp or resp
    rate_re = re.compile(
        r"(429|rate[ _-]?limit|usage limit|quota|resource_exhausted|exhausted your capacity|too many requests|限流)",
        re.IGNORECASE,
    )

    # 保存完整问答文件
    heading_q = f"追问（接 {resume_from}）" if resume_from else "问题"
    md_parts = []
    if dirty:
        md_parts.append(f"> 警告：查询 {code} 期间仓库被修改，结果不可信，请检查 git status 和 git diff。")
    md_parts.extend([f"# {heading_q}", q_text or "（空）", "", "# 答案"])

    is_rate = bool(quota_hhmm or rate_re.search(log_text + "\n" + answer))
    err_line = ""
    out_lines = []
    eff_rc = tool_rc
    if tool_rc != 0:
        if is_rate:
            when = f"，约 {quota_hhmm} 恢复" if quota_hhmm else ""
            err_line = f"查询 {code} 触发限流（exit={tool_rc}）{when}，请稍后重试。"
        else:
            err_line = f"查询 {code} 失败（exit={tool_rc}）：{_reason(log_text, answer)}"
        md_parts.append(err_line)
        out_lines = [err_line]
        if dirty:
            out_lines.append(f"警告：查询 {code} 期间仓库被修改，结果不可信，请检查 git status 和 git diff。")
    elif not answer:
        eff_rc = 1
        err_line = f"查询 {code} 失败：模型没有返回答案。"
        md_parts.append(err_line)
        out_lines = [err_line]
        if dirty:
            out_lines.append(f"警告：查询 {code} 期间仓库被修改，结果不可信，请检查 git status 和 git diff。")
    else:
        if dirty:
            eff_rc = 3
        md_parts.append(answer)
        if dirty:
            out_lines.append(f"警告：查询 {code} 期间仓库被修改，结果不可信，请检查 git status 和 git diff。")
        ans_lines = answer.splitlines()
        while ans_lines and not ans_lines[-1].strip():
            ans_lines.pop()
        truncated = len(ans_lines) > 15
        shown = ans_lines[:15] if truncated else ans_lines
        out_lines.extend(shown)
        meta = f"[{code} · 用时 {_dur(elapsed)} · token {tok_s}]"
        if truncated:
            out_lines.append(f"（答案共 {len(ans_lines)} 行，已截到 15 行；全文见 {md_file}）")
        if model_warn:
            out_lines.append(model_warn)
        out_lines.append(meta)

    if (tool_rc != 0 or not answer) and model_warn:
        out_lines.append(model_warn)

    plat.write_text(md_file, "\n".join(md_parts).rstrip("\n") + "\n")
    plat.write_text(summary_file, "\n".join(out_lines).rstrip("\n") + "\n")
    return tok_s, conv, eff_rc


def ask_model(model, effort):
    """按提问的强度换模型后缀；没有这一档就用不带后缀的，再没有就不换。可选模型查一次管一小时。"""
    suffix = settings.infer_agy_effort(model) if model and effort else ""
    if not suffix or suffix == effort:
        return model
    base = model[:-(len(suffix) + 1)]
    want, cache, models = f"{base}-{effort}", f"{lib.HOME}/ask-models.cache", None
    try:
        if time.time() - os.path.getmtime(cache) < MODELS_FRESH:
            models = lib.json.loads(lib.read(cache))
    except (OSError, ValueError):
        models = None
    if not models:
        models, _ = settings.probe_agy_models()
        if models:
            plat.write_text(cache, lib.json.dumps(models))
    if models:
        return want if want in models else base if base in models else model
    grades = ("low", "medium", "high", "xhigh")
    return want if suffix in grades and effort in grades else model


def front(argv):
    rest, resume_id, questions = list(argv), "", []
    while rest:
        a = rest.pop(0)
        if a in ("--resume", "-r"):
            if not rest:
                die("--resume 缺少编号")
            resume_id = rest.pop(0).lower()
        elif a in ("-f", "--file"):
            if not rest:
                die(f"{a} 缺少文件路径")
            path = rest.pop(0)
            if not os.path.isfile(path):
                die(f"找不到问题文件：{path}")
            text = lib.read(path).strip("\n")
            if not text.strip():
                die(f"问题文件是空的：{path}")
            questions.append(text)
        elif a in ("-h", "--help"):
            die(USAGE, code=0)
        elif a == "--":
            questions += rest
            break
        elif a.startswith("-"):
            die(f"不认识的参数：{a}")
        else:
            questions.append(a)
    if not questions:
        die(USAGE)
    if any(not q.strip() for q in questions):
        die("问题不能为空")
    if resume_id and len(questions) != 1:
        die("--resume 一次只能追问一个问题")
    root, state, conf = lib.resolve_state()

    conv = prev_json = prev_used = ""
    if resume_id:
        if not re.fullmatch(r"q\d+", resume_id):
            die(f"编号不对：{resume_id}（需要 q 开头的查询编号）")
        old = get(resume_id)
        if not old:
            die(f"找不到查询记录：{resume_id}")
        if "end" not in old and plat.alive(old.get("pid")):
            die(f"{resume_id} 还在跑，结束后再追问")
        conv = old.get("conv", "")
        if not conv:
            die(f"{resume_id} 没有可续接的会话 ID，请重新提问")
        prev_used = f"{old.get('model', '')} {old.get('effort', '')}".strip()
        prev_json = f"{old.get('state', '')}/ask/{resume_id}.json"

    effort = (conf.get("AGY_ASK_EFFORT") or "auto").strip().lower()
    effort = "high" if effort == "auto" else effort
    model, me, proj = ask_model(conf.get("AGY_MODEL", ""), effort), lib.who_am_i(), lib.project_name(root)
    boss = boss_info.collect_boss(home=lib.HOME)
    if boss.get("boss_tool") != "terminal":
        boss_info.save_last_boss(boss, home=lib.HOME)
    folder = f"{state}/ask"
    os.makedirs(folder, exist_ok=True)
    codes = []
    for q in questions:
        code = lib.new_code("q")
        q_file = f"{folder}/{code}.q.md"
        plat.write_text(q_file, q.rstrip("\n") + "\n")
        rec(code, kind="ask", role="ask", client=me["client"], group=me["group"], by=me["by"], via=me["via"], host=me["host"], batch=code, proj=proj,
            root=root, state=state, start=now(), model=model, effort=effort, title=re.sub(r"\s+", " ", q).strip()[:40], resume=conv,
            resume_from=resume_id, ask_file=f"{folder}/{code}.md", question_file=q_file, **{k: boss.get(k, "") for k in boss_info.LAST_BOSS_FIELDS})
        given = f"{lib.RUNS}/{code}.vars"
        plat.write_text(given, lib.json.dumps({
            "root": root, "state": state, "code": code, "model": model, "effort": effort, "conv": conv, "resume_from": resume_id,
            "prev_json": prev_json, "prev_used": prev_used, "q_file": q_file, "summary": f"{folder}/.{code}.summary"}, ensure_ascii=False))
        plat.spawn_detached(plat.py("ask.py"), out=f"{lib.RUNS}/{code}.out", env={**os.environ, "AGY_INNER": given}, cwd=root)
        codes.append(code)

    def pending(code, since=time.time()):
        r = get(code)
        if "end" in r:
            return False
        if plat.alive(r.get("pid")) or ("pid" not in r and time.time() - since < 30):
            return True
        time.sleep(0.1)
        if not lib.has(code, "end"):
            rec(code, end=now(), rc=1)
        return False

    try:
        while any([pending(c) for c in codes]):
            time.sleep(0.1)
    except KeyboardInterrupt:
        for c in codes:
            if not lib.has(c, "end"):
                rec(c, stopped_by="terminal", stopped=now())
        sys.exit(130)
    worst = 0
    for i, c in enumerate(codes):
        path = f"{folder}/.{c}.summary"
        text = lib.read(path).rstrip("\n")
        say(*([""] if i else []), text or f"查询 {c} 失败：没拿到结果。")
        plat.remove(path)
        rc = get(c, "rc")
        worst = worst or (int(rc) if rc.lstrip("-").isdigit() else 1)
    sys.exit(worst)


class Ask:
    def __init__(self, d):
        self.__dict__.update(d)
        self.slot = ""

    def finish(self, code):
        if self.slot:
            lib.drop_lock(self.slot)
        if not lib.has(self.code, "end"):
            rec(self.code, end=now(), rc=code)

    def take_slot(self):
        while True:
            for i in range(1, MAX_SLOTS + 1):
                d = f"{lib.HOME}/locks/ask-slot-{i}"
                if lib.try_lock(d, self.code):
                    self.slot = d
                    return
            time.sleep(0.5)

    def others(self):
        """同一个目录有没有别的 agy 在干活：有的话，仓库变了不一定是这次查询改的。"""
        if lib.activity.holder(lib.root_lock_dir(self.root))[0]:
            return True
        here = os.path.realpath(self.root)
        return any(r["code"] != self.code and "end" not in r and r.get("kind") not in ("ask", "review") and r.get("root")
                   and os.path.realpath(r["root"]) == here and plat.alive(r.get("pid")) for r in lib.activity.load_runs())

    def work(self):
        code, folder = self.code, f"{self.state}/ask"
        plat.keep_awake()
        os.chdir(self.root)
        lib.block_push()
        self.take_slot()
        lib.use_bin()
        start = now()
        rec(code, run=start)
        question, log, out_json = lib.read(self.q_file).rstrip("\n"), f"{folder}/{code}.log", f"{folder}/{code}.json"
        if self.conv:
            prompt = f"继续保持只读，按开头的查询规则回答追问（先直接回答，再给依据，总共不超过 15 行，分清「查到的」和「推测的」）。\n\n追问：\n{question}"
        else:
            rules = lib.read(f"{lib.SKILL}/references/ask-rules.md").rstrip("\n")
            prompt = f"{rules}\n\n---\n## 问题\n{question}"
        warn, used = "", f"{self.model} {self.effort}"
        if self.conv and self.prev_used and self.prev_used != used:
            warn = f"注意：追问时模型或强度（{used}）和原会话（{self.prev_used}）不同，缓存可能失效。"
        busy, before = self.others(), lib.repo_snapshot(self.root, self.state)
        plat.write_text(log, f"start {stamp()} code={code} kind=ask model={self.model} effort={self.effort} resume={self.resume_from or '无'}\n")
        rc = watch.exec_with_guard(out_json, lib.RUNS, code, log, lib.agy_args(self.model, self.effort, self.conv),
                                   stall_sec=float("inf"), prompt=prompt, env=lib.reader_env())
        lib.check_stopped([code])
        dirty = False
        if lib.repo_snapshot(self.root, self.state) != before:
            steps = lib.read(f"{lib.RUNS}/{code}.steps")
            if busy or self.others():
                plat.append(log, "INFO repo changed while another agy is active in same dir\n")
            elif steps and '"w": 1' not in steps:  # 它从头到尾只读过，改动来自老板会话或你自己，答案照样可信
                plat.append(log, "INFO repo changed during ask run, but every step was read-only\n")
            else:
                dirty = True
                plat.append(log, "WARN repo modified during read-only ask run\n")
        hhmm = ""
        if rc == 0:
            gate.clear_quota()
        else:
            quota = gate.quota_note(log, rec_path=lib.rec_path(code), model=self.model)
            hhmm = quota["hhmm"] if quota.get("is_quota") else ""
        end = now()
        tok, conv, final = answer_of(lib.load_json(out_json), lib.load_json(self.prev_json) if self.prev_json else {}, log, self.q_file,
                                     f"{folder}/{code}.md", self.summary, code, rc, dirty, max(0, end - start), hhmm, self.resume_from, warn)
        plat.append(log, f"end {stamp()} exit={final}\n")
        rec(code, end=end, rc=final, tokens=tok, **({"conv": conv} if conv else {}), **({"dirty_repo": 1} if dirty else {}))
        lib.ledger(self.state, "ask", code, final, tok, f"{code}{' 仓库被改' if dirty else ''}")
        return final


def main():
    a = Ask(lib.adopted() or front(sys.argv[1:]))
    lib.rec_me(a.code)
    lib.on_stop(lambda: [a.code])
    lib.guarded(a.work, a.finish)


if __name__ == "__main__":
    plat.setup()
    main()
