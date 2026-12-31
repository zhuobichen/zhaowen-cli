# audio-brief

把当天订阅的公众号 AI 文章，压成一份**跑步时听的 30 分钟中文口播稿**（文本 + mp3），并发到邮箱。

它读的是 [weflow-cli](https://www.npmjs.com/package/weflow-cli) 已经生成好的日报产物，所以顺序是：

```
weflow-cli daily --date YYYY-MM-DD   →   audio-brief   →   send_mail
        （抓取+分类）                      （选题+写稿+TTS）      （发邮件）
```

## 它怎么工作

1. **读**：`~/.weflow-cli/output/biz-daily/<日期>/AI/*.md`（当天 AI 主题的公众号全文）。
2. **剔除**：促销/招生/活动预告/跑题（催化、遥感、Steam、游戏这类），规则写死在代码里，每次运行打印剔除了哪篇、命中哪条。
3. **打分排序（Jev）**：同一篇问两个 0–4 的量表——
   - **实用价值**：对「正在搭 Agent 与 AI-Native 工具的人」有多大用；
   - **重大性**：抛开他用不用得上，**这件事本身**在 AI 领域有多大（AI 解决黎曼猜想这类要能兜住）。
   进稿门槛是"或"：实用 ≥1.6 **或** 重大 ≥2.6；另外重大性当天前 5 名**无条件进稿**。
4. **选题**：分块归堆（每块 25 篇，4–6 个话题）→ 合并成 10–13 个话题 → 单话题最多 7 篇。
5. **写稿**：`qwen-flash` 逐段写，一次一段（便宜模型写不长，但写一段很稳）。字数按"偏慢语速 292 字/分钟"倒推，
   **低于 30 分钟就用没进稿的材料补段**，超过 38 分钟就停。
6. **合成**：edge-tts，`zh-CN-YunyangNeural`，`-10%` 语速。

## 代码结构

| 文件 | 干什么 |
|---|---|
| `audio_brief.py` | 命令行入口：选题（分块归堆 → 合并 → 保底）→ 逐段写稿 → 合成音频 |
| `prompts.py` | 所有喂给模型的文本模板（**最常改的部分**：判据措辞一改，分数就会动） |
| `jev.py` | Jev 打分：实用价值 + 重大性两个量表 |
| `filters.py` | 收集当天 AI 全文，剔除促销/招生/广告/跑题 |
| `ledger.py` | 跨天台账与增量判断（计划任务关闭） |
| `model.py` | 调模型（weflow 配置里的 OpenAI 兼容端点） |
| `config.py` | 常量、语速、路径解析（去哪找 weflow-cli 的 scripts） |
| `send_mail.py` | 把 mp3 + txt 发到邮箱 |
| `ops/daily-scheduled.sh` | 23:40 的 cron 链条（Linux + X11） |

## 依赖

- Python 3.10+
- `edge-tts`（`pip install edge-tts`）。只在合成音频时需要，`--no-tts` 可以跳过。
- **已安装的 weflow-cli**（读配置、解 `lock:` 加密的 key、调 Jev 都复用它）。
  路径按 `WEFLOW_CLI_SCRIPTS` > `npm root -g` > 常见安装位置 依次查找。
- `ffprobe` 可选：没有就报 0 时长，不影响出声。

## 用法

```bash
# 生成（默认输出到 /tmp/ai-podcast）
python3 audio_brief.py --date 2026-12-09 --minutes 33 --min-minutes 30 --max-minutes 38 \
    --jev-min 1.6 --jev-top 5 --out-dir ~/.weflow-cli/output/podcast/2026-12-09

# 只出稿不发音频（省时间、调试措辞用）
python3 audio_brief.py --date 2026-12-09 --no-tts

# 复用上次的选题，只重写稿（改时长/改 prompt 之后便宜地重跑）
python3 audio_brief.py --date 2026-12-09 --reuse

# 发邮件（mp3 + txt 都在附件里）
python3 send_mail.py --date 2026-12-09 --dir ~/.weflow-cli/output/podcast/2026-12-09
```

主要参数：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--minutes` | 25 | 计划时长，决定总字数预算 |
| `--min-minutes` | 0 | 保底时长，不够就用未进稿材料补段 |
| `--max-minutes` | 0 | 上限，补段时超了就不补 |
| `--jev-min` | 2.0 | 实用分门槛 |
| `--jev-top` | 5 | 重大性前 N 名无条件进稿 |
| `--jev-chars` | 6000 | 给 Jev 看多少字正文（实测 ≈全文） |
| `--no-jev` | — | 跳过打分（没有 Jev 通路时用） |
| `--no-ledger` | — | 不读不写跨天台账（见下） |
| `--reuse` | — | 复用 out-dir 里的 picks 文件 |

## 配套的计划任务

`ops/daily-scheduled.sh` 是我在自己那台 Linux 上跑的 cron 脚本（23:40，一天一条链）：

1. 微信客户端在不在（有窗口才算在，只有 crashpad 进程算"假活"）
2. 登录态闸门（窗口尺寸：主界面约 574×499，登录页 280×380）
3. 库有没有在更新（最新消息距今 > 3 小时就告警并退出，避免拿半天数据出一份"看起来正常"的日报）
4. 补跑昨天（只更新产物不发信）→ 跑当天日报并发邮件
5. **跑本工具生成简报 → 发简报邮件**（当天 AI 篇数 < 8 就跳过，做出来也听不了）

`ops/wechat-pre-login.sh` 是配套的 23:30 预热：日报 23:40 一旦发现没登录就直接退出、什么都不生成，
所以提前 10 分钟把登录界面点到「进入微信」那一步（按钮位置按窗口比例算，不写死屏幕坐标），
人只要在手机上看一眼确认即可；90 秒还没进主界面就发信提醒。

这两个脚本都是 **Linux + X11 专用**的（用 xdotool 判窗口、ImageMagick 截图），Windows 上不适用；
脚本里要改的三处：`WECHAT_BIN`、`DISPLAY`、`$HOME/.local/bin/daily-notify.py`（发通知的小脚本，不在本仓库）。

## 关于"跨天判重"

代码里有一套台账机制（`ledger.jsonl` + 话题级增量判断），用来避免连续几天讲同一批母题。
**手动运行默认开启，计划任务显式关闭**（`--no-ledger` 已写进计划任务）——公众号本来就会连着几天讲同一件事，
刻意回避等于替他做筛选。要开就把 `--no-ledger` 去掉。

## 已知限制

- 段落由便宜模型逐段写，长句偏多、书面语残留（"不仅…更是…"这类）清不干净；
- 补段只在有未进稿材料时有效，材料用完就停，不编；
- Jev 的分数对**判据措辞**敏感：改一个字，同一篇可能从 2.74 变 3.65（实测）。所以门槛值要跟判据一起改。
