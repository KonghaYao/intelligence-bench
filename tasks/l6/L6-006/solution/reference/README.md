# policy-core

`policy-core` 是一个仅使用 Python 3 标准库的规则包编译器、纯函数求值器与审计状态工具。核心分层为：

- `policy.domain`：AST、值工具、规则模型、结构化错误。
- `policy.compiler`：v1/v2 版本解析、兼容层、迁移工具。
- `policy.evaluator`：纯函数求值与资源预算，不进行 I/O，不导入存储、CLI 或扩展加载器。
- `policy.ports`：存储、时钟、扩展函数端口。
- `policy.adapters`：文件/SQLite 状态存储、规则包读取、系统时钟。
- `policy.extensions`：白名单 manifest 扩展函数加载器。
- `policy.cli`：命令行入口。

## 快速开始

架构检查：

```bash
python -m policy check-architecture
```

校验规则包：

```bash
python -m policy validate --package examples/v1_adult_ops.json
python -m policy validate --package examples/v2_adult_ops.json
```

评估黄金样例：

```bash
python -m policy evaluate --package examples/v1_adult_ops.json --input '{"age":20,"role":"ops"}'
python -m policy evaluate --package examples/v2_adult_ops.json --input examples/input_age20_roleops.json
python -m policy evaluate --package examples/v2_adult_ops.json --input '{"age":17,"role":"ops"}'
python -m policy evaluate --package examples/v2_adult_ops.json --input examples/input_age18_admin.json
```

前两组允许输入决策为 `allow`，不匹配输入返回结构化 `NO_MATCH` 错误且退出码非 0。

## 资源限制

规则包可声明：

```json
{
  "limits": {
    "max_steps": 100,
    "max_depth": 8,
    "max_output_size": 256
  }
}
```

也可用 `--max-steps`、`--max-depth`、`--max-output-size` 覆盖。超限返回 `LIMIT_EXCEEDED`：

```bash
python -m policy evaluate --package examples/v2_limit_depth.json --input '{"age":20}'
python -m policy evaluate --package examples/v2_limit_steps.json --input '{"age":20}'
python -m policy evaluate --package examples/v2_limit_output.json --input '{"age":20}'
```

## 审计、幂等与重放

传入 `--decision-id`、`--audit` 或 `--fail-audit` 时，评估成功会先写决策日志，再按 `decision_id` 幂等追加审计。未传这些参数时 `evaluate` 是纯评估，不写状态。

```bash
STATE=/tmp/policy-file-state.json
python -m policy evaluate --package examples/v1_adult_ops.json \
  --input '{"age":20,"role":"ops"}' --decision-id d1 --store file:$STATE
python -m policy audit --store file:$STATE
```

重复相同 `decision_id` 不会产生重复审计。模拟审计写入中断：

```bash
python -m policy evaluate --package examples/v1_adult_ops.json \
  --input '{"age":20,"role":"ops"}' --decision-id d2 --store file:$STATE --fail-audit || true
python -m policy replay --store file:$STATE
python -m policy replay --store file:$STATE
```

最终审计记录数与成功决策数一致且 id 唯一。若手动从状态快照删除审计项，`replay` 也会从决策日志补回。

文件与 SQLite 后端通过同一状态端口切换，evaluator 不需要修改：

```bash
python -m policy evaluate --package examples/v1_adult_ops.json \
  --input '{"age":20,"role":"ops"}' --decision-id s1 --store sqlite:/tmp/policy-state.db
python -m policy audit --store sqlite:/tmp/policy-state.db
python -m policy replay --store sqlite:/tmp/policy-state.db
```

## v1 到 v2 迁移

```bash
python -m policy migrate examples/v1_adult_ops.json -o /tmp/v2.json
python -m policy validate --package /tmp/v2.json
python -m policy evaluate --package examples/v1_adult_ops.json --input examples/input_age20_roleops.json
```

迁移两次得到相同规则包。原 v1 包仍可通过兼容层评估，且与迁移后的 v2 语义一致。已迁移 v2 包再次执行迁移会原样返回。

## 扩展函数

manifest 必须声明名称、参数、返回值，并设置 `whitelisted: true`。示例：

```json
{
  "name": "double",
  "module": "double_plugin.py",
  "callable": "double",
  "entrypoint": "double_plugin.py:double",
  "parameters": [{"name": "value", "type": "number"}],
  "returns": {"type": "number"},
  "whitelisted": true
}
```

加载并调用：

```bash
python -m policy evaluate --package examples/v2_extension_double.json \
  --input '{"n":3}' --manifest plugins/double_manifest.json
```

未声明或未加入白名单的函数返回 `UNKNOWN_EXTENSION`。核心模块只持有 `policy.ports.extensions.ExtensionPort`，不导入具体插件。

## 状态迁移与旧快照

旧文件快照（如 `examples/legacy_state_v0.json`）在读取时自动规范化，也可显式迁移：

```bash
python -m policy migrate-state --store file:examples/legacy_state_v0.json
```

SQLite 打开时同样会识别并升级缺失的 schema version 元数据。

## 测试

```bash
python -m unittest discover -s tests -v
```
