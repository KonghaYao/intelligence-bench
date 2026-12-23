背景：边缘节点采集程序 spooler 需要把 source/ 下的 JSONL 事件可靠写入 sink/events.jsonl。机器会断电或 OOM，进程随时可能被 SIGKILL；采集任务按会话多次启动，必须跨会话保存进度，在重启、源文件轮转或截断后恢复，并保证每个事件最终恰好写入一次。

环境：Python 3.11 标准库，禁止联网和第三方依赖。实现包 spooler 及 __main__.py，提供命令：`python -m spooler run --config config.json [--once]`、`python -m spooler status --state <dir> --json`、`python -m spooler verify --state <dir> --out <report.json>`。

config.json 字段：`source_dir`、`sink_file`、`state_dir`、`batch_size`（默认 100，范围 1-500）、可选 `lock_file`（默认 state_dir/LOCK）。源文件是 source_dir 下所有 `*.log`，每行是 JSON 对象，字段为 id（非空字符串且全局唯一）、ts（整数）、payload（任意 JSON 对象）。文件会被追加，也可能被轮转（改名为后缀 .1）并新建同名文件，或被截断为更短内容。只采集当前扩展名为 .log 的文件。

输出与状态：每条事件写入 sink 时追加一行 JSON，字段固定为 `_source`（相对 source_dir 的文件名）、`_offset`（事件在源文件中的字节起始偏移）、`id`、`ts`、`payload`。sink 必须是合法 JSONL，每个 id 恰好一行。checkpoint 由实现设计并原子写入，至少能恢复每个源文件的设备号、inode 与字节偏移。status 输出 JSON 包含 `sources`（每项 name、inode、offset）和 `sink_ids` 数量。

持久运行约束：
1. 每批先写 sink 并 flush/fsync，再原子更新 checkpoint（临时文件写完后 fsync，再用 os.replace 替换）。重启后从旧 checkpoint 重放，sink 中已有的 id 不得重复写入；若 sink 末尾有不完整行或存在重复 id，恢复收尾时按 `_source` 字典序、`_offset` 数值升序稳定排序并去重重写，每个 id 只保留首次出现的记录。
2. 通过 st_dev、st_ino 与 offset 检测轮转和截断：inode 变化或 offset 大于当前文件大小时，从新文件 offset 0 读取；已提交 id 由去重集合过滤，已提交事件不得丢失。
3. 同一 state_dir 同时只允许一个 run 实例；第二个实例立即退出码 3，stderr 第一行以 `LOCKED:` 开头。锁必须在持锁进程死亡后自动失效（例如 fcntl.flock）。
4. 支持测试钩子：环境变量 `SPOOLER_CRASH_AFTER=sink_write` 表示写完当前批 sink 并 flush 后、更新 checkpoint 前调用 os._exit(17)；`SPOOLER_LOCK_HOLD_MS=<毫秒>` 表示成功获得锁后先休眠指定毫秒再继续。

里程碑：M1 单次采集全部事件、重复运行幂等；M2 sink 写入后崩溃的重放恢复与并发锁；M3 多次 --once 增量会话、轮转/截断处理、verify 报告。verify 输出 report.json，包含 valid（布尔）、total_events、unique_ids、duplicates、corrupted_lines、state_consistent（布尔）。

交付物：可导入的 spooler 包、CLI 入口和持久化状态格式；不得依赖网络或外部守护进程。
