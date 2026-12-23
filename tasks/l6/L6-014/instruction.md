背景：单机多进程任务执行框架 leaseq 需要支持多 worker 进程、跨会话重启、崩溃任务接管、幂等入队、重试与死信队列。所有持久状态保存在一个 SQLite 文件中，各次命令之间不共享内存。

环境：Python 3.11 标准库（含 sqlite3），禁止联网和第三方库。实现包 leaseq，提供以下 CLI：
- `python -m leaseq init --db <path>`
- `python -m leaseq enqueue --db <path> --type <name> --payload-json <json> --idempotency-key <key> [--max-attempts N]`
- `python -m leaseq worker --db <path> --name <worker> [--once | --loops N]`
- `python -m leaseq submit --db <path> --id <task_id> --owner <worker> --token <int> --result-json <json>`
- `python -m leaseq inspect --db <path> --json`
- `python -m leaseq requeue --db <path> --id <task_id>`
- `python -m leaseq reap --db <path>`

时间与租约：环境变量 `LEASEQ_NOW`（整数 epoch 秒）覆盖当前时间，验收不会真实 sleep；未设置时使用系统时间。租约秒数取环境变量 `LEASEQ_LEASE_SECONDS`（默认 30）。任务表结构由实现设计，但 inspect 输出必须包含约定字段。

worker 内置任务类型：
- echo：成功，result 为只含键 echo 的对象，值为原 payload。
- flaky：attempts 为奇数时抛出 RuntimeError，为偶数时成功，result 为只含键 attempts 的对象。
- fail：每次尝试都抛出 RuntimeError。
- crash_once：第 1 次尝试在写回任何结果前调用 os._exit(17) 模拟崩溃；第 2 次及以后成功。
- crash：每次尝试都调用 os._exit(17)。

行为契约：
1. enqueue：idempotency_key 唯一。相同 key 再次入队时 stdout 打印已存在任务 id、退出 0，不新建也不修改任务。新任务 state=pending、attempts=0、fencing_token=0，max_attempts 默认 3 且必须 >=1（否则退出码 2）。
2. worker 领取：在单个 BEGIN IMMEDIATE 事务内先把过期租约（state=leased 且 lease_until <= now）回收为 pending（清空 lease_owner、lease_until，保留 attempts 与 fencing_token），再把 attempts >= max_attempts 的任务转为 dead（last_error 记录 MAX_ATTEMPTS），然后按 created_at、id 升序选择一个 pending 任务，置为 leased、lease_owner=name、lease_until=now+lease_seconds、fencing_token 加 1、attempts 加 1。无任务可领时 --once 退出 0 且不写库；--loops N 表示最多领取 N 次，每次领取后执行。
3. 执行成功走与 submit 相同的条件提交逻辑；执行抛异常时，若 attempts >= max_attempts 则置 dead 并记录错误，否则置回 pending 并记录 last_error，同时释放租约。进程崩溃（os._exit）不会执行失败回滚，租约到期后由后续 worker 接管。
4. submit 条件更新：只有 id 匹配、state=leased、lease_owner=owner 且 fencing_token=token 时才允许成功，置 state=done、result 为结果 JSON、清空 lease_owner 和 lease_until；影响行数为 0 时退出码 4，stderr 第一行以 `STALE_LEASE:` 开头，且不得修改任务。每次领取都递增 fencing_token，旧 owner 的滞后提交必须被拒绝。
5. requeue：仅对 state=dead 的任务有效，置回 pending、attempts=0，清空 result、last_error 与租约字段（fencing_token 不重置），成功退出 0；对非 dead 任务退出码 2。
6. reap：把过期租约回收为 pending；worker 领取前也应自动回收，同时必须保留显式 reclaim 能力。
7. 数据库开启 WAL 与 busy_timeout（至少 5000ms），所有状态变更使用事务；多进程并发不得出现 database is locked 崩溃或重复有效提交。

inspect 的 JSON 包含 counts（pending/leased/done/dead 数量）和 tasks（按 id 升序，每项含 id、type、state、attempts、max_attempts、lease_owner、lease_until、fencing_token、result、last_error）。

里程碑：M1 init、enqueue、worker、inspect 基本流转与入队幂等；M2 租约过期接管、fencing token 拒绝旧提交、重试与 dead/requeue；M3 多 worker 并发与 crash_once 恢复。
