"""派一批或多批活给 agy：登记编号和分组、同一目录排队、实时记下在干啥、按次记账（续接时只记增量）；
支持连续派批（a b c）、接着上一批的会话跑、回答 agy 的提问、中途插话、上下文封顶。
默认干完后在同一脱离进程里自动跑 review.py。结论为返工时全程自动，见 rework.py：续接同一会话照审核意见改 AGY_FIX_ROUNDS 轮（默认 1），
还没好的少而不严重就带进下一批开头先补，多的、严重的单独排一批 <批次>-rest 清理，都接着往下跑；清理过还不行才交给老板收口。
AGY_FIX_TOTAL 设得比它大时，中间再换一次方案。
干活的觉得一批太大，会切成 <批次>-cut2、-cut3…，自动排在这一批后面。
有总清单（goal.md）的，清单做完后自动收尾，见 goal.py：<批次>-final-tidy 收遗留和看得见的小毛病，<批次>-final-check 把成品从头用一遍。
干活的提问先让它按自己的建议定；必须用户点头的不做、不绕过，记下来接着跑后面不受影响的批，最后一起列给老板。
用法：
  agy-run.exe <批次> [批次2 …] [--resume <批次|会话ID>] [--no-review] [--more-fix]
  （--more-fix：用户专门要求接着改同一批时才加，返工轮数重新数）
  agy-run.exe <批次> --answer [--no-review]
  agy-run.exe --accept                        老板自己打完勾的，做总验收
  agy-run.exe path                            打印状态目录"""
import hashlib
import os
import re
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib  # noqa: E402
import boss_info  # noqa: E402
import gate  # noqa: E402
import goal  # noqa: E402
import keep  # noqa: E402
import lessons  # noqa: E402
import plat  # noqa: E402
import report  # noqa: E402
import rework  # noqa: E402
import selfcheck  # noqa: E402
import tier  # noqa: E402
import watch  # noqa: E402
from lib import call, die, get, now, rec, say, stamp  # noqa: E402

USAGE = "用法：agy-run.exe <批次> [批次2 …] [--resume <批次|会话ID> | --answer] [--no-review] [--more-fix] | --accept"
SELF_CHECK_BUDGET = 600000  # 自查最多用这么多 token，超了也叫它收尾


def parse(argv):
    o = {"no_review": False, "resume": None, "answer": False, "more_fix": False, "accept": False, "batches": []}
    flags = {"--no-review": "no_review", "--more-fix": "more_fix", "--answer": "answer", "--accept": "accept"}
    rest = list(argv)
    while rest:
        a = rest.pop(0)
        if a in flags:
            o[flags[a]] = True
        elif a == "--resume":
            if not rest:
                die("--resume 后面要给批次名或会话 ID")
            o["resume"] = rest.pop(0)
        elif a == "--":
            o["batches"] += rest
            break
        elif a.startswith("--"):
            die(f"不认识的参数：{a}")
        else:
            o["batches"].append(a)
    return o


def pick_model(state, root, batch, step=""):
    """这一批用什么模型和强度（见 tier.py）：(模型, 强度, 难度, 为省额度换了模型的原因)。step 是返工的走法。"""
    args = ["pick", state, batch, "--root", root, "--step", step]
    if os.environ.get("AGY_ROLE") == "worker" and os.environ.get("AGY_PARENT"):
        args += ["--parent", lib.rec_path(os.environ["AGY_PARENT"])]
    rc, out = call(tier.main, *args)
    if rc:
        die("解析干活角色设置失败")
    return ((out.split("\n") + [""] * 4)[:4])


def conv_of(state, batch):
    return str(lib.load_json(f"{state}/{batch}.json").get("conversation_id") or "")


def front(argv):
    """检查参数和说明、登记编号，负责人再转交给脱离出去的进程；分身直接往下跑。返回交给 Run 的数据。"""
    o = parse(argv)
    root, state, conf = lib.resolve_state()
    batches = o["batches"]
    if batches == ["path"]:
        die(state, code=0)
    if os.environ.get("AGY_CODE"):  # 同一目录会互相等死
        die("agy 运行中不能再调 agy-run.exe；要并行请用 agy-fork")
    if o["accept"] and not batches:
        got = call(goal.main, "wrap", state)[1]
        if not got:
            die(f"没有总清单（{state}/goal.md），做不了总验收")
        batches = [got.split("\n")[0]]
    if not batches:
        die(USAGE)

    # 开跑前一次性检查所有参数和批次：有一个不对就一个都不开，一次说全
    answer, resume_arg, errs = o["answer"], o["resume"], []
    if answer and resume_arg is not None:
        errs.append("--answer 不能和 --resume 同时使用")
    if answer and len(batches) > 1:
        errs.append(f"--answer 只能配单批使用（当前传了 {len(batches)} 批：{', '.join(batches)}）")
    seen = set()
    for b in batches:
        if b in seen:
            errs.append(f"批次名重复：{b}")
        seen.add(b)
        if not lib.size(f"{state}/{b}.md"):
            errs.append(f"缺少批次说明：{state}/{b}.md")
        if answer and len(batches) == 1:
            if not lib.size(f"{state}/{b}.answer.md"):
                errs.append(f"缺少回答：{state}/{b}.answer.md")
            if not conv_of(state, b):
                errs.append(f"找不到这一批的会话：{state}/{b}.json")
        elif os.path.exists(f"{state}/{b}.json"):
            errs.append(f"批次名 {b} 已经用过。新任务请换个名字；同一任务接着做请加 --resume {b}")
    resume = answer_file = ""
    if resume_arg is not None:
        resume = conv_of(state, resume_arg) if os.path.isfile(f"{state}/{resume_arg}.json") else resume_arg
        if not resume:
            errs.append(f"找不到要续接的会话：{resume_arg}")
    elif answer and len(batches) == 1:
        answer_file = f"{state}/{batches[0]}.answer.md"
        resume = conv_of(state, batches[0])
    if errs:
        die(*errs)

    b = batches[0]
    model, effort, level, saved = pick_model(state, root, b)
    bad = call(tier.main, "check", state, *batches)[1]
    if bad:
        die(bad)
    # 模型或强度一变，旧会话的缓存全部作废，等于把整个上下文重付一遍，比新开会话贵。
    # 接着做同一批、回答提问、点名某个会话的，照会话原来的模型做；派新的一批就新开会话。
    used = lib.read(f"{state}/.conv-{resume}").strip("\n") if resume else ""
    if used and used != f"{model} {effort}":
        if answer or resume_arg == resume or b.startswith(f"{resume_arg}-"):
            model, effort = (used.split(" ", 1) + [""])[:2]
            saved = ""
        else:
            say(f"这一批用 {model}，和 {resume_arg} 的会话（{used}）不一样，新开会话做")
            resume = ""

    reviewer = lib.role("reviewer", state, root)[0]
    fix_rounds = int(conf.get("AGY_FIX_ROUNDS") or 1)
    fix_total = os.environ.get("AGY_FIX_TOTAL") or str(fix_rounds)  # 设得比 fix_rounds 大，返工没好时会再换一次方案
    fix_total = int(fix_total) if re.fullmatch(r"0*[1-9]\d*", fix_total) else 4
    rules = f"{state}/rules.md"
    if not lib.size(rules):
        rules = f"{lib.SKILL}/references/agy-rules.md"
    role = os.environ.get("AGY_ROLE") or "lead"
    worker = role == "worker"
    if worker and len(batches) > 1:
        die("分身不支持一次派多批")
    if not worker and not answer:  # 返工到上限的批次不再派，打印怎么收口
        bad = call(rework.main, "more" if o["more_fix"] else "check", state, fix_total, *batches)[1]
        if bad:
            die(bad)
        # 要送审的批，说明里得有用例和真实环境验收：审核和脚本都照着它查。缺的一次说全，一个都不派
        if not o["no_review"] and reviewer != "boss":
            bad = call(selfcheck.main, "brief", state, *batches)[1]
            if bad:
                die(bad, f"补上再派，写法见 {plat.slash(lib.SKILL)}/references/batch-template.md；确实用不着的写「不需要：<原因>」")
    note = ""
    if worker:
        note = (f"你是分身：负责人 {os.environ.get('AGY_PARENT') or '?'} 拆出来的一块。工作目录 {root}，"
                f"分支 {lib.git(root, 'branch', '--show-current')}。按长期规则「分身」一节做。\n\n")

    # 登记：编号、分组（主会话，见 session.py）、发起的会话、项目、进程。分身的编号由 agy-fork 预先分好。
    me = lib.who_am_i()
    code = os.environ.pop("AGY_NEW_CODE", "") or lib.new_code("a")
    title, base = lib.title_of(f"{state}/{b}.md"), lib.git(root, "rev-parse", "HEAD")
    who = {"role": role, "client": me["client"], "group": me["group"], "by": me["by"], "via": me["via"], "host": me["host"]}
    proj = lib.project_name(root)
    rec(code, kind="agy", **who, parent=os.environ.get("AGY_PARENT", ""))
    rec(code, ("from", call(rework.main, "from", state, b)[1]), batch=b, proj=proj, root=root, state=state, start=now(),
        model=model, effort=effort, tier=level, saved=saved, resume=resume, title=title, base=base)
    if len(batches) > 1:
        rec(code, queue=",".join(batches[1:]))
    boss_info.main(["record", lib.rec_path(code)])
    say(f"agy 编号 {code}（组 {me['label']}{me['note']}）")
    data = {
        "root": root, "state": state, "batches": batches, "resume": resume, "answer": answer_file, "model": model, "effort": effort,
        "tier": level, "saved": saved, "timeout": os.environ.get("AGY_TIMEOUT") or "0s", "rules": rules, "worker": worker, "worker_note": note,
        "add": [x for d in conf["AGY_ADD_DIRS"] if os.path.isdir(d) for x in ("--add-dir", d)],
        "code": code, "who": who, "proj": proj, "title": title, "base": base, "no_review": o["no_review"], "reviewer": reviewer,
        "fix_rounds": fix_rounds, "fix_total": fix_total, "boss_context": conf.get("AGY_BOSS_CONTEXT") or "150000",
        "worker_context": int(conf.get("AGY_WORKER_CONTEXT") or 200000), "worker_budget": int(conf.get("AGY_WORKER_BUDGET") or 3000000),
        "self_check": conf.get("AGY_SELF_CHECK") or "on",
    }
    if not worker:
        lib.power_hint()  # 返工和后面几批都在后一半里跑，一条链只到这里一次
        lib.hand_off("agy_run.py", code, data)
    return data


class Run:
    def __init__(self, d):
        self.__dict__.update(d)
        self.multi = len(self.batches) > 1
        self.items = []         # 多批时每批的摘要
        self.first = self.cur = self.code
        self.codes = [self.code]  # 这次运行先后用过的编号，停掉其中任何一个都算停掉整条链
        self.batch = self.batches[0]
        self.out = get(self.code, "out") or f"{lib.RUNS}/{self.code}.out"
        self.rules_sum = hashlib.sha1(lib.read(self.rules).encode()).hexdigest()[:16]
        self.conv = self.resume
        self.held = self.prev = ""
        self.asks, self.blocked = [], []  # 有事等用户点头的批；要等答案才能做、先拿下来的批
        self.rest = self.batches[1:]
        self.rework_note = self.goal_note = self.net_reason = self.quota_at = ""
        self.asked = False
        self.warn = self.saved

    # ---- 收尾 ----

    def finish(self, code):
        if self.held:
            lib.drop_lock(self.held)
        if self.prev:
            plat.remove(self.prev)
        if not lib.has(self.cur, "end"):
            rec(self.cur, end=now(), rc=code)
        kept = self.keep_notes()
        if kept:
            plat.append(f"{self.state}/{self.batch}.log", kept + "\n")

    def keep_notes(self):
        """说明、汇报、审核意见和清单另存一份到 AGY_HOME/keep，见 keep.py：每次开跑前、整条链退出时各存一次。"""
        return call(keep.main, self.state, self.root)[1]

    def stopped(self):
        lib.check_stopped(self.codes)

    # ---- 说明 ----

    def prompt_for(self, batch, brief_file, resume, answer=""):
        state = self.state
        paths = "这一批的提问写到 @ASK_FILE@，插话看 @INBOX_FILE@，拆分身时说明写到 @FORK_BRIEF@，切到后面几批的说明写到 @CUT_BRIEF@（以这里为准）。"
        rules = lib.read(self.rules).rstrip("\n")
        brief = lib.read(brief_file).rstrip("\n")
        refresh = ""
        if resume and lib.read(f"{state}/.rules-{resume}").strip() != self.rules_sum:
            refresh = f"长期规则更新了，从这一批起以下面这份为准：\n\n{rules}\n\n---\n\n"
        if answer:
            p = f"{refresh}这是对你提问的回答：\n\n{lib.read(answer).rstrip()}\n\n照回答把这一批剩下的做完，汇报格式不变。{paths}"
        elif refresh:
            p = f"{refresh}{paths}下面是新的一批。\n\n{brief}"
        elif resume:
            p = f"继续遵守本会话开头的长期规则。{paths}下面是新的一批。\n\n{brief}"
        else:
            p = f"{rules}\n\n---\n\n{self.worker_note}{brief}"
        if not self.worker:
            said = call(goal.main, "said", state, batch)[1]
            if said:
                p += f"\n\n## 用户原话（这一批要做到的，和上面说法对不上的以它为准）\n{said}"
            book = "" if re.search(r"-fix\d+", batch) else call(lessons.main, "show", self.root)[1]
            if book:
                p += f"\n\n## 错题本（这个项目以前被审核退回过的，开工前看一遍，交活前逐条对一遍）\n{book}"
        for mark, path in (("@ASK_FILE@", ".ask.md"), ("@INBOX_FILE@", ".inbox.md"), ("@FORK_BRIEF@", "-<名>.md"), ("@CUT_BRIEF@", "-cut2.md")):
            p = p.replace(mark, f"{state}/{batch}{path}")
        return p

    def own_call(self, ask, old):
        """干活的提了问：没人在等着回答，除了必须用户点头的，都让它按自己的建议定。"""
        lines = [
            f"没有人在等着回答。你刚才的提问（已存到 {old}）这样处理：",
            "- 除了下面这几类，都按你自己的建议定，现在接着做完。定了什么、为什么，写进汇报第 6 项，每条用「自己定的：」开头。",
            "- 必须用户本人点头的只有这几类：删除用户的数据；改门禁、CI 或上限；放宽白名单；长期规则「不许做」里的其他事；本批说明写明要用户定的。"
            f"这几类不要做，也不要换个办法绕过去。重新写到 {ask}：背景、可选做法、你的建议，一次写全；不受影响的部分照样做完、提交。",
        ]
        if self.rest:
            lines += ["- 后面还排着这几批，会接着跑：", *(f"  - {n}（{self.state}/{n}.md）" for n in self.rest),
                      f"  其中要等这个答案才能做的，在 {ask} 最后单独写一行「挡住：<批次>、<批次>」；都不影响就不写。"]
        lines.append("最后按规定格式重写完整汇报：它会替换上一份，前面做过的也要写全。")
        return "\n".join(lines)

    # ---- 排批 ----

    def queue_next(self, names):
        """插到当前这批后面接着跑；单批也就成了多批。"""
        self.batches[self.at + 1:self.at + 1] = names
        self.multi = True
        self.queue_changed()

    def queue_changed(self):
        self.rest = self.batches[self.at + 1:]
        rec(self.cur, queue=",".join(self.rest))

    def take_cuts(self):
        """干活的把放不下的切成了 <批次>-cut2、-cut3…：排到这一批后面接着跑。"""
        if self.worker:
            return
        new = [n for n in call(rework.main, "cuts", self.state, self.orig_b)[1].split() if n not in self.batches]
        if new:
            rec(self.cur, cut=",".join(new))
            self.queue_next(new)

    def note_ask(self):
        """还在等用户点头的：记下是哪一批；要等答案才能做的后面几批先拿下来，别的照跑。"""
        ask = f"{self.state}/{self.batch}.ask.md"
        if not lib.size(ask):
            return
        if self.batch not in self.asks:
            self.asks.append(self.batch)
        held = call(rework.main, "blocked", ask)[1].split()
        stay = [n for n in self.rest if n not in held]
        if len(stay) != len(self.rest):
            self.blocked += [n for n in self.rest if n in held]
            self.batches[self.at + 1:] = stay
            self.queue_changed()

    # ---- 跑一次 agy ----

    def run_agy(self, prompt, resume, self_check=""):
        """在当前编号、当前批次上跑 agy：断网自动续接，提问让它自己定，交活前自查一次。返回退出码。"""
        state, code, batch = self.state, self.cur, self.batch
        log, out_json, path = f"{state}/{batch}.log", f"{state}/{batch}.json", lib.rec_path(self.cur)
        max_retries, retries = lib.env_int("AGY_NET_MAX_RETRIES", 3), 0
        told = ""             # 提问时回给它的话；不为空表示已经回过一次
        first_json = ck = ""  # 自查前的结果、给它的自查说明；first_json 不为空表示已经在自查
        self.net_reason = self.quota_at = ""
        kept = self.keep_notes()  # 放在 start 前面：判断断网只看 start 以后的，它的报错混不进去
        plat.write_text(log, (kept + "\n" if kept else "") + f"start {stamp()} code={code} model={self.model} effort={self.effort} "
                        f"worker_context={self.worker_context} timeout={self.timeout} resume={resume or '无'}\n")
        os.environ.update(AGY_CODE=code, AGY_GROUP=self.who["group"], AGY_ROLE=self.who["role"], AGY_STATE_DIR=state, AGY_BATCH=batch, AGY_ROOT=self.root)
        rec(code, run=now())
        if self.worker_budget > 0:
            rec(code, budget=self.worker_budget)
        env = dict(os.environ)
        env.pop("AGY_CLI_AUTO_COMPACT_OVERRIDE", None)
        if self.worker_context > 0:
            env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] = str(self.worker_context)

        cur, conv = prompt, resume
        while True:
            args = lib.agy_args(self.model, self.effort, conv, self.timeout, self.add)
            rc = watch.exec_with_guard(out_json, lib.RUNS, code, log, args, prompt=cur, env=env)
            self.stopped()
            if rc == 0:
                gate.clear_quota()
                now_conv = get(code, "conv")
                ask = f"{state}/{batch}.ask.md"
                if not self.worker and not told and lib.size(ask) and now_conv not in ("", "?"):
                    old = f"{state}/{batch}.ask.{stamp('%m%d-%H%M%S')}.md"
                    plat.replace(ask, old)
                    told = cur = self.own_call(ask, old)
                    rec(code, own_call=1)
                    plat.append(log, "--- own call ---\n")
                    conv, retries = now_conv, 0
                    continue
                # 交活前自查一次：同一个会话接着查，还算在这一批里。返工批已经有具体意见，不再自查。
                # 自查关着时，也要看汇报里的证据全不全，缺了先补上再送审
                if self_check and not first_json:
                    ck = call(selfcheck.main, "prompt", state, batch, code, lib.RUNS, self.root, self.base, self_check)[1]
                    if ck and os.path.isfile(out_json):
                        first_json = f"{state}/.first-{batch}.json"
                        shutil.copyfile(out_json, first_json)
                        rec(code, selfcheck=1)
                        if self.worker_budget > SELF_CHECK_BUDGET:
                            rec(code, budget=SELF_CHECK_BUDGET)
                        plat.append(log, "--- self check ---\n")
                        cur, conv, retries = ck, now_conv, 0
                        continue
                break
            if rc == 124:
                net = {"is_net": True, "err": f"模型等待超过 {watch.format_stall_label()}无动静"}
            else:
                net = gate.net_note(log, rec_path=path)
            if net.get("is_net"):
                if retries >= max_retries:
                    self.net_reason = f"断网中断（已自动接 {retries} 次仍失败）"
                    rec(code, net_exhausted=1)
                    break
                retries += 1
                rec(code, net_retries=retries)
                plat.append(log, f"net retry {retries} ({net['err']})\n")
                waited = gate.net_wait(os.getpid(), rec_path=path)
                self.stopped()
                if waited:
                    self.net_reason = f"断网等待超时（15 分钟内未恢复，已自动接 {retries - 1} 次）"
                    rec(code, net_exhausted=1)
                    break
                plat.append(log, f"--- net retry {retries} ---\n")
                if str(net["err"]).endswith("not_started"):
                    continue  # agy 没跑起来，这次的说明还没送到，原样再来
                got = lib.conv_from(out_json, code, resume)
                if got:
                    conv, cur = got, "刚才断网中断，先看 git status 和待办，接着做。"
                    if told:
                        cur += "\n\n" + told
                    if first_json:  # 断在说明送到之前，会话里就没有它
                        cur = "刚才断网中断，接着自查。\n\n" + ck
                else:
                    cur = "刚才断网中断，先看 git status 和待办，接着做。\n\n" + prompt
                continue
            quota = gate.quota_note(log, rec_path=path, model=self.model)
            if quota.get("is_quota"):
                self.quota_at = quota["hhmm"]
            break
        if first_json:  # 自查没跑成（限流、断网、出错）不连累已经做完的活
            rec(code, selfcheck_tokens=call(selfcheck.main, "merge", first_json, out_json, rc)[1])
            if rc:
                rec(code, selfcheck="failed")
            rc, self.net_reason, self.quota_at = 0, "", ""
            plat.remove(first_json)
        plat.append(log, f"end {stamp()} exit={rc}\n")
        self.settle_run(rc, resume, log, out_json)
        return rc

    def settle_run(self, rc, resume, log, out_json):
        """记账、记会话，单批时打印这一次的摘要。"""
        state, code, batch = self.state, self.cur, self.batch
        d, conv, tokens, detail = lib.load_json(out_json), "?", "?", "没拿到结果，看日志"
        if d:
            resp, last = d.get("response") or "", (d.get("last_response") or "").strip()
            with open(f"{state}/{batch}.out.md", "w", encoding="utf-8", newline="\n") as f:
                f.write(last if len(last) >= 80 else resp)
            before = lib.load_json(self.prev)
            pu = (before.get("usage") or {}) if before.get("conversation_id") == d.get("conversation_id") else {}

            def used(k):
                v = (d.get("usage") or {}).get(k)
                n = v - (pu.get(k) or 0) if isinstance(v, (int, float)) else -1
                return n if n >= 0 else "?"
            conv, tokens = d.get("conversation_id", "?"), used("total_tokens")
            detail = (f"状态 {d.get('status', '?')}，输入 {used('input_tokens')}，输出 {used('output_tokens')}，"
                      f"思考 {used('thinking_tokens')}，缓存读 {used('cache_read_tokens')}")
        if conv and conv != "?":
            if not resume:
                plat.write_text(f"{state}/.conv-{conv}", f"{self.model} {self.effort}\n")
            plat.write_text(f"{state}/.rules-{conv}", self.rules_sum + "\n")
            self.conv = conv
        r = get(code)
        notes = [self.warn] if self.warn else []
        if r.get("subagents"):
            notes.append(f"用了 {r['subagents']} 次自带子代理（规则不允许）")
        if "over_budget" in r:
            notes.append(f"用量过了上限 {r.get('budget', '')}，已叫它收尾")
        nudged = len(re.findall(r"(?m)^nudged=", lib.read(lib.rec_path(code))))
        if nudged:
            notes.append(f"光读不动手，提醒过 {nudged} 次")
        note = "；".join(notes)
        self.asked = lib.size(f"{state}/{batch}.ask.md") > 0
        rec(code, end=now(), rc=rc, tokens=tokens, **({"conv": conv} if conv != "?" else {}), **({"ask": 1} if self.asked else {}))
        lib.ledger(state, "agy", batch, rc, tokens, f"{code} {conv}{' 续接' if resume else ''}{' ' + note if note else ''}{' 提问' if self.asked else ''}")
        if rc == 0:
            self.take_cuts()
            if self.asked and not self.worker:
                self.note_ask()
        if self.multi:
            return
        level = {"hard": "难", "normal": "普通", "easy": "简单", "named": "点名"}.get(self.tier, self.tier)
        say(f"agy {batch}（{code}）exit={rc} 会话={conv}{'（续接）' if resume else ''} 模型={self.model}{f'（{level}）' if level else ''} "
            f"本次 token={tokens}（{detail}）{' 注意：' + note if note else ''}", f"汇报：{state}/{batch}.out.md")
        forks = [k for k in lib.activity.load_runs() if k.get("parent") == code and k.get("kind") == "agy"]
        if forks:
            say("分身：" + "".join(f"{k['code']} {k.get('name', '')} exit={k.get('rc', '')} token={k.get('tokens', '')}；" for k in forks))
        if self.asked:
            say(f"agy 有事等用户点头：{state}/{batch}.ask.md")
        if os.path.exists(f"{state}/{batch}.inbox.md"):
            say(f"插话还没被读到：{state}/{batch}.inbox.md")
        if rc:
            say(*lib.read(log).splitlines()[-5:])
            if self.net_reason:
                say(f"{self.net_reason}；网通后用：agy-run.exe {batch}-cont --resume {batch}")
            elif self.quota_at:
                say(f"这是限流不是出错，约 {self.quota_at} 恢复；现在 --resume {batch} 会自动等到点再开始。")
            else:
                say(f"没正常结束（被停掉、中断或出错）。先看 git status，再用 --resume {batch} 让它接着做；连续两次都这样就停下告诉用户。")

    # ---- 换到下一个编号 ----

    def register(self, batch, title, conv, **more):
        """给下一批或返工建好登记，再往上一个写 next=（反过来的话等它的脚本会追丢）。"""
        code, t = lib.new_code("a"), now()
        if get(self.cur, "queue"):
            rec(self.cur, queue="")
        rec(code, kind="agy", **self.who, batch=batch, title=title, proj=self.proj, root=self.root, state=self.state, start=t, run=t,
            model=self.model, effort=self.effort, tier=self.tier, base=self.base, resume=conv, conv=conv, out=self.out)
        rec(code, *more.pop("pairs", ()), **more)
        if self.rest:
            rec(code, queue=",".join(self.rest))
        lib.rec_me(code)
        rec(self.cur, next=code)
        self.cur, self.batch = code, batch
        self.codes.append(code)

    def snapshot_usage(self, conv):
        """记下这个会话到现在用了多少，跑完只记增量。"""
        if self.prev:
            plat.remove(self.prev)
        self.prev, best = f"{self.state}/.prev-{self.batch}.json", {}
        if conv:
            for f in os.scandir(self.state):
                if f.name.endswith(".json"):
                    d = lib.load_json(f.path)
                    if d.get("conversation_id") == conv and self._total(d) >= self._total(best):
                        best = d
        plat.write_text(self.prev, lib.json.dumps(best))

    @staticmethod
    def _total(d):
        return (d.get("usage") or {}).get("total_tokens") or 0

    # ---- 审核和返工 ----

    def review(self, last_rev, last_file):
        """在子进程里跑审核，返回被审批次登记里的结果。审核出错、限流、没输出、读不懂的，等一会儿重审一次。"""
        args = [self.batch, "--parent-code", self.cur, "--inline"]
        for flag, v in (("--base", self.base), ("--prev-review-rev", last_rev), ("--prev-review", last_file)):
            if v:
                args += [flag, v]
        for again in (True, False):
            rec(self.cur, review_state="running")
            p = lib.child(plat.py("review.py", *args), env={**os.environ, "AGY_STATE": self.state}, stderr=lib.subprocess.STDOUT)
            rec(self.cur, review_state="done")
            self.stopped()
            r = get(self.cur)
            if again and (r.get("review_error") == "1" or "review_verdict" not in r):
                rec(self.cur, review_retry=1)
                time.sleep(lib.env_float("AGY_REVIEW_RETRY_WAIT", 60))
                continue
            break
        if not self.multi:
            say(p.stdout.rstrip("\n"))
        return r

    def make_plan(self, review_file):
        """返工换做法：让编排先出一份方案；出不了也照样换，由干活的自己重新查原因。返回方案文件和它的编号。"""
        name = call(rework.main, "plan-brief", self.state, self.orig_b, review_file)[1]
        rec(self.cur, review_state="running")
        p = lib.child(plat.py("plan.py", name, "--inline", "--parent-code", self.cur), env={**os.environ, "AGY_STATE": self.state}, stderr=lib.subprocess.DEVNULL)
        rec(self.cur, review_state="done")
        self.stopped()
        plan = f"{self.state}/{name}.plan.md"
        return [plan] if p.returncode == 0 and lib.size(plan) else [], get(self.cur, "plan_code")

    def review_loop(self, chain):
        """审核、返工直到有结论。返回 (结论, 返工轮数, 最后的审核文件, 建议条数, 返工出错没有, 退出码)。"""
        state, orig = self.state, self.orig_b
        rounds, last_file, last_rev, title = 0, "", "", self.title or self.orig_b
        while True:
            r = self.review(last_rev, last_file)
            last_file, last_rev = r.get("review_file", ""), r.get("review_rev", "")
            suggest, verdict = int(r.get("review_suggestions") or 0), r.get("review_verdict") or "ask"
            if r.get("review_code"):
                chain.append(r["review_code"])
            if suggest:
                call(rework.main, "minor", state, orig, last_file)
            if verdict == "rework" and rounds == 0:  # 首审退回的记进错题本；复审说的多半是同一处，不重复记
                call(lessons.main, "note", self.root, last_file)
            if verdict == "pass":
                self.rework_note = call(rework.main, "passed", state, orig)[1]
                return "pass", rounds, last_file, suggest, False, 0
            # 问老板但也写了「必须改」的，先照着改；没有要改的才算有事要老板看
            if verdict == "ask" and call(rework.main, "must", last_file)[0]:
                return "ask", rounds, last_file, suggest, False, 0
            # 先照审核意见改；还没好就收口，没改好的由下一批开头补。轮数按账本数；再看一眼 rounds，账本写不进去时也停得下来
            step, _, tail = call(rework.main, "next", state, self.fix_rounds, self.fix_total, orig, last_file)[1].partition("\n")
            if rounds > self.fix_rounds or tail or step not in ("fix", "replan"):
                self.rework_note = tail or self.rework_note
                rec(self.cur, review_verdict="rework_limit")
                return "rework_limit", rounds, last_file, suggest, False, 0

            rounds += 1
            batch = f"{orig}-fix{rounds}"
            if os.path.exists(f"{state}/{batch}.json"):
                batch += stamp("-%H%M%S")
            before = (self.model, self.effort)
            self.model, self.effort, self.tier, self.saved = pick_model(state, self.root, orig, step)
            conv = self.conv if before == (self.model, self.effort) and self.conv != "?" else ""  # 升了一档就新开会话，返工说明里材料是全的
            plan, name = [], title
            if step == "replan":  # 开新会话做，免得被前几轮的思路带着走
                conv, name = "", f"换个做法，{title}"
                plan, plan_code = self.make_plan(last_file)
                if plan_code:
                    chain.append(plan_code)
            call(rework.main, "brief", state, orig, batch, step, last_file, *plan)
            if not lib.size(f"{state}/{batch}.md"):
                return "ask", rounds, last_file, suggest, False, 0
            self.register(batch, f"返工第 {rounds} 轮：{name}", conv, pairs=[("from", self.cur)], fix_of=self.orig_code, fix_round=rounds)
            chain.append(self.cur)
            self.snapshot_usage(conv)
            self.warn = ""
            rc = self.run_agy(self.prompt_for(batch, f"{state}/{batch}.md", conv), conv)
            if rc:
                return "ask", rounds, last_file, suggest, True, rc

    def boss_hint(self):
        """结论末尾给老板的几行：等用户点头的、遗留、总进度、老板自己的花费。"""
        out = [f"等用户点头：{self.state}/{b}.ask.md（有答案后写进 {self.state}/{b}.answer.md，跑 agy-run.exe {b} --answer）" for b in self.asks]
        if self.blocked:
            out.append(f"要等这个答案的批先没跑：{'、'.join(self.blocked)}（答完用 agy-run.exe {' '.join(self.blocked)} --resume {self.asks[-1]} 接着派）")
        out += [self.rework_note, self.goal_note, call(boss_info.main, "calls-hint", self.first)[1], call(boss_info.main, "context-hint", self.boss_context)[1]]
        return "\n".join(x for x in out if x)

    # ---- 整条链 ----

    def work(self):
        os.chdir(self.root)
        plat.keep_awake()
        lib.block_push()
        lib.use_bin()
        # 限流退避期先等（在拿目录锁之前，避免占着目录挡住别人）
        if gate.quota_wait(os.getpid(), rec_path=lib.rec_path(self.code)):
            self.stopped()
        lock = lib.root_lock_dir(self.root)
        lib.take_lock(lock, f"{self.code}（{self.batch}）")
        self.held = lock

        answer, stop_at, reason, remain, final = self.answer, "", "", [], 0
        self.at = -1
        while self.at + 1 < len(self.batches):
            self.at += 1
            self.orig_b, self.rest = self.batches[self.at], self.batches[self.at + 1:]
            state, orig = self.state, self.orig_b
            brief = f"{state}/{orig}.md"
            if self.at:
                self.stopped()  # 上一批已被停掉的，绝不开下一批
                if self.conv in ("", "?"):
                    stop_at, reason, remain, final = orig, "上一批未返回有效会话 ID，无法续接", [orig, *self.rest], 1
                    break
                before = (self.model, self.effort)
                self.model, self.effort, self.tier, self.saved = pick_model(state, self.root, orig)
                if before != (self.model, self.effort):
                    self.conv = ""  # 换了模型就新开会话
                self.base, self.title = lib.git(self.root, "rev-parse", "HEAD"), lib.title_of(brief)
                self.register(orig, self.title, self.conv, pairs=[("from", call(rework.main, "from", state, orig)[1])], saved=self.saved)
                boss_info.main(["record", lib.rec_path(self.cur)])
                answer, self.warn = "", self.saved
            self.orig_code = self.cur
            conv = self.conv
            # 旧的提问和已用过的回答归档，免得和这次混在一起
            t = stamp("%m%d-%H%M%S")
            prompt = self.prompt_for(orig, brief, conv, answer)
            if os.path.exists(f"{state}/{orig}.ask.md"):
                plat.replace(f"{state}/{orig}.ask.md", f"{state}/{orig}.ask.{t}.md")
            if answer:
                plat.replace(answer, f"{state}/{orig}.answer.{t}.md")
            chain, start = [self.cur], now()
            self.snapshot_usage(conv)
            reviewed = not (self.worker or self.no_review or self.reviewer == "boss")
            # 只有要送审的首批才自查；分身由负责人看，不送审的由老板看
            rc = self.run_agy(prompt, conv, ("full" if self.self_check == "on" else "evidence") if reviewed else "")

            def note(verdict, rounds=0, failed=False, rev_file="", suggest=0, **more):
                rec(self.orig_code, final_verdict=verdict, fix_rounds=rounds)
                self.items.append({
                    "orig_code": self.orig_code, "orig_b": orig, "cur_b": self.batch, "base_rev": self.base, "verdict": verdict, "rounds": rounds,
                    "start": start, "end": now(), "failed": failed, "asked": self.asked, "rev_file": rev_file, "suggest": suggest, "codes": chain, **more})

            if not reviewed or rc:
                if not self.multi:
                    return rc
                if rc == 0:
                    note("pass", no_review=True)
                    continue
                note("error", failed=True)
                reason = self.net_reason or (f"触发限流，约 {self.quota_at} 恢复" if self.quota_at else f"运行出错（exit={rc}）")
                stop_at, remain, final = orig, self.rest, rc
                break

            verdict, rounds, rev_file, suggest, failed, rc = self.review_loop(chain)

            # 返工过还没好：带进下一批开头先补，或者单独排一批清理，不停下来等人。自动返工关着时由老板定，照旧停下
            carried, left, stuck = "", False, False
            if verdict == "rework_limit" and self.fix_rounds > 0:
                how, _, tail = call(rework.main, "settle", state, orig, self.rest[0] if self.rest else "", rev_file)[1].partition("\n")
                if how == "carry":
                    carried = self.rest[0]
                elif how.startswith("rest "):
                    carried = how[5:]
                    self.queue_next([carried])
                left = how == "leave"
                self.rework_note = tail or self.rework_note
                if carried:
                    rec(self.cur, carried_to=carried)
            # 有总清单的，这一批有结论了就打勾；连着几批没往前，停下来换办法
            if verdict in ("pass", "rework_limit"):
                self.goal_note = call(goal.main, "note", state, orig)[1]
                if self.goal_note.startswith("stuck\n"):
                    stuck, self.goal_note = True, self.goal_note[6:]
                # 清单做到头了：接着收遗留和看得见的小毛病，再把成品从头用一遍。没走完的、等用户点头的先不收
                if self.goal_note and (verdict == "pass" or left) and not self.rest and not self.asks:
                    name, _, text = call(goal.main, "wrap", state, orig)[1].partition("\n")
                    if name:
                        self.goal_note += "\n" + text
                        if name != "-":
                            stuck = False
                            self.queue_next([name])

            if not self.multi:
                say(report.single(lib.RUNS, state, self.root, self.base, self.batch, rev_file, verdict, rounds, start, failed, self.boss_hint(), chain))
                rec(self.orig_code, final_verdict=verdict, fix_rounds=rounds)
                return rc if failed else 0

            self.asked = self.asked or orig in self.asks  # 首轮留下的问题，返工以后还在
            note(verdict, rounds, failed, rev_file, suggest, carried_to=carried, left=left)
            # 接着跑的：通过、没改好的已经有去处、审核只是有话跟老板说（写了「后面先停」的除外）
            go = verdict == "pass" or bool(carried) or left
            if verdict == "ask" and get(self.cur, "review_error") == "0" and not re.search(r"后面先停[：:]", lib.read(rev_file)):
                go = True
            if go and not failed and not (stuck and self.rest):
                continue
            if failed:
                reason, final = self.net_reason or f"返工出错（exit={rc}）", rc
            elif go:
                reason = "总进度没往前"
            else:
                reason = f"返工已达上限（{rounds} 轮）" if verdict == "rework_limit" else "问老板"
            stop_at, remain = orig, self.rest
            break

        cmd = f"agy-run.exe {' '.join(remain)} --resume {stop_at}{' --no-review' if self.no_review else ''}" if stop_at and remain else ""
        say(report.multi(lib.RUNS, self.state, self.root, self.items, stop_at, reason, cmd, self.boss_hint(), remain))
        return final


def main():
    run = Run(lib.adopted() or front(sys.argv[1:]))
    lib.rec_me(run.code)
    lib.on_stop(lambda: run.codes)
    lib.guarded(run.work, run.finish)


if __name__ == "__main__":
    plat.setup()
    main()
