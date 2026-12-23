# buildplane

本地构建缓存控制平面，仅使用 Python 3 标准库与 SQLite。

## 快速开始

```bash
python -m buildplane check-architecture
python -m buildplane init --schema-version 2
python -m buildplane submit --command build --payload <payload>
python -m buildplane lease acquire --worker A --ttl 30
python -m buildplane status
python -m buildplane worker --name B --once
python -m buildplane recover
python -m buildplane gc --retention 0
python -m buildplane migrate
```

默认数据库为 `.buildplane/state.sqlite3`，对象目录为 `.buildplane/objects`。可用 `--db`、`--objects`、`--clock-file` 或 `--config examples/config.json` 覆盖。

## 可注入时钟

配置 `clock_file` 后，所有租约与 GC 时间都来自该文件：

```bash
python -m buildplane --clock-file .buildplane/clock clock show
python -m buildplane --clock-file .buildplane/clock clock advance 60
```

## 故障注入

```bash
python -m buildplane worker --name A --once --ttl 5 --fault after-write
python -m buildplane clock --clock-file .buildplane/clock advance 10
python -m buildplane recover
python -m buildplane worker --name B --once
```

`after-write` 会在对象写出并登记 staged 引用后、确认结果前以退出码 70 退出。

## 迁移

`buildplane/schema/v1.sql` 为旧 schema，`v2.sql` 增加 completion、staged 对象和 LRU 时间戳。`python -m buildplane migrate` 幂等执行。

## 插件

配置项 `scheduler` 与 `eviction` 接受别名 `fifo`、`lifo`、`lru`、`largest`，也接受 `module:ClassName`。新增插件只需提供无参策略类并在配置中引用，无需修改核心模块。

## 测试

```bash
python -m unittest discover -s tests -v
```
