# 上一轮缓存调整决策（2025-02-22）

依据 `exp-2025-02-21-t30-prefetch-repeat` 的 p50 与命中率，将 TTL 从 5 秒提高到 30 秒，
并开启全量预取。上线后 `monitoring/latest.json` 显示 p50 有改善，但 `stale_reads_total`
与 `peak_rss_mb` 持续上升，说明该结论需要复核。
