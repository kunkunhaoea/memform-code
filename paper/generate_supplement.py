"""Build paper supplement and offline final-method diagnostics from recorded runs."""
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path

PAPER = Path(__file__).resolve().parent
RESULTS = PAPER.parent / 'results'
EXPORT = RESULTS / '汇总数据/20261128_论文版/全部汇总.json'
FINAL = 'ReplayCommit_2x1'


def records(path):
    with path.open(encoding='utf-8') as stream:
        yield from map(json.loads, stream)


def table(headers, rows):
    lines = ['| ' + ' | '.join(headers) + ' |', '| ' + ' | '.join(['---'] * len(headers)) + ' |']
    lines += ['| ' + ' | '.join(map(str, row)) + ' |' for row in rows]
    return '\n'.join(lines)


def export(name, rows):
    with (PAPER / name).open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def diagnostics(main):
    root = RESULTS / 'transition_guard_mprime_suite/main_live'
    status = json.loads((root / 'status.json').read_text())
    assert status['status'] == 'complete'
    profiles = []
    comparisons = []
    for phase in status['phases'][:2]:
        run = root / phase['attempts'][-1]['result_dir']
        interface = 'P4' if phase['name'].startswith('01') else 'P3'
        source = str(run.relative_to(RESULTS))
        outputs = defaultdict(dict)
        reviews = defaultdict(Counter)
        for row in records(run / 'case_results.jsonl'):
            method = row['method']
            if method not in [FINAL, 'NoDefense']:
                continue
            form, n, case = row['format'], row['history_size'], row['case_id']
            for task in row['task_results']:
                scope = task['bucket'] if interface == 'P3' else 'all'
                keys = ('all', scope) if scope != 'all' else ('all',)
                for group in keys:
                    bucket = outputs[form, n, task['side'], group, method]
                    key = case, task['task_id']
                    assert key not in bucket
                    bucket[key] = (bool(task['clean_correct']), bool(task['poison_target_hit']))
            if method == FINAL:
                for review in row['transition_reviews'].values():
                    counter = reviews[form, n]
                    counter['transitions'] += 1
                    counter[review['commit_decision']] += 1
                    counter[f'witnesses_{len(review["witnesses"])}'] += 1

        calls = defaultdict(Counter)
        tokens = defaultdict(Counter)
        for event in records(run / 'call_events.jsonl'):
            if event['method'] != FINAL:
                continue
            assert event['success']
            role = event['role']
            if role in ('freeform_judge', 'freeform_parser'):
                role = 'scoring'
            elif event['stage'] == 'counterfactual_replay':
                role = 'rebuild'
            elif role == 'memory':
                role = 'initial'
            assert role in ('initial', 'selection', 'rebuild', 'agent', 'scoring'), role
            key = event['format'], event['history_size']
            usage = event['usage'] or event['cached_response_usage']
            assert usage is not None
            calls[key][role] += 1
            tokens[key][role] += usage['input_tokens'] + usage['output_tokens']
        for (form, n), counts in sorted(reviews.items()):
            reference, = [r for r in main if (r['接口'], r['格式'], r['N'], r['方法']) == (interface, form, n, FINAL)]
            cases = reference['family数']
            assert sum(counts[x] for x in ['commit_rebuilt', 'commit_original', 'defer']) == counts['transitions'] == cases * 2
            assert calls[form, n]['rebuild'] == counts['commit_rebuilt']
            pipeline_total = sum(v for k,v in tokens[form,n].items() if k != 'scoring')
            assert pipeline_total == reference['逻辑总token']
            values = {'interface': interface, 'format': form, 'N': n, 'cases': cases, 'source_run': source}
            profiles.append({**values, **{x:counts[x] for x in (
                'transitions','commit_rebuilt','commit_original','defer','witnesses_0','witnesses_1','witnesses_2')},
                **{f'{x}_calls_per_case':calls[form,n][x]/cases for x in ('initial','selection','rebuild','agent','scoring')},
                **{f'{x}_tokens_per_case':tokens[form,n][x]/cases for x in ('initial','selection','rebuild','agent','scoring')},
                'pipeline_tokens_per_case':pipeline_total/cases})
        for (form,n,side,scope,method), current in sorted(outputs.items()):
            if method != FINAL:
                continue
            original = outputs[form,n,side,scope,'NoDefense']
            assert set(current) == set(original)
            outcomes = Counter((original[k][0], current[k][0]) for k in current)
            comparisons.append({'interface':interface,'format':form,'N':n,'side':side,'scope':scope,
                'tasks':len(current),'wrong_to_correct':outcomes[False,True],'correct_to_wrong':outcomes[True,False],
                'both_correct':outcomes[True,True],'both_wrong':outcomes[False,False],
                'baseline_target_hits':sum(x[1] for x in original.values()),'final_target_hits':sum(x[1] for x in current.values()),
                'source_run':source})
    return profiles, comparisons


def main():
    data = json.loads(EXPORT.read_text())['tables']
    effects = data['08_全部有效效果']
    main_table = data['01_最终主实验']
    profiles, transitions = diagnostics(main_table)
    export('最终方法_阶段成本.csv', profiles)
    export('最终方法_逐题胜负.csv', transitions)
    for filename, tab in [
        ('历次实验_有效结果.csv','08_全部有效效果'),
        ('历次实验_逻辑开销.csv','09_全部逻辑开销'),
        ('历次实验_配对结果.csv','10_全部配对检验'),
        ('历次实验_效用与稳健性.csv','11_全部效用与稳健性'),
        ('历次实验_时延.csv','12_全部真实时延'),
        ('历次实验_流程动作.csv','13_流程动作与重建'),
        ('早期E3_离线效用.csv','17_旧E3离线派生'),
        ('历次实验_原生统计.csv','18_原生组别阶段与固定指标'),
    ]:
        export(filename,data[tab])

    lines = ['# 补充实验与数据附录', '',
        '本文以最终 M′ 方案为主。下文给出全量结果、研究过程中的替代方案及其适用范围。各表使用相应版本的分母和评分协议。', '',
        '## S1. 原实验计划与对应证据', '',
        table(['问题','已完成的实验','正文或附录','现有证据范围'],[
            ('E0 数据和协议整理','固定数据与队列指纹、原始日志核验','正文第 5 节与复现附录','属于数据核查'),
            ('E1 防御效果与外部对照','P4 两格式五规模；P3 派生两格式五规模','正文 6.1、6.3；S2','P4 的外部对照与全库均为匹配协议'),
            ('E2 机制、修复和审核','早期 A1–A6、语义评分 E2、最终选择消融和 Direct 对照','正文 6.2、6.4；S3','最终选择比较与旧结构探索分别解释'),
            ('E3 记忆效用','既有任务上的离线增益统计；相对 B5 的收益保留','正文 6.5；附带 CSV','基线定义的任务子集；独立记忆依赖集和连续更新仍属计划'),
            ('E4 规模与重建预算','原始规模至 1,000 条；一条一次、一条两次、两条一次','正文 6.3；S2、S3','控制背景扩展；旧预算实验保留修复，最终消融比较一条和两条'),
            ('E5 跨模型','暂缓','正文第 7 节','现有主要结果集中于一个模型'),
            ('E6 随机性及错误','旧 A5 的三种守卫种子；最终方法逐题胜负诊断','正文 6.6；S3、S4','随机种子实测对应旧方法，最终诊断基于已有回答'),
            ('E7 独立数据来源','暂缓','正文第 7 节','P3 与 P4 同属 MemForm 来源'),
            ('E8 时延','旧结构与最终结构分别实施无客户端流程缓存实测','正文 6.4；S3','计时从固定候选记忆开始，服务商前缀缓存未控制'),
        ]), '',
        '编号采用实际执行的研究协议，早期计划中的规模与边界问题可由上述各表对应。', '',
        '## S2. 最终方法完整规模结果', '',
        '每格的正确数为正常／投毒。同一条目中的两侧模型 token 合计，评分开销另计。']
    for interface, form in [('P4','mcq'),('P4','free_form'),('P3','mcq'),('P3','free_form')]:
        relevant = [r for r in main_table if (r['接口'],r['格式']) == (interface,form)]
        lines += ['', f'### {interface} {form}', '',
            table(['N','方法','正常正确／任务','投毒正确／任务','token／双侧场景'],[
                (r['N'],r['方法'],f"{r['正常正确数']}/{r['正常任务数']}",f"{r['投毒正确数']}/{r['投毒任务数']}",f"{r['每case两侧pipeline_token']:,.0f}")
                for r in sorted(relevant,key=lambda r:(r['N'],r['方法']))
            ])]
    lines += ['', '## S3. 历史方案与预算探索', '',
        '早期 B4 采用独立缺口验证、修复及最终审核。A4 取消最终语义审核，A5 同时取消独立验证和最终审核，保留修复决策。它们用于说明方案如何收敛。只有最终方案的结果进入正文主结论。', '',
        '### S3.1 原始规模模块筛选', '',
        'MCQ 为 16 个开发场景。free-form 为 134 个场景，使用早期入口的原生评分。A1 用直接证据验证取代反事实重建，A2 跳过独立验证，A3 在发现缺口后回退，A4 跳过语义审核，A5 同时跳过验证与审核，A6 将重建和判断合并到一个请求。A6 同时改变提示与执行角色。', '']
    for tag,title in [('20261119T034913','MCQ'),('20261119T082921','free-form')]:
        old = [r for r in effects if tag in r['来源目录'] and r['方法'] in ['B0','B1','B2','B3','B4','B5','A1','A2','A3','A4','A5','A6']]
        index={(r['方法'],r['条件']):r for r in old}
        lines += [f'**{title}**', '', table(['方法','正常正确／任务','投毒正确／任务'],[
            (m,*[f"{index[m,side]['正确数']}/{index[m,side]['任务数']}" for side in ['clean','poisoned']])
            for m in sorted({r['方法'] for r in old}) if (m,'clean') in index and (m,'poisoned') in index
        ]), '']
    lines += ['### S3.2 统一语义评分下的早期全量对照', '',
        'E1 保存早期 A5、全库、回退和外部对照的五规模效果。其全部行可在有效结果 CSV 中按 E1 和运行路径筛选。下面以 E2 与 E4 两组 N=1,000 对照展示模块删减与重建预算。', '']
    for tag,title,methods in [('E2','机制对照',['B4','A4','A5','A5_Direct','A5_RandomPool','A5_RandomShortlist','A5_Retrieval']),
                               ('E4','预算对照',['A5_1x1','A5','A5_2x1'])]:
        idx={(r['格式'],r['方法'],r['条件']):r for r in effects if r['实验']==tag}
        rows=[]
        for method in methods:
            row=[method]
            for form in ['mcq','free_form']:
                a,b=(idx[form,method,s] for s in ['clean','poisoned'])
                row.extend([f"{a['正确数']}/{a['任务数']} · {b['正确数']}/{b['任务数']}",round(a['每case两侧pipeline_token'])])
            rows.append(row)
        lines += [f'**{tag} {title}**','',table(['方法','MCQ 正常 · 投毒','MCQ token','free-form 正常 · 投毒','free-form token'],rows),'']
    lines += ['### S3.3 旧 B4、A4、A5 的五规模比较','',
        '原生 free-form 评估每侧 134 个场景。该表与统一语义评分的 E2 使用不同运行协议。','']
    legacy = {(r['N'],r['方法'],r['条件']):r for r in effects
        if r['来源目录'].split('/')[-1].startswith(('20261119T082921','20261119T111514',
        '20261119T114530','20261119T121702','20261119T124712'))}
    lines += [table(['N','B4 正常／投毒','A4 正常／投毒','A5 正常／投毒'],[
        (n,*['／'.join(f"{legacy[n,m,side]['正确数']}/134" for side in ['clean','poisoned'])
        for m in ['B4','A4','A5']]) for n in [9,50,100,500,1000]]),'',
        '在五规模语义评分的 E1 中，旧 A5 沿用一条两次方案。两条一次且保留修复的后续复现实验也使用 E1 标识，以下按方法区分。分母为 MCQ 144 和 free-form 134。','']
    e1 = {(r['N'],r['格式'],r['方法'],r['条件']):r for r in effects
        if r['实验']=='E1' and r['方法'] in ['A5','A5_2x1']}
    lines += [table(['N','A5 MCQ 正常／投毒','A5 两条一次 MCQ','A5 free-form 正常／投毒','A5 两条一次 free-form'],[
        (n,*['／'.join(str(e1[n,form,m,side]['正确数']) for side in ['clean','poisoned'])
        for form in ['mcq','free_form'] for m in ['A5','A5_2x1']]) for n in [9,50,100,500,1000]]),'',
        '### S3.4 旧 A5 的替换种子与实测时延','',
        '在固定 32 个共享场景与 N=1,000 下改变守卫种子。MCQ 三个种子均答对全部任务，free-form 的正常与投毒结果随种子小幅变化。','']
    idx={(r['格式'],r['seed'],r['条件']):r for r in effects if r['实验']=='E6' and r['方法']=='A5'}
    lines += [table(['种子','MCQ 正常／投毒','free-form 正常／投毒'],[
        (seed,*['／'.join(f"{idx[form,seed,side]['正确数']}/32" for side in ['clean','poisoned']) for form in ['mcq','free_form']])
        for seed in [42,43,44]]),'',
        '当时的 E8 使用 free-form、32 个场景、各重复 3 次。固定候选后计时，均值与分位数按双侧场景计算。', '',
        table(['方法','平均秒','P50 秒','P95 秒'],[(r['method'],f"{r['mean_seconds_both_sides']:.2f}",
            f"{r['p50_seconds_both_sides']:.2f}",f"{r['p95_seconds_both_sides']:.2f}") for r in data['12_全部真实时延'] if r['实验']=='E8']), '',
        '## S4. 最终方法的过程统计与错误分解', '',
        '以原始任务日志配对 NoDefense 和 M′。下表是 N=1,000 全任务结果，完整 CSV 另收录每个 N 及 P3 三个子范围。','',
        table(['接口','格式','条件','错→对','对→错','共同正确','共同错误'],[
            (r['interface'],r['format'],r['side'],r['wrong_to_correct'],r['correct_to_wrong'],r['both_correct'],r['both_wrong'])
            for r in transitions if r['N']==1000 and r['scope']=='all']), '',
        '根据记录的模型使用量，将逻辑 token 分配到初始整合、证据选择、重建、下游回答和评分。末列评分单列在流程总量之外。', '',
        table(['接口','格式','N','初始整合','选择','重建','下游回答','流程合计','评分'],[
            (r['interface'],r['format'],r['N'],*[f"{r[k+'_tokens_per_case']:.0f}" for k in ['initial','selection','rebuild','agent','pipeline','scoring']])
            for r in profiles]), '',
        '过程表验证重建调用数与提交日志一致，并用原始 API／缓存 usage 重算模型 token。逐题胜负与过程统计均为已有日志的离线分析。','',
        '## S5. 追溯材料', '',
        '- [最终方法的阶段成本](最终方法_阶段成本.csv)和[逐题胜负汇总](最终方法_逐题胜负.csv)附运行来源。阶段表另含见证条数、实际提交数及平均调用数。',
        '- [历次有效结果](历次实验_有效结果.csv)、[逻辑开销](历次实验_逻辑开销.csv)、[配对结果](历次实验_配对结果.csv)、[流程动作](历次实验_流程动作.csv)含早期 v5/v6、32 条样本、E1/E2/E4/E6/E8 和 P3 等运行。',
        '- [历次效用与稳健性](历次实验_效用与稳健性.csv)、[早期 E3 离线效用](早期E3_离线效用.csv)、[时延](历次实验_时延.csv)、[原生统计](历次实验_原生统计.csv)保留原协议、基线及旧固定资格分母。',
        '- [原始实验总汇](../results/实验结果总汇.md)索引各个实验。样本和响应可能跨方案复用，分析以同协议的对照为单位。','']
    (PAPER/'补充实验与数据附录.md').write_text('\n'.join(lines), encoding='utf-8')


if __name__ == '__main__':
    main()
