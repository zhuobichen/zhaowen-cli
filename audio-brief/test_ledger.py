import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ledger


class LedgerTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        replace = patch.object(ledger, 'LEDGER', Path(root.name) / 'test.jsonl')
        replace.start()
        self.addCleanup(replace.stop)

    def test_current_multi_source_rows(self):
        title = '本地样本报告的完整测试标题'
        angle = '新增的具体细节'
        topic = '本次版本变化'
        ledger.append_ledger('2026-12-01', [{
            'pick': {'topic': topic, 'angle': angle},
            'members': [{'title': '同主题的其他材料'}, {'title': title}],
        }])
        items = [{'title': title, 'body': angle + '。' + topic}]
        self.assertEqual(ledger.mark_repeats(items, ledger.load_ledger()), (1, 0))
        self.assertEqual(items[0]['repeat']['kind'], 'hard')

    def test_legacy_rows(self):
        row = {'title': '旧记录兼容', 'angle': '版本升级', 'digest': '旧台账样本'}
        item = {'title': row['title'], 'body': '版本升级。旧台账样本'}
        self.assertEqual(ledger.mark_repeats([item], [row]), (1, 0))

    def test_malformed_records_and_order(self):
        ledger.LEDGER.write_text(
            'null\n42\n[]\n{\n{"date":1}\n{"date":"2026-12-01"}\n'
            '{"date":"2026-12-03"}\n{"date":"2026-12-02"}\n', encoding='utf-8')
        self.assertEqual([row['date'] for row in ledger.load_ledger(2)], ['2026-12-03', '2026-12-02'])


class LedgerDocTest(unittest.TestCase):
    """P2-3：台账注释必须和实现一致——不传 --no-ledger 就读台账，即默认开启。"""

    def test_doc_matches_default_on(self):
        brief = Path(ledger.__file__).with_name('audio_brief.py').read_text(encoding='utf-8')
        # 实现：--no-ledger 是 store_true，不传 = 默认读台账
        self.assertIn("'--no-ledger', action='store_true'", brief)
        self.assertNotIn('默认关掉跨天判重', brief)
        doc = Path(ledger.__file__).read_text(encoding='utf-8').split('"""')[1]
        self.assertIn('默认开启', doc)
        self.assertNotIn('默认关闭', doc)
