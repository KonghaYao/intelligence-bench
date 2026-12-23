# ADR 0001: 模块边界与依赖方向

## 状态

已采纳。

## 背景

原同步脚本把调度、源读取、目标写入和状态拼接在一起。每增加一种数据源都要修改核心，且进程重启会丢失同步位点。需要让核心只依赖抽象端口，具体实现通过组合根注入。

## 包划分

- `synccore.contracts`：记录模型、端口协议、错误类型、插件注册表和原子文件工具。
- `synccore.core`：配置迁移、任务状态机、任务编排和架构守卫。
- `synccore.storage`：检查点、任务状态与幂等记录的持久化实现。
- `synccore.adapters`：本地目标等基础设施适配器。
- `synccore.plugins`：具体数据源插件。
- `synccore.cli`：命令行解析和组合根；`synccore.__main__` 只负责入口。

## 依赖方向

```text
contracts <- core
contracts <- storage
contracts <- adapters
contracts <- plugins
all -> cli（组合根）
```

更精确地说：

- `contracts` 只依赖自身和标准库。
- `core` 只允许依赖 `core` 与 `contracts`，不得导入 `plugins`、`adapters`、`storage` 或 `cli`。
- `storage`、`adapters`、`plugins` 只允许依赖自身与 `contracts`。
- `cli` 是组合根，可以依赖所有层并注入具体实现。
- 所有模块依赖必须无环。

`python -m synccore check-architecture` 使用 AST 解析所有 `synccore` 源文件的 import，建立模块图并执行越界边检查和环检测。

## 插件注册

插件通过 `contracts.ports.SourcePlugin` / `TargetPlugin` 契约接入。组合根中的 `PluginRegistry` 负责按名称或 `module:Class` / `file.py:Class` 解析和注册插件。核心只接收已经构造好的源与目标端口对象，不参与具体插件加载。

## 错误语义

- 配置错误、状态 schema 错误、插件加载错误：进程返回 1，并给出错误类型和消息。
- 任务插件执行异常：将对应任务状态转为 `failed` 并记录 `error`，其他任务状态不变，进程返回 1。
- 故障注入点：在目标写入完成、检查点提交之前抛出 `FaultInjected`，将当前任务记为 `failed`，保留旧检查点，进程返回 2。下次运行可从旧检查点恢复。
- 架构违规或导入环：`check-architecture` 返回 1，并输出违规边或环路径。
