#!/usr/bin/env python3
"""Four-stage M-prime supplement; reuse proven queue helpers without old-file edits."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.run_final_suite import now, save, successful, child_command, run_child, identity as archived_identity


def plans(mode, smoke=False):
    phases = [
        ('01_p4_scale', ['--experiment','main','--dataset','p4','--sizes','9','50','100','500','1000','--sample-size','0']),
        ('02_p3_scale', ['--experiment','main','--dataset','p3','--profile','primary','--sizes','12','50','100','500','1000','--sample-size','0']),
        ('03_p4_selection', ['--experiment','selection','--dataset','p4','--sizes','1000','--sample-size','0']),
        ('04_p3_selection', ['--experiment','selection','--dataset','p3','--profile','primary','--sizes','1000','--sample-size','0']),
    ]
    result=[]
    for name,args in phases:
        if smoke:
            args[args.index('--sample-size')+1]='1'
        result.append({'name':name,'module':'experiments.transition_guard_mprime.run','args':[*args,'--mode',mode]})
    return result


def identity(mode, smoke):
    config=archived_identity(mode,smoke)
    files=[Path(__file__).resolve(), *sorted((ROOT/'experiments/transition_guard_mprime').glob('*.py'))]
    config.update(version='transition-guard-mprime-suite-v1', phases=plans(mode,smoke),
        mprime_implementation_sha256=hashlib.sha256(b''.join(str(p.relative_to(ROOT)).encode()+p.read_bytes() for p in files)).hexdigest())
    return config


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
        phase_count = len(config['phases'])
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
                    print(f'[suite] [{i}/{phase_count}] skip {phase["name"]}: already complete', flush=True)
                    continue
                # Recover completion if parent stopped after child wrote summary.
                latest = directory / phase['attempts'][-1]['result_dir'] if phase['attempts'] else None
                if latest and successful(latest, mode):
                    phase['status'] = 'validated' if mode == 'validate' else 'complete'
                    save(directory, state)
                    print(f'[suite] [{i}/{phase_count}] recovered completed {phase["name"]}', flush=True)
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
                    print(f'[suite] [{i}/{phase_count}] {phase["name"]}: attempt {serial}, resume={bool(resume)}', flush=True)
                    # Keep the lock in an orphaned child too if the suite parent
                    # is forcibly killed; a second launch must not duplicate API work.
                    code = (run_child(command, log, lock.fileno()) if runner is run_child else runner(command, log))
                    attempt.update(returncode=code, finished_utc=now())
                    if code == 0 and successful(result, mode):
                        phase['status'] = attempt['status'] = 'validated' if mode == 'validate' else 'complete'
                        save(directory, state)
                        print(f'[suite] [{i}/{phase_count}] complete {phase["name"]}', flush=True)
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
            print(f'[suite] ALL PHASES {state["status"].upper()}. Index: {directory / "results_index.md"}', flush=True)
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
    p.add_argument('--smoke', action='store_true', help='Mock only: one case per setting')
    p.add_argument('--status', action='store_true', help='Read progress only; never launch experiments')
    a = p.parse_args()
    directory = (a.output_dir or ROOT / 'results/transition_guard_mprime_suite' / ('main_' + a.mode)).resolve()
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
