# zhaowen-cli

个人自用的命令行小工具集：每个工具一个子目录，独立可用、独立成篇。

**先记住一件事：目录名、发布包名、命令名是三个不同的东西。**
最容易懵的就是 Windows 便签那个：目录叫 `winnote-cli/`，发布包名是 `winotes-cli`，而敲的命令是 `wn`。

## 五个工具一览

| 工具 | 目录 | 发布名（pip 包名） | 命令 | 平台前提 |
|---|---|---|---|---|
| OneNote CLI | [`onenote-cli/`](onenote-cli/) | `onenote-local-mcp-server-cli`（PyPI 无此包，源码装） | `onenote` | Windows + Microsoft Office OneNote 桌面版（走 Interop）；Python 3.10+ |
| Windows 便签 | [`winnote-cli/`](winnote-cli/) | `winotes-cli`（PyPI 无此包，源码装） | `wn` | Windows 10/11 且已装便签（Sticky Notes）；Python 3.10+ |
| 智能体对话管理 | [`agent-dialog-management/`](agent-dialog-management/) | 无发行包（脚本 + skill） | `python scripts/agent_dialog.py <子命令>` | Windows（恢复会话走 Windows Terminal `wt`）+ 本机有 Claude Code / Codex 数据 |
| 跑步简报 audio-brief | [`audio-brief/`](audio-brief/) | 无发行包（单脚本） | `python audio_brief.py --date …` | Python 3.10+、已装 `weflow-cli`、按需 `edge-tts` |
| 讯飞 Pokee ACP | [`iflytek-pokee-acp/`](iflytek-pokee-acp/) | 无发行包（脚本 + 报告） | `python acp_client.py` | Windows（Win32 HID）+ 插入讯飞 Pokee 录音笔 |

上表每个字段都能在仓库里找到出处：包名与命令取自各自 `pyproject.toml` 的 `name` 与 `[project.scripts]`
（`winnote-cli/pyproject.toml` 第 6 行 `winotes-cli`、第 22–23 行 `wn`；`onenote-cli/pyproject.toml` 第 6 行
`onenote-local-mcp-server-cli`、第 18–19 行 `onenote`），其余三个没有 `pyproject.toml`，入口是对应脚本的 `main()`。

> ⚠️ **PyPI 上目前没有本仓库两个 Python 包的正式发行版**：`winotes-cli` 与
> `onenote-local-mcp-server-cli` 查询都是 404。所以下文只给「从源码装」的命令，不写 `pip install <包名>`。
> 另外：PyPI 上确实有一个叫 `onenote-cli` 的包，但它是**另一位作者**（rvben/onenote-cli）的项目，
> 不是本仓库的，别装错。

## 最短成功路径（Windows 便签，约 5 分钟）

已实测（Windows + Python 3.11.9）：

```powershell
# 在仓库根目录（本 README 所在目录）执行
python -m pip install ./winnote-cli
wn list -n 1
```

**成功信号**：`wn list -n 1` 打印**一行 JSON 数组**，退出码 0。本机没有便签时是空数组，**空数组也算成功**——
它说明 CLI 已经跑通，只是便签库为空：

```
[]
```

有记录时是一行 JSON 对象数组（`winnote-cli/winotes_cli/cli.py` 第 26–35 行统一走 `json.dumps` 输出）。
怕 `wn` 不在 PATH，等价写法是 `python -m winotes_cli list -n 1`。

**失败怎么办**（下面每条都对得上代码或实测，不是猜的）：

| 现象 | 原因 | 处理 |
|---|---|---|
| `ModuleNotFoundError: No module named 'winotes'` | 依赖 `winotes` 没装上；`cli.py` 第 9 行直接 `from winotes import Winotes` | 用 `python -m pip install ./winnote-cli` 装，别只拷目录——它会带上 `winotes>=0.1.0` |
| stderr `{"error": "Note not found: <id>"}`、退出码 1 | `id` 不存在。错误一律走 stderr（`cli.py` 第 38–40 行），由 `get/update/delete/restore` 第 56–57 行等触发 | 别猜 id，先 `wn list` 拿真实 id |
| `wn: error: argument command: invalid choice ...` | 子命令拼错；`wn` 只有 `list/get/create/update/delete/restore/search/themes` | 按报错括号里列出的写 |
| 命令找不到 | 装进了没进 PATH 的环境 | 用 `python -m winotes_cli` 等价调用 |
| 输出是 Python 报错堆栈而不是 `{"error": ...}` | 在 import 阶段就挂了（依赖或 Python 版本，需 3.10+） | 先解决依赖，再谈命令 |

## 每个工具四句话

### 1. OneNote CLI（`onenote-cli/`）

- **装了什么**：源码目录。`python -m pip install ./onenote-cli` 装成 `onenote-local-mcp-server-cli`，带 `pythonnet` + `lxml`；无 PyPI 发行版。
- **命令在哪**：装后是 `onenote`；不装也能直接跑 `python onenote_cli.py`（或 `onenote.bat`）。
- **成功返回什么**：默认打印人类可读的笔记本 / 分区 / 页面清单；**加 `--json` 才输出 JSON**（`onenote_cli.py` 第 128–130 行）。只读：`list` / `read` / `search` / `tree` / `info`。
- **失败怎么办**：没装 Office OneNote 桌面版 → stderr `错误: 未安装 Microsoft Office OneNote Desktop`、退出码 1（`onenote_cli.py` 第 30–32 行，判据是 Interop DLL 是否存在）；没装 `pythonnet` 则在 import `clr` 阶段就 `ModuleNotFoundError`。

> 本机没有 Office，所以「成功返回什么」是按代码推的，未实跑；其余四条为实测。

### 2. Windows 便签（`winnote-cli/`）

- **装了什么**：`python -m pip install ./winnote-cli`，包名 `winotes-cli`，依赖上游 `winotes>=0.1.0`，装完得到命令 `wn`。无 PyPI 发行版。
- **命令在哪**：`wn`（或 `python -m winotes_cli`）。
- **成功返回什么**：stdout 一行 JSON 数组，退出码 0；便签库为空时是 `[]`（已实测）。单条查询/创建返回 JSON 对象。
- **失败怎么办**：见上面「最短成功路径」的失败表。

### 3. 智能体对话管理（`agent-dialog-management/`）

- **装了什么**：不需要安装。纯脚本 + `SKILL.md`（可作为 Claude Code skill 挂载）。
- **命令在哪**：`python scripts/agent_dialog.py <子命令>`；子命令有 `list / search / show / export / note / star / resume-cmd / running / snapshot / restore / codex-index / paths` 等，`--help` 可查全。
- **成功返回什么**：`list --limit 1` 打印 `[D] <id> <时间> <标题>` 加一行摘要、退出码 0；`paths` 会列出各数据源路径，最后一行是 `当前共索引 N 个对话`（实测本机 18 个）。`export` 写 Markdown 文件。
- **失败怎么办**：数据源是**只读**的 `~/.claude/projects`、`~/.codex/sessions`，没有对应客户端数据就查不到东西（不会崩，只是 0 条）。恢复会话依赖 Windows Terminal 的 `wt`（`agent_dialog.py` 第 162 行），没有 `wt` 就开不了。

### 4. 跑步简报 audio-brief（`audio-brief/`）

- **装了什么**：不需要安装，单脚本。前置：**已安装 `weflow-cli`**（复用它读配置、解 `lock:` key、调 Jev）；合成音频还需 `edge-tts`。
- **命令在哪**：`python audio_brief.py --date YYYY-MM-DD …`；加 `--no-tts` 只出稿、不做音频。
- **成功返回什么**：往 `--out-dir` 写出口播稿与 mp3（`--no-tts` 时只有稿），过程中打印剔除了哪篇、命中了哪条规则、选了哪些话题。
- **失败怎么办**：找不到 `weflow-cli` → `RuntimeError: 找不到 weflow-cli 的 scripts 目录，读不到 API key`（`model.py` 第 14 行 / `jev.py` 第 85 行）；可用环境变量 `WEFLOW_CLI_SCRIPTS` 直接指定它的 `scripts` 目录。

### 5. 讯飞 Pokee USB HID（`iflytek-pokee-acp/`）

- **装了什么**：不需要安装，单脚本 + 逆向报告。
- **命令在哪**：`python acp_client.py`，选项 `--list`（列 HID 路径）/ `--read <CTRL>` / `--dump`（读全部已确认系统块）。
- **成功返回什么**：打印 `MI_04` read Feature 报告的十六进制，例如 README 记录的实测值 `00 00 01 00 03 04 00 08 00`。
- **失败怎么办**：**Windows only**——直接 ctypes 调 `hid.dll` / `kernel32`（`acp_client.py` 第 66–67 行），非 Windows 跑不起来；没插设备则 `--list` 枚举不到。协议只读，**不能**读录音文件或控制录音启停。

## 工具清单（原表，含说明）

| 工具 | 目录 | 说明 |
|---|---|---|
| OneNote CLI | [`onenote-cli/`](onenote-cli/) | 命令行读取本地 OneNote 笔记本（只读：`list` / `read` / `search` / `tree` / `info`），Windows + Office Interop |
| winotes-cli | [`winnote-cli/`](winnote-cli/) | Windows 便签的命令行接口（JSON 输出，AI 友好），PyPI 已发布 `winotes-cli` |
| 智能体对话管理 | [`agent-dialog-management/`](agent-dialog-management/) | 统一管理本机 Claude Code / Codex 对话记录：查找、查看、导出与一键恢复会话（含 SKILL.md，可作 skill 挂载） |
| 跑步简报 audio-brief | [`audio-brief/`](audio-brief/) | 把当天公众号 AI 文章压成 30 分钟跑步听的中文口播稿（mp3 + 逐字稿 + 邮件），Jev 打分排序、重大新闻保底 |
| 讯飞 Pokee USB HID (ACP) | [`iflytek-pokee-acp/`](iflytek-pokee-acp/) | 讯飞录音笔 Pokee 的 MVsilicon ACP 协议只读客户端与逆向报告：已确认 MI_04 使用 `A5 5A` 帧，能读固件版本/系统音频块；不含文件读取或录音控制接口 |

> 原表注记「PyPI 已发布 `winotes-cli`」与当前实际不符（PyPI 查询 404），保留原文以便追溯，以本文上方表格为准。

## 收录说明

- 2026-10 由 `OneNote-cli`、`winnote-cli`、`agent-dialog_management` 三库合并而成，**各自 git 历史完整保留**（`git log --graph` 可见全部原始提交，各合并点第二父链即原仓库历史）。
- `qchat-cli`、`server_manager` 保持独立仓库，不在本合集。
- 后续新增小工具按同样模式追加子目录。
