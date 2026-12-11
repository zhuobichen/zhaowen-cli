"""收集当天 AI 全文，按规则剔掉促销/招生/跑题。"""
from __future__ import annotations

import json
import pathlib
import re


HARD_BLOCK = (
    ('促销/领券', ('代金券', '优惠券', '新用户送', '免费送会员', '免费领', '限时',
                   '折扣', '薅', '羊毛', '积分', '送书', '抽奖')),
    ('招生/课程', ('训练营', '私教', '1V1', '1v1', '开启报名', '招募', '冬令营',
                   '开课了', '组队学习', '培训班')),
    ('自家产品广告', ('云平台，仅', '稳定安全不卡顿', '我想推荐给所有人')),
)

# 软剔除：形式上像营销，但**标题里有技术实质就豁免**。
# 为什么分两档：12-09 实测误杀过「直播预告！如何构建面向长程 Coding Agent 的规模化训练环境」
# ——形式是预告，内容正是他要的。硬杀会把最有价值的一条丢掉。
SOFT_BLOCK = (
    ('直播/活动预告', ('直播预告', '看直播', '直播见', '大赏赛', '预约直播', '分享会')),
    ('互动/闲聊', ('聊一聊', '你用过', '脑洞丨', '匿名话题', '详情戳')),
)

# 技术实质信号：命中任一，软规则不生效
TECH_SIGNALS = ('agent', '智能体', 'mcp', 'skill', 'harness', '架构', '基准', '评测',
                '开源', '训练环境', '工具调用', '上下文', '编排', '工作流', 'workflow',
                '多智能体', '插件', 'rag', '推理', 'token', '协议', '拆解', '复现')

# 跑题领域：与 Agent 构建、AI-Native 工具无关。
# 注意不放「抽卡」——那是 AI 生图的行话（反复试运气），不是游戏专有词，
# 12-09 实测它误杀了两条讲 skills 与工作流的内容。
# 也不放孤立的「环境」二字：Agent 文章里「运行环境 / 训练环境」满地都是，
# 12-09 那一版唯一混进来的跑题稿，就是靠"环境催化"过了分数门槛——
# 所以这里只放**不会在 Agent 语境里出现**的复合词。
OFF_TOPIC = ('Steam', '雷曼', '新品节', '游戏像短剧', '手环', '手表',
             '3D 打印机打印', '东博会', '流行语',
             # 读者以前的领域（环境科学/遥感），现在对这份简报是跑题
             '催化', '陆面', '再分析', 'ERA5', '气溶胶', '遥感',
             '生态环境', '碳汇', '土壤修复')


def is_blocked(title: str, source: str) -> str:
    """返回命中的剔除理由；空字符串表示留下。"""
    t = f'{source} {title}'
    for label, words in HARD_BLOCK:
        for w in words:
            if w in t:
                return f'{label}（命中「{w}」）'
    technical = any(w in t.lower() for w in TECH_SIGNALS)
    if not technical:
        for label, words in SOFT_BLOCK:
            for w in words:
                if w in t:
                    return f'{label}（命中「{w}」，且标题无技术实质）'
        for w in OFF_TOPIC:
            if w in t:
                return f'跑题（命中「{w}」）'
    return ''


def read_body(path: pathlib.Path) -> str:
    """读一篇 md 的正文：去 frontmatter、图片、链接壳与 markdown 记号。"""
    text = path.read_text(encoding='utf-8')
    text = re.sub(r'^---\n.*?\n---\n', '', text, flags=re.S)
    text = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', text)
    text = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', text)
    text = re.sub(r'^\s*[#>*`|]+\s*', '', text, flags=re.M)
    text = text.replace('**', '').replace('__', '')
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def collect(date: str, cap: int | None) -> tuple[list[dict], dict]:
    """读当天**全部** AI 文章。cap=None 表示不截断（全文注入）。"""
    day = pathlib.Path.home() / '.weflow-cli/output/biz-daily' / date
    articles = json.loads((day / '.articles.json').read_text(encoding='utf-8')).get('articles') or []
    ai_meta = [a for a in articles if a.get('topic') == 'AI']
    by_title = {(a.get('title') or '').strip(): a for a in ai_meta}

    items, total_raw, total_used = [], 0, 0
    dropped = []
    for path in sorted((day / 'AI').glob('*.md')):
        body = read_body(path)
        # md 第一行是标题；用它对回 json 拿来源与相关度
        title = (body.split('\n', 1)[0] or path.stem).strip()
        meta = by_title.get(title, {})
        source = meta.get('source') or ''
        why = is_blocked(title, source)
        if why:
            dropped.append((source, title, why))
            continue
        total_raw += len(body)
        used = body if cap is None else body[:cap]
        total_used += len(used)
        items.append({
            'title': title,
            'source': source,
            'relevance': meta.get('relevance') or '',
            'score': float(meta.get('relevanceScore') or 0),
            'body': used,
        })
    stats = {'files': len(items), 'raw_chars': total_raw, 'injected_chars': total_used,
             'meta_matched': sum(1 for i in items if i['source']), 'dropped': dropped}
    return items, stats
