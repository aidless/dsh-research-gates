# dsh-research-gates

科研工作流的五道机器闸：每道闸都自带 `--selftest`，且自测必须包含反证
（注入违规必须红），否则视为装饰门。

全部脚本只依赖 Python 标准库（≥3.12），无第三方依赖。

## 工具

| 脚本 | 管什么 |
|---|---|
| `scripts/research_failure_mode_gate.py` | AI 科研 7 种失效模式（硬模式注入违规当场阻断，软模式警告后终闸复查才阻断） |
| `scripts/experiment_provenance_gate.py` | 「实验到底跑没跑」：声明了实验就必须有落盘证据，缺证据 fail-closed |
| `scripts/figure_trace_gate.py` | 图表溯源：六键齐全 + `transformation` 钉哈希与盘上生成脚本比对 + 正文反向覆盖（漏声明必红） |
| `scripts/ledger_append.py` | 教训台账单次追加（O_APPEND + flock + 撞号拒绝 + 前后前缀一致性），禁止整份写回 |
| `scripts/shared_file_guard.py` | 无锁共享文件的 claim/verify/release 三段门 |

## 快速验证（每道闸的自测）

```bash
python3 scripts/research_failure_mode_gate.py --selftest
python3 scripts/experiment_provenance_gate.py --selftest
python3 scripts/figure_trace_gate.py --selftest
python3 scripts/ledger_append.py --selftest
python3 scripts/shared_file_guard.py --selftest
```

五条全部 `rc=0` 才算这套工具在你机器上可用。每道闸的完整参数以
`python3 scripts/<name>.py --help` 为准。

## 默认布局假设

- 台账路径默认 `.agent-memory/ledger/lessons.md`，可用 `--ledger` 覆盖。
- 其余路径约定（稿件、证据目录等）见各脚本 `--help`。

## 来源

从 aidless 的多项目科研工作区抽出（2026-12-12），原工作区仍在私有仓库中使用同一批脚本持续迭代；本仓是抽出的可复现快照。
