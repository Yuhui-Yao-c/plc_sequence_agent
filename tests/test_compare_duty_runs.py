import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import Workbook
from tests.compare_duty_runs import compare


class CompareDutyRunsTests(unittest.TestCase):
    def fixture(self, base, label, kind, *, ms=0, digest='source'):
        root = base / label
        run = root / '过程'
        run.mkdir(parents=True)
        (run/'trace_prepared.json').write_text(json.dumps({'inputs': dict(source_sha256=digest,trace_sha256='trace',options={})}))
        (run/'workflow_status.json').write_text(json.dumps(dict(version=label,workstation_xlsx=dict(stage='final',out='C:\\line\\report.xlsx'))))
        for name in ['trace_jumps.csv','trace_segments.csv']:
            (run/name).write_text('same')
        for name, header in [('trace_branch_observations.csv','开始标签 结束标签 发生次数 有效计时次数 中位数时长ms 分支判定 分支ID'),
                             ('trace_action_branches.csv','分支ID 开始标签 结束标签 源码位置 原始条件')]:
            with (run/name).open('w',encoding='utf-8-sig',newline='') as f:
                csv.writer(f).writerow(header.split())
        book=Workbook();sheet=book.active;sheet.title='时序拆解'
        sheet.append(['工程']);sheet.append('动作 开始标签 结束标签 时长（ms）'.split())
        sheet.append([kind,'Cursor=7','Cursor=8',ms])
        if kind=='等待':
            sheet['A3'].number_format=';;;@"（暂定）"'
        book.save(root/'report.xlsx');book.close()
        return root

    def test_unassigned_retains_zero_and_is_not_a_business_kind(self):
        with TemporaryDirectory() as t:
            p=Path(t);a=self.fixture(p,'old','等待');b=self.fixture(p,'new','待核')
            diff=compare(a,b)
            self.assertTrue(all(diff['checks'].values()))
            self.assertEqual(diff['before']['provisional'],1)
            self.assertEqual((diff['after']['kinds'],diff['after']['timed_unassigned']),({},1))
            self.assertEqual(diff['changes'],[dict(before=('等待','暂定'),after=('待核','待核'),count=1)])

    def test_changed_timing_is_not_silently_reconciled(self):
        with TemporaryDirectory() as t:
            p=Path(t);a=self.fixture(p,'old','等待')
            changed=compare(a,self.fixture(p,'new','待核',ms=None))
            self.assertFalse(changed['checks']['主表逐行端点与时长'])
            self.assertIsNone(changed['changes'])
            with self.assertRaisesRegex(ValueError,'输入'):
                compare(a,self.fixture(p,'other','动作',digest='different'))
