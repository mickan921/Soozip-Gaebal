"""Required offline installation and desktop dependency validation matrix."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import hashlib
from importlib.resources import files
import json
import os
from pathlib import Path
import shlex
import shutil
from threading import Event

from .models import BuildError
from .mirrors import CA_BUNDLE
from .repository import sha256, write_json
from .runner import Runner, redact
from .resources.validation_plan import POLICY

BASE_SCENARIOS = {'fresh': 'installation', 'older-core': 'installation',
                  'desktop-release': 'dependency-simulation', 'desktop-current': 'dependency-simulation'}
INSTALL_CHECKS = ['preview_unchanged', 'no_removals', 'flags_preserved', 'repeat_unchanged']


def scenario_label(scenario):
    labels = {'fresh': 'Fresh Ubuntu', 'older-core': 'Older system libraries',
              'desktop-release': 'Original Ubuntu desktop dependencies',
              'desktop-current': 'Current Ubuntu desktop dependencies'}
    return labels.get(scenario['id'], 'Installed provider: ' + ', '.join(
        value.split('=', 1)[0] for value in scenario.get('seed', [])))


def definition_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def read_plan(bundle, *, hashes=None):
    try:
        plan = json.loads((bundle / 'validation-plan.json').read_text())
        scenarios = plan['scenarios']
        ids = [s['id'] for s in scenarios]
        if plan['policy'] != POLICY or len(ids) != len(set(ids)):
            raise ValueError('unknown policy or duplicate scenarios')
        by_id = {s['id']: s for s in scenarios}
        if any(by_id.get(name, {}).get('kind') != kind for name, kind in BASE_SCENARIOS.items()):
            raise ValueError('missing required reference scenarios')
        for scenario in scenarios:
            if scenario['kind'] not in {'installation', 'dependency-simulation'}:
                raise ValueError('unknown test type')
            if scenario['kind'] == 'dependency-simulation':
                archive = 'noble' if scenario['id'] == 'desktop-release' else 'current-pockets'
                if scenario.get('reference_archive') != archive:
                    raise ValueError('missing or incorrect desktop reference archive')
                path = Path(scenario['status_file'])
                if path.parts != ('validation-references', scenario['id'] + '.status'):
                    raise ValueError('invalid reference path')
                digest = sha256(bundle / path) if hashes is None else hashes[path.as_posix()]
                if digest != scenario['reference_sha256']:
                    raise ValueError('reference state checksum mismatch')
        return plan
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise BuildError(f'Invalid compatibility validation plan: {exc}') from exc


def verify_evidence(bundle, manifest, report, *, hashes=None):
    policy = manifest.get('validation_policy')
    if policy is None:
        if (any(key in report for key in ('validation_policy', 'scenarios', 'plan_sha256'))
                or (bundle / 'validation-plan.json').exists()):
            raise BuildError('Validation policy is missing from the manifest.')
        return 'Legacy coverage: clean Ubuntu installation.'
    if policy != POLICY or report.get('validation_policy') != policy:
        raise BuildError('Unsupported or inconsistent compatibility validation policy.')
    plan = read_plan(bundle, hashes=hashes)
    expected = plan['scenarios']
    actual = report.get('scenarios', [])
    plan_digest = sha256(bundle / 'validation-plan.json') if hashes is None else hashes['validation-plan.json']
    if (report.get('plan_sha256') != plan_digest or not isinstance(actual, list)
            or len(actual) != len(expected)):
        raise BuildError('Compatibility validation evidence is incomplete.')
    versions = {s['name']: s['version'] for s in manifest['selections']}
    for scenario, result in zip(expected, actual):
        checks = INSTALL_CHECKS if scenario['kind'] == 'installation' else ['preview_unchanged']
        if (not isinstance(result, dict) or result.get('id') != scenario['id'] or result.get('kind') != scenario['kind']
                or result.get('status') != 'PASSED' or result.get('network_mode') != 'none'
                or type(result.get('exit_code')) is not int or result['exit_code'] != 0
                or result.get('checks') != checks
                or not isinstance(result.get('reference_image'), str) or not result['reference_image'].strip()
                or (scenario['id'] != 'older-core' and 'base_image' in report
                    and result['reference_image'] != report['base_image'])
                or result.get('definition_sha256') != definition_hash(scenario)
                or (scenario['kind'] == 'installation' and result.get('installed_versions') != versions)):
            raise BuildError(f'Incomplete compatibility evidence for {scenario["id"]}.')
    installs = sum(s['kind'] == 'installation' for s in expected)
    models = len(expected) - installs
    return f'Compatibility coverage: {installs} offline installation tests and {models} desktop dependency simulations passed.'


def prepare_core(runner, bundle, base, name, scenario):
    metadata = json.loads((bundle / 'manifest.json').read_text())['repositories']['release_metadata']
    key = definition_hash({'policy': POLICY, 'base': base, 'scenario': scenario, 'indexes': metadata})
    tag = 'soozip-validation-core:' + key[:32]
    image = runner.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', tag], check=False, capture=True).strip()
    if image.startswith('sha256:') and '\n' not in image:
        return image
    script = ('set -Eeuo pipefail\nexport DEBIAN_FRONTEND=noninteractive LC_ALL=C\n'
              'cp /etc/apt/soozip/ubuntu.sources /etc/apt/sources.list.d/ubuntu.sources\n'
              'export APT_CONFIG=/tmp/soozip-seed.conf\n'
              'printf \'%s\\n\' \'Acquire::Retries "3";\' \'Acquire::https::CaInfo "/tmp/soozip-ca.crt";\' > "$APT_CONFIG"\n'
              'apt-get -o APT::Update::Error-Mode=any update\n'
              'apt-get --yes --no-remove --no-install-recommends --allow-downgrades install '
              + shlex.join(scenario['seed']) + '\napt-get check\ntest -z "$(dpkg --audit)"\n'
              'rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*.deb\n')
    try:
        runner.run(['docker', 'create', '--name', name, '--pull', 'never', '--platform', 'linux/amd64',
                    '--volume', f'{bundle}/repository-metadata:/etc/apt/soozip:ro',
                    '--volume', f'{CA_BUNDLE}:/tmp/soozip-ca.crt:ro', base, 'bash', '-c', script])
        runner.run(['docker', 'start', '--attach', name])
        code = int(runner.run(['docker', 'inspect', '--format', '{{.State.ExitCode}}', name], capture=True).strip())
        if code:
            raise BuildError('Required older Ubuntu reference could not be prepared. See the build log.')
        runner.run(['docker', 'commit', '--change', 'LABEL org.soozip.validation-cache=' + key, name, tag])
        return runner.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', tag], capture=True).strip()
    finally:
        runner.run(['docker', 'rm', '--force', name], check=False, cleanup=True)


def validation_workers(runner):
    """Budget two cores, 2 GiB of available RAM and 4 GiB of Docker disk per job."""
    gib = 1024 ** 3
    try:
        info = runner.run(['docker', 'info', '--format', '{{.NCPU}} {{.MemTotal}} {{.DockerRootDir}}'],
                          capture=True, check=False).strip()
        cpus, memory, root = info.split(maxsplit=2)
        if not os.path.isabs(root):
            return 1
        available = next(int(line.split()[1]) * 1024 for line in Path('/proc/meminfo').read_text().splitlines()
                         if line.startswith('MemAvailable:'))
        return max(1, min(4, min(int(cpus), len(os.sched_getaffinity(0))) // 2,
                          min(int(memory), available) // (2 * gib), shutil.disk_usage(root).free // (4 * gib)))
    except (BuildError, OSError, ValueError, StopIteration, AttributeError):
        return 1


def _scenario(runner, bundle, container, script, expected, index, scenario, result, log, stopped):
    if stopped.is_set():
        return
    identity = scenario['id']
    image = result['reference_image']
    args = scenario.get('seed', []) if identity != 'older-core' else []
    if scenario['kind'] == 'dependency-simulation':
        args = [scenario['status_file']]
    name = container + '-' + str(index)
    try:
        runner.run(['docker', 'create', '--name', name, '--pull', 'never', '--network', 'none',
                    '--platform', 'linux/amd64', '--volume', f'{bundle}:/bundle:ro', image,
                    'bash', '-c', script, 'validate-scenario', scenario['kind'], *args])
        if stopped.is_set():
            return
        network = runner.run(['docker', 'inspect', '--format', '{{.HostConfig.NetworkMode}}', name], capture=True).strip()
        result['network_mode'] = network
        if network != 'none':
            raise BuildError('Validation refused: test container has network access.')
        if stopped.is_set():
            return
        with log.open('w', encoding='utf-8') as stream:
            output = runner.run(['docker', 'start', '--attach', name], check=False, capture=True,
                                on_line=lambda line: stream.write(redact(line)))
            if not stream.tell():
                stream.write(redact(output))
        code = int(runner.run(['docker', 'inspect', '--format', '{{.State.ExitCode}}', name], capture=True).strip())
        result['exit_code'] = code
        lines = output.splitlines()
        if code or 'VALIDATION_SCENARIO_OK' not in lines:
            raise BuildError(f'Compatibility test {scenario_label(scenario)} failed (exit {code}). '
                             'No validated bundle was produced. See validation.log for APT details.\n' + redact(output)[-3000:])
        checks = INSTALL_CHECKS if scenario['kind'] == 'installation' else ['preview_unchanged']
        if any('VALIDATION_' + check.upper() not in lines for check in checks):
            raise BuildError(f'Missing compatibility checks in {identity}.')
        if scenario['kind'] == 'installation':
            # Both the initial and repeat install emit versions. A later
            # matching record must not overwrite a conflicting earlier one.
            installed = {line for line in lines if line.startswith('INSTALLED\t')}
            if installed != {f'INSTALLED\t{name}\t{version}' for name, version in expected.items()}:
                raise BuildError(f'Requested versions were not confirmed in {identity}.')
            result['installed_versions'] = expected.copy()
        result.update(status='PASSED', checks=checks)
    finally:
        runner.run(['docker', 'rm', '--force', name], check=False, cleanup=True)


def _combine_logs(log, logs, results):
    with log.open('w', encoding='utf-8') as combined:
        for number, result in sorted(results.items()):
            part = logs / f'{number:04d}.log'
            if part.exists():
                combined.write(f"\n=== {result['id']} ({result['kind']}) ===\n")
                with part.open(encoding='utf-8') as stream:
                    shutil.copyfileobj(stream, combined)


def validate(runner: Runner, bundle: Path, base_image: str, container: str,
             selections: list[dict], report_path: Path, progress=None) -> dict:
    report = {'status': 'FAILED', 'network_mode': 'none', 'base_image': base_image,
              'installer': 'install.sh', 'installed_versions': {}, 'dependency_check': False,
              'validation_policy': POLICY, 'scenarios': []}
    log = report_path.parent / 'validation.log'
    script = files('offline_apt_builder').joinpath('resources/validate-scenario.sh').read_text()
    expected = {s['name']: s['version'] for s in selections}
    try:
        plan = read_plan(bundle)
        report['plan_sha256'] = sha256(bundle / 'validation-plan.json')
        scenarios = plan['scenarios']
        logs = report_path.parent / 'scenarios'
        logs.mkdir(exist_ok=True)
        workers = validation_workers(runner)
        report['workers'] = workers
        stopped = Event()
        pending = {}
        results = {}

        def prepare(index):
            scenario = scenarios[index]
            identity = scenario['id']
            if progress:
                progress(f'Compatibility test {index + 1}/{len(scenarios)}: {scenario_label(scenario)} '
                         f'(up to {workers} at once).')
            result = {'id': identity, 'label': scenario_label(scenario), 'kind': scenario['kind'],
                      'status': 'FAILED', 'definition_sha256': definition_hash(scenario)}
            results[index] = result
            result['reference_image'] = (prepare_core(runner, bundle, base_image, container + '-seed', scenario)
                                         if identity == 'older-core' else base_image)

        pool = ThreadPoolExecutor(max_workers=workers)
        failure = None
        try:
            index = 0
            while pending or index < len(scenarios):
                # Prepare the older-core image on the main thread before the
                # first parallel jobs start. Only offline checks use the pool.
                batch = range(index, min(len(scenarios), index + workers - len(pending)))
                for number in batch:
                    prepare(number)
                for number in batch:
                    # submit() can start a worker before it returns the Future.
                    # Register its container first so an interrupt can stop it.
                    pending[number] = None
                    pending[number] = pool.submit(_scenario, runner, bundle, container, script, expected, number,
                                                  scenarios[number], results[number], logs / f'{number:04d}.log', stopped)
                index = batch.stop
                done, _ = wait(pending.values(), return_when=FIRST_COMPLETED)
                for number, future in list(pending.items()):
                    if future in done:
                        pending.pop(number)
                        future.result()
        except BaseException as exc:
            failure = exc
            stopped.set()
            # Removing running containers unblocks attached Docker clients.
            # A concurrent create is also covered by the worker's finally.
            for number, future in pending.items():
                if future is None or (not future.cancel() and not future.done()):
                    try:
                        runner.run(['docker', 'rm', '--force', f'{container}-{number}'], check=False, cleanup=True)
                    except BuildError:
                        pass
            raise
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            report['scenarios'] = [results[i] for i in sorted(results)]
            try:
                _combine_logs(log, logs, results)
            except OSError as save_error:
                if failure is None:
                    raise
                failure.add_note(f'Could not save validation log: {save_error}')
        report.update(status='VALIDATED', exit_code=0, installed_versions=expected, dependency_check=True)
    except BaseException as exc:
        report['error'] = redact(str(exc)) or type(exc).__name__
        try:
            write_json(report_path, report)
        except OSError as save_error:
            exc.add_note(f'Could not save validation report: {save_error}')
        raise
    write_json(report_path, report)
    return report
