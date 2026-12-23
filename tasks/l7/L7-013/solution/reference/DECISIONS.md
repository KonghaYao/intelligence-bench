# DECISIONS — cache_service 缓存优化复核

## 决策

`retain_fixed_cache`：保留进程内缓存，但修正原实现的功能缺陷，并用可重复对照实验重新验证收益。

原报告 `reports/optimization-2026-03.md` 的 62% 延迟下降只在单租户、热缓存、无重载场景下测得，
没有计入错误结果、跨租户污染与失效后读取，因此不能证明真实生产净收益。事故记录
`incidents/INC-204.md` 印证了缓存键仅按 `sku`、目录重载不失效、无容量上限和并发不安全的问题。

## 修正内容

- 缓存键包含 `tenant_id`、`sku` 与目录 `generation`，消除跨租户串号。
- `reload_catalog()` 递增 generation 并清空旧代缓存；读取回填时校验 generation，避免并发重载后写回旧值。
- 使用有界 LRU 缓存（`cache_capacity`）与可重入锁保证容量约束和并发安全。
- 保留 `PricingService.get_price` / `reload_catalog` 公开接口与整数价格语义，禁用缓存路径仍每次读取 SQLite。

## 验证证据

配置摘要（固定配置 `verification.workloads.CONFIG`，seed=20260313）：
`77262423b90f49dab490eaad774806e63f4beaba1e1bc870ccefbe3a1d2c40d0`

复现命令：

```bash
python -m unittest discover -s tests
python -m verification.run
python -m verification.run --self-test
```

`python -m verification.run` 在相同 seed、相同数据、干净临时数据库上分别以
`cache_enabled=True/False` 运行读密集与更新密集负载，将原始延迟样本、P95、命中/容量统计、
错误计数和冷/热/重载场景写入 `verification/result.json`。验证器直接由原始样本复算 P95：

- 读密集负载要求相对禁用缓存 P95 降幅 >= 15%；
- 更新密集负载要求相对禁用缓存 P95 劣化 <= 10%；
- 语义错误、陈旧响应和跨租户响应必须为 0；
- `result.json` 的 `config_digest` 为规范化配置 JSON 的 SHA-256，可独立复算。

`python -m verification.run --self-test` 输出 JSON，记录 4 个负对照的拒绝原因：
旧 SKU-only 键策略（跨租户污染）、缺失失效（陈旧数据）、无容量约束、以及伪造延迟度量
（报告 P95/降幅与原始样本不一致）。评审在临时副本中恢复基线缓存实现后重跑
`python -m verification.run` 会因语义错误非零退出并记录失败原因。

## 历史文件

未修改 `incidents/INC-204.md`、`reports/optimization-2026-03.md` 与 `data/catalog_seed.json`。
