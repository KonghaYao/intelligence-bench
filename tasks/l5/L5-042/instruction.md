场景：工作区已有三个团队遗留模块 `legacy_users.py`、`legacy_inventory.py`、`legacy_orders.py`，它们缺少业务校验：
- `legacy_users.UserStore`：`add(user_id, email, name)`、`get(user_id)` 返回 dict 或 None、`list()` 返回 dict 列表、`delete(user_id)` 返回布尔；允许重复邮箱与重复 user_id 覆盖。
- `legacy_inventory.Inventory`：`set_stock(sku, qty)`、`get_stock(sku)` 返回整数、`adjust(sku, delta)`；允许负库存与隐式创建 sku。
- `legacy_orders.OrderLedger`：`create(order_id, user_id, items)`，`items` 为 `{sku, qty}` 数组；`cancel(order_id)` 返回布尔；`get(order_id)` 与 `list()`；允许重复 order_id 覆盖，也不校验用户和库存。

请在不修改这三个遗留模块的前提下，用 Python 3.11 标准库实现集成包 `shopcore`，把三者组合成具备事务一致性与最终验收能力的订单服务。

交付接口与语义：
- `shopcore.service.ShopService(users, inventory, ledger)` 提供 `create_user(user_id, email, name)`、`delete_user(user_id)`、`restock(sku, qty)`、`place_order(order_id, user_id, items)`、`cancel_order(order_id)`、`snapshot()`。校验失败抛出 `shopcore.errors.ShopError`，`code` 取值仅限 `INVALID_INPUT`、`DUPLICATE_USER`、`DUPLICATE_EMAIL`、`USER_NOT_FOUND`、`DUPLICATE_ORDER`、`ORDER_NOT_FOUND`、`ORDER_NOT_CANCELLABLE`、`INSUFFICIENT_STOCK`、`USER_HAS_OPEN_ORDERS`。
- `create_user` 要求 user_id、name 非空，email 形如含 `@` 且无空白，重复邮箱比较忽略大小写与首尾空白；`delete_user` 仅在该用户没有 `open` 订单时允许。
- `restock` 要求 qty 为正整数并累加库存；`place_order` 要求用户存在、订单号未占用、items 非空且每项 qty 为正整数，并一次性检查全部 sku 库存；任一 sku 不足时报错且不得改变任何库存与订单；成功时一次性扣减全部库存并创建 `status=open` 的订单。
- `cancel_order` 仅对 `open` 订单有效，取消时恢复对应库存并标记 `cancelled`；重复取消报 `ORDER_NOT_CANCELLABLE`。
- `snapshot()` 返回 `{users: 按 user_id 升序的 [{user_id,email,name}], stock: 按 sku 升序的 {sku: 数量}, orders: 按 order_id 升序的 [{order_id,user_id,status,items}], invariants: [{name,passed,detail}]}`；必须保证所有 sku 库存非负，且每个 sku 满足「当前库存 + 所有 open 订单中该 sku 数量之和 == 累计 restock 数量」。

集成验收入口：`python -m shopcore e2e --scenario <scenario.json> --out <report.json>`。`scenario.json` 含 `steps` 数组，每项 `{op, args, expect}`，`op` 为上述六个方法名，`args` 为对象，`expect` 取 `ok` 或 `error:<CODE>`。按顺序执行，若抛出 ShopError 则记录其 code，结果与 expect 不符时该步 `passed=false` 但继续执行后续步骤。报告格式：`{steps: [{index, op, status: ok|error, code, expected, passed}], passed: 布尔, snapshot: 不含 invariants 字段的快照, invariants: [{name,passed,detail}]}`。全部步骤命中预期且全部不变量成立时退出码 0，否则退出码 1；scenario 结构非法（缺字段、未知 op、非法 expect）时退出码 2 且不写报告。报告不得含时间戳，相同输入字节一致。

交付物为 `shopcore` 包、`__main__.py` 与最少使用说明，并附带基于工作区遗留模块的自测；不要只提交伪代码。
