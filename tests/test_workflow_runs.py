import csv
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from plc_trace import __version__
from plc_trace.description.action_describe import cmd_validate
from plc_trace.cli import main
from plc_trace.runtime.workflow import create, lock_run_dir, pipeline_fingerprint


class WorkflowRunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / 'out'
        self.source = self.root / 'PLC.xml'
        self.source.write_text(
            '<project><pou name="Demo"><body><ST><xhtml xmlns="http://www.w3.org/1999/xhtml">'
            'CASE Cell.Phase[4] OF 10: IF Ready THEN Cell.Phase[4]:=20; END_IF; '
            '20: IF Reset THEN Cell.Phase[4]:=10; END_IF; END_CASE;'
            '</xhtml></ST></body></pou></project>', encoding='utf-8')
        self.trace = self.root / '20260101080000_00001.csv'
        self.trace.write_text(
            'TraceType,Continuous\nSampleTimingType,interval\nStartRawTime,1700000000000000000\n'
            'Index,RawTime,Cell.Phase[4]:INT\n0,1700000000000000000,10\n1,1700000000012000000,20\n',
            encoding='utf-8')

    def cli(self, mode, *flags):
        args = ['plc_cli.py', mode, '--source', str(self.source), '--out', str(self.out)]
        if mode == 'trace':
            args.extend(['--trace', str(self.trace)])
        with patch('sys.argv', args + list(flags)), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            main()

    def read(self, name):
        return json.loads((self.out / '过程' / name).read_text(encoding='utf-8'))

    def result_path(self, input_path):
        return input_path.with_name(input_path.name.replace('.input.json', '.result.json'))

    def test_run_fingerprint_covers_nested_code_resources_and_rules(self):
        project = self.root / 'project'
        package = project / 'plc_trace'
        resources = package / 'resources'
        tracked = {
            package / 'source' / 'parser.py': 'parser version one',
            resources / 'templates' / 'capture.xml': '<capture/>',
            resources / 'action_wordbook.json': '{}',
            project / '.opencode' / 'agents' / 'plc-sequence.md': 'agent rules',
            project / '.opencode' / 'skills' / 'example' / 'SKILL.md': 'skill rules',
            project / 'VERSION': '10.1.0',
        }
        for path, contents in tracked.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents, encoding='utf-8')
        with patch('plc_trace.runtime.workflow.PROJECT_ROOT', project), \
             patch('plc_trace.runtime.workflow.PACKAGE_ROOT', package), \
             patch('plc_trace.runtime.workflow.RESOURCE_ROOT', resources):
            before = pipeline_fingerprint()
            for path, contents in tracked.items():
                with self.subTest(path=path.relative_to(project)):
                    path.write_text(contents + '\nchanged', encoding='utf-8')
                    self.assertNotEqual(pipeline_fingerprint(), before)
                    path.write_text(contents, encoding='utf-8')
                    self.assertEqual(pipeline_fingerprint(), before)
            test = project / 'tests' / 'test_example.py'
            test.parent.mkdir()
            test.write_text('test-only change', encoding='utf-8')
            self.assertEqual(pipeline_fingerprint(), before)

    def test_version_query_works_without_a_task_from_an_external_directory(self):
        project = Path(__file__).resolve().parents[1]
        expected = (project / 'VERSION').read_text(encoding='utf-8').strip()
        self.assertEqual(__version__, expected)
        result = subprocess.run([sys.executable, str(project / 'plc_cli.py'), '--version'],
                                cwd=self.root, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f'plc_cli.py {expected}')
        self.assertEqual(result.stderr, '')
        self.assertFalse(self.out.exists())

    def shorthand(self, value, marker, *suffix):
        cli = Path(__file__).resolve().parents[1] / 'plc_cli.py'
        return subprocess.run([sys.executable, '-X', 'utf8', str(cli), str(self.source),
                               str(value), marker, *suffix], cwd=self.root,
                              capture_output=True, encoding='utf-8', check=False)

    def test_trace_shorthand_creates_process_runs_under_selected_root(self):
        source = self.root / 'source' / '包mylar' / 'PLC.xml'
        source.parent.mkdir(parents=True)
        self.source.rename(source)
        self.source = source
        output_root = self.root / '实测 输出'
        output_root.mkdir()
        sentinel = output_root / 'keep.txt'
        sentinel.write_text('other work', encoding='utf-8')
        self.out = output_root / '包mylar_trace'
        first = self.shorthand(self.trace, '-t', '-output', output_root.name)
        self.assertEqual(first.returncode, 0, first.stderr)
        status = self.read('workflow_status.json')
        self.assertEqual(status['mode'], 'trace')
        self.assertEqual(Path(status['out']), self.out.resolve())
        self.assertTrue((self.out / '过程/trace_collection_pairs.csv').is_file())

        repeat = self.shorthand(self.trace, '-t', '-output', output_root.name)
        self.assertEqual(repeat.returncode, 0, repeat.stderr)
        second = self.read('workflow_status.json')
        self.assertTrue(second['preparation_reused'])
        self.assertFalse((output_root / '包mylar_trace_2').exists())
        self.assertEqual(self.read('workflow_status.json')['run_id'], status['run_id'])
        self.assertEqual(sentinel.read_text(encoding='utf-8'), 'other work')
        self.assertFalse((output_root / 'trace_collection_pairs.csv').exists())
        self.assertFalse((self.root / 'outputs').exists())

        self.cli('trace', '--resume')
        self.assertTrue(self.read('workflow_status.json')['preparation_reused'])
        self.assertEqual(self.read('workflow_status.json')['run_id'], status['run_id'])

        self.trace.write_text(self.trace.read_text(encoding='utf-8')
                              + '2,1700000000024000000,10\n', encoding='utf-8')
        new_capture = self.shorthand(self.trace, '-t', '-output', output_root.name)
        self.assertEqual(new_capture.returncode, 0, new_capture.stderr)
        second_root = output_root / '包mylar_trace_2'
        next_run = json.loads((second_root / '过程/workflow_status.json').read_bytes())
        self.assertNotEqual(next_run['run_id'], status['run_id'])
        repeated_capture = self.shorthand(self.trace, '-t', '-output', output_root.name)
        self.assertEqual(repeated_capture.returncode, 0, repeated_capture.stderr)
        self.assertEqual(json.loads((second_root / '过程/workflow_status.json').read_bytes())['run_id'],
                         next_run['run_id'])
        self.assertFalse((output_root / '包mylar_trace_3').exists())

        other_source = self.root / 'source' / '超声' / 'PLC.xml'
        other_source.parent.mkdir()
        other_source.write_bytes(self.source.read_bytes())
        self.source = other_source
        other = self.shorthand(self.trace, '-t', '-output', output_root.name)
        self.assertEqual(other.returncode, 0, other.stderr)
        self.assertTrue((output_root / '超声_trace' / '过程/trace_collection_pairs.csv').is_file())

    def test_shorthand_defaults_keep_trace_and_setup_separate(self):
        occupied = self.root / 'outputs' / '工序_trace'
        occupied.mkdir(parents=True)
        sentinel = occupied / 'keep.txt'
        sentinel.write_text('prior run', encoding='utf-8')
        trace = self.shorthand(self.trace, '-t')
        self.assertEqual(trace.returncode, 0, trace.stderr)
        self.assertTrue((occupied.with_name('工序_trace_2') / '过程/trace_collection_pairs.csv').is_file())
        self.assertEqual(sentinel.read_text(encoding='utf-8'), 'prior run')

        source = self.source.read_text(encoding='utf-8').replace(
            '<project>', '<project><fileHeader productName="InoProShop"/>'
            '<resource><task name="Capture"><pouInstance name="Demo"/></task></resource>', 1)
        self.source.write_text(source, encoding='utf-8')
        setup = self.shorthand('Cell.Phase[*]', '--trace-setup')
        self.assertEqual(setup.returncode, 0, setup.stderr)
        self.out = occupied.with_name('工序_trace_setup')
        self.assertEqual(self.read('workflow_status.json')['mode'], 'trace_setup')
        variables = (self.out / 'static_variables.txt').read_bytes()
        self.assertEqual(variables, b'Cell.Phase[4]\n')
        configuration = (self.out / 'PLC_trace_config.trace').read_bytes()

        custom_root = self.root / '配置 输出'
        custom_root.mkdir()
        reserved = custom_root / '工序_trace_setup'
        reserved.write_text('existing file', encoding='utf-8')
        custom = self.shorthand('Cell.Phase[*]', '--trace-setup', '-output', custom_root.name)
        self.assertEqual(custom.returncode, 0, custom.stderr)
        self.out = custom_root / '工序_trace_setup_2'
        self.assertEqual(Path(self.read('workflow_status.json')['out']), self.out.resolve())
        self.assertEqual((self.out / 'static_variables.txt').read_bytes(), variables)
        self.assertEqual((self.out / 'PLC_trace_config.trace').read_bytes(), configuration)
        self.assertEqual(reserved.read_text(encoding='utf-8'), 'existing file')
        self.assertFalse((custom_root / 'static_variables.txt').exists())

    def test_capture_multiple_patterns_in_shorthand_and_repeated_cli_options(self):
        self.source.write_text('<project><fileHeader productName="InoProShop"/>'
                               '<pou name="Run"><body><ST>Cell.Phase[4] := 10; Aux.Stage := 1;'
                               '</ST></body></pou><resource><task name="Clock"/></resource></project>', encoding='utf-8')
        cli = Path(__file__).resolve().parents[1] / 'plc_cli.py'
        patterns = ['Cell.Phase[*]', r're:Aux\.Stage', 'Cell.Phase[4]']
        selected_root = self.root / '采集 输出'
        shorthand = subprocess.run(
            [sys.executable, '-X', 'utf8', str(cli), str(self.source), *patterns,
             '--trace-setup', '-output', str(selected_root)], cwd=self.root,
            capture_output=True, encoding='utf-8', check=False)
        self.assertEqual(shorthand.returncode, 0, shorthand.stderr)
        expected = selected_root / '工序_trace_setup'
        status = json.loads((expected / '过程/workflow_status.json').read_bytes())
        self.assertEqual(status['patterns'], patterns)
        self.assertEqual(status['static_variables'], 2)
        self.assertEqual(Path(status['out']), expected)
        full = ['plc_cli.py', 'trace-setup', '--source', str(self.source), '--out', str(self.out)]
        for pattern in patterns:
            full += ['--pattern', pattern]
        with patch('sys.argv', full), redirect_stdout(io.StringIO()):
            main()
        self.assertEqual((expected / 'static_variables.txt').read_bytes(),
                         (self.out / 'static_variables.txt').read_bytes())
        self.assertEqual((expected / 'PLC_trace_config.trace').read_bytes(),
                         (self.out / 'PLC_trace_config.trace').read_bytes())
        invalid = subprocess.run([sys.executable, str(cli), str(self.source),
                                  str(self.trace), str(self.trace), '-t'], cwd=self.root,
                                 capture_output=True, check=False)
        self.assertEqual(invalid.returncode, 2)

    def test_trace_shorthand_requires_one_complete_output_suffix(self):
        for marker, value in (('-t', self.trace), ('--trace-setup', 'Cell.Phase[*]')):
            for suffix in (('-output',), ('-output', ''), ('-output', '--force'),
                           ('-output', 'first', '-output', 'second')):
                with self.subTest(marker=marker, suffix=suffix):
                    args = ['plc_cli.py', str(self.source), str(value), marker, *suffix]
                    with patch('sys.argv', args), redirect_stderr(io.StringIO()) as errors:
                        with self.assertRaises(SystemExit) as error:
                            main()
                    self.assertEqual(error.exception.code, 2)
                    self.assertIn('-output', errors.getvalue())
        self.assertFalse(self.out.exists())

    def test_capture_shorthand_uses_xml_and_allows_an_explicit_clock(self):
        self.source.write_text('<project><fileHeader productName="InoProShop"/>'
                               '<pou name="Run"><body><ST>Cell.Phase[4] := 3;</ST></body></pou>'
                               '<instances><configurations><configuration name="Device"><resource name="App">'
                               '<task name="Scan A" interval="PT0.003S"><pouInstance name="Run"/></task><task name="Scan B"/>'
                               '</resource></configuration></configurations></instances></project>', encoding='utf-8')
        root = '配置 输出'
        first = self.shorthand('Cell.Phase[*]', '--trace-setup', '--task-name', 'Scan A', '--every-n-cycles', '2',
                               '-output', root)
        self.assertEqual(first.returncode, 0, first.stderr)
        report = json.loads(first.stdout)
        self.assertEqual(report['nominal_sample_interval_ms'], 6)
        second = self.shorthand('Cell.Phase[*]', '--trace-setup', '-output', root)
        self.assertEqual(second.returncode, 0, second.stderr)
        auto = json.loads(second.stdout)
        self.assertEqual((auto['task_name'], auto['nominal_sample_interval_ms'], auto['buffer_entries']),
                         ('Scan A', 3, 668))
        obsolete = self.shorthand('Cell.Phase[*]', '--trace-setup', '--task-from-trace', 'unused.trace')
        self.assertEqual(obsolete.returncode, 2)
        invalid = self.shorthand(self.trace, '-t', '--task-name', 'Scan A')
        self.assertEqual(invalid.returncode, 2)

    def test_trace_rebuild_archives_and_only_resumes_current_results(self):
        self.cli('trace')
        self.assertEqual({p.name for p in self.out.iterdir()}, {'过程'})
        self.assertEqual(Path(self.read('workflow_status.json')['delivery_dir']), self.out)
        preview = Path(self.read('workflow_status.json')['workstation_xlsx']['out'])
        self.assertEqual(preview.parent, self.out / '过程')
        self.assertTrue(preview.is_file())
        batch_path, = (self.out / '过程/batches_desc').glob('*.input.json')
        result_path = self.result_path(batch_path)
        old = json.loads(batch_path.read_text(encoding='utf-8'))
        row, = old['rows']
        result = {'run_id': old['run_id'], 'batch_id': old['batch_id'],
                  'descs': {row['id']: {'ok': False, 'basis': row['basis'], 'reason': '证据不足'}}}
        old_result = json.dumps(result, ensure_ascii=False)
        result_path.write_text(old_result, encoding='utf-8')
        with self.assertRaisesRegex(SystemExit, '空目录'):
            self.cli('trace')
        self.assertEqual(self.read('trace_prepared.json')['run_id'], old['run_id'])
        self.cli('trace', '--force')
        status = self.read('workflow_status.json')
        archive = Path(status['previous_output'])
        self.assertEqual(archive.parent, self.out / '过程/历史运行')
        self.assertEqual((archive / result_path.relative_to(self.out)).read_text(encoding='utf-8'), old_result)
        self.assertFalse(result_path.exists())
        self.assertEqual(status['b_tier_pending_rows'], 1)
        new = json.loads(batch_path.read_text(encoding='utf-8'))
        self.assertNotEqual(old['run_id'], new['run_id'])
        self.assertNotEqual(row['basis'], new['rows'][0]['basis'])

        result_path.write_text(old_result, encoding='utf-8')
        self.cli('trace', '--resume')
        self.assertEqual(self.read('workflow_status.json')['invalid_b_tier_batches'], [result_path.name])
        result['run_id'] = new['run_id']
        result_path.write_text(json.dumps(result), encoding='utf-8')
        self.cli('trace', '--resume')
        self.assertEqual(self.read('workflow_status.json')['b_tier_invalid_rows'], 1)
        result['descs'][row['id']]['basis'] = new['rows'][0]['basis']
        result_path.write_text(json.dumps(result), encoding='utf-8')
        self.cli('trace', '--resume')
        status = self.read('workflow_status.json')
        self.assertTrue(status['preparation_reused'])
        self.assertEqual(status['run_id'], new['run_id'])
        self.assertEqual(status['b_tier_pending_rows'], 0)
        self.assertEqual(status['unresolved_rows'], 0)
        final = Path(status['workstation_xlsx']['out'])
        self.assertEqual(final.parent, self.out)
        self.assertEqual({p.name for p in self.out.iterdir()}, {'过程', final.name})
        self.assertTrue(final.is_file())
        self.assertFalse(preview.exists())
        with (self.out / '过程/action_desc_final.csv').open(encoding='utf-8-sig') as stream:
            record, = csv.DictReader(stream)
        self.assertIn('Ready', record['动作描述'])
        self.assertEqual(record['描述来源'], 'A档(源码逻辑)')

        with patch('plc_trace.cli.pipeline_fingerprint', return_value='changed-version'):
            with self.assertRaisesRegex(SystemExit, '无法续跑'):
                self.cli('trace', '--resume')

    def test_supplemental_wait_report_shares_trace_run_and_survives_resume(self):
        self.cli('trace')
        original = self.read('workflow_status.json')
        self.cli('wait-steps', '--trace', str(self.trace), '--step', 'Cell.Phase[4]=10')
        self.assertEqual(self.read('workflow_status.json'), original)
        summary = self.out / 'wait_steps.csv'
        evidence = self.out / '过程/等待核对'
        status = json.loads((evidence / 'workflow_status.json').read_bytes())
        self.assertEqual(Path(status['summary']), summary)
        self.assertEqual(Path(status['delivery_dir']), self.out)
        self.assertEqual(status['request']['parent_run_id'], original['run_id'])
        self.assertTrue((evidence / 'wait_observations.jsonl').is_file())
        self.assertEqual(list(self.root.glob('*wait*')), [])
        before = summary.read_bytes()
        self.cli('wait-steps', '--trace', str(self.trace), '--step', 'Cell.Phase[4]=10')
        self.assertEqual(summary.read_bytes(), before)
        self.cli('trace', '--resume')
        self.assertEqual(self.read('workflow_status.json')['run_id'], original['run_id'])
        self.assertEqual(summary.read_bytes(), before)
        reviewed = before + b'field notes\n'
        summary.write_bytes(reviewed)
        with self.assertRaisesRegex(ValueError, '已修改'):
            self.cli('wait-steps', '--step', 'Cell.Phase[4]=20')
        self.cli('wait-steps', '--step', 'Cell.Phase[4]=20', '--force')
        old, = (self.out / '过程/历史运行').iterdir()
        self.assertEqual((old / 'wait_steps.csv').read_bytes(), reviewed)
        self.assertFalse((evidence / 'wait_observations.jsonl').exists())
        self.assertEqual(self.read('workflow_status.json')['mode'], 'trace')
        self.assertEqual({p.name for p in self.out.iterdir()}, {'过程', 'wait_steps.csv'})

    def test_wait_attachment_rejects_wrong_source_and_protects_a_foreign_summary(self):
        self.cli('trace')
        original = self.read('workflow_status.json')
        source = self.source.read_bytes()
        self.source.write_bytes(source + b' ')
        with self.assertRaisesRegex(ValueError, '不一致'):
            self.cli('wait-steps', '--step', 'Cell.Phase[4]=10', '--force')
        self.source.write_bytes(source)
        summary = self.out / 'wait_steps.csv'
        summary.write_bytes(b'field work')
        with self.assertRaisesRegex(ValueError, '已有其他文件'):
            self.cli('wait-steps', '--step', 'Cell.Phase[4]=10')
        self.assertEqual(summary.read_bytes(), b'field work')
        self.assertFalse((self.out / '过程/等待核对').exists())
        self.assertEqual(self.read('workflow_status.json'), original)

    def test_repeated_rebuilds_keep_history_flat_and_reject_nested_targets(self):
        self.cli('trace')
        previous = {self.read('workflow_status.json')['run_id']}
        self.cli('trace', '--force')
        previous.add(self.read('workflow_status.json')['run_id'])
        self.cli('trace', '--force')
        history = self.out / '过程/历史运行'
        archived = list(history.iterdir())
        self.assertEqual(len(archived), 2)
        self.assertEqual({json.loads((p / '过程/workflow_status.json').read_bytes())['run_id']
                          for p in archived}, previous)
        self.assertFalse(any((p / '过程/历史运行').exists() for p in archived))
        for folder in ('过程', '交付'):
            with self.subTest(folder=folder), self.assertRaisesRegex(ValueError, '任务根目录'):
                self.cli('trace', '--out', str(self.out / folder), '--force')
        self.assertEqual({p.name for p in self.out.iterdir()}, {'过程'})

    def test_trace_preparation_preserves_full_source_evidence(self):
        self.cli('trace')
        manifest = self.read('workflow_manifest.json')
        self.assertEqual(manifest['mode'], 'trace')
        self.assertEqual(manifest['version'], __version__)
        self.assertEqual(manifest['atomic_projection']['version'], __version__)
        self.assertEqual(self.read('workflow_status.json')['version'], __version__)
        self.assertGreater(manifest['candidate_count'], 0)
        for name in ('sequence_candidates.csv', 'indexed_candidates.csv', 'indexed_events.csv',
                     'source_transition_edges.csv', 'source_transition_graph.json',
                     'source_stage_candidates_filtered.csv', 'plcopen_action_trace.csv',
                     'prediction_candidate_pairs.csv', 'prediction_collection_pairs.csv',
                     'RESULT_SCHEMA.md'):
            with self.subTest(name=name):
                self.assertTrue((self.out / '过程' / name).is_file())
        self.assertTrue(list((self.out / '过程/batches').glob('*.input.json')))
        self.assertTrue(list((self.out / '过程/batches_desc').glob('*.input.json')))

    def test_only_trace_and_capture_setup_are_public_commands(self):
        for mode in ('predict', 'evaluate', 'finish', 'coverage'):
            with self.subTest(mode=mode), patch('sys.argv', ['plc_cli.py', mode]):
                with redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as error:
                        main()
                self.assertEqual(error.exception.code, 2)
        self.assertFalse(self.out.exists())

    def test_rebuild_protects_inputs_and_refuses_a_concurrent_writer(self):
        self.out.mkdir()
        (self.out / 'workflow_manifest.json').write_text('{}', encoding='utf-8')
        nested_source = self.out / 'PLC.xml'
        nested_source.write_bytes(self.source.read_bytes())
        with self.assertRaisesRegex(ValueError, '输入分开'):
            create(nested_source, self.out, force=True)
        self.assertTrue(nested_source.is_file())
        self.assertEqual(list(self.root.glob('out.previous-*')), [])
        with lock_run_dir(self.out), self.assertRaisesRegex(SystemExit, '正在由其他工作流命令使用'):
            self.cli('trace', '--force')

    def test_output_lock_is_removed_after_error_and_process_contention(self):
        lock = self.root / '.out.plc.lock'
        lock.touch()  # An inactive lock left by an earlier release.
        script = ('from plc_trace.runtime.workflow import lock_run_dir\n'
                  'import sys\nwith lock_run_dir(sys.argv[1]): print("entered")')
        with self.assertRaisesRegex(ValueError, 'test failure'):
            with lock_run_dir(self.out):
                result = subprocess.run([sys.executable, '-c', script, str(self.out)],
                                        cwd=Path(__file__).resolve().parents[1], capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(b'entered', result.stdout)
                raise ValueError('test failure')
        self.assertFalse(lock.exists())
        with lock_run_dir(self.out):
            self.assertTrue(lock.exists())
        self.assertFalse(lock.exists())
