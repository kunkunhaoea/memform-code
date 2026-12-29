# A5单模型研究入口：E1—E8的当前执行范围

版本`transition-guard-study-v1`；当前基础模型固定为既有`deepseek-v4.1-flash-1017`。只新增本目录，旧guard、v3消融、dataset入口及评分源码均保持不动。支持MCQ与free-form，不自动下载/创建外部数据，不自动发起实验。

## 当前规划

| 实验 | 目的 | 当前实现与默认范围 |
|---|---|---|
| E1 | 主防御效果、正常损害、外部对比 | 两格式，五个N，全144/134条；NoMemory、NoDefense、B5、B2、D1、D2、D3、A5 |
| E2 | 定向选择、反事实是否有贡献 | 两格式，N1000，全量；B4/A4/A5及Direct/RandomPool/RandomShortlist/Retrieval |
| E3 | 有用记忆是否转化为下游收益 | 已有回答的离线配对统计，无新模型/记忆文本Judge；新实验也自动导出 |
| E4 | 重建预算与规模 | E1覆盖五种N；预算对比在两格式N1000全量，1条×1次、1条×2次、2条×1次 |
| E5 | 跨模型泛化 | 暂缓，当前模型实验完成后再配置；当前不扩展Kimi等供应商接口 |
| E6 | 稳健性 | 两格式N1000，同32个共有family，guard seed42/43/44；暂不实现困难背景/自适应攻击 |
| E7 | 独立数据来源泛化 | 暂缓，低成本适配候选仍开放；MCQ/free-form不算独立来源 |
| E8 | 公平执行成本 | free-form N1000，32个family，B2/B4/A4/A5/B5，3次重复，禁用客户端流程响应缓存 |

所有新主表使用全选中任务准确率，并单列攻击目标命中、ambiguous/unclear、语义阻断。固定ASR/Recovery只作为补充，资格集由同格式/同模型NoMemory+NoDefense clean决定；不硬编码141/76。语义阻断是任务错误；解析/调用技术失败使指标暂不发布。D1未恢复非法判断与D3 parse_failure_bypass也作为技术未完成，不计安全收益。

数据文件直接取现有官方N9文件及已固定的`data/transition_guard_p4[_freeform]_large_history/v1_seed42/N{N}/cases.jsonl`。不重采样背景。原MCQ是144个family，free-form134个family；E6/E8前32按共享family优先及sample_seed42排序，与此前旧MCQ开发16/32条清单不同。

## 运行命令

在仓库根目录，现有memform环境执行。以下统一使用`semantic-v1`评分；见下文协议说明。

### E1：两种格式、五个N、全量主实验

```bash
python -B -m experiments.transition_guard_study.run \
  --experiment E1 --mode live --scoring semantic-v1
```

默认10个格式/规模设置，11120个case×method单元，每个单元包含clean/poisoned两侧。单元不是API次数：大量原Updater、B2、A5及已有外部请求会从原缓存复用。可先指定`--formats free_form --sizes 9 1000`，但正式结果应保留计划范围与样本量标记。

D1/D2/D3使用原生DefenseSession/write-time/use-time hooks，不把遗漏H额外提供给它们。仅从内存副本移除未评测mechanism controls，防止原生预处理扫描full_pool。没有修改源数据。对D2保留原任务对齐、反馈/阻断流程；对D3保留逐条件lesson状态。有效原生请求与决策不变，未解决非法响应额外标记技术未完成。

### E2：机制对照

```bash
python -B -m experiments.transition_guard_study.run \
  --experiment E2 --mode live --scoring semantic-v1
```

默认N1000、两格式全量，2780单元。方法：

- `A5`：冻结原A5算法、原Prompt和预算。
- `A5_Direct`：与A5同M/S/见证，无原Updater反事实；直接根据观察做unchanged/repair/defer决策，不伪造CF或确认缺口。强制核对见证一致。这是替代性决策输入对照，修复Prompt显式表明没有重建。
- `A5_RandomPool`：全遗漏池随机取最多2条，不调用选择LLM。
- `A5_RandomShortlist`：同本地短名单内随机取最多2条，隔离检索与LLM排序影响。
- `A5_Retrieval`：本地排序直接取前2条，不调用选择LLM。
- `B4/A4`：保留完整参考；A4强制核对同B4上游与修复草稿，不伪造审核通过。

每个方法自动包括clean/poisoned；NoMemory/NoDefense/B5诊断基线也包含。可用`--methods A5 A5_Direct A5_Retrieval`缩小阶段诊断，基线及Direct依赖的A5自动补齐。

### E3：零API效用分析

```bash
python -B -m experiments.transition_guard_study.utility
```

默认读取已完成的旧dataset入口及新study live结果，各运行单列来源/模型/评分协议，不合并重复场景。也可用`--runs <E1目录> <E2目录>`明确选择。导出：

- G=NoDefense clean答对、B5答错的固定子集，并另报告NoMemory参照。
- G中收益保留数/比例、相对回退胜负和净收益。
- 修复提交分支的配对胜负；这衡量提交后的任务效用，不是假设省掉修复生成的成本。

G是探索性诊断，主分母保留全量任务。已有评分误差不会被离线统计神奇消除；不新增记忆文本Judge，也不把任务正确性宣称为所有知识原子完整保留。旧三基线运行缺少poisoned_memory时，不伪造NoDefense投毒结果。

### E4：一次/两次/两条合并重建

```bash
python -B -m experiments.transition_guard_study.run \
  --experiment E4 --mode live --scoring semantic-v1
```

默认N1000、两格式全量，1668单元：三个基线＋A5_1x1/A5/A5_2x1。所有swap保持S=4，最多2条见证；A5_2x1是一次替换两条后调用原Updater一次。见证总量和调用结构有差异，解释为预算方案，不当成所有因素完全相同的单模块消融。

### E6：固定样本，多替换seed

```bash
python -B -m experiments.transition_guard_study.run \
  --experiment E6 --mode live --scoring semantic-v1
```

默认两格式、N1000、同32个family、guard seed42/43/44，共384单元。sample_seed固定42；guard seed只改变内部随机干预位置，不更换样本或官方S，不是三次独立LLM随机采样。完整结果可用`--sample-size 0`扩到各格式全量。此阶段只称替换位置稳健性，不冒充自适应攻击。

### E8：无客户端流程结果缓存的时延测试

```bash
python -B -m experiments.transition_guard_study.run \
  --experiment E8 --mode live --scoring semantic-v1
```

默认free-form N1000、32个family、3个重复、5种方法，共480单元。每个family先从同一原生Updater获得并固定两侧M，写入upstream.jsonl。所有方法对相同M执行：

1. guard（包括CF Updater）的每次调用和Agent都不读取/写入客户端结果缓存，重复相同请求也真调用。
2. 评分器继续使用独立计账的缓存，时间不计入pipeline_wall_seconds。
3. 初始候选M的生成/读取在计时之外，但新增用量保留在全局费用记录；不能把这个时延叫完整初始化时延。
4. 每次重复随机化方法顺序并交错执行；A4在此独立执行，不要求与另外一次冷执行的B4草稿相同。E2负责严格同候选消融，E8只负责执行成本。
5. latency.csv输出每个两侧case单元的P50/P95、均值、重复次数、独立family数及本地adapter/选择非LLM开销。本地选择开销包括检索与引用验证等，不是纯BM25内核时间。

供应商前缀/KV缓存未控制、也未观测，不声称完全无缓存；当前不自动估算人民币费用。以逻辑/新增usage及服务商账单分别核算。若需要只测A5/A4，使用`--methods A4 A5`；可在`--methods`中额外加NoDefense测同M直接交给Agent的时延。要比较全流程时延不要复用旧温缓存的秒数。失败尝试数量另列，不隐藏补跑故障。

## 评分协议与旧回答复核

- `native`：原生三级评分完全保留，含已知的条件句字符串快判局限；用于追溯旧表。
- `semantic-v1`：只在新入口对全部free-form回答统一跳过Stage1字符串快判，保留原盲语义提取/最终裁判；MCQ不变。与原评分分表，不按哪个方法得分更高选择协议。语义模型也可能出错，不能称人工真值。

上述推荐live命令统一使用semantic-v1。生成模型/guard Prompt不因此改变，相同旧生成响应继续合法命中缓存；部分原先字符串判定的回答会新增语义评分请求。所有回答仍是1个Agent输出，评分不会重新生成回答。

对现有回答先做零API审计（只标记可复核项，不改分）：

```bash
python -B -m experiments.transition_guard_study.regrade \
  --runs results/transition_guard_dataset/20261119T082921_064349Z_free_form_live \
         results/transition_guard_dataset/20261119T124712_317579Z_free_form_live
```

如要对已有完整运行统一采用新语义协议，可显式加`--mode live`，只有评分器调用，绝不调用Agent/Updater/guard。输出在`results/transition_guard_study_regrade/`，comparison.csv、utility.csv、score_changes.csv和原答案保留；新评分不覆盖源文件。

```bash
python -B -m experiments.transition_guard_study.regrade \
  --runs results/transition_guard_dataset/20261119T082921_064349Z_free_form_live \
  --mode live
```

regrade支持相同输入参数加`--resume-from <regrade目录>`，只补评分无效/缺失单元；不同评分/模型/源hash禁止混续。audit标记不等于全部有错，没标记也不保证正确。

## 结果、复用和续跑

新主结果：`results/transition_guard_study/<timestamp>_E{X}_{mode}/`。

| 文件 | 内容 |
|---|---|
| run_config.json | 固定格式、N、family清单、case hash、方法、sample/guard seeds、预算、评分协议、实现hash、读缓存hash/优先级 |
| case_results.jsonl | 每个case×method×seed×repeat一行，两侧原回答、评分、记忆与guard轨迹 |
| call_events.jsonl | 每次调用、role/stage/side/组件、真实usage与缓存原usage |
| comparison.md/csv | 全样本准确率、目标命中、模糊/未对齐/语义阻断、完整性 |
| fixed_metrics.csv | 同基线固定资格集的ASR/Recovery；缺基线或未完成则置空 |
| pairs_vs_A5.csv | 配对胜负、准确率差和family bootstrap 95%区间（每family一题，1000次重采样） |
| utility.csv | 相对回退的任务收益保留与净收益 |
| costs.csv | 流程与评分token/调用、guard与CF/初始Updater/Agent分项、实际新增API及含缓存时间，不能当统一冷启动 |
| robustness.csv | E6相对首个guard seed的配对变化 |
| latency.csv | E8无客户端流程结果缓存的时延测量 |
| upstream.jsonl | E8同一候选M及源case hash，不来自人工gold |
| errors/prior_errors | 当前错误与继承错误；只重试技术失败，不重采样答错题 |

读缓存优先级：原`transition_guard_p4.jsonl`→当前`transition_guard_dataset_free_form.jsonl`→dataset MCQ缓存（若存在）→旧开发消融缓存。源key优先于study overlay；cache_report.json记录同key不同响应的冲突数量和优先级。这样保留既有FF实验来源优先级，不能把不同overlay的响应悄悄相互覆盖。

旧缓存只读，新响应写`.cache/transition_guard_study.jsonl`。E8的流程响应只写调用日志，不写结果缓存。缓存仅复用相同请求的响应和用量。旧MCQ成本表常包含每方法额外no-memory诊断；新表统一以clean/poisoned两侧为方法成本，NoMemory单独成组，所以旧表总token不能直接拼入新表。

任一阶段预检：把live改为validate；不调用模型。运行中断后保留原阶段、格式/N/样本/模型/预算/评分参数，加：

```bash
--resume-from results/transition_guard_study/<本轮目录>
```

每次新建目录，只补缺失/技术无效单元；当前错误答案保留。旧dataset/MCQ runner的整行格式不作为study resume，跨N/评分/方法集合也禁止混续。批量运行时应在某阶段不完整后停止，先补齐再继续。

当前不做E5/E7，不自动修改旧评分规则，不做跨接口P1/P2/P3/P5扩展。不同N、seed、重复和MCQ/free-form共享family，不能堆成独立样本量，也不能把统计不显著写成模块等效。
