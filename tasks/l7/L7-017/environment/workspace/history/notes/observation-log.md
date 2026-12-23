# 夜间构建观察记录（试行期）

- `nightly-2025-03-02`（p0）：墙钟约 1150 秒，无超时，缓存命中 0。
- `nightly-2025-03-07`（p1 首日）：墙钟短暂下降，但并发提升后 `e2e-regression` 开始出现 420 秒超时并触发重试。
- `nightly-2025-03-09`、`nightly-2025-03-10`、`nightly-2025-03-11`：`contract-tests` 连续出现相同的确定性失败，每次仍被重试两次；同期 `e2e-regression` 在并发争用下超时。
- `nightly-2025-03-12`：`e2e-regression` 偶发失败经一次重试恢复。
- 所有事件中 `inputs` 均带有每次构建变化的 `ci_timestamp` 与 `ci_build_number`，回放显示缓存几乎没有命中。
