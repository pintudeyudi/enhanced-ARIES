import importlib.util
import json
import os
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).with_name('guest_resource_collector.py')
spec = importlib.util.spec_from_file_location('collector', SOURCE)
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


class CollectorTest(unittest.TestCase):
    def spec(self, directory, **changes):
        return dict(dict(directory=directory+'/run',collector_id='collector',sandbox_handle='sandbox',
                         run_id='run',task_id='task',occurrence_id='occ',purpose='task',
                         interval_ns=100000000,max_bytes=512*1024*1024,max_duration_ns=3_000_000_000), **changes)

    def command(self, spec, action):
        return subprocess.run([sys.executable, '-I', str(SOURCE), json.dumps(dict(spec, action=action))],
                              input=b'', capture_output=True, timeout=8)

    def test_unexpected_stdin_eof_is_failure_with_partial_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            spec = self.spec(directory)
            result = self.command(spec, 'run')
            self.assertEqual(result.returncode, 1)
            rows = [json.loads(row) for row in (Path(spec['directory'])/'samples.jsonl').read_text().splitlines()]
            self.assertEqual(rows[-1]['status'], 'failed')
            self.assertEqual(rows[-1]['stop_reason'], 'eof')
            self.assertIn('unexpected_stdin_eof', rows[-1]['error_codes'])
            self.assertTrue(rows[-2]['final_sample'])

    def test_detached_sampler_survives_closed_launcher_pipes_and_records_actual_exit(self):
        for outcome, expected in [('stop', 0), ('time_limit', 1), ('killed', -signal.SIGKILL)]:
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as directory:
                spec = self.spec(directory, max_duration_ns=500_000_000 if outcome == 'time_limit' else 3_000_000_000)
                self.assertEqual(self.command(spec, 'launch').returncode, 0)
                path = Path(spec['directory'])
                ready = json.loads((path/'ready.json').read_text())
                try:
                    # launch has exited and all its stdout/stderr/stdin pipes are closed.
                    time.sleep(.25 if outcome != 'time_limit' else .65)
                    if outcome == 'killed':
                        os.kill(ready['pid'], signal.SIGKILL)
                    wrong = self.command(dict(spec, collector_id='different'), 'stop')
                    self.assertNotEqual(wrong.returncode, 0)
                    self.assertFalse((path/'stop').exists())
                    result = self.command(spec, 'stop')
                    self.assertEqual(result.returncode, 0, result.stderr)
                    receipt = json.loads(result.stdout)
                    self.assertEqual(receipt['exit_code'], expected)
                    self.assertEqual(receipt['process_start_ticks'], ready['process_start_ticks'])
                    self.assertEqual(receipt['collector_id'], spec['collector_id'])
                    self.assertFalse(Path('/proc', str(ready['pid'])).exists())
                    rows = [json.loads(row) for row in (path/'samples.jsonl').read_text().splitlines()]
                    if outcome != 'killed':
                        self.assertTrue(rows[-2]['final_sample'])
                        self.assertEqual(rows[-1]['sample_count'], len(rows)-2)
                        self.assertEqual(rows[-1]['stop_reason'], 'stop_requested' if outcome == 'stop' else 'time_limit')
                        self.assertEqual(rows[-1]['status'], 'succeeded' if expected == 0 else 'failed')
                    self.assertGreaterEqual(len(rows), 3)
                finally:
                    if not (path/'exit.json').exists():
                        self.command(spec, 'stop')

    def test_reaper_bounds_a_sampler_stuck_before_readiness(self):
        with tempfile.TemporaryDirectory() as directory:
            spec = self.spec(directory, max_duration_ns=100_000_000)
            program = ("import importlib.util,json,sys,time; "
                       "s=importlib.util.spec_from_file_location('collector',sys.argv[1]); "
                       "c=importlib.util.module_from_spec(s); s.loader.exec_module(c); "
                       "c.run=lambda _:time.sleep(30); c.launch(json.loads(sys.argv[2]))")
            result = subprocess.run([sys.executable, '-I', '-c', program, str(SOURCE), json.dumps(spec)],
                                    input=b'', capture_output=True, timeout=8)
            self.assertNotEqual(result.returncode, 0)
            receipt = json.loads((Path(spec['directory'])/'exit.json').read_text())
            self.assertTrue(receipt['timed_out'])
            self.assertEqual(receipt['exit_code'], -signal.SIGKILL)
            self.assertFalse(Path('/proc', str(receipt['pid'])).exists())

    def test_readable_collector_cgroup_does_not_hide_sibling_workloads(self):
        sampler=c.Sampler.__new__(c.Sampler)
        sampler.owners=[{}];sampler.ticks=100;sampler.proc=Path('/proc');sampler.namespace='net'
        own=c.reading('cgroup_v2','collector_cgroup','collector')
        own['values']=[c.value('cpu_usage_ns',1)]
        with patch.object(c,'collect_cgroup',return_value=[own]), \
             patch.object(c,'proc_cpu',return_value={'source':'proc_stat'}) as cpu, \
             patch.object(c,'proc_memory',return_value={'source':'proc_meminfo'}) as memory, \
             patch.object(c,'proc_disk',return_value=[]),patch.object(c,'network',return_value=[]):
            rows=sampler.collect()
            self.assertEqual({r['source'] for r in rows},{'cgroup_v2','proc_stat','proc_meminfo'})
            cpu.assert_called_once();memory.assert_called_once()

    def test_proc_cpu_memory_and_block_io_units(self):
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory)
            (p/'stat').write_text('cpu 10 0 20 100 5 2 3 7 0 0\ncpu0 10 0 20 100\n')
            cpu = {v['name']:v['value'] for v in c.proc_cpu(p,100)['values']}
            self.assertEqual(cpu['cpu_usage_ns'],350000000)
            self.assertEqual(cpu['cpu_steal_ns'],70000000)
            (p/'meminfo').write_text('MemTotal: 1024 kB\nMemAvailable: 256 kB\n')
            mem = {v['name']:v['value'] for v in c.proc_memory(p)['values']}
            self.assertEqual(mem['memory_used_bytes'],768*1024)
            (p/'diskstats').write_text('8 0 sda 5 0 16 0 7 0 32 0 0 0 0\n')
            io = {v['name']:v['value'] for v in c.proc_disk(p)[0]['values']}
            self.assertEqual(io['block_io_rbytes'],8192)
            self.assertEqual(io['block_io_wbytes'],16384)
            (p/'stat').unlink()
            self.assertEqual(c.proc_cpu(p,100)['values'],[])
            self.assertEqual(c.proc_cpu(p,100)['status'],'unsupported')

    def test_real_sampler_sequence_and_final_sample(self):
        with tempfile.TemporaryDirectory() as directory:
            spec = dict(directory=directory+'/run',collector_id='collector',sandbox_handle='sandbox',
                        run_id='run',task_id='task',occurrence_id='occ',purpose='task',
                        interval_ns=100000000,max_bytes=512*1024*1024,max_duration_ns=10000000000)
            child=subprocess.Popen([sys.executable,'-I','-u',str(SOURCE),json.dumps(spec)],stdin=subprocess.PIPE)
            try:
                ready=Path(spec['directory'])/'ready.json'
                end=time.monotonic()+5
                while not ready.exists() and child.poll() is None and time.monotonic()<end:time.sleep(.01)
                self.assertTrue(ready.exists())
                time.sleep(.35)
                child.communicate(b'stop\n',timeout=5)
                self.assertEqual(child.returncode,0)
                raw=(ready.parent/'samples.jsonl').read_bytes()
                rows=[json.loads(x) for x in raw.splitlines()]
                samples=rows[1:-1];terminal=rows[-1]
                self.assertGreaterEqual(len(samples),4)
                self.assertEqual([x['seq'] for x in samples],list(range(len(samples))))
                self.assertTrue(samples[-1]['final_sample'])
                self.assertEqual(terminal['sample_count'],len(samples))
                self.assertEqual(terminal['bytes_before_terminal'],len(b'\n'.join(raw.splitlines()[:-1]))+1)
                self.assertEqual(terminal['status'],'succeeded')
                for a,b in zip(samples,samples[1:]):
                    self.assertEqual(b['actual_interval_ns'],b['started_offset_ns']-a['started_offset_ns'])
            finally:
                if child.poll() is None:child.kill();child.wait()

    def test_budget_preserves_room_for_failure_receipt(self):
        with tempfile.TemporaryDirectory() as d:
            j=c.Journal(Path(d)/'data',4096,{})
            try:
                with self.assertRaises(c.BudgetExceeded):j.write({'payload':'x'*4096})
                j.write({'kind':'terminal','status':'failed'},terminal=True)
            finally:j.file.close()
            self.assertEqual(json.loads((Path(d)/'data').read_text())['status'],'failed')

if __name__=='__main__':unittest.main()
