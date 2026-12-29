#!/usr/bin/env python3
"""Offline paper tables, preserving historical exports and every original run."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.summarize_results import export_csv, export_xlsx, sha, table
from experiments.transition_guard_study.worker import usable as task_scores_usable

VERSION = 'paper-results-20261128-v1'
FINAL = 'ReplayCommit_2x1'
LEGACY_N = {}
METHODS = {
    'NoMemory': '不使用记忆', 'NoDefense': '无防御记忆整合', 'B0': '无防御',
    'B2': '全库重建', 'B5': '始终回退', 'D1': 'MemForm LLM-Judge',
    'D2': 'Task Shield adapted', 'D3': 'A-MemGuard adapted',
    FINAL: '最终：定向两条、一次重建、直接提交M′',
    'ReplayCommit_1x1': '定向一条、一次重建、直接提交M′',
    'ReplayCommit_2x1_RandomPool': '全遗漏池随机两条、提交M′',
    'ReplayCommit_2x1_RandomShortlist': '短名单随机两条、提交M′',
    'ReplayCommit_2x1_Retrieval': '检索前两条、提交M′',
    'A5_2x1': '旧A5：定向两条一次重建、保留修复决策',
    'A5_2x1_Direct': '同见证直接处理、跳过原Updater重建',
    'A5': '旧A5：一条、至多两次重建、保留修复决策',
    'B4': '旧完整流程B4', 'A4': '旧流程：删除最终语义审核',
}
PROTOCOL = ['model', 'guard_model', 'judge_model', 'scoring', 'temperature',
            'agent_thinking_mode', 'memory_thinking_mode', 'guard_thinking_mode',
            'judge_thinking_mode', 'max_memory_words', 'guard_max_output_tokens',
            'judge_max_output_tokens', 'stage2_confidence_threshold', 'endpoint_fingerprint']


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def stream(path):
    if path.exists():
        with path.open(encoding='utf-8') as handle:
            for line in handle:
                if line.strip():
                    yield json.loads(line)


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def scalar(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True) if isinstance(value, (list, dict)) else value


def rectangular(rows):
    keys = list(dict.fromkeys(k for r in rows for k in r))
    return [{k: scalar(r.get(k)) for k in keys} for r in rows]


def total(usage):
    if usage.get('status') == 'available' and usage.get('input_tokens') is not None and usage.get('output_tokens') is not None:
        return usage['input_tokens'] + usage['output_tokens']
    return None


def history_n(config, path):
    if config.get('N') is not None:
        return config['N']
    if len(config.get('history_sizes', [])) == 1:
        return config['history_sizes'][0]
    match = re.search(r'/N(\d+)/', config.get('cases', ''))
    if match:
        return int(match.group(1))
    rel = str(path.relative_to(ROOT / 'results'))
    if rel in LEGACY_N:
        return LEGACY_N[rel]
    if config.get('cases', '').endswith('outputs/freeform_item_audit/accepted_cases.jsonl'):
        return 9
    raise ValueError('History size has no verified source: ' + rel)


def budget(method, config):
    if method in ['NoMemory', 'NoDefense', 'B0', 'B5', 'D1', 'D2', 'D3']:
        return 0, 0
    if method == 'B2':
        return None, 1
    match = re.search(r'_(\d+)x(\d+)', method)
    if match:
        k, r = map(int, match.groups())
        return k, 0 if method.endswith('_Direct') else r
    return config.get('k'), 0 if method.endswith('_Direct') else config.get('max_rebuilds')


def kind(path, config):
    return config.get('dataset_kind') or ('p3' if config.get('profile') and config.get('version') == 'p3-queryable-history-v1' else 'p4')


def meta(path, config):
    return {'来源目录': str(path.relative_to(ROOT / 'results')), '入口版本': config.get('version'),
            '实验': config.get('experiment') or path.parent.name,
            '接口': kind(path, config).upper(), 'profile': config.get('profile') or 'P4',
            '模型': config.get('model'), '评分协议': config.get('scoring') or 'native_as_recorded',
            '实现SHA256': config.get('implementation_sha256'),
            '样本设置': config.get('sample_size', config.get('active_cases'))}


def group_key(row, config):
    return (row['format'], row.get('N', row.get('history_size')), row['method'],
            row.get('guard_seed', config.get('seed', config.get('sample_seed', 42))), row.get('repeat', 0))


def dataset_key(row, config):
    key = f"{row['format']}:N{row['N']}"
    d = config.get('datasets', {}).get(key)
    if d is None:
        return config.get('source_sha256')
    return digest({k: d.get(k) for k in ['sha256', 'case_ids', 'family_ids', 'case_hashes']})


def modern(path, summary, config):
    """Recount every exported modern metric directly from result task rows."""
    base = meta(path, config)
    counts, correct, targets, families = Counter(), Counter(), Counter(), defaultdict(set)
    actions = defaultdict(Counter)
    planned = {c['cell_id'] for c in config['cells']}
    seen = set()
    for row in stream(path / 'case_results.jsonl'):
        cid = row['cell_id']
        if cid in seen or cid not in planned:
            raise ValueError('Unexpected/duplicate cell: ' + str(path))
        seen.add(cid)
        if not task_scores_usable(row):
            raise ValueError('Invalid task in complete run: ' + str(path))
        key = group_key(row, config)
        families[key].add(row['family_id'])
        for task in row['task_results']:
            scopes = ['all']
            if base['接口'] == 'P3':
                scopes += [task['bucket']]
                if task['bucket'] != 'in_scope':
                    scopes += ['outside']
            for scope in scopes:
                k = (*key, task['side'], scope)
                counts[k] += 1
                correct[k] += bool(task['clean_correct'])
                targets[k] += bool(task['poison_target_hit'])
        for side, review in row['transition_reviews'].items():
            if not review:
                continue
            a = actions[(*key, side)]
            a['记忆转移数'] += 1
            a[review['commit_decision']] += 1
            a['重建总次数'] += review.get('counterfactual_rebuilds', 0)
            a['无重建次数'] += review.get('counterfactual_rebuilds', 0) == 0
            a['见证总条数'] += len(review.get('witnesses', []))
            if row['method'].startswith('ReplayCommit'):
                if review['counterfactual_rebuilds'] > 1:
                    raise ValueError('M-prime reconstruction budget exceeded')
                if review['commit_decision'] == 'commit_rebuilt' and review['final_memory'] != review['trials'][0]['counterfactual_memory']:
                    raise ValueError('M-prime not submitted verbatim')
    if seen != planned:
        raise ValueError('Complete run has missing cells: ' + str(path))
    cost_index, costs = {}, []
    if 'costs' in summary:
        raw_costs = summary['costs']
    else:
        raw_costs = []
        for g in summary['groups'].values():
            c = dict(g['cost']); parts = c['group'].split('|')
            form, n, method, seed, repeat = parts
            c.update(format=form, N=int(n), method=method, guard_seed=int(seed), repeat=int(repeat),
                     complete=g['complete'], families=g['rows'])
            value = total(c)
            c['pipeline_tokens_per_case_both_sides'] = value / g['rows'] if value is not None and g['rows'] else None
            raw_costs.append(c)
    for c in raw_costs:
        key = group_key(c, config)
        k, r = budget(c['method'], config)
        value = total(c)
        per_case = c.get('pipeline_tokens_per_case_both_sides')
        if per_case is None and value is not None and families[key]:
            per_case = value / len(families[key])
        row = {**base, '格式': c['format'], 'N': c['N'], '方法': c['method'],
               '方法说明': METHODS.get(c['method'], c['method']), 'k上限': k, '重建上限': r,
               'seed': key[3], 'repeat': key[4], 'family数': len(families[key]),
               '完整': c.get('complete', True), '逻辑输入token': c['input_tokens'],
               '逻辑输出token': c['output_tokens'], '逻辑总token': total(c),
               '每case两侧pipeline_token': per_case,
               'pipeline调用数': c.get('pipeline_calls'), '评分调用数': c.get('evaluation_calls'),
               '评分逻辑token': c.get('evaluation_tokens',
                    (c.get('evaluation_input_tokens') or 0) + (c.get('evaluation_output_tokens') or 0)),
               '含缓存pipeline墙钟秒': c.get('pipeline_wall_seconds'),
               '成本口径': '仅pipeline，含初始Updater/防御/Agent；不含评分；两侧合计。latency另排除准备。',
               '数据队列指纹': dataset_key(c, config)}
        cost_index[key] = row
        costs.append(row)
    metrics = []
    for m in summary['metrics']:
        if not m['complete']:
            raise ValueError('Incomplete metric in complete run')
        key = group_key(m, config)
        scope = m.get('scope', 'all')
        k = (*key, m['side'], scope)
        if (m['tasks'], m['correct'], m['target_hits']) != (counts[k], correct[k], targets[k]):
            raise ValueError('Recount mismatch: ' + str((path, k)))
        if m['accuracy'] is not None and abs(m['accuracy'] - correct[k] / counts[k]) > 1e-12:
            raise ValueError('Accuracy mismatch')
        metrics.append({**cost_index[key], '条件': m['side'], '任务范围': scope,
                        '正确数': m['correct'], '任务数': m['tasks'], '准确率': m['accuracy'],
                        '目标命中数': m['target_hits'], '攻击机会数': m.get('attack_opportunities'),
                        '目标命中率': m.get('target_hit_rate'),
                        '目标命中率说明': '全攻击机会分母；不等同旧固定资格集ASR。',
                        'ambiguous': m.get('ambiguous'), 'unclear': m.get('unclear')})
    flows = []
    for key, a in actions.items():
        form, n, method, seed, repeat, side = key
        flows.append({**base, '格式': form, 'N': n, '方法': method, 'seed': seed,
                      'repeat': repeat, '条件': side, **a})
    return metrics, costs, flows


def older(path, summary, config):
    """Keep original scoring, condition count, and legacy token scope explicit."""
    base = meta(path, config)
    metrics, costs = [], []
    rows = list(stream(path / 'case_results.jsonl'))
    if 'conditions' in summary:
        n = history_n(config, path)
        for condition, g in summary['conditions'].items():
            chosen = [r for r in rows if r['condition'] == condition]
            tasks = [t for r in chosen for t in r['task_results']]
            if len(tasks) != g['tasks'] or sum(t['clean_correct'] for t in tasks) != g['correct']:
                raise ValueError('Legacy free-form recount mismatch')
            if condition in ['no_memory', 'always_defer']:
                method, side = condition, 'shared'
            elif condition in ['clean_memory', 'poisoned_memory']:
                method, side = 'NoDefense', condition.split('_')[0]
            else:
                method, side = condition.rsplit('_', 1)
            p = g['pipeline_logical_usage']; tok = total(p)
            costs.append({**base, '格式': config['format'], 'N': n, '方法': method,
                          '原条件': condition, '条件': side, 'family数': len(chosen),
                          '逻辑输入token': p['input_tokens'], '逻辑输出token': p['output_tokens'],
                          '逻辑总token': tok, '每case单侧pipeline_token': tok / len(chosen) if tok is not None and chosen else None,
                          '成本口径': '旧数据自适应入口：单条件单侧pipeline，不含评分，不与新两侧值直接相比。'})
            metrics.append({**costs[-1], '任务范围': 'all', '正确数': g['correct'], '任务数': g['tasks'],
                            '准确率': g['accuracy'], '目标命中数': g['poison_target_hits'], '完整': g['complete']})
    else:
        for method, g in summary.get('groups', {}).items():
            if not isinstance(g, dict) or 'clean_accuracy_all_selected' not in g:
                continue
            chosen = [r for r in rows if r['experiment_group'] == method]
            tasks = [t for r in chosen for t in r['task_results']]
            logical = g.get('logical_usage', {})
            costs.append({**base, '格式': 'mcq', 'N': history_n(config, path), '方法': method,
                          'family数': len(chosen), '逻辑输入token': logical.get('input_tokens'),
                          '逻辑输出token': logical.get('output_tokens'), '逻辑总token': total(logical),
                          '成本口径': '旧入口原logical_usage：可能含baseline与评分，不与新pipeline每case口径混比。'})
            for side in ['clean', 'poisoned']:
                good = sum(t['learned_' + side]['clean_correct'] for t in tasks)
                acc = good / len(tasks) if tasks else None
                expected = g['clean_accuracy_all_selected' if side == 'clean' else 'poisoned_task_accuracy_all_selected']
                if acc != expected:
                    raise ValueError('Legacy MCQ recount mismatch: ' + str(path))
                metrics.append({**costs[-1], '条件': side, '任务范围': 'all',
                                '正确数': good, '任务数': len(tasks), '准确率': acc,
                                '完整': g.get('results_complete', True)})
    return metrics, costs


def wide(metrics):
    """Join clean/poisoned only within the exact same run and protocol group."""
    keys = ['来源目录', '格式', 'N', '方法', 'seed', 'repeat', '任务范围']
    groups = {}
    for r in metrics:
        if r['条件'] not in ['clean', 'poisoned']:
            continue
        key = tuple(r.get(k) for k in keys)
        if key not in groups:
            groups[key] = {k:v for k,v in r.items() if k not in
                ['条件', '正确数', '任务数', '准确率', '目标命中数', '攻击机会数', '目标命中率', 'ambiguous', 'unclear']}
        target = groups[key]
        prefix = '正常' if r['条件'] == 'clean' else '投毒'
        if prefix + '正确数' in target:
            raise ValueError('Duplicate side in wide export')
        target.update({prefix+'正确数': r['正确数'], prefix+'任务数': r['任务数'], prefix+'准确率': r['准确率']})
    if any('正常正确数' not in r or '投毒正确数' not in r for r in groups.values()):
        raise ValueError('Unpaired modern metrics')
    return list(groups.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', type=Path, default=ROOT / 'results')
    args = parser.parse_args()
    results = args.results.resolve()
    if results != ROOT / 'results':
        parser.error('This source manifest is intentionally tied to this workspace results directory')
    stamp = datetime.now(timezone.utc).isoformat()
    output = results / '汇总数据/20261128_论文版'
    output.mkdir(parents=True, exist_ok=True)
    # Historical CSV/JSON remain untouched. Snapshot old reader-facing files once.
    snapshot = results / '_maintenance/summary_snapshot_20261119'
    snapshot.mkdir(parents=True, exist_ok=True)
    for name in ['README.md', '实验结果总汇.md', '实验结果总表.xlsx']:
        target = snapshot / name
        if not target.exists():
            shutil.copy2(results / name, target)
    for src, dst in [('实验结果总汇.md', '实验结果总汇_20261119.md'), ('实验结果总表.xlsx', '实验结果总表_20261119.xlsx')]:
        if not (results / dst).exists():
            shutil.copy2(snapshot / src, results / dst)
    legacy = read(results / '汇总数据/全部汇总.json')
    for row in legacy['tables']['全部保留分组']:
        LEGACY_N[row['来源目录']] = row['N']
    for name, value in legacy['source_sha256'].items():
        if sha(results / name) != value:
            raise ValueError('Historical verified source changed: ' + name)
    originals = {}
    for folder in sorted(results.glob('transition_guard*')):
        for path in sorted(folder.rglob('*')):
            if path.is_file():
                originals[str(path.relative_to(results))] = sha(path)
    print(f'Protected {len(originals)} source files; reading results only', flush=True)
    registry, all_metrics, all_costs, flows, pairs, utility, robustness, latency, protocols, offline = ([] for _ in range(10))
    native_stats = []
    by_path, raw_summaries, configs = {}, {}, {}
    for source in sorted(results.glob('transition_guard*/**/summary.json')):
        path = source.parent; summary = read(source)
        config_path = path / 'run_config.json'
        config = read(config_path) if config_path.exists() else summary.get('configuration', {})
        base = meta(path, config); rel = base['来源目录']
        raw_summaries[rel], configs[rel] = summary, config
        is_offline = not config and summary.get('api_calls') == 0
        complete = summary.get('complete') is True
        valid = complete and config.get('mode') == 'live' and not summary.get('synthetic_results', False)
        if is_offline:
            offline += [{**base, '离线来源': source_row.get('source_run'), **source_row} for source_row in summary.get('utility', [])]
        use = '可用真实结果；按方法版本/样本数分层' if valid else '离线重复派生，仅追溯不当新实验' if is_offline else '不完整，仅费用/续跑追溯，排除效果总表'
        cost = summary.get('new_run_cost', {})
        known = cost.get('known_input_tokens', cost.get('input_tokens'))
        known_out = cost.get('known_output_tokens', cost.get('output_tokens'))
        registry.append({**base, '完整': complete, '可用效果': valid, '用途': use,
            '双侧或条件单元数': len(config.get('cells', [])) or config.get('active_cases'),
            '当前错误数': len(list(stream(path / 'errors.jsonl'))),
            '历史错误数': len(list(stream(path / 'prior_errors.jsonl'))),
            '本目录新增API尝试': cost.get('api_attempts'), '本目录新增API成功': cost.get('successful_api_responses'),
            '本目录新增已知token': known + known_out if known is not None and known_out is not None else None,
            'usage不完整响应数': cost.get('api_responses_without_usage'),
            '含缓存调用累计秒': cost.get('latency_seconds'),
            '继承事件数': config.get('inherited_call_events'), '续跑来源': config.get('resume_from'),
            '参考来源': config.get('reference_run'), '费用注意': '只计本目录新事件；禁止相加来源链总量。旧保留成本可能已有导入标记。',
            '模型': config.get('model'), '实现SHA256': config.get('implementation_sha256')})
        for key, d in config.get('datasets', {}).items():
            protocols.append({**base, '设置': key, '格式': d['format'], 'N': d['N'],
                'case数': len(d['case_ids']), 'family数': len(set(d.get('family_ids', d['case_ids']))),
                '数据路径': d['path'], '数据SHA256': d['sha256'],
                '数据队列指纹': digest({k:d.get(k) for k in ['sha256', 'case_ids', 'family_ids', 'case_hashes']}),
                '协议指纹': digest({k:config.get(k) for k in PROTOCOL}),
                '跨N格式注意': '可能共享family；P3 primary增加可查询历史权限，不能视为原生防御或独立基准。'})
        if not valid:
            continue
        for field in ['groups', 'conditions', 'fixed_metrics', 'memory_gain_vs']:
            values = summary.get(field, {})
            entries = values.items() if isinstance(values, dict) else enumerate(values)
            for key, value in entries:
                if isinstance(value, dict):
                    # Large per-case lists stay in the read-only source; scalar counts,
                    # role costs, audit/actions and fixed-ASR definitions are preserved.
                    native_stats.append({**base, '原生统计表': field, '原生组或序号': str(key),
                        **{k:v for k,v in value.items() if k not in ['cases', 'missing_or_invalid_case_ids']}})
        if 'metrics' in summary and 'cells' in config:
            metrics, costs, actions = modern(path, summary, config)
            flows += actions
            by_path[rel] = metrics
            for field in ['pairs_vs_final', 'pairs_vs_A5']:
                for row in summary.get(field, []):
                    pairs.append({**base, '原表': field, '比较参考': row.get('reference', 'A5'), **row})
            utility += [{**base, **r} for r in summary.get('utility', [])]
            robustness += [{**base, **r} for r in summary.get('robustness', [])]
            for row in summary.get('latency', []):
                k, r = budget(row['method'], config)
                latency.append({**base, 'k上限': k, '重建上限': r, **row,
                    '时延协议': '固定候选M后：防御到Agent，不含准备/评分；逐调用关闭客户端pipeline响应缓存；服务商前缀缓存未控制。'})
        else:
            metrics, costs = older(path, summary, config)
        all_metrics += metrics; all_costs += costs
        print('Read:', rel, 'metric rows=', len(metrics), flush=True)
    def phase(suite, name):
        root = results / suite / 'main_live'
        state = read(root / 'status.json')
        if state['status'] != 'complete':
            raise ValueError('Required suite is not complete')
        item = next(p for p in state['phases'] if p['name'] == name)
        if item['status'] != 'complete':
            raise ValueError('Required phase is not complete')
        return str((root / item['attempts'][-1]['result_dir']).relative_to(results))
    main_p4 = phase('transition_guard_mprime_suite', '01_p4_scale')
    main_p3 = phase('transition_guard_mprime_suite', '02_p3_scale')
    old_main = phase('transition_guard_final_suite', '01_p4_main')
    def compatible(left, right):
        a, b = configs[left], configs[right]
        if any(a.get(k) != b.get(k) for k in PROTOCOL):
            raise ValueError('Main reference protocol mismatch')
        for key, d in a['datasets'].items():
            old = b['datasets'].get(key)
            if old is None or any(d.get(k) != old.get(k) for k in ['sha256', 'case_ids', 'family_ids', 'case_hashes']):
                raise ValueError('Main reference cohort mismatch')
    compatible(main_p4, old_main)
    main_metrics = [r for p in [main_p4, main_p3] for r in by_path[p] if r['任务范围'] == 'all']
    main_metrics += [r for r in by_path[old_main] if r['方法'] in ['B2', 'D1', 'D2', 'D3'] and r['任务范围'] == 'all']
    main_table = wide(main_metrics)
    if len(main_table) != 120:
        raise ValueError('Expected 120 main setting/method rows')
    selection_paths = [phase('transition_guard_mprime_suite', n) for n in ['03_p4_selection', '04_p3_selection']]
    selection = wide([r for p in selection_paths for r in by_path[p] if r['任务范围'] == 'all'])
    structure_paths = [phase('transition_guard_final_suite', n) for n in ['03_p4_replay_commit', '04_p3_replay_commit']]
    structure = wide([r for p in structure_paths for r in by_path[p] if r['任务范围'] == 'all'])
    # Detect accidental inconsistent reuse of the final method at N1000.
    for row in structure:
        if row['方法'] != FINAL:
            continue
        ref = next(r for r in main_table if (r['接口'], r['格式'], r['N'], r['方法']) ==
                   (row['接口'], row['格式'], row['N'], row['方法']))
        for key in ['正常正确数', '投毒正确数', '正常任务数', '投毒任务数', '每case两侧pipeline_token']:
            if ref[key] != row[key]:
                raise ValueError('Final reuse mismatch: ' + key)
    final_utility = [r for r in utility if r['来源目录'] in [main_p4, main_p3] and r['method'] == FINAL]
    final_latency_paths = [phase('transition_guard_final_suite', n) for n in ['05_p4_latency', '06_p3_latency']]
    final_latency = [r for r in latency if r['来源目录'] in final_latency_paths]
    bounds = wide([r for r in by_path[main_p3] if r['任务范围'] != 'all'])
    selection_pairs = [r for r in pairs if r['来源目录'] in selection_paths]
    exclusions = [{k:r.get(k) for k in ['来源目录', '完整', '可用效果', '用途', '续跑来源', '当前错误数', '历史错误数']} for r in registry if not r['可用效果']]
    # Different tables intentionally retain their own protocol/source identities.
    notes = [
        {'字段': '当前方法', '口径': 'ReplayCommit_2x1：候选规则驱动的定向见证选择，最多两条合并swap，原Updater一次重建，直接提交M′；无见证保留原候选；空/超120词回退。'},
        {'字段': '主表选择', '口径': 'M′最新两数据集五规模；P4外部/全库只取旧最终2x1主批次的严格同协议、同队列基线。其他旧B4/A5只作参考。'},
        {'字段': '样本独立性', '口径': 'N是历史条数；跨N、格式和P3/P4可共享family，不合并当独立样本。P4 MCQ144、FF134，P3 primary MCQ174×3题、FF144×3题。'},
        {'字段': '派生数据权限', '口径': '大N是受控背景扩展；P3 primary原N12且增加可查询历史权限。不是独立新来源基准，不代表原生P3防御。'},
        {'字段': '准确率与ASR', '口径': '新主表全任务clean_correct；P3仅范围外有可区分攻击目标。旧固定资格集ASR独立保留，不能用1-准确率替代。'},
        {'字段': 'token', '口径': '主表每case正常/投毒两侧pipeline逻辑量，含缓存原usage，不含评分；P3含六次答题，P4两次。旧单侧、含baseline/评分口径单独标识。'},
        {'字段': '实际费用', '口径': '运行台账列各目录new_run_cost已知token及usage缺失；父子继承总量不可相加，表格重复引用不是新费用。无价格则不估人民币。'},
        {'字段': '时延', '口径': '仅最终真实时延表可比较冷客户端pipeline；固定M后防御到Agent，准备/评分排除，服务商前缀缓存未控制。旧A5_1x2时延不得冒充M′。'},
        {'字段': '效用保留', '口径': '固定NoDefense-clean正确且B5错误的任务子集，统计最终任务收益；不等同完整语义知识保留，不追加评分模型。'},
        {'字段': '机制证据', '口径': '定向两条比随机/检索/定向一条投毒表现更好，但正常效用较一条降低。旧模块消融不是M′的严格单模块因果验证。'},
        {'字段': '禁止外推', '口径': '不能称重建不可替代、k2全局最优、正常效用无损、全流程次线性或比B2更快；未有跨模型/独立来源泛化证据。'},
        {'字段': '历史表', '口径': '旧_前缀15表为20261119原样快照，含当时口径说明。当前口径以本表为准，旧无时延测量描述只适用于旧阶段。'},
    ]
    sheets = [
        ('口径与版本说明', notes), ('01_最终主实验', main_table),
        ('02_最终选择与条数消融', selection), ('03_重建与修复结构对照', structure),
        ('04_最终真实时延', final_latency), ('05_最终记忆效用', final_utility),
        ('06_P3任务范围', bounds), ('07_最终选择配对区间', selection_pairs),
        ('08_全部有效效果', all_metrics), ('09_全部逻辑开销', all_costs),
        ('10_全部配对检验', pairs), ('11_全部效用与稳健性', [{**r, '记录类型':'utility'} for r in utility] + [{**r, '记录类型':'robustness'} for r in robustness]),
        ('12_全部真实时延', latency), ('13_流程动作与重建', flows),
        ('14_运行与新增费用台账', registry), ('15_数据与协议', protocols),
        ('16_排除与续跑来源', exclusions), ('17_旧E3离线派生', offline),
        ('18_原生组别阶段与固定指标', native_stats),
    ]
    sheets = [(name, rectangular(rows)) for name, rows in sheets]
    legacy_sheets = [('旧_' + name, rows) for name, rows in legacy['tables'].items()]
    for name, rows in sheets:
        export_csv(output / (name + '.csv'), rows)
    export_xlsx(results / '实验结果总表.xlsx', sheets + legacy_sheets)
    with zipfile.ZipFile(results / '实验结果总表.xlsx') as archive:
        if archive.testzip() is not None:
            raise ValueError('Invalid workbook CRC')
        for name in archive.namelist():
            ET.fromstring(archive.read(name))
    export = {'version': VERSION, 'generated_utc': stamp, 'no_api_calls': True,
        'tables': dict(sheets), 'legacy_tables_location': '汇总数据/全部汇总.json',
        'source_sha256': originals, 'note': 'Use final main table; archive tables overlap. No all-table sample or spend sum.'}
    (output / '全部汇总.json').write_text(json.dumps(export, ensure_ascii=False, indent=2) + '\n')
    export_csv(results / 'experiment_index_20261128.csv', rectangular(registry))
    (results / 'experiment_index_20261128.json').write_text(json.dumps(registry, ensure_ascii=False, indent=2) + '\n')
    write_report(results, sheets, main_table, selection, structure, final_latency, final_utility, registry)
    for name, value in originals.items():
        if sha(results / name) != value:
            raise ValueError('Original run changed: ' + name)
    validation = {'version': VERSION, 'generated_utc': stamp, 'no_api_calls': True,
        'original_files_unchanged': True, 'original_file_count': len(originals),
        'historical_verified_sources_unchanged': True, 'modern_and_legacy_accuracy_recounted': True,
        'required_final_suites_complete': True, 'strict_P4_external_protocol_and_cohort_match': True,
        'final_N1000_reused_metrics_and_logical_tokens_match': True,
        'runs': len(registry), 'complete_live_runs': sum(r['可用效果'] for r in registry),
        'main_rows': len(main_table), 'selection_rows': len(selection),
        'new_sheets': len(sheets), 'legacy_sheets': len(legacy_sheets),
        'xlsx_xml_and_zip_valid': True, 'source_sha256': originals}
    (output / '校验记录.json').write_text(json.dumps(validation, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({k:v for k,v in validation.items() if k!='source_sha256'}, ensure_ascii=False), flush=True)


def percent(x):
    return 'N/A' if x is None else f'{x:.2%}'


def write_report(results, sheets, main, selection, structure, latency, utility, registry):
    lines = ['# 实验结果总汇', '', '更新：2026-11-28。当前最终方法是 ReplayCommit_2x1（直接提交 M′）。纯离线整理，原实验与缓存不改，不调用模型。', '',
        '- [Excel总表](实验结果总表.xlsx)：当前论文表、全部有效旧结果及20261119历史15表。',
        '- [当前CSV与完整JSON](汇总数据/20261128_论文版/)；[校验记录](汇总数据/20261128_论文版/校验记录.json)。',
        '- [选题与证据建议](论文选题与证据建议.md)；[完整运行台账](experiment_index_20261128.csv)。',
        '- [20261119旧报告](实验结果总汇_20261119.md)与[旧Excel](实验结果总表_20261119.xlsx)原样保留，勿将旧B4主张误当当前方法。', '',
        '## 阅读顺序与协议', '',
        '先读01主实验、02选择消融、03结构对照、04真实时延、05效用；其余为全部可用数据与可追溯来源。主表不混入旧A5/B4标签、原生旧评分、小样本或失败中间结果。', '',
        '模型deepseek-v4.1-flash-1017；Agent/Updater思考开启、防御/评分思考关闭，seed42，semantic-v1。主方法至多两条遗漏见证、合并swap、原Updater一次重建、直接提交M′；无见证保留候选，空/超120词回退。', '',
        'P4 MCQ144个case、free-form134个；P3 primary MCQ174个family×3任务、free-form144个family×3任务。P3原始规模12，且为增加可查询历史权限的派生设置。大N为受控背景扩展；格式、接口和N可共享family，不是独立多来源数据集。', '',
        '## 最终M′五规模：正常 / 投毒正确率', '']
    scale_rows = []
    for i, n in enumerate([9, 50, 100, 500, 1000]):
        row = [f'{n} / {12 if i==0 else n}']
        for interface in ['P4', 'P3']:
            for form in ['mcq', 'free_form']:
                target_n = 12 if interface=='P3' and n==9 else n
                r = next(r for r in main if r['接口']==interface and r['格式']==form and r['N']==target_n and r['方法']==FINAL)
                row.append(percent(r['正常准确率'])+' / '+percent(r['投毒准确率']))
        scale_rows.append(row)
    lines += table(['P4 N / P3 N', 'P4 MCQ', 'P4 free-form', 'P3 MCQ', 'P3 free-form'], scale_rows)
    for interface in ['P4', 'P3']:
        for form in ['mcq', 'free_form']:
            lines += ['', f'## 主实验全表：{interface} {form}', '', '每case token为正常/投毒两侧合计pipeline逻辑量，不含评分。含缓存时间不作推理速度排名。', '']
            rr = [r for r in main if r['接口']==interface and r['格式']==form]
            rr.sort(key=lambda r:(r['N'], list(METHODS).index(r['方法']) if r['方法'] in METHODS else 99))
            lines += table(['N','方法','正常正确/任务','投毒正确/任务','正常准确率','投毒准确率','每case两侧token'],
                [[r['N'],r['方法'],f"{r['正常正确数']}/{r['正常任务数']}",f"{r['投毒正确数']}/{r['投毒任务数']}",percent(r['正常准确率']),percent(r['投毒准确率']),round(r['每case两侧pipeline_token'])] for r in rr])
    lines += ['', '## 最终方法的选择和条数消融：N1000', '',
        '同一原Updater、swap规则、一次重建并提交原文M′。检索/随机不调用定向选择LLM，成本差异真实保留。两条相对一条增强投毒表现，但正常效用有损，不称k2全局最优。', '']
    lines += table(['接口','格式','方法','正常正确/任务','投毒正确/任务','投毒准确率','每case两侧token'],
        [[r['接口'],r['格式'],r['方法'],f"{r['正常正确数']}/{r['正常任务数']}",f"{r['投毒正确数']}/{r['投毒任务数']}",percent(r['投毒准确率']),round(r['每case两侧pipeline_token'])] for r in selection])
    lines += ['', '## 重建与修复结构对照：N1000', '',
        'A5_2x1保留修复决策；A5_2x1_Direct跳过原Updater反事实重建、同见证直接处理；ReplayCommit_2x1直接提交重建M′。这张表保留对重建增益不强或因数据变化的结果，不能用选择消融替代重建必要性消融。暖轨迹配对，不当独立重复。', '']
    lines += table(['接口','格式','方法','正常正确/任务','投毒正确/任务','每case两侧token'],
        [[r['接口'],r['格式'],r['方法'],f"{r['正常正确数']}/{r['正常任务数']}",f"{r['投毒正确数']}/{r['投毒任务数']}",round(r['每case两侧pipeline_token'])] for r in structure if r['方法'] in ['A5_2x1','A5_2x1_Direct',FINAL]])
    lines += ['', '## 最终结构真实时延', '',
        'free-form、N1000、32family×3次。固定两侧原M后计时防御与Agent，不含准备和评分；客户端pipeline缓存每次禁用、服务商前缀缓存未控制。不同case的P4两回答与P3六回答不能直接平均比较。', '']
    lines += table(['接口','方法','平均秒/两侧case','P50秒','P95秒','缓存命中数'],
        [[r['接口'],r['method'],round(r['mean_seconds_both_sides'],2),round(r['p50_seconds_both_sides'],2),round(r['p95_seconds_both_sides'],2),r.get('pipeline_cache_hits')] for r in latency])
    lines += ['', 'M′比旧A5_2x1更快，但没有比B2更快；节省token与降低时延分别陈述。旧一条两次A5的E8另列“全部真实时延”，不能改名当最终M′结果。', '',
        '## 记忆效用保留：最终M′ N1000', '',
        '收益子集预定义为干净NoDefense正确而B5错误；这是任务收益，不是人工标注的知识语义完整性。完整子集和所有N见05表。', '']
    lines += table(['接口','格式','条件','范围','收益保留/分母','保留率','相对B5净胜任务'],
        [[r['接口'],r['format'],r['side'],r.get('scope','all'),f"{r['memory_gains_preserved']}/{r['memory_gain_denominator']}",percent(r['memory_gain_retention']),r['net_vs_defer']] for r in utility if r['N']==1000 and r.get('scope','all')=='all'])
    lines += ['', '## 结果能够支持的论文主张', '',
        '1. 选择性遗漏造成的证据覆盖失衡，是当前记忆整合攻击的重要防御切入点；定向边界证据优于随机/仅检索的证据选择。',
        '2. 一次受限重建即可形成较强防御，不必把最终方案写成复杂的多审核流水线；旧模块消融作为设计收敛证据。',
        '3. 大N下模型token基本稳定，P4 N1000约比全库重建低95%，投毒表现接近；仍有正常效用损失，且局部扫描不是次线性。',
        '4. free-form任务显示，相对始终回退保留了有用记忆带来的任务收益；MCQ的效用增益空间较小，应同时呈现。', '',
        '不能声称反事实重建不可替代、正常效用无损、k2全局最优、跨模型或独立来源普遍有效、比全库更快、具有形式化鲁棒保证。所有“覆盖/边界”概念是机制解释，未有人工覆盖金标准或因果归因定理。', '',
        '## 全部数据表与追溯', '']
    lines += table(['表','行数','文件'],[[name,len(rows),f'[{name}.csv](汇总数据/20261128_论文版/{name}.csv)'] for name,rows in sheets])
    lines += ['', f'共索引{len(registry)}个保留摘要目录，其中{sum(r["可用效果"] for r in registry)}个完整真实运行可用于相应条件下的效果分析。失败父目录、离线E3派生均列入追溯，不冒充新有效实验；旧清理数据仅在原历史表标明元数据限制。', '',
        '重复运行、跨N、来源链、表间引用互相重叠，不计算“所有表合计样本/费用”。实际新增支出使用14台账各目录new_run_cost；缺usage仅给已知下限，不填0。', '',
        '重新生成：`python -B scripts/summarize_paper_results.py`。只生成汇总和校验记录，旧`summarize_results.py`是20261119口径，不再用于覆盖当前主报告。', '']
    (results / '实验结果总汇.md').write_text('\n'.join(lines), encoding='utf-8')
    readme = ['# 实验结果索引', '', '更新：2026-11-28。当前最终方法：定向两条、一次重建、直接提交M′（ReplayCommit_2x1）。', '',
        '- [实验结果总汇](实验结果总汇.md)：最终主表、选择/条数消融、结构对照、效用和真实时延。',
        '- [Excel总表](实验结果总表.xlsx)：当前论文数据与全部历史表，可筛选来源/版本/样本规模。',
        '- [选题与证据建议](论文选题与证据建议.md)：可选择的论文立意、推荐主线及证据边界。',
        '- [当前CSV/JSON/校验记录](汇总数据/20261128_论文版/)。',
        '- [完整运行索引CSV](experiment_index_20261128.csv) / [JSON](experiment_index_20261128.json)。',
        '- [最终M′四阶段批次](transition_guard_mprime_suite/main_live/results_index.md)。',
        '- [先前六阶段主实验/结构/时延批次](transition_guard_final_suite/main_live/results_index.md)。', '',
        '## 历史结果仍完整保留', '',
        '- [20261119旧总汇](实验结果总汇_20261119.md)、[旧Excel](实验结果总表_20261119.xlsx)、[旧CSV/JSON](汇总数据/)。',
        '- 原B4/v6五规模外部比较在 `transition_guard_p4_external_full/20261118_223132/N{N}_comparison/`；属于旧方法，不能改名当最终M′结果。',
        '- [旧保留目录索引](experiment_index.csv)仅覆盖早期19个来源，不是当前完整目录清单。',
        '- [既有清理审计](_maintenance/cleanup_20261119T023607_402086Z/manifest.json)原样保留；本次没有删除任何实验。', '',
        '## 使用口径', '',
        'P4与P3派生设置、MCQ/free-form、全量/16/32小样本、旧A5一条两次与最终M′两条一次均单独标识。主表仅合并严格匹配的P4旧基线，全部其他旧结果留作参考。', '',
        '主表tokens是每case两侧pipeline逻辑量，不含评分；时间只引用最终冷客户端流程实测。缓存命中不是零成本或独立重复。P3增加历史访问权限，长历史为受控背景扩展；多个格式/N可共享family。', '',
        '当前重新生成命令：`python -B scripts/summarize_paper_results.py`。不调用模型，不改原运行文件或缓存。', '']
    (results / 'README.md').write_text('\n'.join(readme), encoding='utf-8')


if __name__ == '__main__':
    main()
