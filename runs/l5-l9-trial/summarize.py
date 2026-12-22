#!/usr/bin/env python3
"""Summarize L5-L9 candidate trial results."""
from __future__ import annotations

import collections
import json
from pathlib import Path

from common import HERE, load_candidates, now_iso

RESULTS_DIR = HERE / "results"
REPORT_DIR = HERE / "report"


def read_results(model: str) -> dict[str, dict]:
    path = RESULTS_DIR / f"{model}_results.json"
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {r["id"]: r for r in data.get("results", [])}


def read_meta_dir(path: Path) -> dict[str, dict]:
    out = {}
    if not path.exists():
        return out
    for p in sorted(path.glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            out[d.get("id") or p.stem] = d
        except Exception:
            pass
    return out


def pct(a: int, b: int) -> str:
    if b == 0:
        return "-"
    return f"{a}/{b} ({100.0 * a / b:.1f}%)"


def main() -> None:
    tasks = load_candidates(("L5", "L6", "L7", "L8"))
    by_id = {t["id"]: t for t in tasks}
    preflight = json.loads((HERE / "preflight.json").read_text(encoding="utf-8"))
    res_ref = read_results("reference")
    res_ds = read_results("deepseek")
    res_qw = read_results("qwen")
    test_meta = read_meta_dir(HERE / "tests_meta")
    ref_meta = read_meta_dir(HERE / "references_meta")
    sol_meta_ds = read_meta_dir(HERE / "solutions_meta" / "deepseek")
    sol_meta_qw = read_meta_dir(HERE / "solutions_meta" / "qwen")

    active_ids = [t["id"] for t in tasks if t["level"] in ("L5", "L6")]
    levels = ["L5", "L6", "L7", "L8", "L9"]
    summary_rows = []
    for lvl in levels:
        if lvl == "L9":
            summary_rows.append({"level": "L9", "count": 0, "status": "reserved_no_dataset",
                                 "deepseek": "-", "qwen": "-", "reference": "-"})
            continue
        ids = [t["id"] for t in tasks if t["level"] == lvl]
        row = {
            "level": lvl,
            "count": len(ids),
            "status": next((x["status"] for x in preflight["tasks"] if x["level"] == lvl), "n/a"),
            "deepseek": pct(sum(1 for i in ids if res_ds.get(i, {}).get("pass")), len(ids)) if lvl in ("L5", "L6") else "blocked",
            "qwen": pct(sum(1 for i in ids if res_qw.get(i, {}).get("pass")), len(ids)) if lvl in ("L5", "L6") else "blocked",
            "reference": pct(sum(1 for i in ids if res_ref.get(i, {}).get("pass")), len(ids)) if lvl in ("L5", "L6") else "manual",
            "_ds_n": sum(1 for i in ids if res_ds.get(i, {}).get("pass")),
            "_qw_n": sum(1 for i in ids if res_qw.get(i, {}).get("pass")),
            "_ref_n": sum(1 for i in ids if res_ref.get(i, {}).get("pass")),
        }
        summary_rows.append(row)

    cap_rows = []
    for cap in sorted({c for t in tasks if t["level"] in ("L5", "L6") for c in t["capabilities"]}):
        ids = [t["id"] for t in tasks if cap in t["capabilities"]]
        cap_rows.append({
            "capability": cap,
            "count": len(ids),
            "deepseek": sum(1 for i in ids if res_ds.get(i, {}).get("pass")),
            "qwen": sum(1 for i in ids if res_qw.get(i, {}).get("pass")),
            "reference": sum(1 for i in ids if res_ref.get(i, {}).get("pass")),
        })

    # Test validity / reference pass
    ref_fail = []
    for tid in active_ids:
        m = ref_meta.get(tid) or {}
        if m.get("status") == "parse_error":
            ref_fail.append({"id": tid, "error_type": "parse_error", "detail": str(m.get("error", ""))[:400]})
            continue
        r = res_ref.get(tid)
        if r and not r.get("pass"):
            ref_fail.append({"id": tid, "error_type": r.get("error_type"), "detail": str(r.get("detail", ""))[:400]})
        elif not r:
            ref_fail.append({"id": tid, "error_type": "missing_result", "detail": "no reference grading result"})

    meta_by_model = {
        "reference": ref_meta,
        "deepseek": sol_meta_ds,
        "qwen": sol_meta_qw,
    }
    parse_errors = {}
    error_types = {}
    for name, res in (("deepseek", res_ds), ("qwen", res_qw), ("reference", res_ref)):
        c = collections.Counter()
        pe = []
        meta_map = meta_by_model[name]
        for tid in active_ids:
            m = meta_map.get(tid) or {}
            r = res.get(tid)
            if m.get("status") == "parse_error":
                c["parse_error"] += 1
                pe.append({"id": tid, "error": str(m.get("error", ""))[:240]})
            elif not r:
                c["missing"] += 1
            elif r.get("pass"):
                c["pass"] += 1
            elif r.get("error_type") == "missing_solution" and m.get("status") not in ("ok", None):
                c[str(m.get("status"))] += 1
            else:
                c[r.get("error_type") or "unknown"] += 1
        error_types[name] = dict(c)
        parse_errors[name] = pe

    missing_solutions = {}
    for name, res in (("deepseek", res_ds), ("qwen", res_qw)):
        missing_solutions[name] = [
            tid for tid in active_ids
            if res.get(tid, {}).get("error_type") == "missing_solution"
        ]

    candidate_defects = [
        "候选题集不是正式 Harbor 任务包：`candidates/` 只有题面/验收 JSONL，`tasks/l5`..`tasks/l9` 只有占位 README；本试验的 L5/L6 检查脚本是按题目元数据合成的候选阶段检查，不是正式隐藏测试。",
        "L5-021..L5-030 的题面声称项目目录已提供 data/、fixtures/、mock_providers.py 或 tests，但 candidates/l5.jsonl 只包含题面文本，没有随包文件；本次合成的检查脚本在临时工作区副本中注入了按题面推导的最小 fixture/mock，可能降低或改变这些题的实际难度。",
        "L5-042 的题面声称工作区已有 legacy_users.py、legacy_inventory.py、legacy_orders.py，但候选题包未提供；检查脚本在临时副本中注入了按题面推导的最小遗留模块。",
        "L6-019..L6-024 的题面引用仓库附带的 v1 状态/fixture，但 candidates/l6.jsonl 未附带任何文件；这些题的交付物本身也要求生成 v1 fixture，因此检查把求解方交付的 fixture 产物纳入验证，存在解释不确定性。preflight 共标记 37 道 L5/L6 题存在未随包提供的工作区文件，详见 `preflight.json`。",
        "L7 的 20 道题全部依赖既有 baseline 仓库/工作区，候选包未提供任何文件；`preflight.json` 中 20/20 标记为 `blocked_missing_workspace`。",
    ]
    test_adaptations = [
        "L5-013、L5-022..L5-030、L5-031、L5-037、L5-038、L5-039、L5-042、L5-044、L5-046、L5-047、L6-008、L6-011、L6-012 的合成检查在参考实现自检后做了修正（路径重定向前缀、临时 fixture/遗留模块/mock 注入、Pydantic 类路径处理、响应 status 与显式 success=false 的区分、时间戳/函数签名修正、接受题面允许的两种字段取值、修正 fixture 构造与锚点选择器、接受 stdout/stderr 结构化错误前缀、对齐 readers 列表格式）；L5-026 与 L5-030 还调整了触发配额/容量耗尽路径的测试数据。",
        "L6-001、L6-003、L6-006、L6-022、L6-023、L6-024、L6-026、L6-027 的检查脚本因生成截断/退化为正则片段而重新生成；common.strip_fences 改为选择最长代码围栏，生成脚本改用 AST 校验提取 Python 代码并将截断输出标为 invalid。",
        "L6-001、L6-003、L6-004、L6-006、L6-019、L6-020、L6-022、L6-023、L6-024、L6-028 在参考实现自检后修正了检查脚本缺陷：架构方向/插件扫描/路径、get_help 缓存/后端发现/迁移参数、--db 状态参数识别与 worker 候选顺序、错误输出路径选项误匹配/审计删除范围、重复健康失败 incident 计数（接受去重为 1 条或记录 2 条唯一事件）、list 输出同时含 tasks/jobs 别名时重复计数、SQL fixture 物化与超大 CLI 参数、快照 ID/临时目录计数、detected=false/lock PID/v2 标记、JSON v1 fixture 与状态文件支持、全局变量声明与 JSON 错误码接受。",
        "参考实现阶段：L6-004、L6-006、L6-026、L6-027、L6-028、L6-029、L6-030 的参考输出曾因 API 截断/解析失败缺失，后以 effort=medium、max_tokens=131072 重新生成；当前 references_meta 80/80 为 ok（无参考输出解析失败）。",
    ]
    residual_issues = [
        "L5-009（参考实现缺陷）：参考实现的 audit.depends_on 未包含 backup-expiry 终止任务，earliest_day/estimated_closure_day 计算（8 vs 32）与题面定义不一致；检查保持不变。",
        "L5-024（参考实现缺陷）：参考实现未按题面先依次耗尽当前工具 fallback 列表再尝试其余候选，顺序为 [A,F1,R,F2] 而非 [A,F1,F2,...]。",
        "L5-026/L5-028/L5-029/L5-034/L5-035（参考实现缺陷）：参考实现自带的 pytest/unittest 自测失败，属于参考实现自身不完整或 bug，检查按正常失败记录。",
        "L6-020（参考实现缺陷）：参考实现 scheduler.py 使用 updated_at 列而 schema 为 updated_at_ms，导致迁移后运行报 no such column: updated_at。",
        "L6-025（参考实现不完整）：参考实现仅生成 4 个 Python 文件，缺少 flowforge/__main__.py 与完整 migrate/replay CLI，无法按题面运行 python -m flowforge。",
        "L6-026/L6-027（参考实现不完整）：参考实现 __main__.py 引用不存在的 .cli 模块，且缺少 README/ADR/测试等交付物。",
        "L6-029（参考实现缺陷 + 场景字段歧义）：参考实现 timeline 分支未处理 query 动作，且场景访问频率字段与检查脚本使用的 access_pattern/access_schedule 约定不一致，导致 query_count=0、tier_transitions=0。",
        "L6-030（参考实现缺陷）：参考实现 cachectl.runtime 无法导入 _percentile，replay 启动即报错。",
        "L6-021（测试/参考解释歧义）：参考实现提供 fixtures/v1/records.json + python -m segstore.fixture 物化器，而非预物化 v1 段目录；检查无法通用地调用参考实现私有物化命令，暂记录为未解决。",
        "L6-004（未解决测试/参考差异）：参考实现无 --now 模拟时钟参数（仅 clock-file/部分环境变量），导致依赖 now 注入的租约/GC 检查无法按预期过期；另有对象元数据、自动回收策略与 workspace 污染相关检查失败，未逐项判定为参考缺陷或检查过严。",
        "L6-005（参考实现缺陷/限制）：参考实现未能观察到 FIFO 背压（队列上限/背压指标路径），且 exporter 插件启动崩溃时直接使 run 失败而未隔离其他并行 exporter。",
        "L6-028（未解决测试/参考语义差异）：参考实现自动合并生成 1 个段而非大量分段，metrics 字段命名与检查要求的能力类别不一致，replay 场景字段约定不一致导致 disk pressure/migration resume 指标为 0；测试已修正 UnboundLocalError 与结构化 JSON 错误码接受，其余未逐项判定。",
    ]

    l8_ids = [t["id"] for t in tasks if t["level"] == "L8"]
    l7_ids = [t["id"] for t in tasks if t["level"] == "L7"]
    l8_gate = None
    gate_path = REPORT_DIR / "l8_pre_gate.json"
    if gate_path.exists():
        try:
            l8_gate = json.loads(gate_path.read_text(encoding="utf-8"))
        except Exception:
            l8_gate = None
    l8_meta_path = HERE / "solutions_meta" / "deepseek" / "L8-001.json"
    l8_meta = None
    if l8_meta_path.exists():
        try:
            l8_meta = json.loads(l8_meta_path.read_text(encoding="utf-8"))
        except Exception:
            l8_meta = None

    summary = {
        "generated_at": now_iso(),
        "candidate_counts": {lvl: len([t for t in tasks if t["level"] == lvl]) for lvl in ("L5", "L6", "L7", "L8")},
        "levels": [{k: v for k, v in r.items() if not k.startswith("_")} for r in summary_rows],
        "capabilities": cap_rows,
        "error_types": error_types,
        "parse_errors": parse_errors,
        "reference_validation_failures": ref_fail,
        "residual_issues": residual_issues,
        "candidate_defects": candidate_defects,
        "test_adaptations": test_adaptations,
        "missing_solutions": missing_solutions,
        "l7_blocked_reason": "all 20 L7 candidate prompts assume a pre-existing repository/workspace (source, baseline tag, fixtures, tests) that is not shipped in candidates/ or tasks/l7/",
        "l8_status": "manual/expert review required; no automated pass/fail in this candidate trial",
        "l9_status": "reserved by RFC-0002; candidates/l9.jsonl and tasks/l9 tests do not exist",
        "l8_attempt": {
            "model": "deepseek-flash",
            "effort": "high",
            "protocol": "single-turn file-map JSON (candidate-stage smoke attempt, not formal)",
            "meta": l8_meta,
            "pre_gate": l8_gate,
        },
        "notes": [
            "Candidate-stage trial only; synthesized acceptance tests are not official hidden tests.",
            "L5/L6 solver saw only task prompt; acceptance and reference answer were hidden.",
            "Synthesized checks were generated from prompt+acceptance+answer with a separate DeepSeek call.",
        ],
    }
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    (REPORT_DIR / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = []
    lines.append("# intelligence-bench L5–L9 候选题测试报告（候选阶段）")
    lines.append("")
    lines.append(f"- 生成时间：`{summary['generated_at']}`")
    lines.append("- 状态：**候选阶段试跑，不是正式评测成绩**")
    lines.append("- 范围：L5（50）、L6（30）、L7（20）、L8（1）、L9（0，预留）")
    lines.append("")
    lines.append("> 本试验只对 L5/L6 执行了模型解题与自动检查；L7 缺少题目依赖的既有仓库/工作区，L8 需专家评审，L9 按 RFC-0002 预留无数据集。详细证据见各节。")
    lines.append("")
    lines.append("## 1. 总体结果")
    lines.append("")
    lines.append("| 层级 | 题量 | 状态 | deepseek-flash (effort=high) | qwen3.8-27b | 参考实现/测试自检 |")
    lines.append("|---|---:|---|---:|---:|---:|")
    for r in summary_rows:
        lines.append(f"| {r['level']} | {r['count']} | {r['status']} | {r['deepseek']} | {r['qwen']} | {r['reference']} |")
    lines.append("")
    lines.append("说明：L5/L6 通过率按 `pass / 该层全部题数` 计算；JSON 解析失败、输出截断、检查脚本超时均记为未通过。参考实现由生成验收脚本的同一模型在给定验收条件与参考语义下完成，仅用于验证合成检查是否可满足，不代表模型正式能力。")
    lines.append("")
    lines.append("### 候选题缺陷与测试适配（重要）")
    lines.append("")
    for x in candidate_defects:
        lines.append(f"- {x}")
    lines.append("")
    for x in test_adaptations:
        lines.append(f"- {x}")
    lines.append("")
    lines.append("## 2. 能力细分（L5–L6）")
    lines.append("")
    lines.append("| 能力 | 题量 | DeepSeek | Qwen | 参考实现 |")
    lines.append("|---|---:|---:|---:|---:|")
    for r in cap_rows:
        lines.append(f"| {r['capability']} | {r['count']} | {r['deepseek']}/{r['count']} | {r['qwen']}/{r['count']} | {r['reference']}/{r['count']} |")
    lines.append("")
    lines.append("## 3. 错误类型")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(error_types, ensure_ascii=False, indent=2))
    lines.append("```")
    lines.append("")
    lines.append("### API 输出解析/截断失败")
    lines.append("")
    any_pe = False
    for name, pe in parse_errors.items():
        if pe:
            any_pe = True
            ids = "、".join(f"`{x['id']}`" for x in pe)
            lines.append(f"- {name}（{len(pe)} 题）：{ids}")
    if not any_pe:
        lines.append("- 无")
    lines.append("")
    lines.append("### 缺失参考文档/无有效文件映射")
    lines.append("")
    any_ms = False
    for name, ids in missing_solutions.items():
        if ids:
            any_ms = True
            lines.append(f"- {name}（{len(ids)} 题）：" + "、".join(f"`{x}`" for x in ids))
    if not any_ms:
        lines.append("- 无")
    lines.append("")
    lines.append("## 4. 测试有效性自检")
    lines.append("")
    if ref_fail:
        lines.append(f"参考实现未完成或未通过 {len(ref_fail)} 道（含输出截断/JSON 解析失败的题目）；这些情况可能来自合成检查过严、验收条件歧义或参考实现自身不完整：")
        lines.append("")
        for x in ref_fail[:30]:
            lines.append(f"- `{x['id']}` ({x['error_type']}): {x['detail']}")
        if len(ref_fail) > 30:
            lines.append(f"- 其余 {len(ref_fail)-30} 条见 `report/summary.json`")
    else:
        lines.append("参考实现在全部完成评分的题目上通过（见上表）；仍不能证明合成检查等价于正式隐藏测试。")
    lines.append("")
    lines.append("### 已知遗留问题判定（参考实现缺陷 / 检查与题面歧义）")
    lines.append("")
    for x in residual_issues:
        lines.append(f"- {x}")
    lines.append("")
    lines.append("## 5. L7–L9 说明")
    lines.append("")
    lines.append("### L7（全部 blocked）")
    lines.append("")
    lines.append(summary["l7_blocked_reason"])
    lines.append("")
    lines.append("已核对 20/20 道 L7 prompt 都要求接手一个既有仓库/工作区（含 baseline 标签、已有源码、测试、样例数据、遥测/工单材料等），但候选 JSON 只有题面文本，`tasks/l7/` 只有占位 README，没有任何可执行环境。因此无法在缺省候选题上复现 L7 验收；需要先为每题补充 baseline 仓库或改为自包含任务，再进入测试。")
    lines.append("")
    lines.append("### L8（需人工/专家评审；单次模型尝试仅做预检）")
    lines.append("")
    lines.append("L8-001 是原创研究题，验收包含证明可机检证书、性能门槛和两名评审的新颖性/严谨性/可复现性/显著性判定；当前没有正式自动评测器，无法给出可信自动通过率。")
    if l8_gate:
        lines.append("")
        lines.append("本次候选题阶段对 L8-001 做了一次 DeepSeek-V4.1-Flash（effort=high）单次文件映射尝试，并运行了自建预检（不是 L8 正式评分）：")
        for c in l8_gate.get("checks", []):
            lines.append(f"- `{c['name']}`：{'通过' if c.get('pass') else '失败'}" + (f"（{c.get('detail','')[:200]}）" if c.get('detail') else ""))
        lines.append("")
        lines.append("该预检只覆盖交付物存在性、源码静态离线约束、`solve_mis` 在小型独立图集上的精确性，以及提交自带的证书检查脚本能否运行；理论证明链条、证书新颖性、隐藏基准性能门槛与两名专家评审均未验证。因此即使预检通过也不得视为 L8 通过；本次预检本身在证书自检项失败。")
    lines.append("")
    lines.append("### L9（预留）")
    lines.append("")
    lines.append("按 RFC-0002 与 `tasks/l9/README.md`，L9 仅保留定义、无正式数据集与评测方法；无 `candidates/l9.jsonl`，本次不评测。")
    lines.append("")
    lines.append("## 6. 限制")
    lines.append("")
    lines.append("- 候选题集不是正式 Harbor 任务包；本报告不是正式评测结果。")
    lines.append("- L5/L6 的自动检查由 LLM 依据题面/验收/参考语义合成，未经过人工逐题审计，可能过严或过松；参考实现自检仅能排除明显不可满足的检查。")
    lines.append("- L5/L6 题目要求工作区实现；本次给模型的协议是单次返回完整文件映射 JSON，不提供多轮工具/调试环境，和正式 L5–L7 多步执行设定存在差距。")
    lines.append("")
    (REPORT_DIR / "report.md").write_text("\n".join(lines), encoding="utf-8")
    print("wrote", REPORT_DIR / "summary.json", "and", REPORT_DIR / "report.md")
    for r in summary_rows:
        print(r["level"], r["count"], r["status"], r["deepseek"], r["qwen"], r["reference"])


if __name__ == "__main__":
    main()
