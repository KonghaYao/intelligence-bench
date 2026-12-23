# synccore

`synccore` 是一个仅使用 Python 3 标准库的数据同步工具，采用契约、核心、存储、适配器、插件和 CLI 分层。

## 运行环境

- Python 3.8+
- 不访问网络
- 从仓库根目录执行

## 架构检查

```bash
python -m synccore check-architecture
```

正常时返回 0 并输出模块依赖方向；如果核心依赖了插件、适配器，或存在模块导入环，返回非 0 并输出违规边或环。

## 无故障运行

仓库附带示例：

```bash
python -m synccore run --config examples/v1_config.json --state .synccore-state.json --once
```

目标文件是 JSON Lines，每行一个同步记录：

```json
{"id":"1","task_id":"example-task","value":"alpha"}
```

目标适配器按 `(task_id, id)` 幂等写入，并使用临时文件加原子替换，因此写入完成但检查点未提交时重启不会产生重复记录。

## 故障注入与恢复

在 v1 配置中加入：

```json
"fault_after_write_before_commit": 3
```

或在 v2 配置的 `options` 中加入同名键。系统在写入第 3 条记录之后、提交该记录的检查点之前以非 0 状态退出。再次执行同一命令会从最后已提交位点继续，并通过目标幂等键跳过已写入但未提交的记录。

已完成任务再次执行是 no-op，目标文件不会被重写。

## 配置迁移

v1 平铺格式仍可直接运行，运行时自动在内存中迁移到 v2。也可以显式迁移：

```bash
python -m synccore migrate-config --input examples/v1_config.json --output /tmp/config-v2.json
```

迁移器按 schema 版本逐级转换；对已经是 v2 的配置重复迁移结果不变。输出使用稳定的 JSON 排序格式。

v2 示例：

```json
{
  "schema_version": 2,
  "task_id": "task-a",
  "source": {
    "plugin": "local_file",
    "options": {
      "path": "source.json",
      "id_field": "id",
      "value_field": "value",
      "format": "json"
    }
  },
  "target": {
    "plugin": "local_target",
    "options": {"path": "target.jsonl"}
  },
  "options": {}
}
```

## 扩展插件

源插件契约是 `synccore.contracts.ports.SourcePlugin`：构造函数接收一个 options 映射，提供 `read()` 方法并产出 `RecordRecord`。目标插件契约是 `TargetPlugin`，提供 `write(task_id, record) -> bool`，返回是否实际写入。

新增源插件只需使用现有契约，不需要修改核心。例如创建 `my_plugin.py`：

```python
from synccore.contracts.models import Record

class MySource:
    def __init__(self, options):
        self.options = options

    def read(self):
        for i in range(int(self.options.get("count", 2))):
            yield Record(key=str(i), value="item-" + str(i))
```

在 v2 配置中使用模块路径或文件路径引用：

```json
"source": {
  "plugin": "/absolute/path/my_plugin.py:MySource",
  "options": {"count": 2}
}
```

也支持 `package.module:ClassName`。插件由 CLI 组合根中的 `PluginRegistry` 按契约注册和实例化；核心不导入任何具体实现。

内置第二个源插件是 `synccore.plugins.simulated_source:SimulatedSourcePlugin`，它只依赖契约，用于展示扩展方式。配置中可通过完整模块路径引用。

## 多任务与失败隔离

任务由 `task_id` 区分。多个任务的配置可以使用同一个 `--state` 文件（或已存在目录，此时状态文件为目录下的 `state.json`）。状态更新使用文件锁、临时文件、`fsync` 和 `os.replace`。某个任务插件抛出异常时，只把该任务标记为 `failed`，其他任务的检查点不受影响。

## 状态模型

状态文件包含：

- `schema_version`: 当前为 1
- `tasks.<task_id>.status`: `pending | running | done | failed`
- `tasks.<task_id>.checkpoint`: `position` 与 `last_key`
- `tasks.<task_id>.idempotency`: 幂等键到位置的映射
- `tasks.<task_id>.error`: 最近一次错误

## 自动化测试

```bash
python -m unittest discover -s tests -v
```

测试覆盖架构检查、v1 运行、故障恢复、重复执行哈希不变、配置迁移幂等、外部插件扩展以及多任务失败隔离。
