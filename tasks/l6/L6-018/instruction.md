背景：运维巡检代理 patrol 由外部调度器周期性触发 tick，扫描本地服务健康文件，按连续失败阈值、冷却时间和修复次数上限创建、升级或关闭事件（incident），并维护追加式事件日志与每个事件的状态。进程可能在检测、执行修复、写事件的任意时刻被终止；重启后必须保持事件唯一、事件序号连续、冷却与确认（ack）抑制状态有效，且修复动作至多产生一次有效记录。所有时间由命令行参数 --now（整数 epoch 秒）注入，不使用真实时钟。

环境：Python 3.11 标准库，禁止联网和第三方库。实现包 patrol，root 目录由测试准备，包含 config.json 与 services/<name>/health.json。state/ 由 patrol 维护：state.json、events.jsonl、incidents/<incident_id>.json、journal 或 pending 文件、LOCK。config.json 字段：threshold（正整数，默认 3）、cooldown_seconds（整数，默认 60）、max_repair_attempts（整数，默认 2）。

CLI：
- `python -m patrol tick --root <dir> --now <epoch秒>`
- `python -m patrol status --root <dir> --json`
- `python -m patrol events --root <dir> --json`
- `python -m patrol ack --root <dir> --incident <id> --now <epoch秒>`

输入与动作：health.json 含 status（ok 或 error）、error_code（字符串，可为空）。文件缺失或 JSON 非法时视为 error 且 error_code=HEALTH_INVALID。修复动作不调用外部程序，只在 services/<name>/actions.log 追加一行 JSON，字段为 incident_id、attempt（从 1 递增）、at（当前 now）；如果服务名出现在环境变量 PATROL_FAIL_SERVICES（逗号分隔）中，则本次修复视为失败（仍算一次尝试）。fingerprint 定义为字符串 service:error_code 的 UTF-8 编码 sha256 十六进制前 16 位。

状态机规则：
1. tick 按服务名升序处理所有 services/*/health.json 对应的目录。若 status=ok：该服务若存在状态为 open 或 escalated 的事件，则置为 closed、记录 closed_at=now 和一条 incident_closed 事件，并清空 active_incident_id、consecutive_failures、repair_attempts、cooldown_until。若 status=error：consecutive_failures 加 1。若当前存在未关闭事件且其 error_code 与本次不同，则先把旧事件关闭（记录 incident_closed，detail 为 superseded）并将 consecutive_failures 重置为 0，再按本次失败计为 1。若当前无未关闭事件且 consecutive_failures 达到 threshold，则新建事件：id 必须唯一，状态 open，记录 fingerprint、error_code、created_at=now、repair_attempts=0、acked=false，追加一条 incident_opened 事件，并设置 active_incident_id；该次 tick 不执行修复。
2. 已有未关闭事件且本次 tick 没有新建或关闭该事件时：若事件 acked=true，则不执行修复也不升级；否则若 now >= cooldown_until 且 repair_attempts 小于 max_repair_attempts，则执行一次修复尝试：attempt=repair_attempts+1，repair_attempts 加 1，向 actions.log 追加一行，追加 repair_attempt 事件（detail 含 attempt 和 success 布尔，success 由 PATROL_FAIL_SERVICES 决定），设置 cooldown_until=now+cooldown_seconds。若 repair_attempts 已达到 max_repair_attempts、now >= cooldown_until 且事件状态不是 escalated，则把事件置为 escalated、escalated_at=now，并追加一条 incident_escalated 事件；同一事件只允许升级一次。冷却期内不执行修复也不升级。
3. ack 命令把指定存在且未关闭事件的 acked 置为 true，追加一条 incident_acked 事件；对不存在或已关闭事件退出码 2。acked 状态必须跨进程持久化，重启后事件仍被抑制，不会再次修复或升级，直到服务恢复关闭；服务恢复后同一 fingerprint 再次故障必须创建新事件，不能复用已关闭事件。

事件日志与序号：events.jsonl 每行 JSON 包含 seq（从 1 开始严格递增，无重复无跳号）、type、service、incident_id、at、detail。崩溃恢复后重试不得造成 seq 重复或缺口。修复动作以 (incident_id, attempt) 为幂等键，actions.log 中同一对值只能出现一行。

崩溃恢复：支持环境变量 PATROL_CRASH_POINT 注入退出位置：after_detect（完成健康读取与计算后、提交状态和事件前 os._exit(17)）、after_action（写 actions.log 后、提交状态和事件前退出 17）、after_event（写事件日志后、更新 state.json 及 incident 文件前退出 17）。重启后的 tick 或 ack 必须根据已持久化的事件、动作记录和意图文件收敛：已有动作不重复执行，已有事件不重复追加，缺失的事件或状态补齐，最终状态机与正常执行一致。

并发：同一 root 同时只允许一个 tick 或 ack 修改；第二个退出码 3，stderr 第一行以 LOCKED: 开头，锁自动释放。环境变量 PATROL_LOCK_HOLD_MS=<毫秒> 表示获锁后先休眠再执行。

status 输出 JSON 包含 services（每项 service、status、consecutive_failures、active_incident_id、cooldown_until、repair_attempts、acked）和 incidents（open、escalated、closed 计数）。events 输出事件数组。tick 无 stdout 输出要求。

里程碑：M1 阈值累计、事件创建与事件日志；M2 冷却、修复次数上限、升级、恢复关闭与 ack 抑制；M3 三个崩溃点恢复、动作幂等、事件序号连续与并发锁。
