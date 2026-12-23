背景：一个本地历史数据集需要从 schema v1 经 v2、v3 逐步升级到 v4。升级跨多个发布窗口分步执行，执行器进程可能在任何一步被中断，必须持久化迁移账本，支持断点续跑、每步备份、数据校验、回滚和旧版本兼容读取。

环境：Python 3.11 标准库，禁止联网和第三方库。实现包 migrator，数据根目录 root 包含 data/records.jsonl、schema.json，并在运行过程中维护 ledger.json、backups/、audit.jsonl。root 以手工准备，不要求 init 命令。

CLI：
- `python -m migrator plan --root <root>`：输出 JSON 数组，列出当前版本到 v4 的待执行步骤名，如 v1->v2、v2->v3、v3->v4。
- `python -m migrator status --root <root> --json`：输出 schema_version、applied_steps、last_step、pending_steps、dirty（布尔）。
- `python -m migrator apply --root <root> --to <v2|v3|v4>`：顺序执行未应用步骤直到目标版本；目标低于当前版本、高于 v4 或非法时退出码 2。
- `python -m migrator verify --root <root>`：校验记录逐行符合当前 schema 且与账本摘要一致；通过退出 0 并输出包含 valid 为 true、version、records 的 JSON；失败退出 1 并输出 valid 为 false 及 reason。
- `python -m migrator rollback --root <root>`：回滚最近一个成功应用的步骤。
- `python -m migrator read --root <root> --version <v1|v2|v3|v4> --out <file>`：以指定版本视图导出 JSONL；目标版本高于当前版本时退出码 2。

数据与转换规则（必须精确实现，迁移需幂等）：
- v1 记录字段顺序为 id、name、created_at；id 为正整数且唯一，name 为非空字符串，created_at 为 YYYY-MM-DDTHH:MM:SS（无时区，视为 UTC）。
- v1→v2：新增 display_name，值为 name 去除首尾空白、把连续空白折叠为单个空格后的结果；若结果为空则取 anonymous。保留 name。
- v2→v3：从 created_at 拆出 created_date（前 10 个字符）与 created_time（后 8 个字符），删除 created_at；字段顺序为 id、name、display_name、created_date、created_time。
- v3→v4：新增 tags 数组：按空白切分 display_name，每个 token 先转小写，再用正则 `[^a-z0-9]+` 删除所有不属于 a-z0-9 的字符，丢弃空串，去重后按字典序升序排列；字段顺序为 id、name、display_name、created_date、created_time、tags。
- schema.json 内容为 version 字段，可取 v1、v2、v3、v4。对已经达到或超过目标版本的迁移再次执行时结果必须不变。

持久运行与恢复契约：
1. apply 每个步骤时，先把当前 data/records.jsonl 复制到 backups/<step_id>/records.jsonl 并写 sha256 文件；然后对 data/records.jsonl.tmp 写转换结果，校验每行符合目标 schema、总记录数与被备份一致，再 os.replace 为 records.jsonl，原子更新 schema.json，最后原子更新 ledger.json（记录 applied_steps、current_version、checksum 和备份路径）。ledger 更新完成后才认为该步骤成功。
2. 支持环境变量 MIGRATOR_CRASH_POINT 注入退出位置：after_backup（备份完成后、写 tmp 前 os._exit(17)）、after_replace（records.jsonl 已替换但 schema.json 与 ledger.json 尚未更新时退出 17）、after_schema（schema.json 已更新但 ledger.json 未更新时退出 17）。任意注入点退出后，再次执行 apply 或 rollback 必须自动检测并收敛，不得重复转换、丢失记录、产生半行文件或重复成功审计。
3. 若存在残留的 data/records.jsonl.tmp，启动时应视为未完成临时文件清理或忽略，以正式文件、备份和账本为准。
4. rollback 读取最近成功步骤的备份，原子恢复 records.jsonl 与该步骤前的 schema.json，更新 ledger 并追加回滚审计；回滚后可以再次 apply 同一步骤。无可回滚步骤时退出码 2。
5. 同一 root 的 apply 与 rollback 互斥：第二个修改命令退出码 3，stderr 以 LOCKED: 开头，锁在进程退出后自动释放。环境变量 MIGRATOR_LOCK_HOLD_MS=<毫秒> 表示获得锁后先休眠指定毫秒再执行。
6. audit.jsonl 使用追加写，记录成功的 step_apply 与 step_rollback（至少含 action、step、from_version、to_version）；一个逻辑步骤正常成功后只追加一条对应审计。verify 只读不加排他锁。

兼容读：当前版本高于 --version 时，按逆变换导出，v4→v3 删除 tags；v3→v2 用 created_date 与 created_time 重新拼出 created_at（中间加 T），删除 date/time 字段；v2→v1 删除 display_name。跨多个版本时连续应用逆变换并保持相应键顺序。

里程碑：M1 plan、apply 单步与 verify；M2 三版本分步 apply 及 after_replace、after_schema 崩溃恢复；M3 rollback、跨版本兼容 read 与并发锁。
