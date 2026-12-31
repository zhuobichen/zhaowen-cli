"""跨天台账与增量判断（计划任务用 --no-ledger 关闭）。

保留的理由：文章级相似度抓不到"同母题不同文章"（12-10 实测命中 0 篇），
真正有效的是话题级判断。

开关口径（以代码行为为准）：**手动运行默认开启**——不传 --no-ledger 就读台账；
只有计划任务（cron）里显式关掉，那才是产品决定（公众号本来就会连着几天讲同一件事，
刻意回避等于替车主筛选），不是它不 work。
"""
from __future__ import annotations

import json
import pathlib
import re

from model import call_model, _parse_json
from prompts import NOVELTY_PROMPT


# ---------------------------------------------------------------- 台账：防重复
# 问题（2026-12-11 实测）：两天进稿的文章**标题零重叠**，但话题是同一层东西换措辞——
# 12-09「Agent Harness 工业级工程实践 / Skill 体系 / Token 效率」，12-10 又出
# 「多模型协同调度（Harness 生态）/ 工具链构建 / 模型能力跃迁」。听的人第二天会觉得"又是这些"。
#
# 所以判重不能只看文章，要看**话题与论点**。台账记每天讲了什么，第二天先比对：
#   · 与近 N 天某篇近似 ≥ DUP_HARD  → 直接剔（同一件事换家媒体转载）
#   · 介于 DUP_SOFT~DUP_HARD        → 保留，但只许"一句话更新"，不许独立成段
# 相似度用**字符 3-gram 的 Jaccard**，纯本地、不花钱、可复现；语义近似靠 Jev 的
# 重大性/实用性排序兜不住的部分，用这个来兜。
LEDGER = pathlib.Path.home() / '.weflow-cli/output/podcast/ledger.jsonl'
DUP_HARD = 0.85          # 到这个程度就是同一件事换家转载
DUP_SOFT = 0.52          # 到这个程度是同一件事的后续报道
LEDGER_DAYS = 10         # 回看多少天


def _shingles(text: str, n: int = 3) -> set[str]:
    t = re.sub(r'\s+', '', text or '')
    return {t[i:i + n] for i in range(max(0, len(t) - n + 1))}


def _similar(a: str, b: str) -> float:
    sa, sb = _shingles(a), _shingles(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def load_ledger(days: int = LEDGER_DAYS) -> list[dict]:
    """读最近 N 天的台账（主题+角度+标题），按日期新的在前。"""
    if not LEDGER.is_file():
        return []
    rows = []
    for line in LEDGER.read_text(encoding='utf-8').splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and isinstance(row.get('date'), str) and row['date'].strip():
            rows.append(row)
    dates = sorted({r.get('date') for r in rows if r.get('date')}, reverse=True)[:days]
    keep = set(dates)
    return sorted((r for r in rows if r['date'] in keep), key=lambda r: r['date'], reverse=True)


def mark_repeats(items: list[dict], ledger: list[dict]) -> tuple[int, int]:
    """给每篇打上 repeat 标记；返回 (硬重复剔除数, 软重复标记数)。

    比对对象是台账里的三样文本拼起来：话题名 + 角度 + 标题。只用标题会漏掉
    "换个说法讲同一件事"，只用角度又容易被模板化的措辞骗过，所以三样一起算。
    """
    if not ledger:
        return 0, 0
    hard, soft = 0, 0
    for it in items:
        mine = f"{it['title']}。{it['body'][:600]}"
        best, best_ref = 0.0, None
        for row in ledger:
            titles = row.get('titles')
            if isinstance(titles, list) and titles:
                # Compare each source separately so unrelated members do not dilute the match.
                refs = (f"{title}。{row.get('angle', '')}。{row.get('topic', '')}" for title in titles)
            else:
                refs = [f"{row.get('title', '')}。{row.get('angle', '')}。{row.get('digest', '')}"]
            sim = max(_similar(mine, ref) for ref in refs)
            if sim > best:
                best, best_ref = sim, row
        if best >= DUP_HARD:
            it['repeat'] = {'sim': round(best, 2), 'kind': 'hard', 'ref': best_ref}
            hard += 1
        elif best >= DUP_SOFT:
            it['repeat'] = {'sim': round(best, 2), 'kind': 'soft', 'ref': best_ref}
            soft += 1
    return hard, soft


def judge_novelty(chosen: list[dict], ledger: list[dict], model: str) -> tuple[list[dict], dict]:
    """让模型在**话题层**判断重复，而不是靠文章相似度。

    为什么要单独一步（2026-12-11 实测）：文章级的 3-gram 相似度在 12-10 上命中 **0 篇**——
    两天的文章标题零重叠，但话题是同一层东西。重复发生在"议题"这一层，不在"文章"这一层，
    所以必须拿话题文本去比话题文本，而且"母题相同算不算重复"需要判断，不是字符串能算出来的。

    判 hard 的话题直接不写；判 soft 的保留，但把 delta 塞进 prompt，要求只讲增量。
    """
    recent = render_recent(ledger, per_day=12)
    if not recent or not chosen:
        return chosen, {'hard': 0, 'soft': 0, 'new': len(chosen)}
    today = '\n'.join(
        f"{i}. {c['pick'].get('topic', '')}｜角度：{c['pick'].get('angle', '')[:100]}"
        for i, c in enumerate(chosen, 1))
    prompt = NOVELTY_PROMPT.format(days=LEDGER_DAYS, recent=recent, today=today)
    try:
        raw, _u = call_model(prompt, model, max_tokens=2500, tries=2)
        data = _parse_json(raw, '增量判断')
    except Exception as e:                          # noqa: BLE001
        err = re.sub(r'\s+', ' ', str(e))[:70]
        print(f"  增量判断失败（{err}），照原样写")
        return chosen, {'hard': 0, 'soft': 0, 'new': len(chosen)}
    verdicts = {}
    for row in data.get('judge') or []:
        try:
            verdicts[int(row.get('id'))] = row
        except (TypeError, ValueError):
            continue
    kept, stats = [], {'hard': 0, 'soft': 0, 'new': 0}
    for i, c in enumerate(chosen, 1):
        row = verdicts.get(i) or {}
        verdict = (row.get('verdict') or 'new').strip().lower()
        if verdict == 'hard':
            stats['hard'] += 1
            print(f"    ✂ 判为重复，不写：{c['pick'].get('topic', '')[:40]}"
                  f"（≈{row.get('ref_date') or '之前'}）")
            continue
        if verdict == 'soft':
            stats['soft'] += 1
            c['pick']['_delta'] = row.get('delta') or ''
            c['pick']['_ref_date'] = row.get('ref_date') or ''
            print(f"    ↗ 判为递进，只讲增量：{c['pick'].get('topic', '')[:36]}"
                  f"｜{c['pick']['_delta'][:40]}")
        else:
            stats['new'] += 1
        kept.append(c)
    return kept, stats


def append_ledger(date: str, chosen: list[dict]) -> int:
    """把今天讲过的话题写进台账，供明天判重。

    记的是**话题 + 角度 + 材料标题**，不是全文：判重要的是"这件事讲没讲过"，
    存全文既臃肿又会让相似度被同源转载的套话拉高。
    """
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open('a', encoding='utf-8') as f:
        for c in chosen:
            pk = c.get('pick') or {}
            ms = c.get('members') or [c]
            f.write(json.dumps({
                'date': date,
                'topic': pk.get('topic', ''),
                'angle': pk.get('angle', ''),
                'why': pk.get('why', ''),
                'weight': pk.get('weight', ''),
                'titles': [m['title'] for m in ms],
                'jev': round(max((m.get('jev') or {}).get('score') or 0 for m in ms), 2),
            }, ensure_ascii=False) + '\n')
    return len(chosen)


def render_recent(ledger: list[dict], per_day: int = 8) -> str:
    """把台账压成"最近讲过什么"的清单，塞进选题/写稿 prompt。"""
    by_date: dict[str, list[dict]] = {}
    for row in ledger:
        by_date.setdefault(row.get('date', ''), []).append(row)
    lines = []
    for date in sorted(by_date, reverse=True):
        rows = by_date[date][:per_day]
        items = '；'.join(f"{r.get('topic', '')}" for r in rows)
        lines.append(f"- {date}：{items}")
    return '\n'.join(lines)
