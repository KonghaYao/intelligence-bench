# syncnote

`syncnote` 是本地协作文档同步引擎，支持 v2 操作日志与因果合并、内容寻址附件、后台压缩与安全 GC、运行时策略、v1 存储迁移与旧客户端兼容。

## 命令

```bash
python -m syncnote migrate --store <dir> --to 2
python -m syncnote verify --store <dir>
python -m syncnote replay --scenario <json> --workdir <dir>
```

## 特性

- 每个文档拥有独立操作日志、去重表、游标和不可变快照。
- 同路径并发写按（逻辑时钟，client_id，op_id）全序决胜；墓碑阻止旧操作复活。
- 压缩生成快照并原子切换清单；GC 仅在活跃游标越过后回收旧操作。
- v1 扁平存储到 v2 的幂等可续跑迁移与旧客户端快照差异适配器。
