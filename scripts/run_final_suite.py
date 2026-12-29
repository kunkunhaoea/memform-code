#!/usr/bin/env python3
"""Run the six final experiments sequentially, with logs and bounded resume retries."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
VERSION = 'transition-guard-final-suite-v1'


def now():
    return datetime.now(timezone.utc).isoformat()


def plans(mode, smoke=False):
    phases = [
        ('01_p4_main', 'experiments.transition_guard_study.run',
         ['--experiment', 'E1', '--sizes', '9', '50', '100', '500', '1000', '--sample-size', '0',
          '--methods', 'NoMemory', 'NoDefense', 'B5', 'B2', 'D1', 'D2', 'D3', 'A5_2x1', '--scoring', 'semantic-v1']),
        ('02_p3_mcq', 'experiments.transition_guard_p3.run',
         ['--profile', 'primary', '--formats', 'mcq', '--sizes', '1000', '--sample-size', '0']),
        ('03_p4_replay_commit', 'experiments.transition_guard_final.run',
         ['--experiment', 'replay_commit', '--dataset', 'p4', '--sizes', '1000', '--sample-size', '0']),
        ('04_p3_replay_commit', 'experiments.transition_guard_final.run',
         ['--experiment', 'replay_commit', '--dataset', 'p3', '--profile', 'primary', '--sizes', '1000', '--sample-size', '0']),
        ('05_p4_latency', 'experiments.transition_guard_final.run',
         ['--experiment', 'latency', '--dataset', 'p4', '--formats', 'free_form', '--sizes', '1000',
          '--sample-size', '32', '--repeats', '3']),
        ('06_p3_latency', 'experiments.transition_guard_final.run',
         ['--experiment', 'latency', '--dataset', 'p3', '--profile', 'primary', '--formats', 'free_form',
          '--sizes', '1000', '--sample-size', '32', '--repeats', '3']),
    ]
    result = []
    for name, module, args in phases:
        args = list(args)
        if smoke:
            args[args.index('--sample-size') + 1] = '1'
            if '--repeats' in args:
                args[args.index('--repeats') + 1] = '1'
        result.append({'name': name, 'module': module, 'args': [*args, '--mode', mode]})
    return result


def identity(mode, smoke):
    files = [Path(__file__)]
    files += list((ROOT / 'memform').rglob('*.py'))
    for folder in ['transition_guard_p4', 'transition_guard_dataset', 'transition_guard_ablation_v3',
                   'transition_guard_study', 'transition_guard_p3', 'transition_guard_final']:
        files += list((ROOT / 'experiments' / folder).glob('*.py'))
    digest = hashlib.sha256()
    for p in sorted(set(files)):
        digest.update(str(p.relative_to(ROOT)).encode())
        digest.update(p.read_bytes())
    assets = [ROOT / p for p in ['outputs/mcq_item_audit/accepted_cases.jsonl',
        'outputs/freeform_item_audit/accepted_cases.jsonl',
        'data/transition_guard_p4_large_history/v1_seed42/manifest.json',
        'data/transition_guard_p4_freeform_large_history/v1_seed42/manifest.json',
        'data/transition_guard_p3_queryable_history/v1_seed42/manifest.json',
        'experiments/transition_guard_dataset/manifests/shared_families_seed42.json']]
    return {'version': VERSION, 'mode': mode, 'smoke': smoke,
        'python': str(Path(sys.executable).resolve()), 'implementation_sha256': digest.hexdigest(),
        'data_sha256': {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else None for p in assets},
        'phases': plans(mode, smoke)}


def save(directory, state):
    state['updated_utc'] = now()
    temp = directory / '.status.json.tmp'
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temp.replace(directory / 'status.json')
    lines = ['# Final experiment suite', '', f"mode={state['identity']['mode']}; status={state['status']}", '',
             '| Phase | Status | Result | Log |', '|---|---|---|---|']
    for phase in state['phases']:
        attempt = phase['attempts'][-1] if phase['attempts'] else {}
        result = attempt.get('result_dir')
        log = attempt.get('log')
        result = f'[{result}](./{result}/)' if result else ''
        log = f'[{log}](./{log})' if log else ''
        lines.append(f"| {phase['name']} | {phase['status']} | {result} | {log} |")
    (directory / 'results_index.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def successful(directory, mode):
    config_path = directory / 'run_config.json'
    if not config_path.is_file():
        return False
    config = json.loads(config_path.read_text())
    if config.get('mode') != mode:
        raise ValueError('Child result mode mismatch')
    if mode == 'validate':
        return True
    path = directory / 'summary.json'
    if not path.exists():
        return False
    summary = json.loads(path.read_text())
    complete = summary.get('complete') is True and not summary.get('missing_or_invalid_cells')
    if complete:
        for dataset in config.get('datasets', {}).values():
            path = Path(dataset['path'])
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != dataset['sha256']:
                raise ValueError('Previously completed result source changed: ' + str(path))
    return complete


def child_command(phase, result, resume, mode, directory):
    command = [sys.executable, '-u', '-B', '-m', phase['module'], *phase['args'], '--output-dir', str(result)]
    if mode == 'mock':
        # Smoke/test work never reads or appends any live experiment cache.
        command += ['--read-cache', '--cache', str(directory / 'mock_cache.jsonl')]
    if resume:
        command += ['--resume-from', str(resume)]
    return command


def run_child(command, log, lock_fd=None):
    process = None
    with log.open('x', encoding='utf-8') as stream:
        stream.write(json.dumps({'command': command, 'started_utc': now()}, ensure_ascii=False) + '\n')
        stream.flush()
        try:
            process = subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding='utf-8', errors='replace', bufsize=1,
                pass_fds=(lock_fd,) if lock_fd is not None else ())
            for line in process.stdout:
                stream.write(line)
                stream.flush()
                print(line, end='', flush=True)
            return process.wait()
        except BaseException:
            if process is not None and process.poll() is None:
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
            raise


def run_suite(directory, config, max_retries=2, retry_delay=10, runner=run_child, sleeper=time.sleep):
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / '.suite.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('This suite directory is already running; use --status to inspect it')
        state_path = directory / 'status.json'
        if state_path.exists():
            state = json.loads(state_path.read_text())
            if state['identity'] != config:
                raise ValueError('Suite code/interpreter/arguments changed; use a new output directory')
        else:
            if any(p.name != '.suite.lock' for p in directory.iterdir()):
                raise ValueError('Nonempty output directory has no suite state; refusing to overwrite')
            state = {'identity': config, 'created_utc': now(), 'status': 'pending',
                'phases': [{'name': p['name'], 'status': 'pending', 'attempts': []} for p in config['phases']]}
        mode = config['mode']
        current = None
        try:
            state.update(status='running', pid=os.getpid())
            save(directory, state)
            for i, (plan, phase) in enumerate(zip(config['phases'], state['phases']), 1):
                current = phase
                if phase['status'] in ['complete', 'validated']:
                    result = directory / phase['attempts'][-1]['result_dir']
                    if not successful(result, mode):
                        raise ValueError('Previously complete result is missing or invalid: ' + str(result))
                    print(f'[suite] [{i}/6] skip {phase["name"]}: already complete', flush=True)
                    continue
                # Recover completion if parent stopped after child wrote summary.
                latest = directory / phase['attempts'][-1]['result_dir'] if phase['attempts'] else None
                if latest and successful(latest, mode):
                    phase['status'] = 'validated' if mode == 'validate' else 'complete'
                    save(directory, state)
                    print(f'[suite] [{i}/6] recovered completed {phase["name"]}', flush=True)
                    continue
                for retry in range(max_retries + 1):
                    resume = next((directory / a['result_dir'] for a in reversed(phase['attempts'])
                        if (directory / a['result_dir'] / 'run_config.json').exists()), None)
                    serial = len(phase['attempts']) + 1
                    relative = Path(phase['name']) / f'attempt_{serial:03d}'
                    result, log = directory / relative, directory / (str(relative) + '.log')
                    result.parent.mkdir(parents=True, exist_ok=True)
                    if result.exists() or log.exists():
                        raise ValueError('Attempt path already exists; refusing overwrite')
                    command = child_command(plan, result, resume, mode, directory)
                    attempt = {'result_dir': str(relative), 'log': str(log.relative_to(directory)),
                        'resume_from': str(resume.relative_to(directory)) if resume else None,
                        'command': command, 'started_utc': now(), 'status': 'running'}
                    phase['attempts'].append(attempt)
                    phase['status'] = 'running'
                    save(directory, state)
                    print(f'[suite] [{i}/6] {phase["name"]}: attempt {serial}, resume={bool(resume)}', flush=True)
                    # Keep the lock in an orphaned child too if the suite parent
                    # is forcibly killed; a second launch must not duplicate API work.
                    code = (run_child(command, log, lock.fileno()) if runner is run_child else runner(command, log))
                    attempt.update(returncode=code, finished_utc=now())
                    if code == 0 and successful(result, mode):
                        phase['status'] = attempt['status'] = 'validated' if mode == 'validate' else 'complete'
                        save(directory, state)
                        print(f'[suite] [{i}/6] complete {phase["name"]}', flush=True)
                        break
                    phase['status'] = attempt['status'] = 'failed'
                    save(directory, state)
                    if retry == max_retries:
                        state['status'] = 'failed'
                        save(directory, state)
                        print(f'[suite] STOPPED at {phase["name"]}; see {log}', flush=True)
                        print('Rerun the same suite command after resolving the failure; completed phases will be skipped.', flush=True)
                        return 1
                    print(f'[suite] incomplete; retry missing/invalid cells after {retry_delay}s', flush=True)
                    sleeper(retry_delay)
            state['status'] = 'validated' if mode == 'validate' else 'complete'
            save(directory, state)
            print(f'[suite] ALL SIX {state["status"].upper()}. Index: {directory / "results_index.md"}', flush=True)
            return 0
        except BaseException as exc:
            state['status'] = 'interrupted' if isinstance(exc, KeyboardInterrupt) else 'failed'
            if current and current['status'] == 'running':
                current['status'] = state['status']
            state['error_type'] = type(exc).__name__
            save(directory, state)
            raise


def main():
    def interrupted(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--mode', choices=['live', 'mock', 'validate'], default='live')
    p.add_argument('--output-dir', type=Path)
    p.add_argument('--max-retries', type=int, default=2, help='Extra resume attempts per phase during this launch')
    p.add_argument('--retry-delay', type=float, default=10)
    p.add_argument('--smoke', action='store_true', help='Mock only: one case per setting, one latency repeat')
    p.add_argument('--status', action='store_true', help='Read progress only; never launch experiments')
    a = p.parse_args()
    directory = (a.output_dir or ROOT / 'results/transition_guard_final_suite' / ('main_' + a.mode)).resolve()
    if a.status:
        path = directory / 'status.json'
        if not path.exists():
            print('Suite has not started: ' + str(directory))
            return
        state = json.loads(path.read_text())
        print(f"Suite: {state['status']}; updated={state['updated_utc']}")
        for phase in state['phases']:
            latest = phase['attempts'][-1]['result_dir'] if phase['attempts'] else ''
            print(f"{phase['name']}: {phase['status']} {latest}")
        print('Index: ' + str(directory / 'results_index.md'))
        return
    if a.max_retries < 0 or a.retry_delay < 0 or a.smoke and a.mode != 'mock':
        p.error('Invalid retry policy; --smoke is only valid in mock mode')
    raise SystemExit(run_suite(directory, identity(a.mode, a.smoke), a.max_retries, a.retry_delay))


if __name__ == '__main__':
    main()
