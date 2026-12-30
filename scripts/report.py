"""派活结束时给老板看的短结论：single 是只派一批的，multi 是连着派几批的。"""
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check  # noqa: E402
import plat  # noqa: E402
import rework  # noqa: E402


def single(runs, state, root, base_rev, cur_b, rev_file, verdict, rounds, start, failed, boss_hint, codes):
    """不超过 20 行。"""
    elapsed = max(0, int(time.time()) - int(start))
    m, s = divmod(elapsed, 60)
    dur = f"{m}m{s}s" if m else f"{s}s"

    total_tok = 0
    unknown_tok = False
    suggest_n = 0
    for c in codes:
        p = plat.join(runs, f"{c}.rec")
        tok_s = ""
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    if line.startswith("tokens="):
                        tok_s = line.split("=", 1)[1].strip()
                    elif line.startswith("review_suggestions="):
                        sv = line.split("=", 1)[1].strip()
                        if sv.isdigit():
                            suggest_n = int(sv)
        except OSError:
            continue
        if tok_s.isdigit():
            total_tok += int(tok_s)
        else:
            unknown_tok = True
    tok_label = f"{total_tok}+（部分未知）" if unknown_tok and total_tok else (str(total_tok) if total_tok else "?")

    changed_count = check.size_label(root, base_rev)

    out_path = plat.join(state, f"{cur_b}.out.md")
    out_text = ""
    if os.path.exists(out_path):
        try:
            with open(out_path, encoding="utf-8", errors="replace") as f:
                out_text = f.read()
        except OSError:
            out_text = ""

    tests_info = "见汇报"
    for line in out_text.splitlines():
        st = line.strip()
        if re.search(r"(Ran \d+ tests?|\d+\s+passed|通过.*测试|测试.*通过|OK$)", st):
            tests_info = st[:100]
            break

    user_change = "见汇报"
    _FIXED_HEADING_RE = re.compile(
        r"^(?:\*\*)?(?:做完了哪几项|做了什么|改动汇总|完成情况|完成清单|提交(?:信息)?|测试结果|验证结果|截图目录[^：:]*|截图里看到的明显问题|没做完或拿不准的地方[^：:]*|风险|汇报)(?:\*\*)?[：:]?\s*$"
    )
    for line in out_text.splitlines():
        st = line.strip()
        if not st or st.startswith("#") or st.startswith("```"):
            continue
        if st.startswith(("---", "===", "|")):
            continue
        st_no_num = re.sub(r"^(?:[-*+•]|\d+[\.、\)])\s*", "", st).strip()
        if not st_no_num:
            continue
        if _FIXED_HEADING_RE.match(st_no_num):
            continue
        st_clean = re.sub(r"^(?:\*\*)?(?:做完了哪几项|做了什么|改动汇总|完成情况|结论)(?:\*\*)?[：:]\s*", "", st_no_num).strip()
        if not st_clean or _FIXED_HEADING_RE.match(st_clean):
            continue
        user_change = st_clean[:100]
        break

    shots = []
    img_re = re.compile(r"[^\s`'\"()\[\],;<>]+\.(?:png|jpg|jpeg|webp)", re.IGNORECASE)
    for match in img_re.finditer(out_text):
        val = match.group(0)
        if val not in shots:
            shots.append(val)
        if len(shots) >= 3:
            break

    boss_items = []
    checked = ""  # 审核写的「核对过」：老板看它就知道哪些不用再看
    _SECTION_STOP_RE = re.compile(
        r"^(?:#{1,6}\s+|(?:\*\*)?(?:结论|档位|必须改|需要老板看|建议(?:（不返工）|\(不返工\))?|核对过|核验依据|审核依据|证据|检查结果|说明|备注|补充|总结|风险)(?:\*\*)?[：:]|(?:-\s*)?(?:\*\*)?(?:核验依据|审核依据|检查结果|结论|必须改|证据)(?:\*\*)?[：:]\s*$)"
    )
    if rev_file and os.path.exists(rev_file):
        try:
            with open(rev_file, encoding="utf-8", errors="replace") as f:
                rlines = f.read().splitlines()
        except OSError:
            rlines = []
        checked = next((x.strip() for x in rlines if x.strip().startswith("核对过：")), "")[:200]
        in_boss = False
        for line in rlines:
            st = line.strip()
            if not in_boss:
                if re.match(r"^(?:\*\*)?需要老板看(?:\*\*)?[：:]?", st):
                    in_boss = True
                    rest = re.sub(r"^(?:\*\*)?需要老板看(?:\*\*)?[：:]?\s*", "", st).strip()
                    if rest:
                        if rest.lstrip("-* ").strip() == "无":
                            break
                        boss_items.append(rest[:120])
                continue
            if not st:
                if boss_items:
                    break
                continue
            if _SECTION_STOP_RE.match(st) or st.startswith("---"):
                break
            if re.match(r"^[-*•]\s*(?:\*\*)?(?:核验依据|审核依据|结论|必须改|证据)(?:\*\*)?[：:]", st):
                break
            cleaned = re.sub(r"^[-*•]\s*", "", st).strip()
            if not boss_items and cleaned == "无":
                boss_items = []
                break
            boss_items.append(st[:120])

    verdict_map = {
        "pass": "通过",
        "rework_limit": "返工已达上限",
        "ask": "问老板",
    }
    res_label = "返工出错" if failed else verdict_map.get(verdict, "问老板")
    sug_suffix = f"；另有 {suggest_n} 条建议" if suggest_n > 0 else ""

    lines = [
        "--- 自动审核闭环结论 ---",
        f"结果：{res_label}（返工 {rounds} 轮）{sug_suffix}",
        f"用时与 token：{dur}，合计 token={tok_label}（链：{' -> '.join(codes)}）",
        f"改了几个文件：{changed_count}",
        f"测试：{tests_info}",
        f"用户能看到的变化：{user_change}",
    ]
    if boss_items and not (len(boss_items) == 1 and boss_items[0].lstrip("- ").strip() == "无"):
        lines.append("需要老板看：")
        tail_reserve = 3 + (1 if shots else 0) + (1 if checked else 0) + len(boss_hint.strip().splitlines())
        max_boss = max(1, 20 - len(lines) - tail_reserve)
        for item in boss_items[:max_boss]:
            lines.append(item if item.startswith("-") else f"- {item}")
    else:
        lines.append("需要老板看：无")

    if checked:
        lines.append(f"审核{checked}")
    if shots:
        lines.append("截图：" + ", ".join(shots))
    lines.append(f"汇报：{out_path}")
    if rev_file:
        lines.append(f"审核：{rev_file}")
    if boss_hint.strip():
        lines.extend(x.strip() for x in boss_hint.strip().splitlines() if x.strip())

    if len(lines) > 20:
        lines = lines[:17] + lines[-3:]
    return "\n".join(lines[:20])


def multi(runs, state, root, items, stopped_at, stop_reason, next_cmd, boss_hint, stop_remain):
    """前面通过的每批最多 4 行，最后一批给完整结论，总共不超过 30 行。items 是每批的摘要。"""
    _FIXED_HEADING_RE = re.compile(
        r"^(?:\*\*)?(?:做完了哪几项|做了什么|改动汇总|完成情况|完成清单|提交(?:信息)?|测试结果|验证结果|截图目录[^：:]*|截图里看到的明显问题|没做完或拿不准的地方[^：:]*|风险|汇报)(?:\*\*)?[：:]?\s*$"
    )
    _SECTION_STOP_RE = re.compile(
        r"^(?:#{1,6}\s+|(?:\*\*)?(?:结论|档位|必须改|需要老板看|建议(?:（不返工）|\(不返工\))?|核对过|核验依据|审核依据|证据|检查结果|说明|备注|补充|总结|风险)(?:\*\*)?[：:]|(?:-\s*)?(?:\*\*)?(?:核验依据|审核依据|检查结果|结论|必须改|证据)(?:\*\*)?[：:]\s*$)"
    )
    verdict_map = {
        "pass": "通过",
        "rework_limit": "返工已达上限",
        "ask": "问老板",
        "error": "出错",
    }

    def summarize(it):
        dur_s = max(0, int(it["end"]) - int(it["start"]))
        m, s = divmod(dur_s, 60)
        dur = f"{m}m{s}s" if m else f"{s}s"
        total_tok = 0
        unknown = False
        sug = int(it.get("suggest") or 0)
        for c in it.get("codes") or []:
            tok_s = ""
            try:
                with open(plat.join(runs, f"{c}.rec"), encoding="utf-8") as f:
                    for line in f:
                        if line.startswith("tokens="):
                            tok_s = line.split("=", 1)[1].strip()
                        elif line.startswith("saved=") and line.strip() != "saved=":
                            it["saved"] = "；" + line.split("=", 1)[1].strip()
                        elif line.startswith("review_suggestions="):
                            sv = line.split("=", 1)[1].strip()
                            if sv.isdigit():
                                sug = int(sv)
            except OSError:
                continue
            if tok_s.isdigit():
                total_tok += int(tok_s)
            else:
                unknown = True
        tok_label = f"{total_tok}+" if unknown and total_tok else (str(total_tok) if total_tok else "?")
        changed = check.size_label(root, it.get("base_rev"))
        out_path = plat.join(state, f"{it['cur_b']}.out.md")
        out_text = open(out_path, encoding="utf-8", errors="replace").read() if os.path.exists(out_path) else ""
        tests_info = "见汇报"
        for line in out_text.splitlines():
            st = line.strip()
            if re.search(r"(Ran \d+ tests?|\d+\s+passed|通过.*测试|测试.*通过|OK$)", st):
                tests_info = st[:80]
                break
        user_change = "见汇报"
        for line in out_text.splitlines():
            st = line.strip()
            if not st or st.startswith(("#", "```", "---", "===", "|")):
                continue
            st_no = re.sub(r"^(?:[-*+•]|\d+[\.、\)])\s*", "", st).strip()
            if not st_no or _FIXED_HEADING_RE.match(st_no):
                continue
            st_cl = re.sub(r"^(?:\*\*)?(?:做完了哪几项|做了什么|改动汇总|完成情况|结论)(?:\*\*)?[：:]\s*", "", st_no).strip()
            if not st_cl or _FIXED_HEADING_RE.match(st_cl):
                continue
            user_change = st_cl[:90]
            break
        shots = []
        for match in re.finditer(r"[^\s`'\"()\[\],;<>]+\.(?:png|jpg|jpeg|webp)", out_text, re.IGNORECASE):
            if match.group(0) not in shots:
                shots.append(match.group(0))
            if len(shots) >= 3:
                break
        boss_items = []
        checked = ""
        rf = it.get("rev_file") or ""
        if rf and os.path.exists(rf):
            rlines = open(rf, encoding="utf-8", errors="replace").read().splitlines()
            checked = next((x.strip() for x in rlines if x.strip().startswith("核对过：")), "")[:200]
            in_boss = False
            for line in rlines:
                st = line.strip()
                if not in_boss:
                    if re.match(r"^(?:\*\*)?需要老板看(?:\*\*)?[：:]?", st):
                        in_boss = True
                        rest = re.sub(r"^(?:\*\*)?需要老板看(?:\*\*)?[：:]?\s*", "", st).strip()
                        if rest:
                            if rest.lstrip("-* ").strip() == "无":
                                break
                            boss_items.append(rest[:100])
                    continue
                if not st:
                    if boss_items:
                        break
                    continue
                if _SECTION_STOP_RE.match(st) or st.startswith("---"):
                    break
                cleaned = re.sub(r"^[-*•]\s*", "", st).strip()
                if not boss_items and cleaned == "无":
                    boss_items = []
                    break
                boss_items.append(st[:100])
        res_label = "返工出错" if it.get("failed") and it.get("verdict") != "error" else verdict_map.get(it.get("verdict"), "问老板")
        if it.get("no_review") and it.get("verdict") == "pass":
            res_label = "完成（未审核）"
        if it.get("carried_to"):
            res_label = f"没全过，剩下的带进 {it['carried_to']}"
        elif it.get("left"):
            res_label = "没全过，剩下的记进遗留"
        if it.get("asked"):
            res_label += "，有事等用户点头"
        return {
            "dur": dur, "tok": tok_label, "sug": sug, "changed": changed,
            "tests": tests_info, "change": user_change, "shots": shots,
            "boss": boss_items, "checked": checked, "out": out_path, "rf": rf, "label": res_label,
        }

    head_word = f"中途停在 {stopped_at}" if stopped_at else f"全部完成（{len(items)} 批）"
    lines = [f"--- 连续派批结论：{head_word} ---"]
    # 只派了一批、后面的是脚本自己接着排的：先给派的那一批一句结论，照批次名找结论的脚本才找得到
    first = items[0]["orig_b"] if items else ""
    if len(items) > 1 and all(x["orig_b"].startswith(first + "-") and rework.derived(state, x["orig_b"]) for x in items[1:]):
        end = items[-1]
        word = "返工已达上限" if end.get("left") else summarize(end)["label"]
        lines.append(f"[{first}] 结果：{word}（剩下的由 {end['orig_b']} 接着做，见下面）")

    # 前面通过的每批最多 4 行（各自独立成行，不截断汇报路径）
    for it in items[:-1]:
        info = summarize(it)
        sug_s = f"；另有 {info['sug']} 条建议" if info["sug"] > 0 else ""
        sug_s += it.get("saved", "")
        lines.append(f"[{it['orig_b']}] {it['orig_code']} {info['label']}（返工 {it['rounds']} 轮，{info['dur']}，token={info['tok']}）{sug_s}")
        lines.append(f"  变化：{info['change']}")
        lines.append(f"  测试：{info['tests'][:70]}")
        lines.append(f"  汇报：{info['out']}")

    # 最后一批给完整结论
    if items:
        last = items[-1]
        info = summarize(last)
        sug_s = f"；另有 {info['sug']} 条建议" if info["sug"] > 0 else ""
        sug_s += last.get("saved", "")
        lines.append(f"[{last['orig_b']}] 结果：{info['label']}（返工 {last['rounds']} 轮）{sug_s}")
        lines.append(f"用时与 token：{info['dur']}，合计 token={info['tok']}（链：{' -> '.join(last['codes'])}）")
        lines.append(f"改了几个文件：{info['changed']}")
        lines.append(f"测试：{info['tests']}")
        lines.append(f"用户能看到的变化：{info['change']}")
        if info["boss"]:
            lines.append("需要老板看：")
            for bi_txt in info["boss"][:3]:
                lines.append(bi_txt if bi_txt.startswith("-") else f"- {bi_txt}")
        else:
            lines.append("需要老板看：无")
        if info["checked"]:
            lines.append(f"审核{info['checked']}")
        if info["shots"]:
            lines.append("截图：" + ", ".join(info["shots"]))
        lines.append(f"汇报：{info['out']}")
        if info["rf"]:
            lines.append(f"审核：{info['rf']}")

    tail = []
    if stopped_at:
        tail.append(f"停在：{stopped_at}（{stop_reason}）")
        if stop_remain:
            tail.append(f"还剩：{', '.join(stop_remain)}")
        if next_cmd:
            tail.append(f"接着跑：{next_cmd}")
    if boss_hint.strip():
        tail.extend(x.strip() for x in boss_hint.strip().splitlines() if x.strip())

    # 硬性保证总行数 <= 30，优先保留开头标题、停靠/续跑提示和结尾提示
    max_total = 30
    if len(lines) + len(tail) > max_total:
        keep_head = max(1, max_total - len(tail) - 1)
        lines = lines[:keep_head] + ["...（前批摘要已压缩）"]
    final_lines = lines + tail
    return "\n".join(final_lines[:max_total])
