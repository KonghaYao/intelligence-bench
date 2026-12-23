# 正式任务包（Harbor 格式）

本目录保存 `intelligence-bench` 的正式可执行任务包。当前已完成 L5–L8 共 101 道题的形式化转换；L9 按 RFC-0002 保持预留（无数据集、无任务目录）；L1–L4 仍停留在 `candidates/` 候选阶段。

## 目录结构

每道正式题位于 `tasks/l{N}/<task-id>/`，遵循 Harbor 原生任务布局：

```text
tasks/l5/L5-001/
├── instruction.md           # 题面；与 candidates/l5.jsonl 中 prompt 完全一致
├── task.toml                # Harbor 配置与 intelligence-bench 元数据
├── environment/
│   ├── Dockerfile           # 可复现运行环境；设置 WORKDIR
│   ├── workspace/           # 可选：预置工作区文件（fixture、baseline 仓库等）
│   └── baseline_setup.sh    # 可选：构建期生成/初始化 baseline 的确定性脚本
├── solution/
│   ├── solve.sh             # 参考实现入口；把 reference/ 应用到工作区
│   ├── reference/           # 参考实现文件（L8 无参考突破解）
│   └── README.md            # L8 说明人工评审协议
└── tests/
    ├── test.sh              # Harbor verifier 入口；写 /logs/verifier/reward.txt
    └── check.py             # 隐藏验收脚本；输出 JSON 并以 0/1 退出
```

## Harbor 约定

- `environment/` 为 Docker 构建上下文。容器内工作目录为 `WORKDIR`（通常为 `/workspace` 或 `/workspace/<project>`），题面中的相对路径与 `/workspace/...` 路径必须与镜像内布局一致。
- `solution/` 挂载到容器 `/solution`。`solve.sh` 必须可执行，并在 `INTELLIGENCE_BENCH_WORKSPACE` 未设置时默认作用于镜像内 `WORKDIR`。
- `tests/` 挂载到容器 `/verifier`。`test.sh` 必须创建 `/logs/verifier/reward.txt`，内容为 `1`（通过）或 `0`（失败）；测试过程不得修改原始工作区。
- `tests/check.py` 接受一个工作区路径参数（`test.sh` 会在隔离临时副本上调用），成功时退出码为 0 且输出包含 `"pass": true` 的 JSON，失败时退出 0 以外并输出失败原因。
- 所有正式任务必须离线可运行：不联网、不安装额外运行时依赖；Python 题限标准库（测试环境额外提供 `pytest` 用于运行题面要求的自测）。
- L7 baseline 仓库通过 Docker 构建期的 `git init` 与 `git tag baseline` 建立基线标签；本地验收脚本会执行相同的初始化步骤。
- L8 为原创研究题，不提供参考突破解；自动检查只能完成预检，必须由两名独立专家按 `tests/EXPERTS.md` 完成评审后写入评审结果，才可能得 1 分。

## 元数据（task.toml）

`task.toml` 顶层使用 Harbor 字段：`version = "1.0"`、`[metadata]`、`[verifier]`、`[agent]`、`[environment]`。`[metadata]` 中固定包含：

- `id`、`level`、`capabilities`、`task_form`、`answer_format`、`domain`、`title`、`source_type`、`workspace_path`、`status = "formal"`；
- `solution_available`：L5–L7 为 `true`；L8 为 `false`；
- `baseline_expected_fail`：隐藏测试在未应用参考解时预期失败；
- `baseline_git`：L7 为 `true`。

## 校验与验收

```bash
# 静态结构校验（全部正式层级）
python3 -B scripts/validate_tasks.py

# 本地无 Docker 参考实现验收：baseline 必须失败，应用 solve.sh 后必须通过
python3 scripts/verify_formal_tasks.py --levels L5,L6,L7,L8 --jobs 4

# 原有候选集校验
python3 -B scripts/validate_candidates.py
python3 -B scripts/validate_registry.py
python3 -B -m unittest discover -s tests
```

每层另有 `tasks/l{N}/manifest.json` 记录该层正式任务清单；`tasks/l9/README.md` 保留预留说明。

## 当前验收状态

截至 2026-12-23：

- **覆盖范围**：L5=50、L6=30、L7=20、L8=1，共 101 个正式任务包；L9 无数据集、无任务目录，保持预留；L1–L4 尚未转换。
- **静态结构校验**：`python3 -B scripts/validate_tasks.py` 通过（`OK: formal task packages valid: L5=50, L6=30, L7=20, L8=1; L9 reserved`）。
- **本地无 Docker 参考验收**：`python3 scripts/verify_formal_tasks.py --levels L5,L6,L7,L8 --jobs 4 --timeout 600` 全量通过（L5 50/50、L6 30/30、L7 20/20、L8 1/1）。L5–L7 每题均满足隐藏测试在 baseline 失败、应用 `solution/solve.sh` 后写出 reward `1`；L8-001 的 baseline 同样失败（reward `0`），但因 `solution_available = false` 而无参考突破解，工具记录 `reference_reward = null`，必须按 `tests/EXPERTS.md` 由两名独立专家评审后才可能得 `1`。
- **候选/注册表/单元测试**：`python3 -B scripts/validate_candidates.py`、`python3 -B scripts/validate_registry.py`、`python3 -B -m unittest discover -s tests` 均通过；`registry.json` 通过 `formal_tasks` 与各层 manifest 记录正式任务状态，`candidates/*.jsonl` 保持候选源记录不变。
- **验证边界**：上述验收只覆盖静态契约与本地临时工作区 oracle，尚未执行真实 Docker 镜像构建、Harbor 原生调度或正式模型评测；不得把本地参考验收等同于正式考试成绩。L8 的原创突破结论不能由自动脚本证明。
