# doc-core

离线优先文档内核，仅使用 Python 3 标准库。

## 运行

```bash
python -m doc_core check-layers
python -m doc_core init --doc-id demo --backend json --data-dir ./data
python -m doc_core apply --doc-id demo --op-id op1 --kind set_title --payload '{"title":"My Note"}'
python -m doc_core apply --doc-id demo --op-id op2 --kind put_block --payload '{"block_id":"b1","text":"hello"}'
python -m doc_core apply --doc-id demo --op-id op3 --kind append_text --payload '{"block_id":"b1","text":" world"}'
python -m doc_core open --doc-id demo --backend json --data-dir ./data
python -m doc_core snapshot --doc-id demo --backend json --data-dir ./data
python -m doc_core compact --doc-id demo --backend json --data-dir ./data
python -m doc_core recover --doc-id demo --backend json --data-dir ./data
```

JSON 存储的日志文件位于 `<data-dir>/<doc-id>.log.jsonl`。在文件末尾追加半条记录后执行 `recover` 即可恢复有效前缀并报告丢弃字节数。

## 副本同步

```bash
python -m doc_core sync-export --doc-id demo --replica A --inbox /tmp/inbox --data-dir /tmp/replicaA
python -m doc_core sync-export --doc-id demo --replica B --inbox /tmp/inbox --data-dir /tmp/replicaB
python -m doc_core sync-import --doc-id demo --inbox /tmp/inbox --data-dir /tmp/replicaA
python -m doc_core sync-import --doc-id demo --inbox /tmp/inbox --data-dir /tmp/replicaB
```

## 存储切换

所有命令均接受 `--backend json|sqlite` 和 `--data-dir`。SQLite 数据文件为 `<data-dir>/doc_core.sqlite3`。

## v1 到 v2 迁移

```bash
python -m doc_core migrate examples/v1_document.json --output /tmp/v2.json
python -m doc_core open --file /tmp/v2.json
python -m doc_core replay --log-file examples/v1_legacy.log.jsonl --doc-id legacy-demo
```

对已存储文档可执行：

```bash
python -m doc_core migrate --doc-id old-doc --data-dir ./data
```

迁移是幂等的；v1 日志通过兼容读取层重放，无法兼容时返回明确错误和非 0 退出码。

## 插件导出

示例配置启用了 `simple_exporter`：

```bash
python -m doc_core init --config examples/config.json --doc-id plugdemo
python -m doc_core apply --config examples/config.json --doc-id plugdemo --kind set_title --title Plugin
python -m doc_core export --config examples/config.json --doc-id plugdemo --exporter simple_exporter
```

新增 exporter 只需在插件目录提供 `manifest.json` 和入口文件，并在配置的 `plugins` 中启用；不需要修改 `doc_core` 核心文件。

## 测试

```bash
python -m unittest discover -s tests -v
```

## 目录与分层

- `model`：不可变操作、校验、文档投影与版本。
- `engine`：只依赖 `model` 与 `ports`，应用操作和查询状态。
- `log`：带校验和的 JSONL 记录、快照、压缩、恢复。
- `sync`：确定性合并与批次。
- `ports`：存储、日志、时钟、传输抽象。
- `adapters`：JSON、SQLite、文件收件箱、系统时钟。
- `plugins`：manifest 插件发现。
- `migrations`：v1 到 v2 兼容迁移。

`python -m doc_core check-layers` 输出模块依赖图，检测跨层依赖和循环依赖；存在违规时返回非 0。
