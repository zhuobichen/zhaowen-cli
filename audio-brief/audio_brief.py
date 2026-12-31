"""audio-brief：把当天公众号 AI 文章压成 30 分钟跑步听的口播稿。

模块分工：config（常量/路径）· prompts（模板）· jev（打分）· filters（收集与剔除）·
ledger（跨天判重，计划任务关闭）· model（调模型）· 本文件（选题/写稿/合成/命令行）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import re
import subprocess
import sys

from config import (  # noqa: F401
    CHARS_PER_MIN, GUARANTEE_RATE, RATE, SECTION_OVERSHOOT, VOICE, WEFLOW_SCRIPTS, _weflow_scripts_dir,
)
from prompts import (  # noqa: F401
    CHUNK_PROMPT, GROUP_HINT, MATERIAL_REFS, MERGE_PROMPT, META_LEADINS, NOVELTY_PROMPT, PART_HINT, PROMPT, SECTION_PROMPT, SOLO_HINT, TRANSITIONS, WRITE_PROMPT,
)
from jev import (  # noqa: F401
    JEV_LEVELS, JEV_MAGNITUDE, JEV_MUST, JEV_QUESTIONS, jev_summary, score_with_jev,
)
from filters import (  # noqa: F401
    HARD_BLOCK, OFF_TOPIC, SOFT_BLOCK, TECH_SIGNALS, collect, is_blocked, read_body,
)
from ledger import (  # noqa: F401
    DUP_HARD, DUP_SOFT, LEDGER, LEDGER_DAYS, _shingles, _similar, append_ledger, judge_novelty, load_ledger, mark_repeats, render_recent,
)
from model import (  # noqa: F401
    _ids_of, _parse_json, call_model,
)


def build_corpus(items: list[dict]) -> str:
    blocks = []
    for it in items:
        # 不注入日报里的"相关度"：那是按另一个读者画像（环境科学）打的分，
        # 拿它当权重会把选题带偏。这里让模型按 Agent 方向自己判断轻重。
        # 编号用**当天全局编号**（it['gid']）：分块归堆时各块的编号能对得上，
        # 而且题面里"1 到 N 都分配完了"这句自查才有意义。
        jev = (it.get('jev') or {}).get('score')
        tag = f"｜Jev价值 {jev:.2f}/4" if isinstance(jev, (int, float)) else ''
        rep = it.get('repeat')
        if rep:
            when = (rep.get('ref') or {}).get('date', '之前')
            tag += f"｜⚠ 与 {when} 讲过的事相似 {rep['sim']:.2f}"
        blocks.append(f"### 材料 {it.get('gid')}｜{it['source']}｜{it['title']}{tag}\n{it['body']}")
    return '\n\n'.join(blocks)


async def synth(text: str, out: pathlib.Path) -> None:
    import edge_tts
    await edge_tts.Communicate(text, VOICE, rate=RATE).save(str(out))


def audio_seconds(path: pathlib.Path) -> float:
    r = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                        '-of', 'default=noprint_wrappers=1:nokey=1', str(path)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def render_candidates(cands: list[dict]) -> str:
    lines = []
    for i, c in enumerate(cands, 1):
        pk, ms = c['pick'], c['members']
        scores = [(m.get('jev') or {}).get('score') for m in ms]
        scores = [s for s in scores if isinstance(s, (int, float))]
        avg = f"｜Jev均分 {sum(scores)/len(scores):.2f}" if scores else ''
        lines.append(f"【候选 {i}】[{pk.get('weight', '')}] {pk.get('topic', '')}{avg}")
        lines.append(f"  为什么：{pk.get('why', '')}")
        lines.append(f"  线索：{pk.get('angle', '')}")
        lines.append(f"  包含 {len(ms)} 篇：" +
                     '；'.join(f"{m['source']}《{m['title'][:34]}》" for m in ms))
    return '\n'.join(lines)


def select_items(items: list[dict], date: str, model: str, lo_picks: int = 10,
                 hi_picks: int = 13, chunk: int = 25,
                 ledger: list[dict] | None = None) -> tuple[list[dict], dict, dict, dict]:
    """第一阶段：读全部，只输出**选题清单**（小输出，可审计）。分两步。

    为什么分两阶段（2026-12-10 实测）：让 qwen-long 一次读 98 篇再直接写 25 分钟稿，
    它会把图像生成、支付基建包装成"AI 理解世界的方式升级"来凑字数，
    甚至把同一话题（Nano Banana / ORGWorld / HySparse）拆成两段重复讲。
    长上下文模型擅长检索归纳，不擅长编辑取舍。

    为什么还要**分块**（2026-12-10 晚实测的坑）：一次把 98 篇（36.8 万 tokens）丢给
    qwen-long 让它归 10 个话题，它只处理了编号 1 到 29 就收工，还写"其余所有材料均按主题
    归堆并覆盖"——覆盖 27/98，而且把「Claude Code 开始用代码调用工具」这种最该讲的漏掉了。
    所以改成：

      1a. **分块归堆**：每 25 篇一次，只要求分 2~4 个话题，并且**每个编号都要有去处**
          （进话题或进 skip）。块内 25 个编号是能用眼睛数清的，漏不掉。
      1b. **合并选题**：把 4 块归出的十几个候选话题（只给话题名+线索+标题，不再给全文）
          合成最终的 10~13 个，排顺序、定深浅。这一步只处理几十行文本，很便宜。

    覆盖面因此由 1a 保证（块内不许漏），时长由 1b 控制（话题数定了，段落数就定了）。
    """
    by_gid = {it['gid']: it for it in items}
    usage_sum = {'prompt_tokens': 0, 'completion_tokens': 0, 'seconds': 0.0}
    cands, unassigned = [], set()

    def absorb(data: dict) -> set:
        """把一次归堆结果并进 cands，返回它分配掉的编号。"""
        local = set()
        for p in data.get('picks') or []:
            ms = []
            for gid in _ids_of(p):
                if gid in by_gid and gid not in local:
                    local.add(gid)
                    ms.append(by_gid[gid])
            if ms:
                cands.append({'members': ms, 'pick': p})
        for s in data.get('skip') or []:
            local.update(g for g in _ids_of(s) if g in by_gid)
        return local

    # 1a：分块归堆。**失败要能降级**：2026-12-10 晚实测，第 2 块被 DashScope 的内容审核
    # 挡了一次（data_inspection_failed，400），而同样的 39 万 tokens 一次性发是过得去的
    # ——说明是块内某篇文章触发的。直接把整篇跑挂了不值得，所以对半切开重试，
    # 切到单篇还过不去就把那篇记为"未进稿（内容审核未通过）"，其余照跑。
    pending = [(items[i:i + chunk], 1) for i in range(0, len(items), chunk)]
    while pending:
        part, level = pending.pop(0)
        tag = f"{part[0]['gid']}-{part[-1]['gid']}"
        try:
            prompt = CHUNK_PROMPT.format(date=date, count=len(part), corpus=build_corpus(part))
            raw, u = call_model(prompt, model, max_tokens=3000, tries=2)
        except Exception as e:                      # noqa: BLE001 - 审核/网络统一降级
            msg = re.sub(r'\s+', ' ', str(e))[:90]
            if len(part) > 4:
                mid = len(part) // 2
                print(f"   块 {tag}（{len(part)} 篇）失败，对半切开重试：{msg}")
                pending.insert(0, (part[mid:], level + 1))
                pending.insert(0, (part[:mid], level + 1))
            else:
                print(f"   块 {tag} 已切到 {len(part)} 篇仍失败，跳过这片：{msg}")
                unassigned.update(it['gid'] for it in part)
            continue
        for k in usage_sum:
            usage_sum[k] += u.get(k) or 0
        data = _parse_json(raw, '分块归堆')
        assigned = absorb(data)
        missing = sorted({it['gid'] for it in part} - assigned)
        unassigned.update(missing)
        skip_n = sum(len(_ids_of(s)) for s in (data.get('skip') or []))
        note = f"，漏编号 {missing}" if missing else ''
        print(f"   块 {tag}: {len(part)} 篇 → "
              f"{len(data.get('picks') or [])} 个候选话题（累计 {len(cands)}），"
              f"skip {skip_n} 篇{note}")

    # 1b：合并成最终话题数
    data = {'picks': [], 'skip': []}
    if cands:
        try:
            mp = MERGE_PROMPT.format(date=date, k=len(cands), lo=lo_picks, hi=hi_picks,
                                     candidates=render_candidates(cands),
                                     recent=render_recent(ledger or []) or
                                     '（没有历史记录；有什么讲什么，不要为了回避重复而舍弃材料）')
            raw, u = call_model(mp, model, max_tokens=4000)
            for k in usage_sum:
                usage_sum[k] += u.get(k) or 0
            data = _parse_json(raw, '合并选题')
        except Exception as e:                      # noqa: BLE001 - 合并失败不能连累整篇
            # 兜底：不合并，按候选顺序取前 hi_picks 个，深浅按候选自带的。宁可粗糙也不崩。
            err = re.sub(r'\s+', ' ', str(e))[:80]
            print(f"   合并选题失败（{err}），改为按候选顺序取前 {hi_picks} 个")
            data = {'picks': [{'ids': [i], **c['pick']}
                              for i, c in enumerate(cands[:hi_picks], 1)],
                    'skipped_reason': '合并这一步失败，按候选顺序截取'}

    chosen = resolve_chosen(data, cands)
    chosen, merged_back = absorb_leftovers(chosen, cands)
    stats = {'candidates': len(cands), 'unassigned': sorted(unassigned),
             'merged_back': merged_back}
    return chosen, data, usage_sum, stats


def absorb_leftovers(chosen: list[dict], cands: list[dict],
                     max_members: int = 7) -> tuple[list[dict], int]:
    """把合并模型漏掉的候选并回现有话题，返回 (chosen, 并回的篇数)。

    为什么要有这一步（2026-12-10 晚实测）：合并那一步只看到候选的标题和线索，
    它按自己的口味挑，把 Jev 打了 3.67 分的 ORGWorld、3.64 分的 FDE 交付体系、
    3.50 分的本地 Skills 全部扔掉了——而这几篇正是排序本意要保住的。
    「用分数排序选内容」如果最后一步由模型自由裁剪，排序就白做了。

    所以这里不问模型，直接并：优先塞进篇目最少的话题（留出口语化的空间），
    每个话题到 7 篇为止，塞不下的新开一个话题（权重给"一句带过"）。
    """
    # chosen 里的成员无法反查候选编号，所以按"成员的 gid 是否出现"来判断漏没漏
    present = {m['gid'] for c in chosen for m in c.get('members') or []}
    leftover = [c for c in cands if not any(m['gid'] in present for m in c['members'])]
    if not leftover:
        return chosen, 0
    added = 0
    for c in leftover:
        ms = list(c['members'])
        while ms:
            room = [i for i, t in enumerate(chosen) if len(t['members']) < max_members]
            if not room:
                chosen.append({**ms[0], 'members': ms,
                               'pick': {**c['pick'], 'weight': '一句带过'}})
                added += len(ms)
                break
            t = min(room, key=lambda i: len(chosen[i]['members']))
            take = max_members - len(chosen[t]['members'])
            chosen[t]['members'].extend(ms[:take])
            added += min(take, len(ms))
            ms = ms[take:]
    return chosen, added


def resolve_chosen(data: dict, cands: list[dict]) -> list[dict]:
    """把合并结果（候选编号）解析回材料，同一个话题里不许重复计入同一篇。"""
    chosen, used = [], set()
    for p in data.get('picks') or []:
        members = []
        for ci in _ids_of(p):
            if 1 <= ci <= len(cands):
                for m in cands[ci - 1]['members']:
                    if m['gid'] not in used:
                        used.add(m['gid'])
                        members.append(m)
        if members:
            chosen.append({**members[0], 'members': members, 'pick': p})
    return chosen


WEIGHT_FACTOR = {'深讲': 1.35, '中等': 1.0, '一句带过': 0.45}


def normalise_topics(chosen: list[dict], lo: int = 10, max_members: int = 7) -> list[dict]:
    """把合并结果收到上限内：**单个话题最多 8 篇**，超出部分退回"未进稿"。

    为什么不再"对半拆"（2026-12-10 晚实测）：原来为保证话题数下限，把超大话题机械
    拆成"（1/3）(2/3)(3/3)"三段。结果三段共用同一个话题名和 angle，模型每一段都把
    "这个话题是什么、核心机制是什么"重新讲一遍——第 1、2、3 段开头几乎同义，
    跑步时听着就是卡带。**同一件事必须只由一段讲**。所以现在宁可把多出来的篇目退回
    未进稿（日志里列出来，可以核对），也不把一件事切成三段。

    时长不再靠话题数控制（见 plan_budgets：字数预算按段分配），所以话题数少于下限
    只是"粒度更粗"，不再是错误。
    """
    out = []
    for c in chosen:
        ms = c['members']
        if len(ms) <= max_members:
            out.append(c)
            continue
        keep, spill = ms[:max_members], ms[max_members:]
        out.append({**keep[0], 'members': keep,
                    'pick': {**c['pick'], '_spilled': [m['gid'] for m in spill]}})
    return out


def bundle_body(members: list[dict], cap: int) -> str:
    """把归到一个话题里的多条材料拼成注入体。

    一条就直接用全文。多条时按条数均分注入预算，避免一个话题塞六篇长文
    把单次输入撑到十几万 token；被截断的条目标出来，让模型知道这里不完整。
    """
    if len(members) == 1:
        return members[0]['body']
    per = max(2200, cap // len(members))
    blocks = []
    for k, m in enumerate(members, 1):
        body = m['body']
        if len(body) > per:
            body = body[:per] + '\n（原文后面还有，这里截断了）'
        blocks.append(f"【材料 {k}】{m['source'] or '这个号'}｜{m['title']}\n{body}")
    return '\n\n'.join(blocks)


def plan_budgets(ws: list[float], body_target: int,
                 overshoot: float = SECTION_OVERSHOOT, floor: int = 560) -> list[int]:
    """给每段派字数，好让**总字数**落在 body_target 上。

    为什么不能简单除一个常数（2026-12-10 晚实测）：qwen-flash 有一条**地板**——
    不管你让它写 267 字还是 358 字，它都写 500~900 字；而目标 880 时它写 1030。
    也就是说 实际 ≈ max(地板 480, 1.5 × 目标)。12 段各除 1.4 之后，
    小目标全被地板抬起，总字数从 8025 涨到 9417（+17%，29 分钟）。

    所以这里二分出**一个统一的缩放系数 c**：让 Σ max(480, 1.5·c·w_i) 正好等于目标。
    地板以下的段就让它写地板（多写一点点比写不出来好），地板以上的段按比例分配。
    ws 是每段的相对权重，返回每段应当要求的字数（requested，不是期望产出）。
    """
    def total(c: float) -> float:
        return sum(max(floor, overshoot * c * w) for w in ws)

    lo, hi = 1.0, 20000.0
    for _ in range(48):
        mid = (lo + hi) / 2
        if total(mid) < body_target:
            lo = mid
        else:
            hi = mid
    c = (lo + hi) / 2
    return [max(120, int(c * w)) for w in ws], total(c)


def write_sections(chosen: list[dict], target: int, model: str,
                   max_tokens: int = 4000, section_cap: int = 16000) -> tuple[str, dict]:
    """逐段写：一次只让模型写一个话题（一个话题可以带多条材料）。

    为什么这么做（2026-12-10 实测）：让便宜模型一次写 8000 字，它写不出来——
    `qwen-plus` 拿 10 个话题只产出 5488 字（16.7 分钟），不管怎么强调字数都不肯展开。
    但**一次只写一段 800 字**，便宜模型完全做得到，而且长度可控。
    代价是调用次数从 1 变成 N，但每次输入只有一篇材料（约 6000 字），
    总输入量与一次性写稿相当，而输出不用推理型模型的思考预算。

    2026-12-10 晚：话题里可以带多条材料（串讲）。注入量按 section_cap 均分控制，
    并且在 prompt 里明确要求"串成一条线"，不是一条材料一句地罗列。
    """
    n = max(1, len(chosen))
    # 开场与收尾各留一点，其余是正文预算
    body_target = max(400, target - 260)
    weights = WEIGHT_FACTOR
    ws = [c['pick'].get('_w') or weights.get(c['pick'].get('weight', '中等'), 1.0)
          for c in chosen]
    wants, est = plan_budgets(ws, body_target)
    print(f"   预算分配：正文目标 {body_target} 字，按地板推算约 {est:.0f} 字"
          f"（{len(chosen)} 段，最大要求 {max(wants)} 字）")
    parts, usage_sum = [], {'prompt_tokens': 0, 'completion_tokens': 0, 'seconds': 0.0}
    for i, (c, want) in enumerate(zip(chosen, wants)):
        members = c.get('members') or [c]
        lo, hi = int(want * 0.85), int(want * 1.15)
        # **把上一段的真实结尾喂进去**：逐段生成时模型看不到前文，
        # 只给固定过渡词它会自己编一个上文（2026-12-10 实测：段 3 说"刚才聊到本地技能
        # 单机执行"，可上一段讲的是决策闭环）。给它真实的最后两句，衔接才对得上。
        prev_tail = ('（这是第一段，开门见山即可）' if not parts
                     else parts[-1][-160:])
        group_hint = (GROUP_HINT.format(n=len(members)) if len(members) > 1 else SOLO_HINT)
        part = c['pick'].get('_part')
        part_note = PART_HINT.format(k=part[0], m=part[1]) if part else ''
        # 台账命中：这一组里如果有"之前讲过"的东西，明确要求只讲增量、不许重讲基础
        reps = [m['repeat'] for m in members if m.get('repeat')]
        repeat_note = ''
        if reps:
            ref = (reps[0].get('ref') or {})
            repeat_note = (f"**注意：这一组里有之前讲过的事**（{ref.get('date', '前几天')} 的"
                           f"《{ref.get('topic', '同一话题')}》，相似度 {reps[0]['sim']:.2f}）。"
                           f"只讲这次**新增**的部分——新机制、新数字、新反例、新边界；"
                           f"基础概念不要再解释一遍，可以用\"上次说到…这次多的是…\"带过。\n\n")
        delta = c['pick'].get('_delta')
        if delta:
            repeat_note += (f"**这是同一方向的递进，不是新话题**（上次 "
                            f"{c['pick'].get('_ref_date') or '最近'} 讲过）。"
                            f"这次比上次多的是：{delta}\n"
                            f"开头用半句话点明「上次说到……这次多的是……」，然后**只讲这个增量**，"
                            f"上一次已经讲清的概念、架构、结论一律不要再复述。\n\n")
        member_titles = '；'.join(f"{m['source']}《{m['title'][:40]}》" for m in members)

        def mk_prompt(body_text: str) -> str:
            return SECTION_PROMPT.format(
                topic=c['pick'].get('topic', ''), angle=c['pick'].get('angle', ''),
                why=c['pick'].get('why', ''), weight=c['pick'].get('weight', '中等'),
                n_materials=len(members), group_hint=group_hint,
                part_note=part_note, member_titles=member_titles,
                repeat_note=repeat_note,
                lo=lo, hi=hi, prev_tail=prev_tail,
                source='、'.join(m['source'] for m in members if m['source']) or '这个号',
                body=body_text)

        try:
            text, u = call_model(mk_prompt(bundle_body(members, section_cap)),
                                 model, max_tokens=max_tokens, tries=2)
        except Exception as e:                      # noqa: BLE001 - 单段失败不能拖垮整稿
            # 内容审核是按整段输入判的；压下材料长度再试一次，通常就过了。
            err = re.sub(r'\s+', ' ', str(e))[:70]
            print(f"   段 {i+1} 失败（{err}），把材料压到三分之一重试")
            try:
                text, u = call_model(mk_prompt(bundle_body(members, max(2500, section_cap // 3))),
                                     model, max_tokens=max_tokens, tries=2)
            except Exception as e2:                 # noqa: BLE001
                err2 = re.sub(r'\s+', ' ', str(e2))[:70]
                print(f"   段 {i+1} 仍然失败（{err2}），跳过这一段")
                continue
        # 模型偶尔仍会把参考材料抄进正文（"上一段的结尾是…现在接上："）。
        # 这里做一道兜底：切掉这类引导语之前的内容，并把段内换行并成连续段落。
        text = re.sub(r'^.*?(?:现在接上|现在接上：|接上：)\s*', '', text, flags=re.S)
        text = re.sub(r'^\s*上一段的结尾[^\n]*\n', '', text)
        text = re.sub(r'\s*\n\s*', '', text.strip())   # 口播一段就是连续的话
        text = clean_spoken(text)
        if parts:
            text = drop_repeated_opening(parts[-1], text)
        parts.append(text)
        for k in ('prompt_tokens', 'completion_tokens'):
            usage_sum[k] += u.get(k) or 0
        usage_sum['seconds'] += u.get('seconds') or 0
        print(f"   段 {i+1}/{n} {len(members)} 篇材料，目标 {want} 字 → 实际 {len(parts[-1])} 字")
    return '\n\n'.join(parts), usage_sum


def write_script(chosen: list[dict], target: int, model: str,
                 max_tokens: int = 16000) -> tuple[str, dict]:
    """第二阶段：只拿选中的材料写稿。用更强的模型做表达。"""
    angles = '\n'.join(
        f"{i}. {c['pick'].get('topic','')}（{c['pick'].get('weight','')}）"
        f"｜角度：{c['pick'].get('angle','')}｜为什么：{c['pick'].get('why','')}"
        for i, c in enumerate(chosen, 1))
    corpus = '\n\n'.join(
        f"### 材料 {i}｜{c['source']}｜{c['title']}\n{c['body']}"
        for i, c in enumerate(chosen, 1))
    prompt = WRITE_PROMPT.format(count=len(chosen), target=target,
                                 target_hi=int(target * 1.1),
                                 per_topic=max(200, target // max(1, len(chosen))),
                                 angles=angles, corpus=corpus)
    return call_model(prompt, model, max_tokens=max_tokens)


def clean_spoken(text: str) -> str:
    """确定性清洗：去掉元话语、讲课腔引导与"材料"这类编辑用语。

    为什么用正则而不是继续加 prompt 条款：2026-12-10 实测，prompt 里写了
    "不要元话语"，它照样写"你正在听的这段内容"。这类固定句式用正则切掉更可靠，
    而且不花 token。只切**段首**的引导语，不动正文。
    """
    for pat in META_LEADINS:
        text = re.sub(r'^\s*' + pat, '', text)
    for pat, rep in MATERIAL_REFS:
        text = re.sub(pat, rep, text)
    # 段首残留的"讲的是…"接不上，补一个主语
    if text.startswith('讲的是'):
        text = '这件事' + text
    return text.strip()


def drop_repeated_opening(prev: str, cur: str, n: int = 14) -> str:
    """两段开头逐字重复时，切掉当前段那句重复的首句。

    兜底用：PART_HINT 已经要求"不要再重新介绍"，但这个毛病值得一道确定性保险——
    重复开场是"卡带"最刺耳的形式，而截掉一句不会有副作用。
    """
    if not prev or not cur or prev[:n] != cur[:n]:
        return cur
    cut = cur.find('。')
    if 0 < cut < 140:
        return cur[cut + 1:].strip()
    return cur


def write_top_up(pool: list[dict], deficit: int, model: str, max_tokens: int,
                 section_cap: int, prev_tail: str) -> tuple[str, dict, list[dict]]:
    """字数不够保底时长时，用**还没进稿的材料**补一段。

    为什么用它来补而不是让模型硬拉长：硬拉长只会把已有话题注水；而每期总有一批
    过了门槛却没进任何话题的篇目（12-10 有 7 篇），拿它们补既补了字数又提了覆盖。
    池子空了就直接返回空串——**宁可不补，也不编**。
    """
    if not pool:
        return '', {}, []
    take = pool[:min(len(pool), max(2, min(6, deficit // 260)))]
    topic = '今天还没讲到的几条，一并串一下'
    angle = ('这几条不单独展开，各用一两句话说清它是什么、跟他搭 Agent 或造工具有什么关系，'
             '合成一整段收尾。')
    prompt = SECTION_PROMPT.format(
        topic=topic, angle=angle, why='把当天值得知道的都覆盖到，不留明显缺口',
        weight='一句带过', n_materials=len(take),
        group_hint=GROUP_HINT.format(n=len(take)) if len(take) > 1 else SOLO_HINT,
        part_note='', member_titles='；'.join(f"{m['source']}《{m['title'][:40]}》" for m in take),
        repeat_note='', lo=int(deficit * 0.85), hi=int(deficit * 1.25), prev_tail=prev_tail,
        source='、'.join(m['source'] for m in take if m['source']) or '这个号',
        body=bundle_body(take, section_cap))
    try:
        text, u = call_model(prompt, model, max_tokens=max_tokens, tries=2)
    except Exception as e:                          # noqa: BLE001
        err = re.sub(r'\s+', ' ', str(e))[:60]
        print(f"  补段失败（{err}），不补了")
        return '', {}, []
    text = re.sub(r'\s*\n\s*', '', text.strip())
    text = clean_spoken(text)
    text = drop_repeated_opening(prev_tail, text) if prev_tail else text
    return text, u, take


def dedupe_paragraphs(text: str) -> tuple[str, int]:
    """去掉重复段落。

    2026-12-10 实测：qwen-long 在长稿末尾会把开场那段**原样再写一遍**
    （8040 字里第 11 段与第 1 段逐字相同）。念出来就是开头话重复一次，
    跑步时听着像卡带。这里按段落归一化后去重，保留首次出现的位置。
    """
    paras = [p.strip() for p in re.split(r'\n\s*\n', text) if p.strip()]
    seen, kept, dropped = set(), [], 0
    for p in paras:
        key = re.sub(r'\s+', '', p)
        if key in seen:
            dropped += 1
            continue
        seen.add(key)
        kept.append(p)
    return '\n\n'.join(kept), dropped


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--date', required=True)
    ap.add_argument('--minutes', type=float, default=25)
    ap.add_argument('--model', default='qwen-long', help='选题阶段（长上下文）')
    ap.add_argument('--writer', default='qwen-flash', help='写稿阶段（表达）')
    ap.add_argument('--per-section', action='store_true', default=True,
                    help='逐段写（默认）：便宜模型也能写够长度')
    ap.add_argument('--one-shot', dest='per_section', action='store_false',
                    help='一次成稿：要用强模型，否则长度不够')
    ap.add_argument('--writer-max-tokens', type=int, default=4000,
                    help='推理型模型要留够思考预算，否则正文 0 字')
    ap.add_argument('--per-article-cap', type=int, default=0,
                    help='每篇最多注入多少字；0=全文（默认）')
    ap.add_argument('--picks-lo', type=int, default=10, help='话题数下限')
    ap.add_argument('--picks-hi', type=int, default=13, help='话题数上限')
    ap.add_argument('--chunk', type=int, default=25, help='分块归堆时每块多少篇')
    ap.add_argument('--section-cap', type=int, default=16000,
                    help='单个话题注入的材料字数上限（多条均分）')
    ap.add_argument('--no-tts', action='store_true')
    ap.add_argument('--reuse', action='store_true',
                    help='复用 out-dir 里已有的 picks-<date>.json（跳过选题，只重写稿）')
    ap.add_argument('--no-jev', action='store_true', help='跳过 Jev 打分（直接让模型选题）')
    ap.add_argument('--no-ledger', action='store_true',
                    help='不读也不写台账（不做跨天判重，用于复现某天的单次结果）')
    # 注：2026-12-11 车主决定**在计划任务里关掉跨天判重**。他的原话是"重复也行吧，反正有什么写什么，
    # 不用刻意回避，毕竟按实际原始文档实事求是"。理由站得住：公众号本来就会连着几天讲同一件事，
    # 刻意回避等于替他筛选，而他要的是当天的原始材料原样呈现。
    # 所以只在 cron 里显式传 --no-ledger；**手动运行默认开启**（不传就读台账），
    # 想复现某天的单次结果时手动加上它即可。
    ap.add_argument('--min-minutes', type=float, default=0,
                    help='保底时长：字数不够就从未进稿材料里补段（按 292 字/分钟算）')
    ap.add_argument('--max-minutes', type=float, default=0,
                    help='上限时长：超过就停补段并告警（0=不限）。用户口径是 30~40 分钟都行')
    ap.add_argument('--jev-min', type=float, default=2.0,
                    help='Jev 实用价值分门槛（0~4），低于它的不进稿')
    ap.add_argument('--jev-chars', type=int, default=6000, help='Jev 看正文多少字')
    ap.add_argument('--jev-workers', type=int, default=5, help='Jev 并发数')
    ap.add_argument('--jev-samples', type=int, default=1,
                    help='每篇问几遍（默认 1；实测加到 2 只改变 117 篇里的 1 篇）')
    ap.add_argument('--jev-top', type=int, default=5,
                    help='当天重大性排前 N 的篇目无条件进稿')
    ap.add_argument('--out-dir', default='/tmp/ai-podcast')
    args = ap.parse_args()

    cap = args.per_article_cap or None
    items, stats = collect(args.date, cap)
    out_dir = pathlib.Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"读入 {stats['files']} 篇 AI 全文，原始 {stats['raw_chars']:,} 字，"
          f"注入 {stats['injected_chars']:,} 字（对上元数据 {stats['meta_matched']} 篇）")
    dropped = stats.get('dropped') or []
    if dropped:
        print(f"硬剔除 {len(dropped)} 篇（促销/招生/预告/跑题）：")
        for src, title, why in dropped:
            print(f"   [{src}] {title[:40]}  ← {why}")

    # 阶段零：Jev 打分排序（把"哪几篇值得讲"变成一个可核对的数，而不是模型的印象）
    ledger = [] if args.no_ledger else load_ledger()
    if ledger:
        print(f"台账：最近 {len({r.get('date') for r in ledger})} 天记了 {len(ledger)} 个话题，"
              f"先做跨天判重")
        hard, soft = mark_repeats(items, ledger)
        # 硬重复（同一件事换家转载）直接不参与——省得它占掉一个名额
        kept, hard_items = [], []
        for it in items:
            (hard_items if (it.get('repeat') or {}).get('kind') == 'hard' else kept).append(it)
        items = kept
        if hard_items:
            print(f"  与之前讲过的近似度 ≥{DUP_HARD:.2f}：剔除 {len(hard_items)} 篇")
            for it in hard_items[:5]:
                ref = (it.get('repeat') or {}).get('ref') or {}
                print(f"     [{it['source']}] {it['title'][:34]}  ≈ "
                      f"{ref.get('date', '?')}《{ref.get('topic', '')[:18]}》"
                      f"（{it['repeat']['sim']:.2f}）")
        if soft:
            print(f"  与之前讲过的近似度 {DUP_SOFT:.2f}~{DUP_HARD:.2f}：{soft} 篇标为"
                  f"「只讲增量」，仍可进稿")
    if not args.no_jev:
        print('Jev 打分中…')
        err = score_with_jev(items, max_chars=args.jev_chars, workers=args.jev_workers,
                             samples=args.jev_samples)
        if err:
            print(f'  Jev 不可用（{err}），跳过打分，退回只靠模型选题')
        else:
            jev_summary(items)
            (out_dir / f'jev-{args.date}.json').write_text(json.dumps(
                [{'gid': it['gid'] if 'gid' in it else i, 'source': it['source'],
                  'title': it['title'], 'chars': len(it['body']), **(it.get('jev') or {})}
                 for i, it in enumerate(items, 1)], ensure_ascii=False, indent=2),
                encoding='utf-8')
    if any((it.get('jev') or {}).get('score') is not None for it in items):
        items.sort(key=lambda it: -((it.get('jev') or {}).get('score') or 0.0))
        if args.jev_min > 0:
            # **没打上分的不许被门槛顺手扔掉**：那些是调用失败的篇目，
            # 悄悄少掉几十篇比留下几篇低分的伤害大得多。失败篇照旧进选题。
            # **重大性达标的不吃实用分门槛**：AI 解决黎曼猜想这类新闻，实用分可能只有 1 分
            # （搬不进他自己的项目），但它必须讲——所以这里用"或"。
            keep, unscored, must_keep = [], 0, 0
            for it in items:
                j = it.get('jev') or {}
                s, mag = j.get('score'), j.get('magnitude')
                if s is None:
                    unscored += 1
                    keep.append(it)
                elif s >= args.jev_min:
                    keep.append(it)
                elif isinstance(mag, (int, float)) and mag >= JEV_MUST:
                    must_keep += 1
                    keep.append(it)
            print(f"  按 Jev 门槛 {args.jev_min:.1f} 分过滤：{len(items)} → {len(keep)} 篇"
                  f"（其中 {unscored} 篇没打上分、{must_keep} 篇重大性≥{JEV_MUST} 被放过，照旧保留）")
            items = keep

    # 全局编号：排序之后才编号，所以 1 号就是分数最高的那篇
    for i, it in enumerate(items, 1):
        it['gid'] = i
    target = int(args.minutes * CHARS_PER_MIN)
    corpus = build_corpus(items)
    prompt = PROMPT.format(date=args.date, count=len(items), target=target,
                           target_hi=int(target * 1.12), target_floor=int(target * 0.6),
                           corpus=corpus)

    print(f"prompt 合计 {len(prompt):,} 字 ≈ {len(prompt)/1.6/1000:.0f}K tokens")
    print(f"目标 {args.minutes:.0f} 分钟 → {target} 字；模型 {args.model}")

    (out_dir / f'corpus-{args.date}.txt').write_text(corpus, encoding='utf-8')

    # 阶段一：选题（先分块归堆保证覆盖，再合并成最终话题数）
    by_gid = {it['gid']: it for it in items}
    picks_path = out_dir / f'picks-{args.date}.json'
    saved = None
    if args.reuse and picks_path.exists():
        saved = json.loads(picks_path.read_text(encoding='utf-8'))
        if not saved.get('_topics'):
            # 旧版本存的 picks 没有话题明细，重建不出来，老实再选一次
            print(f"{picks_path} 里没有话题明细（旧版本格式），改为重新选题")
            saved = None
    if saved is not None:
        # 复用上次的**最终话题**（已经归一过的）：改时长/注入上限之后重写稿，
        # 不用再花一遍选题的钱。写稿阶段照跑，因为要改的正是稿子。
        # 按**标题**回指材料而不是编号：编号依赖排序与门槛，重跑一次就会变。
        by_title = {it['title']: it for it in items}
        chosen, lost = [], 0
        for c in saved.get('_topics') or []:
            ms = [by_title[t] for t in (c.get('titles') or []) if t in by_title]
            if not ms:
                lost += 1
                continue
            chosen.append({**ms[0], 'pick': c['pick'], 'members': ms})
        if lost:
            print(f"  复用时有 {lost} 个话题在本次材料里找不到（标题对不上），已跳过")
        sel = {k: v for k, v in saved.items() if not k.startswith('_')}
        sel_usage = {'prompt_tokens': 0, 'completion_tokens': 0, 'seconds': 0.0}
        sel_stats = {'candidates': len(chosen), 'unassigned': []}
        print(f"复用选题 {picks_path}（{len(chosen)} 个话题）")
    else:
        chosen, sel, sel_usage, sel_stats = select_items(
            items, args.date, args.model, args.picks_lo, args.picks_hi, args.chunk,
            ledger=ledger)
    before = len(chosen)
    chosen = normalise_topics(chosen, args.picks_lo)
    if len(chosen) != before:
        print(f"话题归一：{before} → {len(chosen)} 个（单话题上限 7 篇）")

    # **重大事件排他保底**：分块与合并都是"按有用没用"取舍的，重大但不可迁移的新闻
    # 会在那两步被丢掉（2026-12-11 实测：RSA 被攻破实用分 0.86，两处都会被淘汰）。
    # 所以这里不看模型，凡是重大性 ≥ JEV_MUST 的篇目，没进稿就单独成一个话题补进去。
    must = [it for it in items
            if isinstance((it.get('jev') or {}).get('magnitude'), (int, float))
            and it['jev']['magnitude'] >= JEV_MUST]
    # 再加一条**相对**的保险：当天重大性排前 3 的，即使没到绝对线也补进来
    # （重大性 1.8 以上才算，避免平淡的日子把日常更新硬抬成"大事"）。
    ranked = sorted((it for it in items
                     if isinstance((it.get('jev') or {}).get('magnitude'), (int, float))),
                    key=lambda it: -it['jev']['magnitude'])[:max(1, args.jev_top)]
    for it in ranked:
        if it['jev']['magnitude'] >= 1.8 and it not in must:
            must.append(it)
    if must:
        present = {m['gid'] for c in chosen for m in c['members']}
        added = []
        for it in must:
            if it['gid'] in present:
                continue
            chosen.append({**it, 'members': [it], 'pick': {
                'topic': it['title'][:38],
                'why': f"当天重大事件（重大性 {it['jev']['magnitude']:.2f}/4），"
                       f"不吃实用分门槛",
                'angle': '把这件事本身讲清楚：发生了什么、为什么算重大、边界和不确定性在哪，'
                         '再点一句它对 Agent 与工具构建意味着什么',
                'weight': '中等', '_must': True}})
            added.append(it)
        if added:
            print(f"  重大事件保底：补进 {len(added)} 篇（"
                  f"{'、'.join(x['source'] or '未标注' for x in added)}）")

    # **话题层增量判断**：拿今天的话题去比台账里最近讲过的话题，砍掉"换了说法讲同一件事"的，
    # 把"是同一方向的后续"标出来只讲增量。这一步比文章相似度可靠——重复发生在议题层。
    if ledger and chosen:
        chosen, nov = judge_novelty(chosen, ledger, args.writer)
        if any(nov.values()):
            print(f"  增量判断：重复剔除 {nov['hard']} 个、递进 {nov['soft']} 个、"
                  f"新方向 {nov['new']} 个")
    spilled = [g for c in chosen for g in (c['pick'].get('_spilled') or [])]
    if spilled:
        print(f"  因单话题上限退回未进稿 {len(spilled)} 篇：{spilled[:12]}")
    if sel_stats.get('merged_back'):
        print(f"  合并模型漏掉的候选已并回话题：{sel_stats['merged_back']} 篇")
    used = {m['gid'] for c in chosen for m in c['members']}
    covered = len(used)
    print(f"选题 {len(chosen)} 个话题，覆盖 {covered}/{len(items)} 篇"
          f"（{args.model}，{sel_usage.get('prompt_tokens')} in / "
          f"{sel_usage.get('completion_tokens')} out，{sel_usage.get('seconds'):.0f}s）")
    print(f"  排除说明: {sel.get('skipped_reason','')}")
    for i, c in enumerate(chosen, 1):
        pk = c['pick']
        ms = c.get('members') or [c]
        srcs = '、'.join(dict.fromkeys(m['source'] for m in ms if m['source']))[:40]
        print(f"   {i:>2}. [{pk.get('weight','')}] {pk.get('topic','')}"
              f"（{len(ms)} 篇）  ← {srcs}")
    # 没进任何话题的篇目列出来：覆盖率的分子分母都要能核对
    miss = [it for it in items if it['gid'] not in used]
    if miss:
        print(f"  未进稿 {len(miss)} 篇：")
        for it in miss[:20]:
            print(f"     - [{it['source']}] {it['title'][:38]}")
        if len(miss) > 20:
            print(f"     …… 另有 {len(miss)-20} 篇")
    if sel_stats.get('unassigned'):
        print(f"  分块阶段没分出去的编号 {len(sel_stats['unassigned'])} 个："
              f"{sel_stats['unassigned'][:12]}{'…' if len(sel_stats['unassigned']) > 12 else ''}")
    if not args.reuse:
        # 存**归一之后的最终话题**（不是合并模型给的原始分块结果）：--reuse 才能直接用，
        # 而且顺序、深浅、每条几篇都跟这次实际念的一样，便于核对。
        picks_path.write_text(
            json.dumps({**sel,
                        '_topics': [{'pick': c['pick'],
                                     'gids': [m['gid'] for m in c['members']],
                                     'titles': [m['title'] for m in c['members']]}
                                    for c in chosen]},
                       ensure_ascii=False, indent=2),
            encoding='utf-8')

    # 阶段二：只拿选中的材料写稿
    write_corpus_chars = sum(len(m['body']) for c in chosen
                             for m in (c.get('members') or [c]))
    if args.per_section:
        print(f"写稿材料 {write_corpus_chars:,} 字（{args.writer}，逐段写 {len(chosen)} 次）")
        body, usage = write_sections(chosen, target, args.writer, args.writer_max_tokens,
                                     args.section_cap)
        # 开场与收尾用模板：这两句不需要模型，省钱且稳定
        y, m, d = args.date.split('-')
        head = (f'早上好。这是{int(m)}月{int(d)}日的 Agent 简报。'
                f'今天{len(items)}篇里挑了{covered}篇，串成{len(chosen)}件事，'
                f'都是关于怎么把 Agent 和 AI 工具真正搭起来的。')
        tail = '今天就到这里。原文链接在邮件里，跑完可以挑着看。'

        # **保底时长**：模型逐段写会低于计划（12-10 实测只到计划的 77%），
        # 光把 --minutes 调大是靠运气的。这里按"偏慢语速 292 字/分钟"算出硬下限，
        # 差多少就用**还没进稿的材料**补多少段，直到够或没料可补。
        need = int(args.min_minutes * GUARANTEE_RATE) if args.min_minutes else 0
        cap = int(args.max_minutes * GUARANTEE_RATE) if args.max_minutes else 0
        if need:
            pool = [it for it in items if it['gid'] not in used]
            for rnd in range(1, 5):
                cur = len(head) + len(body) + len(tail)
                deficit = need - cur
                if deficit <= 100:
                    break
                # 上限闸：用户说 30~40 分钟都行，但别真的冲出去。
                # 补段的字数不好预估，所以按"已有 + 缺口"估一下，超上限就不补。
                if cap and cur + deficit > cap:
                    print(f"  补段会把时长顶到 {cap/GUARANTEE_RATE:.0f} 分钟以上，停在这里")
                    break
                print(f"  保底 {args.min_minutes:g} 分钟需要 {need} 字，现在 {cur} 字，"
                      f"差 {deficit} 字 → 用未进稿材料补第 {rnd} 段")
                add, u2, took = write_top_up(pool, deficit, args.writer,
                                             args.writer_max_tokens, args.section_cap,
                                             prev_tail=body[-160:])
                if not add:
                    print('  没有可补的材料了（或补段失败），按现有长度收尾')
                    break
                pool = [it for it in pool if it not in took]
                used.update(m['gid'] for m in took)
                body = body + '\n\n' + add
                for k in ('prompt_tokens', 'completion_tokens'):
                    usage[k] = (usage.get(k) or 0) + (u2.get(k) or 0)
                usage['seconds'] = (usage.get('seconds') or 0) + (u2.get('seconds') or 0)
                print(f"  补段 {rnd}: +{len(add)} 字（用了 {len(took)} 篇："
                      f"{'、'.join(m['source'] or '未标注' for m in took)}）")
        script = head + '\n\n' + body + '\n\n' + tail
        if cap and len(script) > cap:
            print(f"  [WARN] 成稿 {len(script)} 字 ≈ {len(script)/GUARANTEE_RATE:.1f} 分钟，"
                  f"超过上限 {args.max_minutes:g} 分钟（模型逐段超写，不再回切）")
    else:
        print(f"写稿材料 {write_corpus_chars:,} 字（{args.writer}，一次成稿）")
        script, usage = write_script(chosen, target, args.writer, args.writer_max_tokens)
    script, dropped = dedupe_paragraphs(script.strip())
    if dropped:
        print(f'去掉 {dropped} 个重复段落（长稿末尾常把开场再写一遍）')
    n = len(script)
    script_path = out_dir / f'ai-podcast-{args.date}.txt'
    script_path.write_text(script, encoding='utf-8')
    print(f"成稿 {n} 字（目标 {target}，偏差 {(n-target)/target*100:+.0f}%）")
    print(f"用量: {usage}")
    print(f"稿件: {script_path}")

    if not args.no_tts:
        mp3 = out_dir / f'ai-podcast-{args.date}.mp3'
        asyncio.run(synth(script, mp3))
        secs = audio_seconds(mp3)
        print(f"音频: {mp3}  {secs/60:.1f} 分钟  {mp3.stat().st_size/1024/1024:.1f} MB")
        if secs:
            print(f"实测语速 {n/(secs/60):.0f} 字/分钟")

    if not args.no_ledger and chosen:
        # 写完才写台账：中途失败不该把没播出去的东西记成"讲过了"
        cnt = append_ledger(args.date, chosen)
        print(f"台账：记下 {cnt} 个话题 → {LEDGER}")


if __name__ == '__main__':
    main()
