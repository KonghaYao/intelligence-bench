# ci-dispatcher

一个只使用 Python 3 标准库的测试任务分片与 CI runner 派发器。

## 使用

```bash
python -m ci_dispatcher.cli plan \
  --runners fixtures/runners.json \
  --jobs fixtures/jobs.json \
  --out plan.json
```

省略 `--out` 时，计划 JSON 输出到标准输出。

也可以直接导入：

```python
from ci_dispatcher import plan

result = plan(runners, jobs)
```

## 功能

- 在允许范围内枚举分片数，并均衡分配每个作业的测试数。
- 校验 runner 在线状态、标签、OS/架构、GPU、CPU、内存、槽位和时间窗口。
- 按依赖顺序调度，检查依赖作业完成时间。
- 识别依赖环，以及被依赖环阻塞的作业。
- 区分 `dependency_cycle`、`dependency_failed` 和 `no_feasible_runner`。
- 以总费用优先、最晚完成时间次优选择可行方案。
- 输出稳定排序，且不修改输入对象。

## 测试

```bash
pytest -q tests
```
