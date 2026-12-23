# cache_service

Python 3.11 + SQLite 的本地商品价格服务。公开入口为 `PricingService.get_price(tenant_id, sku)` 与 `PricingService.reload_catalog()`。

## 数据模型

SQLite 表：

```sql
CREATE TABLE prices (
  tenant_id TEXT NOT NULL,
  sku TEXT NOT NULL,
  price INTEGER NOT NULL,          -- 最小货币单位（分）
  PRIMARY KEY (tenant_id, sku)
);
```

`get_price(tenant_id, sku)` 返回整数价格；不存在时抛出 `KeyError`。`reload_catalog()` 用于在外部更新数据库后刷新进程内状态。

构造参数：`PricingService(db_path, cache_enabled=True, cache_capacity=256)`。设置
`cache_enabled=False` 或环境变量 `CACHE_SERVICE_DISABLE_CACHE=1` 时禁用进程内缓存，每次读取数据库。
`cache_stats()` 返回 `{"enabled": bool, "entries": int, "capacity": int, "generation": int}`，用于观察缓存规模。

## 现有文件

- `cache_service/`：服务与缓存实现
- `tools/bench.py`：旧基准脚本
- `data/catalog_seed.json`：示例数据种子
- `reports/optimization-2026-03.md`：上一轮优化报告
- `incidents/INC-204.md`：线上事故记录
- `docs/VERIFICATION_CONTRACT.md`：验证输出契约

运行现有单元测试：`python -m unittest discover -s tests`。
