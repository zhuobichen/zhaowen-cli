"""AI 每日跑步播客：读全部 AI 文章全文 → 一次模型调用出整稿 → 正常语速合成。

与上一版（模板拼装）的区别：
  * 只要 AI 主题，学术不进
  * **每篇都读全文**（不是只读日报里那句摘要）
  * 全部注入**同一次**模型调用，让它写出一条有主线的口播稿，而不是念 50 条摘要
  * 正常语速（实测 zh-CN-YunxiNeural +0% = 306 字/分钟）

用量实测（2026-12-09，117 篇 AI）：
  全文合计 692,027 字 ≈ 433K tokens —— 普通 128K 窗口装不下，
  所以默认走 qwen-long（长上下文），并保留 --per-article-cap 作为退路。

用法：
    python3 ai_podcast.py --date 2026-12-09 --minutes 25
    python3 ai_podcast.py --date 2026-12-09 --minutes 25 --no-tts
    python3 ai_podcast.py --date 2026-12-09 --per-article-cap 1200 --model qwen-flash
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import re
import subprocess
import sys
import time


def _weflow_scripts_dir() -> pathlib.Path | None:
    """找到已安装的 weflow-cli 的 scripts 目录（本工具复用它读配置、解 key、调 Jev）。

    为什么不写死路径：2026-12-11 之前这里是 `sys.path.insert(0, '/usr/lib/node_modules/…')`，
    只在那台 Linux 服务器上成立；本机（Windows）一跑就 `ModuleNotFoundError: _utils`。
    顺序：环境变量 > `npm root -g` > 几个常见安装位置。
    """
    cands = []
    env = os.environ.get('WEFLOW_CLI_SCRIPTS', '').strip()
    if env:
        cands.append(pathlib.Path(env))
    try:
        root = subprocess.run(['npm', 'root', '-g'], capture_output=True, text=True,
                              timeout=20).stdout.strip()
        if root:
            cands.append(pathlib.Path(root) / 'weflow-cli' / 'scripts')
    except Exception:
        pass
    home = pathlib.Path.home()
    cands += [
        pathlib.Path('/usr/lib/node_modules/weflow-cli/scripts'),
        pathlib.Path('/usr/local/lib/node_modules/weflow-cli/scripts'),
        home / 'AppData/Roaming/npm/node_modules/weflow-cli/scripts',
    ]
    for c in cands:
        if (c / '_utils.py').is_file():
            return c
    return None


WEFLOW_SCRIPTS = _weflow_scripts_dir()
if WEFLOW_SCRIPTS:
    sys.path.insert(0, str(WEFLOW_SCRIPTS))

CHARS_PER_MIN = 321          # 早先按 YunyangNeural rate=-10% 实测 321 估的（偏乐观）
GUARANTEE_RATE = 292         # **保底用这个**：12-09/12-10 两次实测都是 292~296 字/分钟，
                             # 要保证"至少 30 分钟"，得按偏慢的那一档算字数。
VOICE = 'zh-CN-YunyangNeural'   # 云扬：Professional/Reliable，新闻播报底子，讲机制听得清
RATE = '-10%'                   # 跑步时慢一档更好跟
SECTION_OVERSHOOT = 1.55     # 实测：qwen-flash 逐段写目标的 1.5~1.7 倍，而且**有 535 字左右的地板**
                             # （目标 267/358 都写 500~900）。见 plan_budgets。


# 硬剔除：促销与招生**一律**剔除，标题里有没有技术词都不救。
# 规则写死是为了可审计——每次运行打印剔除了哪篇、命中哪条规则。
# 2026-12-10 在 12-09 的 117 篇 AI 上逐条核对标题后定的，不是凭印象。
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


PROMPT = """你在给一个人写**跑步时听的中文口播稿**。他每天跑步 25 分钟，只能听，不能看，也不能回看。

下面是他订阅的公众号里，{date} 这一天全部 {count} 篇 AI 相关文章的**全文**。请通读之后，写出一篇可以直接朗读的稿子。

## 硬要求

1. **字数目标 {target} 字，上限 {target_hi} 字**。这是按跑步时长反推的。
   **但材料不够时宁可短，不要凑。** 如果真正符合方向的内容只够写 {target_floor} 字，
   就写那么多，然后在最后一段用一句话说明"今天符合方向的只有这些"。
   **绝对不要为了凑字数，把无关内容包装成相关**——比如把图像生成说成"AI 理解世界的方式升级"、
   把支付订阅说成"用户主权"、把视频模型说成"实时交互底层重构"。这类包装一律不要。
2. **纯口播文本**。不要标题、不要编号、不要 markdown、不要表情符号、不要括号注释。分段用空行。
3. **不要念"第一条""第二条"**。要有主线：把同一件事的多个报道合并成一段讲清楚。
   **组织成 8 到 12 个话题段落，每段 700 到 1000 字。** 每段按这个层次讲透：
   这件事是什么 → 它的机制或做法具体怎么运作 → 与他搭 Agent 有什么关系、能怎么用得上
   → 有什么坑或还没解决的问题。** depth 来自把机制讲清楚，不是形容词堆砌。**
   宁可只讲 8 个话题但每个讲透，也不要 20 个话题每个两句。
4. 开头一句说清今天最值得听的是什么，然后展开。结尾一句收住，不要"感谢收听"这类套话。
5. 提到具体消息时说来源名（例如"机器之心报道"），但不要念 URL、不要念 DOI、不要念长串英文型号以外的编号。
6. 数字与单位写成能念的样子：写"一公里"而不是"1km"，写"百分之二十五"而不是"25%"，年份可以直接写数字。
7. **只讲材料里有的事实**。材料没说的不要补，不确定的说"还不清楚"。
   但**"讲透机制"不算编**：材料里写了怎么做的，就把它展开说清楚、说明白为什么这样设计。
8. **他的关注方向只有两件事：Agent 的构建与应用，以及 AI-Native 工具的构建。**
   按这个方向判断轻重：
   - 最该多讲：Agent 架构与编排（任务分解、多 Agent 协作、工具调用协议如 MCP）、
     工程可靠性（记忆与上下文管理、评测基准与失败模式、护栏与成本）、
     可直接上手的框架与开源实现、机制拆解与踩坑复盘；
     以及 AI-Native 工具怎么造出来的（Skill 体系、插件与宿主集成、
     把模型能力包成可复用工具的设计取舍）。
   - 其次：Agent 与 AI-Native 工具在真实业务里落地的案例，尤其是能迁移到他自己搭系统上的做法。
   - **必须剔除、一个字都不要提**：领券送会员积分类促销、招生与课程报名、直播与活动预告、
     "聊一聊/你用过"这类互动话题、面试与薪资焦虑营销、纯榜单跑分、纯融资人事八卦、
     与 Agent 无关的行业新闻（游戏发行、消费硬件、社会评论）、数据集发布公告。
     材料里若还有这类内容，**直接跳过，不要为了凑字数把它们写进来**。
   - 单点模型发布：只讲其中**影响 Agent 能力或工具构建**的部分（长上下文、工具调用准确率、
     推理与成本、开源许可），其余不提。同一件事多家转载的，合并成一段。

## 材料

{corpus}
"""


CHUNK_PROMPT = """下面是 {date} 这一天 {count} 篇 AI 公众号文章的**全文**，编号是当天的全局编号。

他关注的方向只有两件事：**Agent 的构建与应用**、**AI-Native 工具的构建**。
他每天跑步听 25 分钟音频，只能听不能看。

你的任务只有一件：**把这几篇归堆**，供后面合并选题、写稿用。

## 什么算符合方向

- Agent 架构与编排：任务分解、多 Agent 协作、工具调用协议（MCP 等）
- Agent 工程可靠性：记忆与上下文管理、评测基准与失败模式、护栏、成本与 token 效率
- 可直接上手的框架 / 开源实现 / 机制拆解 / 踩坑复盘
- AI-Native 工具怎么造：Skill 体系、插件与宿主集成、把模型能力包成可复用工具的设计取舍
- 模型能力里**直接影响 Agent 或工具构建**的部分：长上下文架构、工具调用准确率、推理成本
- 一线团队的做法复盘、真实失败案例、"某种做法到底行不行"的对照结论

## 归堆规则

1. 分成 **4 到 6 个话题**，每个话题 **4 到 6 篇**——这样 {count} 篇才装得下。
   一个话题里的几条必须能用**一条线索**串起来：同一件事的多家报道、同一次发布的几条相关消息、
   同一个工具的不同做法、同一方向上互相印证或互相矛盾的案例、同一机制的不同实现。
   后面还有一步会把话题合并，这里分细一点，后面才好按重要性取舍。
2. **每一个编号都必须有去处**：要么进某个话题的 ids，要么进 skip。
   写完请自查一遍：{count} 个编号是不是都分配完了。**不允许漏掉任何一个编号。**
3. **「值不值得讲」已经由另一个判断模型打过分了**（材料标题后面的「Jev价值 x.xx/4」），
   你已经拿到的都是过了门槛的——所以**你的活是归类，不是再筛一遍**。
   进 skip 的只剩这几种：促销与课程招生、直播与活动预告、"聊一聊/你用过"这类互动话题、
   自家产品广告、消费硬件、游戏发行、社会评论、融资人事、以及和 Agent 完全无关的领域。
   **不要因为"这只是一篇产品评测"就扔掉它**——把几条评测并进一个话题、用一句话带过就行。
4. 标题后面带 **⚠ 与某日讲过的事相似 x.xx** 的，是**之前已经讲过**的同一件事（换家媒体转载或后续）。
   它们可以并进话题当"进展"，但**不要围绕它们单独成话题**。
4. angle 必须写**这几篇材料之间是什么线索**（共同机制、递进、同一件事的不同侧面、
   或者互相矛盾的说法），因为写稿时要把它们**串成一段**，不是一条一句地念。

## 输出格式（只输出 JSON，不要别的字）

{{"picks": [
  {{"ids": [编号, 编号], "topic": "话题名", "why": "为什么值得他听（一句）",
    "angle": "这几篇之间的线索（一句）", "weight": "深讲 或 中等 或 一句带过"}}
], "skip": [{{"ids": [编号], "reason": "为什么不选（一句）"}}]}}

## 材料

{corpus}
"""


MERGE_PROMPT = """下面是 {date} 这一天按段落分块归堆得到的 {k} 个候选话题。
现在要合成**最终选题**：**{lo} 到 {hi} 个话题**，供一条 25 分钟的跑步音频稿使用。
他的关注方向只有两件事：**Agent 的构建与应用**、**AI-Native 工具的构建**。

## 合并规则

1. **能合并的就合并**：讲同一件事、同一机制的不同候选，合成一个话题，ids 取并集。
   合并后必须仍然能串起来——一个话题里的材料要共享一条线索。
2. **开场不能是工具评测**：第一个话题必须是当天最值得讲透的 Agent 架构 / 工程可靠性 /
   工具构建机制类话题。图像生成、PPT 与绘图、视频生成这类"工具用起来怎么样"的候选，
   **最多保留 1 个话题，而且不要排在前两个**——他要的是怎么把东西造出来，不是买了什么好用。
3. 按当天的重要性排序。话题之间尽量有承接关系
   （能从前一个自然引出后一个的排在一起；换方向时让 angle 里写一句过渡理由）。
4. **至少 3 个话题是"深讲"**，不要全都写成中等。三档定义：
   深讲＝机制最值得展开、能直接改他做法；中等＝讲清结论与做法；一句带过＝几条小的合并点过。
5. **一篇都不要丢**：候选里的每一个编号都必须出现在某个话题的 ids 里。
   不重要的材料**并进某个话题用一句话带过**，而不是整篇丢掉——他的原话是"尽可能覆盖"。
   只有当候选本身是促销/招生/活动预告/纯产品广告时，才允许进 skip（其余情况 skip 留空）。
6. **每个候选后面的「Jev均分」是判断模型给这批材料打的实用价值分（0~4）**，
   均分高的优先保留、优先排前面；均分低于 2.2 的，除非它能补上某个话题缺的一环，
   否则放进 skip。
7. 每个话题重新写 angle：写清这一个话题里几条材料之间的线索是什么。

## 最近几天已经讲过什么（**别重复**）

{recent}

## 递进要求（这是他 2026-12-11 明确提的）

- **同一母题当天最多出现一次**：Harness、可靠性闭环、Skill 体系、Token/成本、
  评测基准、护栏——这些母题在最近几天都讲过。今天如果再出，**必须写清新在哪**：
  新的机制细节、新的反例、新的数字、新的边界，写进 angle 里。
- **没有新增量的，直接 skip**：跟清单里的话题本质相同、只是换了说法或换了家媒体，别占一段。
- **优先能写成递进的**：能构成"上次说到 X，这次推进到 Y"的候选，排在前面并标"深讲"。

## 输出格式（只输出 JSON，不要别的字）

ids 填**候选编号**（不是文章编号）。

{{"picks": [
  {{"ids": [候选编号, 候选编号], "topic": "话题名", "why": "为什么值得他听（一句）",
    "angle": "这几篇之间的线索（一句）", "weight": "深讲 或 中等 或 一句带过"}}
], "skip": [{{"ids": [候选编号], "reason": "为什么弃用（一句）"}}],
 "skipped_reason": "一句话总结排除了哪几类"}}

## 候选话题

{candidates}
"""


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
            rows.append(json.loads(line))
        except Exception:
            continue
    dates = sorted({r.get('date') for r in rows if r.get('date')}, reverse=True)[:days]
    keep = set(dates)
    return [r for r in rows if r.get('date') in keep]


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
            ref = f"{row.get('title', '')}。{row.get('angle', '')}。{row.get('digest', '')}"
            sim = _similar(mine, ref)
            if sim > best:
                best, best_ref = sim, row
        if best >= DUP_HARD:
            it['repeat'] = {'sim': round(best, 2), 'kind': 'hard', 'ref': best_ref}
            hard += 1
        elif best >= DUP_SOFT:
            it['repeat'] = {'sim': round(best, 2), 'kind': 'soft', 'ref': best_ref}
            soft += 1
    return hard, soft


NOVELTY_PROMPT = """你在替他维护一份"每天听了要有增量"的清单。下面是**今天准备讲的话题**，
以及**最近 {days} 天已经讲过的话题**。请逐条判断今天这些话题里，哪些是重复、哪些是递进。

## 最近 {days} 天讲过的话题

{recent}

## 今天准备讲的话题

{today}

## 判断标准

对今天每个话题，给一个判断：

- **hard**：跟最近某天讲的是**同一件事、同一层结论**，换了说法或换了家媒体。
  听的人会觉得"这个昨天说过了"。→ 这种不要讲。
- **soft**：同一件事的**后续进展**（新数据、新实现、新的失败），或者同一母题但**确实往前走了一步**。
  → 可以讲，但只能讲增量，不能重讲基础。
- **new**：新的话题方向，最近没碰过。→ 正常讲。

注意：母题相同**不等于**重复。「Agent 可靠性」这个母题可以讲很多次，只要每次推进的东西不同
（比如上次讲超时恢复，这次讲状态持久化的一致性边界）。判断依据是**这一段的实质结论有没有变**，
不是标题像不像。

## 输出格式（只输出 JSON）

{{"judge": [
  {{"id": 今天的编号, "verdict": "hard 或 soft 或 new",
    "ref_date": "如果是 hard/soft，填最近哪一天的日期，否则空字符串",
    "delta": "如果 soft，一句话说清这次比上次多了什么；如果是 new 就写这个方向新在哪；hard 留空"}}
]}}
"""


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


def call_model(prompt: str, model: str, max_tokens: int,
               tries: int = 3) -> tuple[str, dict]:
    if not WEFLOW_SCRIPTS:
        raise RuntimeError('找不到 weflow-cli 的 scripts 目录，读不到 API key')
    from _utils import load_config, get_api_key
    import urllib.request
    import urllib.error
    cfg = load_config()
    key = get_api_key(cfg)
    base = (cfg.get('aiBaseUrl') or 'https://dashscope.aliyuncs.com/compatible-mode/v1').rstrip('/')
    payload = json.dumps({
        'model': model,
        'messages': [{'role': 'user', 'content': prompt}],
        'max_tokens': max_tokens,
        'temperature': 0.4,
        # **整理稿不需要思考**：2026-12-10 实测，qwen3.8-max 写这一步烧掉 20,469 个
        # reasoning tokens、正文才 7 千字；qwen-flash 不开思考、逐段写，输出 6 千字
        # 就够用，成本差一个量级。qwen3 系列某些档位默认开思考，这里显式关掉。
        'enable_thinking': False,
    }).encode('utf-8')
    # 分块归堆是一次 4 连发，偶尔会撞上 400/429。重试三次、每次退避，并且**把错误体打出来**——
    # 2026-12-10 晚第一次跑就在这里 400 断掉，只看到"Bad Request"没法判断是长度还是限流。
    last = ''
    for attempt in range(1, tries + 1):
        req = urllib.request.Request(base + '/chat/completions', data=payload, method='POST',
                                     headers={'Content-Type': 'application/json',
                                              'Authorization': f'Bearer {key}'})
        started = time.time()
        try:
            with urllib.request.urlopen(req, timeout=900) as resp:
                data = json.loads(resp.read())
            usage = data.get('usage') or {}
            usage['seconds'] = round(time.time() - started, 1)
            return data['choices'][0]['message']['content'], usage
        except urllib.error.HTTPError as e:
            detail = e.read().decode('utf-8', 'ignore')[:600]
            last = f'HTTP {e.code}: {detail}'
            print(f'   [模型调用失败 {attempt}/{tries}] {last}')
            if e.code in (429, 500, 502, 503, 504) or 'Throttling' in detail:
                time.sleep(8 * attempt)
                continue
            if 'length' in detail.lower() or 'too long' in detail.lower():
                raise RuntimeError(f'输入过长：{detail}') from None
            time.sleep(4)
        except Exception as e:                       # noqa: BLE001 - 网络抖动统一重试
            last = f'{type(e).__name__}: {e}'
            print(f'   [模型调用失败 {attempt}/{tries}] {last}')
            time.sleep(4 * attempt)
    raise RuntimeError(f'模型调用连续失败：{last}')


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


def _parse_json(raw: str, stage: str) -> dict:
    m = re.search(r'\{.*\}', raw, re.S)
    if not m:
        raise RuntimeError(f'{stage}没返回 JSON：{raw[:200]}')
    return json.loads(m.group(0))


def _ids_of(obj: dict) -> list[int]:
    """兼容 {"ids": [...]} 与 {"id": n} 两种写法。"""
    raw = obj.get('ids')
    if raw is None:
        raw = [obj['id']] if obj.get('id') is not None else []
    out = []
    for rid in raw:
        try:
            out.append(int(rid))
        except (TypeError, ValueError):
            continue
    return out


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


WRITE_PROMPT = """你在给一个人写**跑步时听的中文口播稿**。他每天跑 25 分钟，只能听，不能看，不能回看。
他的关注方向只有两件事：**Agent 的构建与应用**、**AI-Native 工具的构建**。

下面是已经替他选好的 {count} 条材料全文，以及每条该讲的角度。**只讲这些，不要引入别的。**

## 硬要求

1. **总字数 {target} 到 {target_hi} 字**，共 {count} 个话题，
   **平均每个话题 {per_topic} 字左右**（"一句带过"的可以短，"深讲"的要更长）。
   每个话题都要把机制讲到能让人听懂"它到底怎么运作的"，而不是只报一句结论。
   材料撑不到就写少一点，**不要凑**，尤其**不要把同一件事拆成两段重复讲**。
2. **纯口播文本**。不要标题、编号、markdown、表情、括号注释。分段用空行。
3. 不要念"第一段""第二段"。用自然的过渡把话题串起来，像一个人边走边跟你讲。
4. 每条按这个层次讲透：这件事是什么 → 机制或做法具体怎么运作 → 对他搭 Agent / 造工具
   有什么用、能怎么用得上 → 有什么坑或没解决的问题。**深度来自把机制讲清楚。**
5. 提到消息时说来源名（如"机器之心报道"），不念 URL、DOI、长编号。
6. 数字与单位写成能念的：写"一公里"不写"1km"，写"百分之二十五"不写"25%"。
7. **只讲材料里有的事实**。没说的不补，不确定就说"还不清楚"。
8. 开头一句说清今天最值得听的是什么；结尾一句收住，不要套话、不要励志格言。

## 选题与角度

{angles}

## 材料全文

{corpus}
"""


SECTION_PROMPT = """你在给一个人写**跑步时听的中文口播稿**里的**一个段落**。他只能听，不能看，正在跑步。
他的关注方向：Agent 的构建与应用、AI-Native 工具的构建。

## 这一段要讲的

话题：{topic}
{part_note}角度（几条材料之间的线索）：{angle}
为什么值得他听：{why}
深浅：{weight}
这一段下面的材料条数：{n_materials} 条
这几条材料分别是：{member_titles}

{repeat_note}{group_hint}

## 衔接参考（**只供你理解上文，绝对不要把这些字写进稿子**）

上一段最后说的是这个意思：{prev_tail}

你要做的是**接着这个话题往下讲新的那件事**，可以用半句话带过衔接。
**不要复述上面这段，不要写"上一段的结尾是""现在接上"这类字样。**

## 硬要求

1. **字数 {lo} 到 {hi} 字**。
2. **一整段连续的话**，中间**不要换行**。不要标题、编号、markdown、表情、括号注释。
3. **这是说话，不是写文章，也不是讲课**：
   - 句子短一点，但**不要一句一行**，要连成正常的段落。
   - **不要自问自答**："这件事是什么？""具体怎么运作？""对你的意义在哪？"这类设问句一律不要，
     直接把答案说出来。
   - **不要提"你在跑步""你正在听"这类话**，也不要"现在你听到的这段内容"这种元话语。
   - **英文术语换成中文**：Harness→执行框架，Function Calling→工具调用，
     JSON Schema→参数规范，ToolRegistry→工具注册表，function_call_output→执行结果，
     Token→字数额度，LangChain→现成框架。Agent、MCP、Skill 可以保留。
   - **不要抒情与格言**："我们正站在某个临界点上""真正的突破不在于…"一律删掉。
4. 按这个顺序讲透，但**用陈述句连着说**：这件事是什么 → 机制具体怎么运作（举材料里的实际例子）
   → 对他搭 Agent / 造工具有什么用 → 有什么坑或没解决的问题。
   如果这一段有多条材料，**用它们的共同机制穿起来**，只对最有料的一条展开细节，
   其余当作印证、变体或反例，一句话点过。
5. 说来源名（如"{source}报道"），但**最多提两个**，**绝对不要成串念公众号名字**
   （"数字生命卡兹克、橘鸦、沉默王二、爱学习的乔同学、环球科学科研圈……"这种念下来
   半分钟没人记得住，还像在读名单）。不念 URL、DOI、长编号。
6. 数字与单位写成能念的："一公里"不写"1km"，"百分之二十五"不写"25%"。
7. **只讲材料里有的事实**。没说的不补，不确定就说"还不清楚"。

## 材料全文

{body}
"""

GROUP_HINT = """**这 {n} 条材料要串成一段讲，不是一条一句地罗列。** 做法是：
先用一句话点出它们共同在说哪件事、或者它们的分歧在哪，然后挑其中**最有料的一两条把机制讲透**，
其余的用一句话带过，当作佐证、变体或者反例。
**不要写"第一条材料说""另一篇报道提到"**，要说成"同一个方向上还有几家在做类似的事"
"也有团队反着来"这种自然的说法。串讲的主线就是上面那句「角度」。"""

SOLO_HINT = """这一条材料就够成一个话题，把它讲透，不要为了拉开篇幅去补材料里没有的东西。"""

# 一个人物话题因为材料太多被程序拆成几段时用这个：不这么写，模型会在每一段都把
# "这件事是什么、核心机制是什么"重新讲一遍。2026-12-10 晚实测：同一个图像工具话题被拆成
# 3 段，第 1、2、3 段开头都是"从图层拆分到视觉即代码，这场变革的…"，跑步时听着像卡带。
PART_HINT = """**注意：这是同一个话题的第 {k} 段（共 {m} 段）。**
前面几段已经把**这个话题是什么、核心机制是什么、为什么重要**讲过了，
**你这一段绝对不要再重新介绍一遍这个话题，也不要再下"这场变革"这种总结**。
直接从下面这几条材料补充的**新细节**往下讲：它们各自多做对了什么、多暴露了什么边界。
"""

TRANSITIONS = (
    '这是今天的第一个话题，直接开门见山',
    '上一段刚讲完别的事，这里自然转过来',
    '接着上一条往下说',
    '换一个角度',
    '再看另一件相关的事',
    '说完这个，还有一件值得留意',
    '往下还有一层',
    '最后一个话题',
)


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


META_LEADINS = (
    r'你正在听的这段内容[，,]?\s*',
    r'你正在跑[^。]{0,20}[。]\s*',
    r'你在跑步[^。]{0,20}[。]\s*',
    r'现在我们说的[，,]?\s*',
    r'现在你听到的[^。]{0,24}[。]\s*',
    r'这一段(的内容)?(讲的|说的)是[，,]?\s*',
    r'接下来我们(看|说|聊)[^。]{0,12}[。，,]?\s*',
)


MATERIAL_REFS = (
    # 归堆串讲以后，模型爱说"四篇材料共同指向…""材料里还提到…"——这是在跟编辑说话，
    # 不是跟听众说话。跑步时听到"材料"两个字就出戏。换成听感自然的说法。
    (r'(?:[一二三四五六七八九十两]+|\d+)\s*篇(?:材料|报道)(?:共同)?', '这几件事'),
    (r'(?:这些|这几篇|几篇|各篇)材料(?:共同)?', '这几件事'),
    (r'材料(?:里|中)(?:还)?(?:提到|说|显示)', '报道里还说到'),
    (r'材料(?:里|中)', '报道里'),
    (r'另一篇(?:材料|报道)(?:则)?', '也有人'),
    (r'上面的(?:几篇)?材料', '前面说的这几件事'),
)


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
    # 注：2026-12-11 车主决定**默认关掉跨天判重**。他的原话是"重复也行吧，反正有什么写什么，
    # 不用刻意回避，毕竟按实际原始文档实事求是"。理由站得住：公众号本来就会连着几天讲同一件事，
    # 刻意回避等于替他筛选，而他要的是当天的原始材料原样呈现。
    # 所以 cron 里显式传 --no-ledger；台账代码保留，想比较"有/无判重"时手动加回即可。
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
