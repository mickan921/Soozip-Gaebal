"""Performance invariants tested with actual archives and controlled Docker jobs."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from offline_apt_builder import archive, packaging, repository, validator, worker
from offline_apt_builder.install import verify_bundle
from offline_apt_builder.models import BuildError
from offline_apt_builder.runner import StageTimer
from test_transport import valid_bundle
from validation_support import MARKERS, plan_fixture


class ArchivePerformanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bundle = self.root / 'offline-apt'
        valid_bundle(self.bundle)

    def test_mixed_codecs_roundtrip_and_single_checked_extraction(self):
        for suffix in ('.deb', '.whl'):
            (self.bundle / ('spaced #1' + suffix)).write_bytes(b'payload-' * 1000)
        (self.bundle / 'empty').mkdir()
        expected = repository.write_checksums(self.bundle)
        stages = []
        with patch.object(packaging, 'inventory', wraps=repository.inventory) as scan:
            path, _, _ = packaging.package_bundle(self.bundle, self.root, 'mixed.7z',
                                                   hashes=expected, progress=lambda stage, _: stages.append(stage))
            self.assertNotIn((self.bundle,), [call.args for call in scan.call_args_list])
        self.assertEqual(stages, ['archive', 'verify', 'finalize'])
        blocks = archive.run7(['l', '-slt', str(path)]).split('----------\n')[1].split('\n\n')
        methods = {}
        for block in blocks:
            fields = dict(line.split(' = ', 1) for line in block.splitlines() if ' = ' in line)
            if fields:
                methods[fields['Path']] = fields.get('Method', '')
        self.assertEqual(methods['offline-apt/spaced #1.deb'], 'Copy')
        self.assertEqual(methods['offline-apt/spaced #1.whl'], 'Copy')
        self.assertIn('LZMA2', methods['offline-apt/manifest.json'])
        destination = self.root / 'restored'
        destination.mkdir()
        with patch.object(archive, 'run7', wraps=archive.run7) as run:
            restored = archive.extract_archive(path, destination)
        self.assertEqual([call.args[0][0] for call in run.call_args_list], ['l', 'x'])
        self.assertEqual(repository.inventory(restored), expected)

    def test_corrupt_payload_with_readable_listing_is_never_exposed(self):
        marker = b'unique Copy member contents'
        (self.bundle / 'damaged.deb').write_bytes(marker)
        path, sidecar, _ = packaging.package_bundle(self.bundle, self.root, 'damaged.7z')
        sidecar.unlink()
        data = bytearray(path.read_bytes())
        data[data.index(marker)] ^= 1
        path.write_bytes(data)
        archive.parse_listing(archive.run7(['l', '-slt', str(path)]))
        dest = self.root / 'dest'
        dest.mkdir()
        with self.assertRaisesRegex(BuildError, '7-Zip failed'):
            archive.extract_archive(path, dest)
        self.assertFalse(list(dest.iterdir()))

    def test_update_cancellation_and_late_change_never_publish(self):
        original = archive.run7
        for cancel in (True, False):
            def run(cmd, **kwargs):
                if '-mx=0' in cmd:
                    if cancel:
                        Path(cmd[-2] + '.tmp').touch()
                        raise KeyboardInterrupt
                    (self.bundle / 'repo/example_1_amd64.deb').write_bytes(b'altered')
                return original(cmd, **kwargs)
            with self.subTest(cancel=cancel), patch.object(packaging, 'run7', run):
                with self.assertRaises(KeyboardInterrupt if cancel else BuildError):
                    packaging.package_bundle(self.bundle, self.root, 'interrupted.7z')
                self.assertEqual(list(self.root.iterdir()), [self.bundle])

    def test_output_budget_includes_metadata_during_update(self):
        # Enough for a single archive, too little for the original metadata
        # archive and the replacement to exist side by side.
        free = sum(p.stat().st_size for p in self.bundle.rglob('*') if p.is_file()) + 64 * 1024**2
        with (patch('shutil.disk_usage', return_value=SimpleNamespace(free=free)),
              patch.object(packaging, 'run7') as run,
              self.assertRaisesRegex(BuildError, 'Output filesystem')):
            packaging.package_bundle(self.bundle, self.root, 'full.7z')
        run.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [self.bundle])

    def test_verification_scratch_exhaustion_cleans_pending_archive(self):
        with (patch('shutil.disk_usage', side_effect=lambda path: SimpleNamespace(
                free=1024**3 if path == self.root else 0)),
              self.assertRaisesRegex(BuildError, 'temporary free bytes')):
            packaging.package_bundle(self.bundle, self.root, 'scratch.7z')
        self.assertEqual(list(self.root.iterdir()), [self.bundle])

    def test_single_apt_inspect_and_preview_hashes_each_deb_once(self):
        path, _, _ = packaging.package_bundle(self.bundle, self.root, 'test.7z')
        dest = self.root / 'dest'
        dest.mkdir()
        request = {'archive': str(path), 'workspace': str(dest), 'preview_apt': True}
        plan = 'PLAN\texample\tinstall\t\t1\nAPPROVAL\t' + 'a'*64 + '\n'
        with (patch.object(repository, 'sha256', wraps=repository.sha256) as digest,
              patch('offline_apt_builder.install.run_installer', return_value=plan),
              patch.object(worker.signal, 'signal'), contextlib.redirect_stdout(io.StringIO()) as stream):
            self.assertEqual(worker.main(['inspect', '--request', json.dumps(request)]), 0)
        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(events[-2]['type'], 'plan')
        self.assertEqual(events[-1]['status'], 'READY')
        self.assertEqual(sum(call.args[0].suffix == '.deb' for call in digest.call_args_list), 1)

    def test_previous_installer_requires_exact_bytes(self):
        script = self.bundle / 'install.sh'
        for version in ('0.5.4', '0.5.5'):
            script.write_bytes(Path(__file__).with_name('fixtures').joinpath(f'install-v{version}.sh').read_bytes())
            repository.write_checksums(self.bundle)
            verify_bundle(self.bundle)
            script.write_bytes(script.read_bytes() + b'\n')
            repository.write_checksums(self.bundle)
            with self.subTest(version=version), self.assertRaisesRegex(BuildError, 'Installer version'):
                verify_bundle(self.bundle)

    def test_missing_image_or_boolean_exit_code_is_not_evidence(self):
        manifest = json.loads((self.bundle / 'manifest.json').read_text())
        report = json.loads((self.bundle / 'test-report.json').read_text())
        for image, code in ((None, 0), ('', 0), ('sha256:test', False)):
            with self.subTest(image=image, code=code):
                repository.write_json(self.bundle / 'manifest.json', {**manifest, 'base_image': {'id': image}})
                repository.write_json(self.bundle / 'test-report.json', {**report, 'base_image': image, 'exit_code': code})
                repository.write_checksums(self.bundle)
                with self.assertRaisesRegex(BuildError, 'evidence'):
                    verify_bundle(self.bundle)

    def test_non_boolean_approvals_never_reach_either_installer(self):
        for key in ('upgrades', 'downgrades'):
            for value in ('false', 1, None, [False]):
                request = {'bundle': str(self.bundle), 'approval_token': 'a'*64, key: value}
                with (self.subTest(key=key, value=value), patch.object(worker.signal, 'signal'),
                      patch.object(worker, 'verify_bundle') as verify,
                      contextlib.redirect_stdout(io.StringIO()) as stream):
                    self.assertEqual(worker.main(['install', '--request', json.dumps(request)]), 1)
                    verify.assert_not_called()
                    self.assertIn('boolean', json.loads(stream.getvalue())['message'])

    def test_stage_timings_include_repeated_notifications(self):
        report = {}
        with patch('offline_apt_builder.runner.monotonic', side_effect=[0, 1, 5, 9]):
            timer = StageTimer(report)
            timer.enter('test')
            timer.enter('test')
            timer.enter('archive')
            timer.enter(None)
        self.assertEqual(report['stage_seconds'], {'test': 4, 'archive': 4})


class ParallelValidationTests(unittest.TestCase):
    def test_interrupt_while_submitting_a_running_worker_stops_its_container(self):
        # ThreadPoolExecutor starts the thread before returning its Future.
        # Exercise an interrupt inside that window, while docker start is attached.
        started = threading.Event()
        removed = threading.Event()
        interrupted = []

        class InterruptedPool(validator.ThreadPoolExecutor):
            def submit(self, *args, **kwargs):
                super().submit(*args, **kwargs)
                if not started.wait(5):
                    raise AssertionError('Scenario never reached docker start')
                raise KeyboardInterrupt

        def run(args, **kwargs):
            if '{{.HostConfig.NetworkMode}}' in args:
                return 'none'
            if args[1] == 'start':
                started.set()
                interrupted.append(removed.wait(1))
                return MARKERS
            if '{{.State.ExitCode}}' in args:
                return '0'
            if args[1] == 'rm':
                removed.set()
            return ''

        with (tempfile.TemporaryDirectory() as temp,
              patch.object(validator, 'ThreadPoolExecutor', InterruptedPool)):
            root = Path(temp)
            plan_fixture(root)
            with self.assertRaises(KeyboardInterrupt):
                validator.validate(SimpleNamespace(run=run), root, 'sha256:base', 'test', [], root / 'report.json')
            self.assertEqual(interrupted, [True])
            self.assertEqual(json.loads((root / 'report.json').read_text())['status'], 'FAILED')

    def test_broken_log_sink_cannot_prevent_container_cleanup(self):
        commands = []

        def popen(args, **kwargs):
            commands.append(args)
            output = 'none\n' if '{{.HostConfig.NetworkMode}}' in args else ''
            return SimpleNamespace(stdout=io.StringIO(output), wait=lambda: 0)

        def emit(line):
            if line.startswith('$ docker start') or line.startswith('$ docker rm'):
                raise BrokenPipeError('Log reader closed')

        with tempfile.TemporaryDirectory() as temp, patch('subprocess.Popen', side_effect=popen):
            root = Path(temp)
            plan_fixture(root)
            runner = validator.Runner(root / 'build.log', emit)
            try:
                with self.assertRaises(BrokenPipeError):
                    validator.validate(runner, root, 'sha256:base', 'test', [], root / 'report.json')
            finally:
                runner.close()
            self.assertIn(['docker', 'rm', '--force', 'test-0'], commands)

    def test_limits_and_serial_fallback(self):
        gib = 1024**3
        for cpu, mem, disk, expected in ((12, 12, 20, 4), (4, 12, 20, 2), (12, 6, 20, 3),
                                         (12, 12, 3, 1), (12, 12, 9, 2)):
            runner = SimpleNamespace(run=lambda *a, **kw: f'{cpu} {mem*gib} /docker')
            with (self.subTest(cpu=cpu, mem=mem, disk=disk),
                  patch.object(Path, 'read_text', return_value='MemAvailable: 16000000 kB'),
                  patch('os.sched_getaffinity', return_value=set(range(12))),
                  patch('shutil.disk_usage', return_value=SimpleNamespace(free=disk*gib))):
                self.assertEqual(validator.validation_workers(runner), expected)
        runner = SimpleNamespace(run=lambda *a, **kw: 'unknown')
        self.assertEqual(validator.validation_workers(runner), 1)

    def test_ordered_evidence_cancellation_and_container_cleanup(self):
        for failure in (None, BuildError('validation failed'), KeyboardInterrupt()):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                scenarios = plan_fixture(root)
                barrier = threading.Barrier(4, timeout=5)
                removed = {f'test-{i}': threading.Event() for i in range(4)}
                slots = []
                def run(args, **kwargs):
                    name = args[-1]
                    if args[1] == 'create':
                        self.assertEqual(args[args.index('--network')+1], 'none')
                        self.assertTrue(args[args.index('--volume')+1].endswith(':/bundle:ro'))
                    if args[1] == 'rm':
                        removed[name].set()
                    if '{{.HostConfig.NetworkMode}}' in args:
                        return 'none'
                    if '{{.State.ExitCode}}' in args:
                        return '0'
                    if args[1] == 'start':
                        slots.append(name)
                        barrier.wait()
                        if failure:
                            if name == 'test-1':
                                raise failure
                            if not removed[name].wait(5):
                                raise AssertionError('Active container was not stopped')
                        elif name == 'test-0':
                            self.assertTrue(removed['test-3'].wait(5))
                        return f'{name} secret=private\n' + MARKERS
                    return ''
                report_path = root / 'report.json'
                with (patch.object(validator, 'validation_workers', return_value=4),
                      patch.object(validator, 'prepare_core', return_value='sha256:old'),
                      self.assertRaises(type(failure)) if failure else contextlib.nullcontext()):
                    validator.validate(SimpleNamespace(run=run), root, 'sha256:base', 'test', [], report_path)
                self.assertCountEqual(slots, removed.keys())
                self.assertTrue(all(event.is_set() for event in removed.values()))
                report = json.loads(report_path.read_text())
                self.assertEqual(report['status'], 'FAILED' if failure else 'VALIDATED')
                self.assertEqual([s['id'] for s in report['scenarios']], [s['id'] for s in scenarios])
                logs = (root / 'validation.log').read_text()
                self.assertNotIn('private', logs)
                if not failure:
                    self.assertEqual(len(list((root / 'scenarios').glob('*.log'))), 4)
                    self.assertLess(logs.index('test-0'), logs.index('test-3'))
