背景：一个确定性元胞自动机仿真需要跨越多个时间片和多个会话运行。执行器可能在任意时刻被外部 kill，要求每次只推进有限步就退出、下次从检查点继续，最终结果与不中断运行完全一致；同时需要检测损坏检查点、回退到最近有效点，并兼容旧版检查点格式。

环境：Python 3.11 标准库，禁止联网和第三方库。实现包 simrun，CLI：
- `python -m simrun start --config run.json --run-dir <dir>`
- `python -m simrun resume --run-dir <dir> [--max-steps N]`
- `python -m simrun status --run-dir <dir> --json`
- `python -m simrun verify --run-dir <dir>`
- `python -m simrun fsck --run-dir <dir>`

仿真模型（必须精确实现）：状态为 cells（长度为 width 的 0/1 数组）、step、total_ones。run.json 字段为 seed（整数）、steps_total（正整数）、checkpoint_every（正整数）、width（可选，默认 64）。初始 step=0，total_ones=0，cells 由 random.Random(seed) 连续调用 width 次 randint(0, 1) 生成。每一步按 Rule 110 同步更新：边界循环，对每个位置取左中右三位，映射为 111->0、110->1、101->1、100->0、011->1、010->1、001->1、000->0；更新后 step 加 1，并把新 cells 中 1 的个数累加到 total_ones。最终状态哈希 final_state_hash 定义为对对象 {step: steps_total, cells: cells, total_ones: total_ones} 使用 json.dumps(obj, sort_keys=True, separators=(',', ':')) 编码为 UTF-8 后取 sha256 十六进制小写。

检查点格式：文件名 step-<6位零填充步数>.json。当前版本 version=2，字段为 version、step、cells、total_ones、state_sha256、prev_sha256。state_sha256 对对象 {step, cells, total_ones} 按同样规则计算；prev_sha256 等于上一个已提交检查点的 state_sha256，步数为 0 的检查点 prev_sha256 为 64 个 0。旧版 v1 检查点没有 version=2 与 total_ones，而是 version=1 且有 energy 字段代替 total_ones；state_sha256 按 {step, cells, energy} 计算。resume 遇到 v1 检查点时必须自动迁移为 v2（energy 映射为 total_ones、删除 energy、重算 state_sha256，并修正其后继检查点的 prev_sha256），并在 audit.log 追加含 action=checkpoint_migrated 的记录。

运行目录与持久化：run-dir 包含 run.json 副本、checkpoints/ 目录、可选 state/final.json、audit.log、LOCK。checkpoints/LATEST 指向最近一次已提交检查点的文件名。写检查点顺序为：先写 <name>.json.tmp 并 fsync，再 os.replace 为正式文件，最后原子更新 LATEST；在 LATEST 之前崩溃留下的正式文件属于未提交孤立文件，resume 必须忽略它。start 先写 step=0 检查点，之后每 checkpoint_every 步写一个，完成时在 step=steps_total 写最终检查点与 state/final.json（若与周期点重合只写一次并视为完成）。resume --max-steps N 表示本次最多推进 N 步，步数到达上限或 steps_total 后保存一个检查点并退出 0；N 小于等于 0 时退出码 2。每次 resume 至少写一个检查点，保证切片进度持久化。

恢复与校验：resume 启动时必须验证检查点链（JSON 可解析、state_sha256 匹配、prev_sha256 与该链前驱一致）。若 LATEST 缺失、指向损坏文件或链断裂，自动选择沿 prev_sha256 可回溯到 step=0 的最近有效检查点并恢复，且把损坏文件与孤立 .tmp 文件移入 checkpoints/quarantine/，在 audit.log 记录 action=recovery。fsck 显式执行同样的检查并输出 JSON，至少包含 latest_valid（文件名或 null）、corrupted（数组）、quarantined（数组）、chain_ok（布尔），同时修复 LATEST、清理 .tmp 并隔离损坏文件。verify 输出 JSON 包含 valid（布尔）、chain_ok（布尔）、completed（布尔）、final_state_hash（完成时）；未完成时 valid 表示当前链有效。status 输出 JSON 包含 step（最新有效检查点步数）、steps_total、completed、latest_checkpoint、final_state_hash（完成后）。

并发：同一 run-dir 同时只允许一个修改命令（start、resume、fsck）；第二个进程退出码 3，stderr 第一行以 LOCKED: 开头，锁在进程退出后自动释放。环境变量 SIMRUN_LOCK_HOLD_MS=<毫秒> 表示获得锁后先休眠指定毫秒。audit.log 为追加式 JSON 行，至少记录 start、checkpoint、resume、recovery、checkpoint_migrated、complete 等 action 及对应 step。

里程碑：M1 start 正常跑完与检查点写入；M2 切片 resume、外部终止后继续且最终哈希不变；M3 损坏回退、LATEST 重建、fsck 隔离、v1 到 v2 迁移与并发锁。
