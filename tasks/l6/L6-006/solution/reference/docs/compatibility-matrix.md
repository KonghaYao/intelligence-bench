# 兼容矩阵

| 规则包 schema | 读取 | 评估 | 迁移到 v2 | 说明 |
| --- | --- | --- | --- | --- |
| v1 (`schema_version=1`) | 支持 | 支持 | 支持 | `all`/`any` 与条件对象映射到统一 AST |
| v2 (`schema_version=2`) | 支持 | 支持 | 原样返回 | 模块导入拓扑与导出元数据 |
| 其它 schema | 拒绝 | 拒绝 | 拒绝 | 返回 `UNSUPPORTED_SCHEMA` |

| 状态后端 | 决策日志 | 审计幂等 | replay | 旧快照 |
| --- | --- | --- | --- | --- |
| 文件 JSON | 支持 | 按 decision_id | 支持 | 自动规范化/显式 migrate-state |
| SQLite | 支持 | UNIQUE + 先查询 | 支持 | 补齐 schema 元数据后打开 |

| 表达式能力 | v1 来源 | v2 AST |
| --- | --- | --- |
| and/or/not | all/any/not | and/or/not |
| 比较/成员 | 条件对象 | eq/ne/gt/ge/lt/le/in |
| 算术 | 可扩展 | add/sub |
| 字段/常量 | field/value | field/const |
| 扩展函数 | 不支持 | call |
