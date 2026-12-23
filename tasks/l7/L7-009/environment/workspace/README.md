# relayd

`relayd` 是一个离线运行的本地批处理中继服务，使用 Python 3.11 标准库与 SQLite
为同机批处理脚本提供排队、重试、副作用标记与状态查询。服务不依赖外网或第三方
Python 包。

## 快速开始

```bash
python3 -m relayd init --db var/relayd.sqlite
python3 -m relayd submit --db var/relayd.sqlite --job job.json
python3 -m relayd submit --db var/relayd.sqlite --batch jobs.jsonl
python3 -m relayd run --db var/relayd.sqlite --workers 4 --log-dir logs
python3 -m relayd show --db var/relayd.sqlite --id <job-id>
python3 -m relayd status --db var/relayd.sqlite --json
python3 -m relayd check --db var/relayd.sqlite
```

`run` 处理队列中所有非终态作业后退出；`worker` 作为常驻守护进程运行，直到收到
`SIGTERM`/`SIGINT`。`scripts/soak.py` 提供一个可复跑的模拟压测入口。

## 作业 JSON 约定

单个作业文件是 JSON 对象，批量提交使用 JSONL（每行一个对象）：

```json
{
  "id": "batch-001",
  "command": ["python3", "scripts/run_step.py"],
  "cwd": "/tmp/work",
  "timeout_sec": 30,
  "max_attempts": 3,
  "side_effect": "/tmp/markers/batch-001.done"
}
```

- `id`：必填，非空字符串，队列内唯一。
- `command`：必填，非空 argv 列表，不经过 shell 解析。
- `cwd`：可选工作目录。
- `timeout_sec`：单次执行超时秒数，默认 30。
- `max_attempts`：最大尝试次数，默认 3。
- `side_effect`：可选副作用标记文件路径。成功完成后由 relayd 写入，内容为一行
  `job id`；重试和故障恢复不得重复写入标记。

## 状态与外部字段

作业状态：`queued`、`running`、`done`、`failed`。失败作业可以带
`dead_letter=true` 表示永久失败或尝试耗尽后的终态。

`show` 与 `submit` 输出的作业 JSON 至少保留以下字段，供调用方兼容读取：
`id`、`command`、`cwd`、`timeout_sec`、`max_attempts`、`status`、`attempts`、
`last_error`、`side_effect`、`result`、`created_at`、`updated_at`、`next_run_at`、
`started_at`、`finished_at`、`lease_owner`、`lease_expires_at`、`dead_letter`、
`failure_kind`。

`status --json` 输出各状态计数以及 `dead_letter`、`total`。SQLite `jobs` 表中
`status` 列的取值与 `status` 命令统计保持一致；`PRAGMA integrity_check` 应返回
`ok`。

## 失败分类

作业命令返回非零退出码视为失败。退出码 `2` 表示永久性配置/输入错误，其余非零
退出码与超时属于瞬态失败。瞬态失败应在 `max_attempts` 内重试，永久失败不应无限
重试。

## 日志

`--log-dir` 下保存作业输出与运行日志。日志目录应保持有界，避免失败风暴时无限
增长。
