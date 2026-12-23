# protoevolve

`protoevolve` 是一个仅使用 Python 3 标准库、可离线运行的协议演进规划、校验与滚动执行工具。

## 命令

```bash
python -m protoevolve plan \
  --fleet examples/fleet.json \
  --protocols examples/protocols.json \
  --policy examples/policy.json \
  --out plan.json

python -m protoevolve validate --plan plan.json

python -m protoevolve rollout \
  --plan plan.json \
  --state rollout_state.json \
  --window 1 \
  --out event.json
```

`rollout` 必须从窗口 1 开始按顺序执行，重复执行已完成的窗口会返回状态文件中记录的事件，不会再次修改状态。状态文件和事件文件均使用临时文件、`fsync` 和 `os.replace` 原子写入。

## 规划语义

- 每个可升级客户端通过 `upgrade_to` 最短路径到达 `target_version`。
- 使用确定性最大流调度，在每窗口容量和客户端截止窗口约束下分配协议跳跃。
- 新到达的协议版本在同一窗口进入 `supported`。
- 不再使用的协议版本至少保留一个完整安静窗口后才能进入 `retired`。
- 输出 JSON 使用稳定键序和固定缩进，相同输入重复运行字节一致。

## 失败码

- 参数、JSON 或字段错误：退出码 2，`INVALID_INPUT:`
- 引用不存在的协议版本：退出码 2，`UNKNOWN_VERSION:`
- 没有到目标版本的升级路径：退出码 2，`UNREACHABLE_CLIENT:`
- 截止时间或容量无法满足：退出码 2，`INFEASIBLE_PLAN:`
- 计划校验失败：非零退出码，`INVALID_PLAN:`
