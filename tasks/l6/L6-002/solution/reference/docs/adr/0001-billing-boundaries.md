# ADR 0001：账单边界与依赖方向

## 决策

系统按 `domain`、`ports`、`ingestion`、`rating`、`ledger`、`quota`、`audit`、`adapters`、`cli` 分层。

- `domain` 只包含租户、事件、金额、规则版本、账本分录和审计记录等纯模型，不得导入任何基础设施或其他业务模块。
- `ports` 定义规则端口、事件存储端口、账本存储端口、账本投影端口和审计端口，允许依赖 `domain`。
- `ingestion` 只校验事件并登记去重键，不直接修改余额。
- `rating` 只通过规则端口获取规则并计算费用，不写账本。
- `ledger` 拥有分录、调整分录、余额投影和追加约束；不得导入 `rating`、`ingestion`、`quota` 或具体适配器。
- `quota` 只通过账本投影端口读取余额。
- `adapters` 实现端口，依赖 `ports` 和 `domain`。
- `cli` 是组合根，可以导入各服务和适配器。

## 检测

`python -m billing check-boundaries` 使用 AST 分析导入关系，输出顶层依赖图并检测：

1. `domain` 被基础设施或其他模块反向导入；
2. `ledger` 依赖 `rating` 具体实现；
3. 任意模块循环依赖。

任何一项失败均返回非 0。
