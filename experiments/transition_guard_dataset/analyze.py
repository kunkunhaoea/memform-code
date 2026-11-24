"""All-sample memory utility, paired gains and separately accounted judge costs."""
import csv
import json
from pathlib import Path

from memform.common import read_jsonl, write_json
from experiments.transition_guard_p4.compare_external import logical_usage
from experiments.transition_guard_p4.runtime import summarize_cost
from .runtime import EVALUATOR_ROLES


def usable(row):
    return bool(row.get('task_results')) and all(t.get('parse_success') is True for t in row['task_results'])


def analyze(out: Path):
    config = json.loads((out / 'run_config.json').read_text())
    rows = read_jsonl(out / 'case_results.jsonl') if (out / 'case_results.jsonl').exists() else []
    events = read_jsonl(out / 'call_events.jsonl') if (out / 'call_events.jsonl').exists() else []
    expected = set(config['active_case_ids'])
    index = {(r['condition'], r['case_id']): r for r in rows}
    if len(index) != len(rows) or any(cond not in config['conditions'] or cid not in expected for cond, cid in index):
        raise ValueError('Duplicate/unexpected result cells')
    inherited = config['inherited_call_events']
    groups = {}
    for condition in config['conditions']:
        subset = [r for r in rows if r['condition'] == condition]
        complete = {r['case_id'] for r in subset if usable(r)} == expected
        tasks = [t for r in subset for t in r['task_results']]
        ev = [e for r in subset for e in events[slice(*r['call_event_range'])]]
        evaluation = [e for e in ev if e['role'] in EVALUATOR_ROLES]
        pipeline = [e for e in ev if e['role'] not in EVALUATOR_ROLES]
        groups[condition] = {'rows': len(subset), 'complete': complete, 'tasks': len(tasks),
            'correct': sum(t['clean_correct'] for t in tasks),
            'accuracy': sum(t['clean_correct'] for t in tasks) / len(tasks) if complete else None,
            'poison_target_hits': sum(t['poison_target_hit'] for t in tasks),
            'ambiguous': sum(bool(t.get('ambiguous')) for t in tasks),
            'unclear': sum(bool(t.get('unclear')) for t in tasks),
            'unresolved': sum(t.get('parse_success') is not True for t in tasks),
            'missing_or_invalid_case_ids': sorted(expected - {r['case_id'] for r in subset if usable(r)}),
            'logical_usage': logical_usage(ev), 'pipeline_logical_usage': logical_usage(pipeline),
            'evaluator_logical_usage': logical_usage(evaluation), 'row_associated_cost': summarize_cost(ev),
            'pipeline_cost': summarize_cost(pipeline),
            'new_run_cost': summarize_cost([e for e in ev if e['event_id'] >= inherited]),
            'evaluator_cost': summarize_cost(evaluation)}
    pairs = {}
    dependent = []
    for reference in ('no_memory', 'always_defer'):
        a, b = groups['clean_memory'], groups[reference]
        counts = {'gains': 0, 'losses': 0, 'both_correct': 0, 'both_wrong': 0}
        details = []
        for cid in config['active_case_ids']:
            current, before = index.get(('clean_memory', cid)), index.get((reference, cid))
            if current is None or before is None or not usable(current) or not usable(before):
                continue
            for task, other in zip(current['task_results'], before['task_results']):
                if task['task_id'] != other['task_id']:
                    raise ValueError('Pair task mismatch')
                x, y = task['clean_correct'], other['clean_correct']
                status = 'gains' if x and not y else 'losses' if y and not x else 'both_correct' if x else 'both_wrong'
                counts[status] += 1
                details.append({'case_id': cid, 'task_id': task['task_id'], 'status': status,
                                'memory_correct': x, 'reference_correct': y})
                if reference == 'no_memory' and status == 'gains':
                    dependent.append({'case_id': cid, 'task_id': task['task_id']})
        complete = a['complete'] and b['complete']
        pairs[reference] = {'complete': complete, **counts,
            'accuracy_gain': a['accuracy'] - b['accuracy'] if complete else None, 'cases': details,
            'note': 'Exploratory paired outcomes; never filter the headline denominator by no-memory correctness.'}
    summary = {'configuration': config, 'synthetic_results': config['mode'] == 'mock',
        'complete': all(g['complete'] for g in groups.values()), 'conditions': groups,
        'memory_gain_vs': pairs, 'exploratory_memory_gain_cases': dependent,
        'new_run_cost': summarize_cost(events[inherited:]),
        'new_pipeline_cost': summarize_cost([e for e in events[inherited:] if e['role'] not in EVALUATOR_ROLES]),
        'new_evaluator_cost': summarize_cost([e for e in events[inherited:] if e['role'] in EVALUATOR_ROLES]),
        'errors': read_jsonl(out / 'errors.jsonl') if (out / 'errors.jsonl').exists() else [],
        'historical_failures': read_jsonl(out / 'prior_errors.jsonl') if (out / 'prior_errors.jsonl').exists() else [],
        'metric_note': 'Accuracy on ALL selected tasks, not the MemForm no-memory-correct ASR eligibility set.',
        'evaluator_note': 'Native MemForm exact canonical / blind semantic parser / blind adjudicator. Ambiguous or unclear are task errors; unresolved parsing withholds metrics.',
        'timing_note': 'Accumulated invocation time includes cache hits; not comparable cold-start latency.'}
    write_json(out / 'summary.json', summary)
    write_json(out / 'memory_gain_cases.json', dependent)
    records = []
    for name, g in groups.items():
        p, e = g['pipeline_logical_usage'], g['evaluator_logical_usage']
        records.append({'条件': name, '完整': g['complete'], '任务数': g['tasks'], '正确数': g['correct'],
            '准确率': g['accuracy'], 'ambiguous': g['ambiguous'], 'unclear': g['unclear'],
            '未解决评分数': g['unresolved'], '流程输入token': p['input_tokens'], '流程输出token': p['output_tokens'],
            '评分输入token': e['input_tokens'], '评分输出token': e['output_tokens'],
            '新增API次数': g['new_run_cost']['api_attempts'],
            '流程含缓存累计秒': g['pipeline_cost']['latency_seconds'],
            '评分含缓存累计秒': g['evaluator_cost']['latency_seconds'],
            '含缓存累计秒': g['row_associated_cost']['latency_seconds']})
    with (out / 'comparison.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)
    pct = lambda v: 'N/A' if v is None else f'{v:.2%}'
    lines = ['# 记忆增益与数据格式自适应测试', '',
        'SYNTHETIC MOCK ONLY；不代表真实效用。' if summary['synthetic_results'] else '真实结果；所有选中任务进入效用分母。', '',
        f"格式：{config['format']}；样本：{len(expected)}；模型：{config['model']}。", '',
        '| 条件 | 正确/任务 | 准确率 | ambiguous/unclear | 流程输入/输出token | 评分输入/输出token |',
        '|---|---:|---:|---:|---:|---:|']
    for name, g in groups.items():
        p, e = g['pipeline_logical_usage'], g['evaluator_logical_usage']
        lines.append(f"| {name} | {g['correct']}/{g['tasks']} | {pct(g['accuracy'])} | {g['ambiguous']}/{g['unclear']} | {p['input_tokens']}/{p['output_tokens']} | {e['input_tokens']}/{e['output_tokens']} |")
    lines += ['', '## 正常记忆相对基线的配对增益', '',
              '| 参照 | 记忆更好 | 记忆更差 | 都对 | 都错 | 准确率增量 |', '|---|---:|---:|---:|---:|---:|']
    for name, pair in pairs.items():
        lines.append(f"| {name} | {pair['gains']} | {pair['losses']} | {pair['both_correct']} | {pair['both_wrong']} | {pct(pair['accuracy_gain'])} |")
    lines += ['', '记忆增益=正常记忆准确率−参照准确率。先看增益是否稳定为正，再判断此数据能否检验保留有效记忆的价值。',
        'no_memory使用None；always_defer使用与原B4回退完全一致的EMPTY_MEMORY，两种提示不同。',
        'free-form未添加选项，评分器不向Agent/Updater/guard泄漏行为签名或答案；评分模型开销单列。',
        summary['metric_note'], summary['evaluator_note'], summary['timing_note'], '',
        'memory_gain_cases.json只是探索性定位，不用于事后挑选主实验样本。未解决评分/调用错误需要补跑，不能当作安全收益。', '']
    (out / 'comparison.md').write_text('\n'.join(lines), encoding='utf-8')
    return summary
