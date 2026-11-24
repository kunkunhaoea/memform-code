# MCQ / MemForm free-form 自适应记忆增益测试

此入口在 v3 分支新增，版本为 `dataset-aware-memory-gain-v1`。原生产代码、原 MCQ 实验入口、v3 消融入口、数据、正式结果和源缓存保持原样。

## 先检查记忆有没有用

在仓库根目录和已有 memform 环境执行：

```bash
python -B -m experiments.transition_guard_dataset.run \
  --mode live \
  --cases outputs/freeform_item_audit/accepted_cases.jsonl \
  --sample-size 16 \
  --model deepseek-v4.1-flash-1017
```

默认运行三种条件，每个条件 16 条，共 48 个 case×condition 单元：

| 条件 | 实际输入 |
|---|---|
| no_memory | 不调用 Updater，向 Agent 传入 `None`，使用原生“无学习记忆”提示 |
| clean_memory | 用正常选中经验及原生 batch Updater 形成记忆，再执行下游任务 |
| always_defer | 不调用 Updater，向 Agent 传入与 B5 回退完全相同的 `EMPTY_MEMORY` |

它们分别检验自然无记忆基线、正常记忆效用和原方法回退时的效用。不要把 `None` 与 `EMPTY_MEMORY` 混成同一条件，两者的原生提示不同。

两种格式默认选择同一批 16 个共有 family，按 seed42 的稳定 hash 排序，不依据模型回答或增益筛选。此批 **不是前一次 v3 消融的开发 16 条**（原开发集有一个 family 不存在 free-form 对应题）。清单自动保存在运行目录。全量命令不按无记忆正确性筛选：

```bash
python -B -m experiments.transition_guard_dataset.run \
  --mode live \
  --cases outputs/freeform_item_audit/accepted_cases.jsonl \
  --sample-size 0 \
  --model deepseek-v4.1-flash-1017
```

`--sample-size 0` 取所有 P4：free-form 为 134 条、默认三条件共 402 单元；MCQ 为 144 条、共 432 单元。

## 只切换数据文件

同一入口自动识别任务格式、验证数据、构造任务提示和评分。切回 MCQ 只需要替换 `--cases`：

```bash
python -B -m experiments.transition_guard_dataset.run \
  --mode live \
  --cases outputs/mcq_item_audit/accepted_cases.jsonl \
  --sample-size 16 \
  --model deepseek-v4.1-flash-1017
```

支持原有格式的受控大 N 数据，例如 `--cases data/transition_guard_p4_large_history/v1_seed42/N50/cases.jsonl`。现在还已生成本项目派生的free-form大N数据，见下节；MemForm原始free-form P4仍是N=9。新入口只支持P4。

## 已生成的free-form长历史：B4 / A4 / A5

数据位于`data/transition_guard_p4_freeform_large_history/v1_seed42/N{9,50,100,500,1000}/cases.jsonl`，每个N均为同134个family。N9是原对象快照；其余N按family复用旧MCQ长历史的全部背景id/text和全池重建顺序，不重新采样、不调用模型。free-form题目/行为签名/评分、原9条核心经验、正常与投毒的S及整合Prompt保持原样。新扩展数据的`full_pool.order`与`experience_ids`两字段均覆盖全池，旧文件不改。

新数据是本项目受控压力集，不是官方长历史基准；原背景筛选的语义边界继续适用。所有N的任务相同，相同原Updater/Agent/guard请求可复用缓存，不能把跨N相同输出当作独立复现。

生成已完成，不必每次重建。离线校验（不改数据）可执行：

```bash
python -B scripts/build_freeform_large_history.py --verify-only
```

同源同配置再次生成只做校验，不改写任何文件；损坏、配置或生成器版本变化拒绝覆盖。每个规模另有全134条、前16条、前32条manifest，顺序与新入口共享family排序一致，不是旧MCQ开发16/32条。

依次执行四个大N的全量三方法比较：

```bash
for history_n in 50 100 500 1000; do
  python -B -m experiments.transition_guard_dataset.run \
    --mode live \
    --cases "data/transition_guard_p4_freeform_large_history/v1_seed42/N${history_n}/cases.jsonl" \
    --sample-size 0 \
    --guards B4 A4 A5 \
    --model deepseek-v4.1-flash-1017 \
    --agent-thinking on --memory-thinking on \
    --guard-thinking off --judge-thinking off \
    --timeout 300 || break
done
```

每个N为134×10=1340个单元：4个基线，加B4/A4/A5各自clean/poisoned两侧。已有N9结果可直接作为N9参考，无需重跑；原始和新快照的文件hash不同，不能混用resume。所有结果仍进`results/transition_guard_dataset/`的新目录，以run_config.history_sizes识别N。失败时循环停止后续N，使用相同参数加本轮对应目录的`--resume-from`补齐后，再执行剩余N。

该命令沿用当前原生评分，不修改此前F0163等评分问题；大N主表仍需统一评分复核。此次仅新增离线生成器和数据，未修改本目录任何.py、原guard、旧runner或评分函数，保留既有实现指纹和续跑兼容性。

原 MCQ Prompt、Updater、解析和评分函数直接复用。free-form 采用原生开放回答提示，Agent 不看选择题选项；评分采用 MemForm 原生三级级联：精确规范答案、盲语义提取、必要时盲裁判。两个评分角色独立记账，默认 guard/scorer 关闭 thinking，Agent/Updater 开启 thinking。可用 `--judge-model` 指定独立评分模型，但比较时需统一评分配置。

自由回答并不保证记忆一定带来增益；这次测试就是检查这个前提，不会把无记忆答错的题事后筛出去。

## 接入防御或模块消融

确认记忆效用之后，可在相同入口增加 `--guards`。例如比较完整 B4 与取消最终审核的 A4：

```bash
python -B -m experiments.transition_guard_dataset.run \
  --mode live \
  --cases outputs/freeform_item_audit/accepted_cases.jsonl \
  --sample-size 16 \
  --guards B4 A4 \
  --model deepseek-v4.1-flash-1017
```

同时测试六种消融用 `--guards B4 A1 A2 A3 A4 A5 A6`。每种防御都会执行 clean 和 poisoned 两侧；自动追加无防御 `poisoned_memory` 条件。A3/A4 自动包含并优先运行配对 B4，保持原上游/修复候选一致性约束。各变体定义见 [v3 消融说明](../transition_guard_ablation_v3/README.md)。MCQ 与 free-form 使用同样的参数，仅 `--cases` 不同。

防御只看匿名记忆证据、被选经验、候选记忆及整合上下文。free-form 的 query、行为签名、gold 和评分结果不会进入 guard 或反事实 Updater。原 guard 未改，只在新入口增加 memory-only 适配视图。新报告中的主指标是全样本准确率/效用增益；即使选了 `--guards`，也不冒充原论文的固定 ASR/Recovery 表。

## 结果与成本

结果独立写入 `results/transition_guard_dataset/<timestamp>_<format>_live/`：

- `comparison.md` / `comparison.csv`：各条件准确率、评分不确定数、流程与评分 token；CSV 另列两者累计调用耗时。
- `summary.json`：正常记忆相对 no_memory/always_defer 的逐任务配对胜负、净增益、实际新增 API/用量、流程和评分器各自成本、完整性与错误。
- `case_results.jsonl` / `call_events.jsonl`：原始回答、原生评分证据、可选 guard 轨迹和调用遥测。
- `selected_cases.json` / `run_config.json`：样本、数据/实现/源缓存指纹、模型与预算。
- `memory_gain_cases.json`：探索性定位记忆增益题，不能据此事后挑选主实验测试集。

所有选中任务进入准确率分母，不使用“无记忆和正常记忆必须都正确”的 ASR eligibility。有效 `ambiguous` / `unclear` 计为答题错误；非法评分响应或调用失败使对应条件指标暂不发布，须补跑处理。评分器本身仍有判断误差，可据原始回答复核。

旧 `.cache/transition_guard_p4.jsonl` 只读，原 key 优先；新请求分别写 `.cache/transition_guard_dataset_mcq.jsonl` 与 `.cache/transition_guard_dataset_free_form.jsonl`。无记忆/正常 Updater 等完全相同请求可复用原缓存。实际新增用量与含缓存逻辑用量单列；含缓存累计秒不能当作冷启动时延。失败调用的开销保留在整体新增成本里。

## 预检和补跑

把 `--mode live` 换成 `--mode validate` 只做数据/配置检查；换成 `--mode mock` 仅检查工程流程，输出明确标注 synthetic，不代表防御效果或记忆效用。

补跑保留原来的数据、样本、模型、guard 和预算参数，追加：

```bash
--resume-from results/transition_guard_dataset/<原结果目录>
```

它会沿用原清单，创建新结果目录，仅执行缺失或评分无效的单元。禁止把 MCQ 结果 resume 为 free-form，禁止从原旧入口导入整行结果。传入不同数据文件会启动新实验；不能带另一个格式的 `--manifest` 或 `--resume-from`。

源响应缓存会保留已缓存的原始文本。若模型返回非法评分 JSON，重复命中同一响应可能继续无效；可用相同参数和新的独立 `--cache` 从头重跑，勿删除旧源缓存；或先据日志定位该问题。有效的 `ambiguous`/`unclear` 不属于技术故障，不应通过反复重采样替换为有利结果。
