"""只读独立审核：按 reviewer 设置开一个干净会话（不 resume），
结合批次说明、汇报、check.py 静态检查、精简 diff 和截图路径输出审核结论。
结论写入 <状态目录>/<批次>.review.md，同步更新被审批次的登记。
审核前后校验仓库快照，若被改动强制降级为「结论：问老板」并报警；
审核出错、限流、输出为空或结论第一行无法识别时同样降级为「结论：问老板」。
用法：
  review.exe <批次> [--parent-code <code>] [--base <rev>] [--prev-review-rev <rev>] [--prev-review <file>] [--inline]"""
import os
import re
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402
import check  # noqa: E402
import gate  # noqa: E402
import plat  # noqa: E402
import review_packet  # noqa: E402
import watch  # noqa: E402
from lib import die, get, now, rec, say, stamp  # noqa: E402

USAGE = "用法：review.exe <批次> [--parent-code <code>] [--base <rev>] [--prev-review-rev <rev>] [--prev-review <file>] [--inline]"


def _is_none_line(s):
    return re.sub(r"^[-*•]\s*", "", s.strip()).strip() in ("", "无")


def _normalize_sections(body_lines):
    """统计必须改有效条目、把建议（不返工）截断到最多 10 条。"""
    must_items = []
    sug_count = 0
    out = []
    cur_sec = ""
    sec_re = re.compile(r"^(?:\*\*)?(必须改|需要老板看|建议(?:（不返工）|\(不返工\))?)(?:\*\*)?[：:]?\s*$")
    stop_sec_re = re.compile(r"^(?:#{1,6}\s+|---\s*$|(?:\*\*)?(?:核对过|核验依据|验收核验|审核依据|证据|检查结果|说明|备注|补充|总结|结论|档位)(?:\*\*)?[：:])")
    for raw_ln in body_lines:
        st = raw_ln.strip()
        m_sec = sec_re.match(st)
        if m_sec:
            name = m_sec.group(1)
            if name.startswith("建议"):
                cur_sec = "sug"
                out.append("建议（不返工）：")
            elif name == "必须改":
                cur_sec = "must"
                out.append("必须改：")
            else:
                cur_sec = "boss"
                out.append("需要老板看：")
            continue
        if stop_sec_re.match(st):
            cur_sec = ""
            out.append(raw_ln)
            continue
        if cur_sec == "must" and st and not _is_none_line(st):
            must_items.append(raw_ln)
        elif cur_sec == "sug" and st:
            if _is_none_line(st):
                if sug_count == 0:
                    out.append(raw_ln)
                continue
            if sug_count >= 10:
                continue
            sug_count += 1
        out.append(raw_ln)
    return out, must_items, sug_count


def judge(raw_out, log_path, review_file, tool_rc, dirty, reviewer, tier_line, net_ex, net_msg, batch):
    """把审核的原始输出整理成结论文件，返回 (pass/rework/ask, 建议条数, 审核做成没有, 结论那一行)。"""
    raw_text, log_text = lib.read(raw_out), lib.read(log_path)

    rate_re = re.compile(r"(429|rate[ _-]?limit|quota|resource_exhausted|too many requests|限流)", re.IGNORECASE)
    first_re = re.compile(r"^(?:\*\*)?结论[：:]\s*(通过|返工|问老板)(?:\*\*)?\s*$")

    verdict = "ask"
    suggest_count = 0
    broken = 0  # 1：审核自己没做成（出错、限流、没输出、读不懂），值得重审一次；2：审核期间仓库被改了，要老板先看
    lines = []

    if dirty:
        verdict, broken = "ask", 2
        lines = [
            "结论：问老板",
            tier_line,
            "必须改：",
            "- 无",
            "需要老板看：",
            f"- 警告：审核（{reviewer}）运行期间仓库被修改，结果不可信，请立即检查 git status 和 git diff。",
        ]
    elif tool_rc != 0:
        verdict, broken = "ask", 1
        if net_ex:
            reason = f"{net_msg or '审核断网中断'}；网通后重审：review.exe {batch}"
        else:
            is_rate = bool(rate_re.search(log_text + "\n" + raw_text))
            reason = f"审核（{reviewer}）触发限流（exit={tool_rc}），请稍后重审或改为老板审核。" if is_rate else f"审核（{reviewer}）运行出错（exit={tool_rc}），请看日志：{log_path}"
        snippet = [x.strip()[:160] for x in (log_text.splitlines()[-3:] if log_text.strip() else raw_text.splitlines()[:3]) if x.strip()]
        lines = [
            "结论：问老板",
            tier_line,
            "必须改：",
            "- 无",
            "需要老板看：",
            f"- {reason}",
        ]
        for s in snippet[:3]:
            lines.append(f"- 摘录：{s}")
    elif not raw_text.strip():
        verdict, broken = "ask", 1
        lines = [
            "结论：问老板",
            tier_line,
            "必须改：",
            "- 无",
            "需要老板看：",
            f"- 审核（{reviewer}）输出为空，请看日志：{log_path}",
        ]
    else:
        non_empty = [x.rstrip("\n") for x in raw_text.splitlines() if x.strip()]
        first = non_empty[0].strip() if non_empty else ""
        m = first_re.match(first)
        if not m:
            verdict, broken = "ask", 1
            lines = [
                "结论：问老板",
                tier_line,
                "必须改：",
                "- 无",
                "需要老板看：",
                f"- 审核（{reviewer}）结论第一行无法识别：{first[:120]}",
            ]
            for s in non_empty[:4]:
                lines.append(f"- 原始输出：{s.strip()[:160]}")
        else:
            word = m.group(1)
            cleaned = [x.rstrip("\n") for x in raw_text.splitlines()]
            body = []
            skipped_first = False
            for x in cleaned:
                if not skipped_first and x.strip():
                    skipped_first = True
                    continue
                # 若模型自己写了档位行，避免重复
                if not body and x.strip().startswith("档位："):
                    continue
                body.append(x)
            norm_body, must_items, suggest_count = _normalize_sections(body)
            # 写着通过、「必须改」里却有正式条目的，按返工算；「- 无」后面跟着说明的不算条目
            if word == "通过" and any(re.match(r"\s*[-*•][\s*\[【]*类别\s*[1-5]", x) for x in must_items):
                word = "返工"
            # 只有建议、没有必须改时不返工；必须改和建议都空着，多半格式写乱了，算问老板
            if word == "返工" and not must_items:
                if suggest_count > 0:
                    word = "通过"
                else:
                    word, broken = "问老板", 1
                    note = "- 审核判了返工，但「必须改」和「建议」都为空，可能格式异常，请人工核对。"
                    boss_idx = next((i for i, ln in enumerate(norm_body) if ln.strip() == "需要老板看："), None)
                    if boss_idx is None:
                        norm_body.extend(["需要老板看：", note])
                    else:
                        next_pos = boss_idx + 1
                        while next_pos < len(norm_body) and not norm_body[next_pos].strip():
                            next_pos += 1
                        if next_pos < len(norm_body) and _is_none_line(norm_body[next_pos]):
                            norm_body[next_pos] = note
                        else:
                            norm_body.insert(boss_idx + 1, note)
            verdict = {"通过": "pass", "返工": "rework", "问老板": "ask"}[word]
            lines = [f"结论：{word}", tier_line, *norm_body][:80]

    plat.write_text(review_file, "\n".join(lines[:80]).rstrip("\n") + "\n")
    return verdict, suggest_count, broken, lines[0]


def latest_run(batch):
    """这一批最近一次派活的编号。"""
    best = max(((int(r.get("start") or 0), int(r["code"][1:]), r["code"]) for r in lib.activity.load_runs()
                if r.get("kind") == "agy" and r.get("batch") == batch and r["code"][1:].isdigit()), default=None)
    return best[2] if best else ""


def front(argv):
    names = {"--parent-code": "parent", "--base": "base", "--prev-review-rev": "prev_rev", "--prev-review": "prev_file"}
    d, rest = {"batch": "", "parent": "", "base": "", "prev_rev": "", "prev_file": "", "inline": False}, list(argv)
    while rest:
        a = rest.pop(0)
        if a in names:
            if not rest:
                die(f"{a} 缺少参数")
            d[names[a]] = rest.pop(0)
        elif a == "--inline":
            d["inline"] = True
        elif a.startswith("--"):
            die(f"不认识的参数：{a}")
        elif d["batch"]:
            die(f"多余的参数：{a}")
        else:
            d["batch"] = a
    if not d["batch"]:
        die(USAGE)
    root, state, _ = lib.resolve_state()
    reviewer, model, effort = lib.role("reviewer", state, root)
    if reviewer == "boss":
        die("审核设为跟随老板（boss），由当前老板会话自己审核")
    if reviewer not in ("agy", "codex", "claude"):
        die(f"reviewer 必须是 boss、agy、codex 或 claude（当前：{reviewer}）")
    d["parent"] = d["parent"] or latest_run(d["batch"])
    if not d["base"] and d["parent"]:
        d["base"] = get(d["parent"], "base")
    me, code, t = lib.who_am_i(), lib.new_code("c"), now()
    rec(code, kind="review", role="review", parent=d["parent"], client=me["client"], group=me["group"], by=me["by"], via=me["via"], host=me["host"],
        batch=d["batch"], proj=lib.project_name(root), root=root, state=state, start=t, run=t, model=model, effort=effort, reviewer=reviewer)
    d.update(root=root, state=state, reviewer=reviewer, model=model, effort=effort, code=code)
    if not d["inline"]:
        say(f"审核编号 {code}（{reviewer}，被审 {d['parent'] or d['batch']}）")
        lib.hand_off("review.py", code, d)
    return d


class Review:
    def __init__(self, d):
        self.__dict__.update(d)
        self.net_msg = ""

    def finish(self, code):
        for p in (f"{self.state}/.{self.batch}.review-raw.tmp.{os.getpid()}", f"{self.state}/.{self.batch}.review-agy.json.tmp.{os.getpid()}"):
            plat.remove(p)
        if not lib.has(self.code, "end"):
            rec(self.code, end=now(), rc=code)

    def facts(self):
        """跑 check.py 列事实、出 diff，定快审还是细审。返回 (是不是复审, 提交, 给审核看的 diff 范围)。"""
        state, b = self.state, self.batch
        base, again = self.base, False
        if self.prev_rev and lib.git_ok(self.root, "merge-base", "--is-ancestor", self.prev_rev, "HEAD"):
            base, again = self.prev_rev, True
        elif self.prev_file and os.path.isfile(self.prev_file):
            again = True
        args = ["--repo", self.root, "--out", f"{state}/{b}.review.diff"]
        if base:
            args += ["--base", base]
        if self.parent:
            args += ["--parent-code", self.parent, "--runs", lib.RUNS]
        with open(f"{state}/{b}.check.txt", "wb") as err:
            p = lib.child(plat.py("check.py", *args, "--json"), stderr=err)
        try:
            res = lib.json.loads(p.stdout)
        except ValueError:
            res = {}
        if res.get("ok"):
            plat.write_text(f"{state}/{b}.check.txt", check.format_report(res))
        tier = res.get("review_tier") if res.get("review_tier") == "fast" else "deep"
        reason = " ".join(str(res.get("review_tier_reason") or ("" if res else "无法解析静态检查结果")).split())
        if tier == "fast" and (again or re.search(r"-fix\d+", b)):  # 返工后要判断上次为什么没改好，改动再小也细审
            tier, reason = "deep", "返工后的复审"
        if tier == "fast" and re.search(r"-final-check\d*$", b):
            tier, reason = "deep", "成品总验收"
        if tier == "fast":
            _, self.model, self.effort = lib.role("reviewer-fast", state, self.root)
            rec(self.code, model=self.model, effort=self.effort)
        self.tier, self.reason, self.label = tier, reason, "细审" if tier == "deep" else "快审"
        rec(self.code, review_tier=tier, review_tier_reason=reason, diff_mode=str(res.get("diff_mode") or ("-W" if res else "-U15")).strip())
        return again, str(res.get("head") or "").strip(), " ".join(res.get("diff_refs") or [])

    def run_agy(self, prompt, raw_out, log):
        """断网自动接着审。返回 (退出码, token, 会话)。"""
        out_json = f"{self.state}/.{self.batch}.review-agy.json.tmp.{os.getpid()}"
        most, retries, cur, conv = lib.env_int("AGY_NET_MAX_RETRIES", 3), 0, prompt, ""
        path = lib.rec_path(self.code)
        while True:
            rc = watch.exec_with_guard(out_json, lib.RUNS, self.code, log, lib.agy_args(self.model, self.effort, conv), prompt=cur, env=lib.reader_env())
            lib.check_stopped([self.code])
            if rc == 0:
                break
            if rc == 124:
                net = {"is_net": True, "err": f"模型等待超过 {watch.format_stall_label()}无动静"}
            else:
                net = gate.net_note(log, rec_path=path)
            if not net.get("is_net"):
                break
            if retries >= most:
                self.net_msg = f"审核断网中断，已自动接 {retries} 次仍失败"
                rec(self.code, net_exhausted=1)
                break
            retries += 1
            rec(self.code, net_retries=retries)
            plat.append(log, f"net retry {retries} ({net['err']})\n")
            waited = gate.net_wait(os.getpid(), rec_path=path)
            lib.check_stopped([self.code])
            if waited:
                self.net_msg = f"审核断网等待超时（15 分钟内未恢复），已自动接 {retries - 1} 次"
                rec(self.code, net_exhausted=1)
                break
            plat.append(log, f"--- net retry {retries} ---\n")
            conv = lib.conv_from(out_json, self.code)
            cur = "刚才断网中断，接着完成审核并按原格式输出结论。" if conv else prompt
        d = lib.load_json(out_json)
        if not d:
            return rc, "?", ""
        resp, last = (d.get("response") or "").strip(), (d.get("last_response") or "").strip()
        plat.write_text(raw_out, last if "结论" in last else resp if "结论" in resp else last or resp)
        return rc, lib.token_text(d.get("usage")), str(d.get("conversation_id") or "").strip()

    def work(self):
        state, b, code = self.state, self.batch, self.code
        if not self.inline:  # 跟着派活一起跑的，由外层统一防睡眠
            plat.keep_awake()
        os.chdir(self.root)
        lib.block_push()
        lib.use_bin()
        log, review_file = f"{state}/{b}.review.log", f"{state}/{b}.review.md"
        again, head, refs = self.facts()
        args = ["--skill", lib.SKILL, "--refs", refs, "--brief", f"{state}/{b}.md", "--out", f"{state}/{b}.out.md", "--check", f"{state}/{b}.check.txt",
                "--diff", f"{state}/{b}.review.diff", "--state", state, "--root", self.root, "--batch", b, "--reviewer", self.reviewer,
                "--tier", self.label, "--tier-reason", self.reason, "--prev-review", self.prev_file]
        if again:
            args.append("--rereview")
        if self.parent:
            args += ["--code", self.parent, "--runs", lib.RUNS]
        prompt = lib.call(review_packet.main, *args)[1]

        before = lib.repo_snapshot(self.root, state)
        raw_out = f"{state}/.{b}.review-raw.tmp.{os.getpid()}"
        plat.write_text(raw_out, "")
        plat.write_text(log, f"start {stamp()} code={code} reviewer={self.reviewer} parent={self.parent or '无'} model={self.model} effort={self.effort}\n")
        cache_read = cost = calls = ""
        if self.reviewer == "claude":
            sid = str(uuid.uuid4())
            plat.append(log, f"session id: {sid}\n")
            rc, tok, conv, cache_read, cost, calls = lib.run_claude(prompt, log, code, self.model, self.effort, raw_out, sid=sid)
        elif self.reviewer == "codex":
            args = ["exec", *(["-m", self.model] if self.model else []), *(["-c", f'model_reasoning_effort="{self.effort}"'] if self.effort else []),
                    "-s", "read-only", "-C", self.root, "-o", raw_out]
            rc, tok, conv = lib.run_codex(prompt, log, args, env=lib.reader_env())
        else:
            rc, tok, conv = self.run_agy(prompt, raw_out, log)
        lib.check_stopped([code])

        dirty = lib.repo_snapshot(self.root, state) != before
        if dirty:
            plat.append(log, "WARN repo modified during read-only review run\n")
        tier_line = f"档位：{self.label}" + (f"（{self.reason}）" if self.reason else "")
        verdict, suggest, broken, headline = judge(raw_out, log, review_file, rc, dirty, self.reviewer, tier_line, bool(self.net_msg), self.net_msg, b)
        final = 3 if dirty and rc == 0 else rc
        tok = tok or "?"
        plat.append(log, f"end {stamp()} exit={final} verdict={verdict} tier={self.tier} suggestions={suggest}\n")
        rec(code, end=now(), rc=final, tokens=tok)
        use = lib.usage_note(code, cache_read, cost, calls)
        if conv:
            rec(code, conv=conv)
        rec(code, review_verdict=verdict, review_file=review_file, review_suggestions=suggest)
        rev = {"review_rev": head} if head else {}
        rec(code, **rev, **({"dirty_repo": 1} if dirty else {}))
        if self.parent and os.path.isfile(lib.rec_path(self.parent)):
            rec(self.parent, review_code=code, review_verdict=verdict, review_file=review_file, review_tier=self.tier,
                review_suggestions=suggest, review_error=broken, **rev)
        lib.ledger(state, "review", b, final, tok, f"{code} {self.reviewer} {self.tier} {verdict}{' 仓库被改' if dirty else ''}{use}")
        if dirty:
            say(f"警告：审核（{code}）期间仓库被修改，已强制改为「结论：问老板」。")
        more = f"（另有 {suggest} 条建议）" if suggest else ""
        say(f"审核 {b}（{code}，{self.reviewer}，{self.label}）{headline}{more} token={tok}{use} exit={final}", f"审核文件：{review_file}")
        return final


def main():
    r = Review(lib.adopted() or front(sys.argv[1:]))
    lib.rec_me(r.code)
    lib.on_stop(lambda: [r.code])
    lib.guarded(r.work, r.finish)


if __name__ == "__main__":
    plat.setup()
    main()
