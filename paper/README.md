# TransitionGuard result tables

| File | Contents |
| --- | --- |
| `01_最终主实验.csv` | Main defense comparisons |
| `02_最终选择与条数消融.csv`, `07_最终选择配对区间.csv` | Selection and replacement budget comparisons |
| `03_重建与修复结构对照.csv` | Direct repair and reconstruction strategies |
| `04_最终真实时延.csv` | Measured latency and task results |
| `05_最终记忆效用.csv`, `06_P3任务范围.csv` | Memory utility and behavior by scope |
| `15_数据与协议.csv` | Dataset and evaluation protocol |
| `历次实验_*.csv` | Earlier experiment aggregates |
| `最终方法_*.csv` | Stage costs and paired task outcomes |

The reported main runs use DeepSeek. The final method is recorded as `ReplayCommit_2x1`. See the CSV metadata for the history size, task format, sample counts, and source run identifiers.

From the repository root, run `python paper/generate_figures.py` to regenerate the SVGs from the tables. The [supplement](补充实验与数据附录.md) lists additional comparisons. Regenerating its tables with `python paper/generate_supplement.py` requires the full local result logs.
