"""把播客稿（mp3 + txt）发到邮箱。

凭据与日报共用一份 `~/.weflow-issue-watch.json`（`smtp_user` / `smtp_auth`），
所以这里不新增任何 secret，也不打印它们。
用法：
    python3 podcast_mail.py --date 2026-12-10 --dir /tmp/ai-podcast/1210 --to someone@qq.com
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import smtplib
import sys
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.audio import MIMEAudio
from email.utils import formataddr, formatdate

SMTP_CONFIG = pathlib.Path(os.path.expanduser('~/.weflow-issue-watch.json'))
SMTP_HOST = 'smtp.qq.com'
SMTP_PORT = 465


def smtp_settings() -> tuple[str, str]:
    if not SMTP_CONFIG.is_file():
        raise SystemExit(f'找不到发信凭据 {SMTP_CONFIG}')
    cfg = json.loads(SMTP_CONFIG.read_text(encoding='utf-8'))
    user, auth = cfg.get('smtp_user'), cfg.get('smtp_auth')
    if not user or not auth:
        raise SystemExit(f'{SMTP_CONFIG} 里缺 smtp_user / smtp_auth')
    return user, auth


def default_to() -> str:
    """收件人缺省取 weflow 配置的 dailyMailTo；读不到就要求显式 --to。

    路径不写死：靠 audio_brief 里那个解析函数（它会按环境变量 / npm root -g / 常见位置找）。
    """
    try:
        import audio_brief as ab               # 同一目录；它 import 时已把 scripts 目录加进 sys.path
        if not ab.WEFLOW_SCRIPTS:
            return ''
        from _utils import load_config
        return (load_config() or {}).get('dailyMailTo') or ''
    except Exception:
        return ''


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument('--date', required=True)
    ap.add_argument('--dir', required=True, help='放着 ai-podcast-<date>.mp3/.txt 的目录')
    ap.add_argument('--to', default='')
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()

    d = pathlib.Path(args.dir)
    mp3 = d / f'ai-podcast-{args.date}.mp3'
    txt = d / f'ai-podcast-{args.date}.txt'
    if not txt.exists():
        raise SystemExit(f'找不到稿子：{txt}')
    body = txt.read_text(encoding='utf-8')
    mins = round(len(body) / 292, 1)

    to = (args.to or default_to()).strip()
    if not to:
        raise SystemExit('没有收件人：传 --to，或在配置里设 dailyMailTo')

    # **From 必须是真人地址**：QQ 的 SMTP 会校验 RFC5322，From 只有显示名会被 550 挡回来
    # （实测：`From: =?utf-8?b?...?= <>` → "The From header is missing or invalid"）。
    user, auth = smtp_settings()

    subject = f'Agent 简报 {args.date}（{len(body)} 字 / 约 {mins} 分钟）'
    msg = MIMEMultipart()
    msg['From'] = formataddr((str(Header('Agent 跑步简报', 'utf-8')), user))
    msg['To'] = to
    msg['Subject'] = Header(subject, 'utf-8')
    msg['Date'] = formatdate(localtime=True)
    msg.attach(MIMEText(
        f'{args.date} 的跑步简报。\n\n'
        f'字数 {len(body)}，按实测 292 字/分钟约 {mins} 分钟。\n'
        f'mp3 与逐字稿都在附件里；稿子正文也贴在下面，方便你在手机上直接看。\n\n'
        + '-' * 40 + '\n\n' + body, 'plain', 'utf-8'))

    for path, maintype, subtype in ((mp3, 'audio', 'mpeg'), (txt, 'text', 'plain')):
        if not path.exists():
            continue
        part = MIMEAudio(path.read_bytes(), _subtype=subtype) if maintype == 'audio' \
            else MIMEText(path.read_text(encoding='utf-8'), 'plain', 'utf-8')
        part.add_header('Content-Disposition', 'attachment; filename=%s'
                        % Header(path.name, 'utf-8').encode())
        msg.attach(part)

    size_mb = len(msg.as_string()) / 1e6
    print(f'收件人 {to}｜主题 {subject}｜附件 {mp3.stat().st_size/1e6:.1f} MB｜整封约 {size_mb:.1f} MB')
    if args.dry_run:
        print('[dry-run] 不发送')
        return
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=120) as smtp:
        smtp.login(user, auth)
        refused = smtp.sendmail(user, [to], msg.as_string())
    if refused:
        raise SystemExit(f'被拒收：{refused}')
    print(f'已发送到 {to}')


if __name__ == '__main__':
    main()
