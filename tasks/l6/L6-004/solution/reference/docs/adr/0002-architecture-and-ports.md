# ADR 0002: 模块边界与端口适配器

## 分层

- domain：状态机、任务/租约/对象元数据模型与领域错误。
- ports：Clock、TaskStore、ObjectStore、QueuePort、ReferenceQueryPort、SchedulerPolicy、EvictionPolicy。
- coordinator / gc：只依赖 domain、ports 与 observability，不导入 store、queue、adapters、plugins。
- store / queue / adapters / plugins：具体适配器，只实现端口，不反向依赖 coordinator、gc、api、cli。
- api：应用服务编排，不导入具体适配器。
- cli：组合根，负责读取配置、实例化适配器并调用 api。
- scheduler registry：按 `module:ClassName` 动态加载策略，不静态导入插件实现。

`python -m buildplane check-architecture` 用 AST 构建模块依赖图，检查层间方向和强连通分量；发现违规或环时返回非零。
