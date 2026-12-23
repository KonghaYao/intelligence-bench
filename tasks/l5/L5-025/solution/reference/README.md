# etl_placement

多区域 ETL 作业派发器，仅使用 Python 3 标准库。

## 使用

```bash
python -m etl_placement.cli plan \
  --datasets data/datasets.json \
  --resources data/resources.json \
  --jobs data/jobs.json \
  --out plan.json
```

省略 `--out` 时，计划 JSON 输出到标准输出。

## 规则

- 按依赖拓扑顺序处理作业；就绪作业按优先级升序和输入顺序确定性选择。
- 强制检查 data residency、PII 区域、计算规格、SLA、预算、compute max_jobs 与 storage 累计容量。
- 在合规组合中选择总成本最低者；同成本按 compute id 和 storage id 字典序决定。
- 环内及被环阻塞的作业标记为 `dependency_cycle`；依赖失败标记为 `dependency_failed`。
- 其余未派发原因严格按 no_matching_compute、compliance_blocked、compute_capacity_exhausted、no_matching_storage、storage_capacity_exhausted、cost_or_sla_exceeded 的优先级判定。

## Python API

```python
from etl_placement import plan

result = plan(datasets, resources, jobs)
```

`plan` 不修改入参。配置缺字段、非正存储容量或引用未知数据集时抛出 `ValueError`；CLI 对这些错误返回退出码 2。

## 测试

```bash
pytest -q tests
```
