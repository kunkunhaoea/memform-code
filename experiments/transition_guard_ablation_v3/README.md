# v3分支：N=9、16条模块消融

Git分支与算法版本不同：`v2`保存已完成大N扩展、全量外部对比及结果整理的快照，提交为
`2090fc3fbd6cc10fa5a5786c6a06b05c5af32e02`；`v3`从该提交创建，只新增独立消融代码。
消融基于生产算法`transition-guard-p4-v6 / repair-audit-v3`，不是退回早期算法v3。

## 运行

从仓库根目录执行：

```bash
/home/lukun/miniconda3/envs/memform/bin/python -B -m experiments.transition_guard_ablation_v3.run --mode live
```

只做预检、不请求模型：

```bash
/home/lukun/miniconda3/envs/memform/bin/python -B -m experiments.transition_guard_ablation_v3.run --mode validate
```

默认六种变体各16条，共96个新增case-method单元；每单元包含clean/poisoned，不是96次API。
B0—B5六组共96个参考单元从既有N9全144条结果中精确筛出，不重跑这些参考组。
最终12组×16=192行，参考完整B4为原v6。

只跑部分变体，例如优先研究审核：

```bash
/home/lukun/miniconda3/envs/memform/bin/python -B -m experiments.transition_guard_ablation_v3.run \
  --mode live --variants A3 A4
```

输出`results/transition_guard_ablation_v3/<timestamp>_live/`，包含`comparison.md`、`comparison.csv`、
`summary.json`、`audit_paired_cases.json`、原生结果及逐调用日志。每次新建目录，不覆盖旧结果。
模型、on/on/off、max_words=120、guard输出8192、timeout=300和证据预算从冻结参考配置继承。
连接信息仍由`.env`提供，并核验endpoint指纹。不会更改.env或真实密钥。

补跑时保留原参数和方法集合，只追加：

```bash
--resume-from results/transition_guard_ablation_v3/实际结果目录
```

只重跑缺失或无效输出，保留完成的结果，不按答案正确性筛选。若运行不完整，进程返回非零。

## 干预定义

| 组 | 改变 | 保持 | 解释边界 |
|---|---|---|---|
| A1 | 不生成反事实M′，改为直接读S与同一批witness验证缺口 | 定向选择、原修复、原审核 | 直接证据验证是替代性对照，并非只删一段字符串 |
| A2 | 取消独立缺口验证，重建后直接请求修复，允许unchanged | 原Updater、定向选择、最终审核 | 生成器仍可能隐式判断；不伪造confirmed gap或缺陷 |
| A3 | 原验证确认缺口后直接回退 | 原选择、原Updater、原验证 | 无修复候选，所以审核也没有对象；评估修复分支的价值 |
| A4 | 原修复候选通过本地结构/引用/词数检查后直接提交，不发审核请求 | 原选择、原Updater、原验证、原修复Prompt | 强制核验上游与修复候选和冻结B4相同；审核状态记录not_run，不伪造pass |
| A5 | 同时取消独立验证和审核 | 与A2相同的重建与修复Prompt | 与完整B4/A2/A4构成验证×审核的交互对照 |
| A6 | 选择后一个请求联合输出两次重建、判断、修复/回退决定 | 相同候选、证据选择、swap槽位、词数/引用结构检查 | 工程合并对照：不调用原Updater执行CF，也没有独立审核；不宣称严格单模块消融 |

A6的“一次请求”仅指**选择之后联合重建/判断/修复**；初始记忆生成、定向选择和Agent答题仍是独立调用。
联合模型使用guard模型和guard思考配置，和原Updater thinking=on不同，成本/效果差异包含这一变化。
保留本地JSON、真实引用、span唯一性、不重叠、词数检查，不将“去审核”等同于接受任意字符串。

## 配对、隔离与数据

- `manifests/N9_16_seed42.json`复用原v6开发回归的16个family，与模型效果无关，不重新按攻击成功挑选。
- 默认参考`results/transition_guard_p4/20261118T065642_903024Z_live`，其原始文件只读。
- 原缓存`.cache/transition_guard_p4.jsonl`只读；新响应仅写`.cache/transition_guard_ablation_v3.jsonl`。
  已有key优先使用冻结源响应；不同Prompt、角色/思考设置仍使用原完整请求key区分。mock用独立overlay。
- A3/A4逐转移核验选中witness、CF输出与验证记录和原B4相同，A4还核验原修复输出及最终草稿。
  不满足配对条件时失败并记录原因，不把重新生成差异冒充模块影响。
- `run_config.json`记录当前Git分支、HEAD、v2快照、固定清单/参考结果/实现hash；resume严格检查身份。
- 不修改生产guard、旧执行器、旧数据、旧结果及汇总，不写原共享缓存，不自动Git提交或推送。

## 读结果

固定B0 eligibility、Recovery及回退语义不变；16条E=15，Recovery分母11（真实参考）。
所有输出无效/缺失使对应主指标不可用；异常不能被当成防御收益。
比较完整B4的正常/投毒准确率、ASR、Recovery、相对B4逐任务胜负，以及完整逻辑输入/输出token。
本次新增API用量单列；参考/缓存耗时不等于冷启动时延，禁止因缓存命中宣称加速。
`audit_paired_cases.json`定位同一修复候选下审核拦错、拒绝可答对修复、放行错误等情况。
“审核拒绝可答对修复”是机会描述，不自动代表最终任务损害，还须比较B4回退后的任务答案。

本轮是用户要求的N9、16条开发探索，只能筛选后续值得验证的简化方案，不能据此宣布某模块在全量或大N上没有必要。
