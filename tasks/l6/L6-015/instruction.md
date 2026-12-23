背景：rollupd 按 UTC 整点小时窗口聚合业务事件。它不是一个常驻进程，而是由外部调度器以独立进程多次调用 tick：可能停机多个周期后再追赶，也可能同一周期被重复调用，上游还会在窗口提交后补发迟到事件，输入文件也可能被替换。所有状态保存在 state 目录，跨会话恢复。

环境：Python 3.11 标准库，禁止联网和第三方库。实现包 rollupd，CLI：
- `python -m rollupd tick --input <dir> --state <dir> --until <YYYY-MM-DDTHH:00:00Z>`
- `python -m rollupd status --state <dir> --json`
- `python -m rollupd rebuild --input <dir> --state <dir> --window <YYYY-MM-DDTHH> [--force]`

输入：input 目录下若干 `YYYY-MM-DD/HH.jsonl` 文件，每行事件对象含 event_id、ts、user、amount、op。ts 为 epoch 秒，op 为 add 或 refund，amount 为非负整数，event_id 全局唯一。事件归属哪个小时窗口由 ts 决定，而不是由其所在文件名决定；tick 扫描 input 下所有 jsonl 文件。同一 event_id 多次出现时只按首次出现计一次。

窗口聚合定义（去重后）：count 为事件数；unique_users 为不同 user 数；total_amount 为所有 add 的 amount 之和减去所有 refund 的 amount 之和；events_sha256 的计算方式为：把窗口内事件按 (ts, event_id) 升序排序，每行用 json.dumps(event_obj, sort_keys=True, separators=(',', ':')) 编码并附加换行符，拼接全部字节后取 sha256 十六进制小写。已提交窗口写入 state/windows/<window_id>.json，window_id 形如 2024-05-01T02，字段为 window、count、unique_users、total_amount、events_sha256、event_ids（升序数组）。结果文件不得包含运行时间等易变字段，以保证重复运行字节稳定。

状态与输出：
- state/watermark.json 保存 committed_until（UTC 整点 ISO 字符串），表示所有早于该时间的窗口已经不可变。
- state/late/events.jsonl 记录迟到事件，每行含原事件字段以及 window、detected_until；state/late/summary.json 结构为 windows 对象，按窗口记录 late_events 计数。
- state/runs.jsonl 为追加式审计，每次实际提交窗口或 force 重建追加一行；无副作用的 tick 不追加。
- state/LOCK 用于互斥。

行为契约：
1. tick 首先校验 --until 是整点 UTC 格式且不早于当前 watermark（首次运行时无 watermark），否则退出码 2、stderr 以 INVALID_ARGS: 开头且不修改状态。tick 扫描输入事件并处理：已经出现在任一已提交窗口 event_ids 或已记录于迟到日志的 event_id 直接忽略；事件所属窗口的结束时间不晚于当前 watermark 且尚未包含该事件，则记入迟到文件并更新 late/summary.json，已提交窗口文件不得改变；事件窗口位于 [watermark, until) 区间则聚合后原子写入结果文件；窗口开始不早于 until 的事件留给后续周期。
2. 提交顺序：先用临时文件加 fsync 再 os.replace 原子写入所有窗口结果，最后原子更新 watermark.json 到 until。空窗口不写结果文件，但 watermark 仍推进，表示窗口已关闭，之后出现的事件按迟到处理。
3. 崩溃恢复：环境变量 ROLLUPD_CRASH_POINT=after_window 表示写完本次 tick 的第一个窗口结果后、推进 watermark 前调用 os._exit(17)；ROLLUPD_CRASH_POINT=after_watermark 表示推进 watermark 后、写审计前调用 os._exit(17)。重启后必须收敛：watermark 尚未推进时，已写结果可重算覆盖，其中事件不能被误判为迟到；watermark 已推进时，已包含在结果中的事件不能被误判为迟到，缺失的已关闭窗口结果需从输入按 ts 重建。同一 --until 已处理完毕且无新迟到事件时，tick 输出 windows=[]、late=0，不修改任何结果文件、watermark 或审计。
4. rebuild 仅接受已提交窗口：不带 --force 时退出码 2，stderr 以 IMMUTABLE_WINDOW: 开头且不修改文件；带 --force 时按当前输入重新聚合该窗口并原子覆盖结果（包含迟到事件），追加 action=rebuild 审计，不改变 watermark。
5. tick 与 rebuild 在同一 state 上互斥：第二个写操作退出码 3，stderr 第一行以 LOCKED: 开头，锁在进程退出后自动释放。环境变量 ROLLUPD_LOCK_HOLD_MS=<毫秒> 表示获得锁后先休眠指定毫秒。
6. tick 向 stdout 输出一行 JSON：windows（本次提交的窗口 id 升序数组）、committed_until、late（本次新记录的迟到条数）。

里程碑：M1 追赶多窗口且聚合字段与摘要正确；M2 两个崩溃点的恢复与重复 tick 幂等；M3 迟到隔离、已提交窗口不可变、force 重建与并发锁。
