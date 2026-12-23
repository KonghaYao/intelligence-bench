# transcode-dispatch

纯 Python 3.11 标准库实现的视频转码任务派发器。

## 使用

```bash
python -m transcode_dispatch.cli plan \
  --nodes data/nodes.json \
  --storages data/storages.json \
  --jobs data/jobs.json \
  --out /tmp/plan.json
```

不传 `--out` 时将结果输出到标准输出。配置非法时函数抛出 `ValueError`，CLI 返回退出码 2。

## Python API

```python
from transcode_dispatch import plan_transcode

result = plan_transcode(nodes, storages, jobs)
```

## 规则摘要

- 作业按优先级、到达时间、输入顺序依次规划。
- 仅选择满足在线、编解码器、分辨率、GPU、CPU、带宽要求的节点。
- 存储必须与节点同区域、online、位于 `allowed_regions` 且容量充足。
- 在节点并发上限内选择最早可行开始时间，并满足 deadline。
- 在满足成本上限的组合中选择总成本最小者，同成本按 `(start_minute, node.id, storage.id)` 排序。
- 未派发原因包括 `no_matching_node`、`no_matching_storage`、`sla_infeasible`、`storage_capacity_exhausted`、`cost_exceeded`。

## 测试

```bash
pytest -q tests
```
