"""常量、路径解析、以及"去哪找 weflow-cli 的 scripts 目录"。"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys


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
