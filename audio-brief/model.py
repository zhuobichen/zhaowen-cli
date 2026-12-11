"""调模型（weflow 配置里的 OpenAI 兼容端点）+ 解析小工具。"""
from __future__ import annotations

import json
import re
import time

from config import WEFLOW_SCRIPTS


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
