# otatrain

`otatrain` 是一个仅使用 Python 3 标准库、离线运行的 OTA 版本列车规划、校验、执行与回滚工具。

## 命令

```bash
python -m otatrain plan \
  --fleet examples/fleet.json \
  --firmware examples/firmware.json \
  --policy examples/policy.json \
  --out schedule.json

python -m otatrain validate \
  --schedule schedule.json \
  --fleet examples/fleet.json \
  --firmware examples/firmware.json \
  --policy examples/policy.json

python -m otatrain apply \
  --schedule schedule.json \
  --journal journal.json \
  --window 2026Q1 \
  --out event.json

python -m otatrain rollback \
  --schedule schedule.json \
  --journal journal.json \
  --batch b-2026Q2-cn-1_1-2_0 \
  --current-window 2026Q3 \
  --out rollback.json
```

## 排程与计划格式

- 固件升级图由每个 release 的 `upgrade_to` 定义，单跳边还携带目标版本的 `rollback_to` 信息。
- 对每台设备在升级图上求最短合法路径；critical 设备在策略要求时只使用目标版本可回滚到来源版本的边。
- 按 deadline 与设备 id 的字典序进行确定性分配，受每个窗口、每个地区的容量限制。
- 批次按窗口、地区、来源版本、目标版本聚合，并按批次 id 排序。
- `schedule.devices[].path` 记录完整版本序列，从设备的当前版本开始，到最后的目标版本结束。
- 计划还附带 `firmware` 元数据，使 `apply` 和 `rollback` 在题面规定的参数下仍可执行版本与回滚检查。

## Journal 与原子写入

- `journal.json` 保存已执行窗口、批次、设备当前版本、各窗口事件和回滚历史。
- `apply` 只允许推进下一个未执行窗口；已执行窗口的重复调用是幂等的，只返回已记录事件且不改写 journal。
- `rollback` 仅允许回滚资格为真、固件支持回退且未超过 `rollback_until_window` 的批次。
- 所有成功文件写入均使用同目录临时文件加 `os.replace` 原子替换；失败时不会创建或改写输出文件和 journal。

## 错误前缀

- 计划输入/约束错误：`INVALID_INPUT:`、`UNKNOWN_VERSION:`、`UNREACHABLE_VERSION:`、`INFEASIBLE_SCHEDULE:`，退出码为 2。
- 校验错误：`INVALID_SCHEDULE:`。
- 回滚错误：`INVALID_BATCH:`、`ROLLBACK_EXPIRED:`、`ROLLBACK_UNSUPPORTED:`。

## 示例

`examples/` 中包含题面四季度场景的固件、设备和策略文件。
