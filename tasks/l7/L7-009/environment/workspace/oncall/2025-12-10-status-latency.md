# 值班记录 2025-12-10 状态接口变慢

- 排队高峰时 `status --json` 偶发接近 1 秒，慢查询日志显示整表读取 jobs 后
  在客户端计数。
- 值班同时看到 `PRAGMA integrity_check` 仍为 ok，但 `status` 的 failed 计数与
  作业表中带 failed 的行数对不上，原因是部分失败由不同路径写入。
