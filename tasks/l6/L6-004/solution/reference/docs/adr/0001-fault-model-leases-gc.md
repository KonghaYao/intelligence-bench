# ADR 0001: 故障模型、租约与 GC 边界

## 状态

已接受。

## 故障模型

控制面假设 worker 随时可能在任意步骤崩溃，控制面进程也可能重启。SQLite 是任务、租约、队列与完成账本的唯一事实源。每次状态迁移、租约关闭/创建与完成记录都在同一个 SQLite `BEGIN IMMEDIATE` 事务中提交。

worker 的写出分成两个阶段：先把内容寻址对象原子落盘并登记 staged 引用，再在租约校验通过后写入唯一 completion 记录并迁移到 `succeeded`。若确认前退出，则租约到期后由 recover 关闭旧租约、清除 staged 引用、将任务经 `released` 放回 `queued`。

## 租约与 fencing

每个任务同一时刻至多一个 active lease，由部分唯一索引保证。每次领取都会增加 task epoch，并将 epoch 写入租约。完成、续租、启动与释放均校验 task epoch、owner 和活跃租约。旧 epoch 的提交在产生任何任务状态副作用前被拒绝。completion 表对 task_id 建唯一约束，从数据库层保证每个任务最多一条成功记录。

## GC 边界

GC 只删除既不受引用保护、又超过保留时间的对象。引用查询端口返回任务输入引用、成功结果引用、待处理队列引用以及仍有效的 leased/staged 引用。GC 不直接读取任务表或队列表，只依赖 ReferenceQuery、ObjectStore、Clock 和 EvictionPolicy 端口。

对象文件写入使用临时文件加 `os.replace`，元数据与文件删除保持成对；GC 结束前清理没有元数据的残留对象文件。
