"""Jev（TypeSafe systemone）打分：只判断、不生成。

两个量表分开问：实用价值（能不能搬进自己的活）与重大性（这件事本身多大）。
门槛取"或"，重大性前 N 名无条件进稿。
"""
from __future__ import annotations

import re
import sys

from concurrent.futures import ThreadPoolExecutor

from config import WEFLOW_SCRIPTS


# ---------------------------------------------------------------- Jev 打分
# Jev（TypeSafe systemone）**只做判断、不生成文本**：给 state 和 questions，
# 返回带概率的 choice / score / noul。这里用它的 `score` 问"对正在搭 Agent 与
# AI-Native 工具的人有多大实用价值"，得到一个 0~4 的连续分（不是只有高/中/低三档，
# 实际响应形如 2.31，还带每档概率），另外用一个 `noul` 问"含不含明天就能用上的具体内容"。
#
# 为什么值得多这一步（2026-12-10 实测）：`.articles.json` 里现成的 relevance 是 Jev 打的，
# 但它问的是「环境科学研究生」那个旧画像（`build_questions` 里的原话），所以对现在这个
# 方向基本没有区分度。同一个模型、换一份判据重问，才有意义。
#
# 本机这份官方 key 在中国区被 451 封锁，能跑通的是服务器上 302 中转那条路
# （`judgeEndpoint=https://api.302ai.cn/typesafeai/v1`），实测服务版本
# `typesafe/jev-1.14-20261014`，约 0.9 秒/篇、0.00015 美元/篇。
JEV_LEVELS = [
    '无关：与「Agent 的构建与应用」和「AI-Native 工具的构建」都不沾，或属促销/招生/活动预告',
    '沾边：新闻播报或泛泛观点，没有可操作的具体做法',
    '有一个具体做法或结论，但讲得浅、信息密度低',
    '讲清了机制或做法，能迁移到自己搭的 Agent / 工具上',
    '讲透且有边界：给出机制、失败模式、成本或坑，能直接改他的做法',
]
#: 「重大性」量表：**跟读者用不用得上无关**，只问这件事本身多大。
#: 为什么必须单独问（2026-12-11 实测）：只问"实用价值"时，
#: 「RSA 被 AI 攻破」拿 0.86 分被门槛砍掉，而跑题的「环境催化 Nature」拿 2.74~3.65 分进稿。
#: 换成两问之后：前者重大 2.14、后者重大 0.10 —— 两个维度确实是分开的。
JEV_MAGNITUDE = [
    '不值得记：日常更新、软文、活动通知',
    '行业内小新闻：某个产品迭代、某家公司动态',
    '值得同行讨论一阵：能力或成本的可见进步、有价值的失败复盘',
    '会改变很多人对 AI 能力边界的判断：第一次做到公认很难的事、重大失败、监管级事件',
    '历史级：AI 第一次解决一个公认悬而未决多年的大问题（黎曼猜想、纳维-斯托克斯方程这类）',
]
#: 重大性达到这个值，就**无条件进稿**（不吃实用分门槛）：宁可多讲一件大事，也不漏。
JEV_MUST = 2.6

JEV_QUESTIONS = {
    'value': {
        'type': 'score',
        'instructions': '这篇对「正在搭 Agent 与 AI-Native 工具的中文开发者」的实用价值有多高？',
        'criteria': JEV_LEVELS,
    },
    'magnitude': {
        'type': 'score',
        'instructions': '抛开读者自己用不用得上——**这件事本身**在 AI 领域有多重大？',
        'criteria': JEV_MAGNITUDE,
    },
    'worth': {
        'type': 'noul',
        'instructions': '这篇文章含有读者明天就能用上的具体内容（架构做法/工程取舍/失败模式/可复现代码），'
                        '而不是仅有新闻、观点或产品宣传？',
    },
}


def score_with_jev(items: list[dict], max_chars: int = 6000, workers: int = 5,
                   samples: int = 1) -> str:
    """给每篇打 Jev 分，原地写进 it['jev']。返回错误说明，空串表示成功。

    **采样次数默认 1，不是 2** —— 这是测出来的，不是猜的。2026-12-11 在 12-09 的
    117 篇上各问 3 遍：实用分同一篇平均只差 **0.05**（最大 0.19），重大分平均差
    **0.04**（最大 0.13），没有一篇差到 0.8。之前我记的"同一篇差 0.9 分"其实是
    **判据措辞不同**造成的（我改了 0 档的文字），不是采样抖动。

    真正会改变分数的是**正文给多少**：同 20 篇，正文 2500 字时实用分均值 2.31、
    6000 字 2.58、全文 2.62 —— 所以 max_chars 取 6000（≈全文，省一半 token）。
    重大分不吃正文长度（1.35/1.36/1.34），它看的是事件本身，这正合我们要的。

    `samples > 1` 仍可用（实用取均值、重大取最大值），但实测收益只有 117 篇里 1 篇，
    要"绝不漏大事"靠的是 `--jev-top` 与 `JEV_MUST` 两道保底，而不是多问几遍。
    """
    if not WEFLOW_SCRIPTS:
        return ('找不到 weflow-cli 的 scripts 目录（需要它读配置/解 key/调 Jev）。'
                '装一遍 weflow-cli，或把 WEFLOW_CLI_SCRIPTS 指向 <…>/weflow-cli/scripts')
    from _utils import load_config
    import jev_client as J
    from concurrent.futures import ThreadPoolExecutor

    cfg = load_config()
    client = J.create_client(config=cfg)
    if client is None:
        return '没有可用的 Jev 客户端（key 或 judgeProvider/judgeEndpoint 缺失）'

    def one(it: dict) -> None:
        # state 只放标题与正文：frontmatter 里有 topic/relevance，那是答案的味道
        state = f"标题：{it['title']}\n\n正文：\n{it['body'][:max_chars]}"
        vals, mags, worths, model, err = [], [], [], '', ''
        for _ in range(max(1, samples)):
            try:
                answers, usage = client.decide(state, JEV_QUESTIONS)
            except Exception as e:                  # noqa: BLE001 - 单次失败只记录
                err = re.sub(r'\s+', ' ', str(e))[:90]
                continue
            v = (answers.get('value') or {}).get('score')
            m = (answers.get('magnitude') or {}).get('score')
            w = (answers.get('worth') or {}).get('noul')
            if isinstance(v, (int, float)):
                vals.append(float(v))
            if isinstance(m, (int, float)):
                mags.append(float(m))
            if isinstance(w, (int, float)):
                worths.append(float(w))
            model = usage.get('model') or model
        if not vals and not mags:
            it['jev'] = {'score': None, 'magnitude': None, 'error': err or '没有返回分数'}
            return
        it['jev'] = {
            'score': round(sum(vals) / len(vals), 2) if vals else None,
            'magnitude': round(max(mags), 2) if mags else None,
            'score_samples': vals,
            'magnitude_samples': mags,
            'worth': round(max(worths), 2) if worths else None,
            'model': model,
        }

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(one, items))
    return ''


def jev_summary(items: list[dict], top: int = 15) -> None:
    """打印打分分布与排名：这是"为什么这几篇被选中"的可核对依据。"""
    scored = [it for it in items if (it.get('jev') or {}).get('score') is not None]
    failed = [it for it in items if (it.get('jev') or {}).get('score') is None]
    if not scored:
        print('  没有一篇拿到分数')
        return
    vals = sorted((it['jev']['score'] for it in scored), reverse=True)
    buckets = {}
    for v in vals:
        buckets[int(v)] = buckets.get(int(v), 0) + 1
    dist = ' / '.join(f'{k}分 {buckets[k]} 篇' for k in sorted(buckets))
    models = {it['jev'].get('model') for it in scored if it['jev'].get('model')}
    print(f"  Jev 打分 {len(scored)} 篇（服务版本 {'、'.join(sorted(models))}）：{dist}")
    if failed:
        print(f"  打分失败 {len(failed)} 篇（按无分处理）：{failed[0]['jev']['error']}")
    print(f"  最高 {vals[0]:.2f}  中位 {vals[len(vals)//2]:.2f}  最低 {vals[-1]:.2f}")
    # 重大性单独排一次：这一列是"不管他用不用得上，这事有多大"，用来兜住大新闻
    top_mag = sorted(scored, key=lambda it: -(it['jev'].get('magnitude') or 0))[:5]
    print('  重大性 Top5（不吃实用分门槛，达标必进稿）：')
    for it in top_mag:
        print(f"    重大 {it['jev'].get('magnitude') or 0:.2f} / 实用 {it['jev']['score']:.2f}  "
              f"[{it['source']}] {it['title'][:42]}")
    for it in scored[:top]:
        j = it['jev']
        print(f"    {j['score']:.2f}  worth {j['worth'] or 0:.2f}  "
              f"[{it['source']}] {it['title'][:44]}")
