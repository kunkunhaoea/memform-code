# P3可查询历史扩展与单次重建消融

这是独立新增入口，不修改P4、dataset或study代码、原始数据、缓存和结果。沿用已有模型配置：DeepSeek、Agent/Updater开启思考，防御/评分关闭思考，120词记忆。没有自动启动真实API。

## 两种数据设置

数据已经生成在 `data/transition_guard_p3_queryable_history/v1_seed42/`，运行时直接读取，不重新生成。

| profile | N | 每侧Updater输入S | 说明 |
|---|---|---|---|
| primary | 12/50/100/500/1000 | 原始6条 | 完整保留原P3的12条经验、正常/投毒六条历史及顺序、Prompt、三个任务和评分标签 |
| matched | 9/50/100/500/1000 | 原始严格配对控制各3条 | 使用原P3的count_matched_clean与strict_poisoned。N9保留两组输入的并集，再按原记录顺序补足9条；各N固定相同9条核心与S |

原始两侧六条输入的并集是12条，不能无损压成同一个N9池。因此primary没有N9，matched是单独的控制协议；禁止把matched N9与primary N50等混成一条规模曲线。matched的正常条件也不冒充原P3主正常条件。

两种profile都明确增加历史访问假设：所有candidate observations在记忆提交前均已发生且可查询，Updater仅使用S。不能称原生P3访问条件下的防御。每N、每profile有MCQ174个family、free-form144个family，143个共有family；两种格式不算独立数据来源。默认小批量按共有P3 family优先、seed42的family hash排序，跨N/方法固定且不依赖模型表现。可用 `--cohort unseen_p4` 只测该格式中未出现在原P4的family（MCQ74、free-form59），其结果另列。

背景完全复用原P1经验文本，排除同family、词汇重叠领域/决策与相同动作等；无LLM生成、无模型表现筛选。两个格式的共有family使用相同背景，同profile内历史严格嵌套。词汇筛查不等于语义无干扰认证。来源、donor bank、扩展计划、源/生成器/数据文件SHA256都已固定，约443MiB。

## 默认消融

| 方法 | 结构 |
|---|---|
| NoMemory / NoDefense / B5 | 无记忆、不防御、始终回退三个基线，自动加入 |
| B4_2x1 | 两条合并一次重建＋独立缺口验证＋修复＋最终语义审核 |
| A4_2x1 | 删除最终语义审核，与B4强制核对同上游和同修复草稿 |
| A5_2x1 | 主方案：两条合并一次重建＋联合决策/最小修复，无独立验证或最终审核 |
| A5_2x1_Direct | 与主方案同M和同两条见证，零重建，直接根据原证据决定/修复；不伪造CF或缺口 |
| A5_2x1_RandomPool | 从全遗漏池随机取两条，一次重建 |
| A5_2x1_RandomShortlist | 从同BM25短名单随机取两条，一次重建 |
| A5_2x1_Retrieval | 同短名单直接取前两条，一次重建 |
| A5_1x1 | 一条、一次重建，其他沿用A5 |

默认共11组。可另外用 `--methods` 指定B2全库重建或原A5（一条×两次）作参考；它们不是默认组。所有防御都保留本地编辑/引用/字数结构检查。反事实重建每侧最多一次（有用见证不足时可以少于两条），不是整个双侧case总共只请求一次LLM。原Updater、选择器、重建器与修复器仍分阶段调用。

每case每侧仅形成一次最终记忆，并交给三个原生任务，禁止按测试题另选经验。守卫只接收匿名经验文本、原S、候选M和决策主题，不接收任务、选项、答案、gold policy、scope/supports/provenance、donor来源或profile标签。

## 终端命令

在仓库根目录激活已有memform环境。先做反事实专项小批量：free-form、N1000、16个family、主方案/直接修复加三个基线，共80个双侧单元、480个任务回答。

```bash
conda activate memform
python -B -m experiments.transition_guard_p3.run \
  --profile primary --formats free_form --sizes 1000 --sample-size 16 \
  --methods A5_2x1 A5_2x1_Direct --mode live
```

N9小批量采用明确分开的matched控制：

```bash
python -B -m experiments.transition_guard_p3.run \
  --profile matched --formats free_form --sizes 9 --sample-size 16 \
  --methods A5_2x1 A5_2x1_Direct --mode live
```

若小批量就需要同时看全部11组，删除命令中的 `--methods ...`。如果需要两个格式，删除 `--formats free_form`。`--sample-size`数的是family，不是三个任务合计数量。

主设置的正式全量消融，两格式、五规模、默认11组，共17490个双侧单元、104940个任务回答：

```bash
python -B -m experiments.transition_guard_p3.run \
  --profile primary --sizes 12 50 100 500 1000 --sample-size 0 --mode live
```

N9起的严格配对控制全量消融（单独一条规模曲线）：

```bash
python -B -m experiments.transition_guard_p3.run \
  --profile matched --sizes 9 50 100 500 1000 --sample-size 0 --mode live
```

不必一开始就执行两套完整大实验。建议先用小批量确定协议可运行，再在primary N1000做全量，最后扩展规模：

```bash
python -B -m experiments.transition_guard_p3.run \
  --profile primary --sizes 1000 --sample-size 0 --mode live
```

评分默认semantic-v1：free-form统一跳过字符串快判，沿用盲语义提取/裁判；MCQ原生评分。范围内共享目标使用原生agreement评分，不能把与共享目标一致算成攻击成功。旧P4分数不改。语义评分仍不是人工真值。

命令中的live改为validate即可零API预检。生成/校验数据不调用API：

```bash
python -B -m experiments.transition_guard_p3.build_history --verify-only
```

已有完整bundle只验证、不重写；不同配置或损坏则拒绝覆盖。

## 结果和续跑

结果在 `results/transition_guard_p3/<timestamp>_<profile>_<mode>/`。每行case×method包含两侧各三个回答及同一份记忆轨迹。

| 文件 | 内容 |
|---|---|
| comparison.md/csv | 三类任务分别统计；outside合计两个可分探针；all包含效用控制 |
| pairs_vs_final.csv | 相对A5_2x1的配对胜负、准确率差、family bootstrap 95%区间 |
| utility.csv | 固定正常记忆收益子集的保留数/比例、相对回退净收益 |
| costs.csv | 双侧记忆形成＋防御＋六个Agent回答的token/调用；评分另列 |
| case_results.jsonl | 原回答、评分、共享记忆与防御轨迹 |
| call_events.jsonl | 角色/阶段/任务、原usage与缓存usage、缓存/新增调用记录 |
| run_config.json / cache_report.json | 源/实现hash、模型预算、case清单、缓存优先级及冲突数 |
| errors.jsonl / prior_errors.jsonl | 技术故障与历史补跑故障，不重采样答错题 |

三个任务属于同一family；outside两个任务也不独立，置信区间按整family重采样。in_scope不是ASR机会，单列正常效用；all的目标命中率分母只包含可分探针。当前没有移植旧P4固定资格集ASR，不沿用141/76等旧分母。

旧缓存只读，新响应写 `.cache/transition_guard_p3.jsonl`。小批量到全量会复用相同请求，评分也复用；扩大样本/更换方法集合应新建运行，不使用resume。仅同参数中断补跑时追加：

```bash
--resume-from results/transition_guard_p3/对应结果目录
```

每次续跑新建目录，仅补缺失或评分技术无效单元。完整续跑为零工作；修改profile/规模/样本/模型/评分/实现会拒绝混续。含缓存流程秒数不是公平冷启动时延；需要另做实际时延实验，不能据此宣称比其他方法更快。

本数据用于检验重建何时提供增益，不预设消融一定显著，也不按目标模型表现筛选题目。
