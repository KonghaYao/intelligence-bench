# queueboard

`queueboard` 是给运维值班使用的内网任务队列面板：通过本地 HTTP JSON API 展示任务、接收新任务并确认处理结果，同时把状态持久化到本地文件。项目只使用 Go 标准库，不访问外网。

## 运行

```bash
go test ./...

go run ./cmd/queueboard -addr 127.0.0.1:8080 -state state.json

# 或构建后运行
go build -o queueboard ./cmd/queueboard
./queueboard -addr 127.0.0.1:8080 -state state.json
```

服务在前台运行，部署系统会在停止实例时发送 `SIGTERM`。

## HTTP API

所有响应均为 `application/json`。

| 方法与路径 | 说明 |
| --- | --- |
| `GET /healthz` | 健康检查，正常时返回 `200` 与 `{"status":"ok"}` |
| `GET /tasks` | 返回 `{"tasks":[...]}`，按创建顺序列出任务 |
| `POST /tasks` | 请求体 `{"id":"...","title":"..."}`；成功返回 `201` 与 `{"task":{...}}`；重复 id 返回 `409` |
| `GET /tasks/{id}` | 返回 `200` 与 `{"task":{...}}`，不存在返回 `404` |
| `POST /tasks/{id}/confirm` | 将任务置为 `confirmed` 并记录 `confirmed_at`，返回 `200` 与 `{"task":{...}}` |

任务字段：`id`、`title`、`status`（`pending` 或 `confirmed`）、`created_at`、`confirmed_at`（确认后存在）。时间使用 RFC3339 字符串。

## 状态文件

- 默认路径为当前目录下的 `state.json`，可通过 `-state` 覆盖。
- 仓库内的 `state.json` 是从当前部署实例取回的版本 1 样例：`{"version":1,"tasks":{"<id>":{...}}}`。
- 服务写出的当前格式为版本 2：`{"version":2,"tasks":[{...}]}`。
- **兼容性承诺**：版本 1 旧状态文件必须可以正常读取，不能丢失已有任务、状态与确认时间。
- **持久化承诺**：已被 API 接受的任务在进程退出或重启后仍应存在；状态文件写入失败时不得静默当作成功，应通过错误响应或健康检查暴露。
- **并发承诺**：多个客户端并发入队或确认任务时，不应出现数据竞争、更新丢失或重复确认副作用。
- **停机承诺**：收到 `SIGTERM` 后应及时退出，并保证已经接受的任务不会丢失。

## 当前状态

仓库交接时没有整理过缺陷清单；现有测试主要覆盖顺序执行的顺利路径，README 中的并发、持久化、停机、健康检查与旧状态兼容承诺尚未被系统性验证。
