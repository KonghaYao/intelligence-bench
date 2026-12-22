# Interview · intelligence-bench 按聊天 L 分层重建

## 任务

用户指出原 `/root/konghayao/intelligence-bench` 是根据 BIG-Bench Hard 重建的错误版本（T1–T5、50 道 pilot），与聊天记录最终确定的 L 分层完全不符。用户确认：

1. **删除整个仓库目录**（含 `.git` 与 `.peri`），重新初始化；
2. 按聊天记录中的 L 定义与数据范围重建 **RFC + 配额 + 仓库骨架**，不编造 501 道正式题目。

## 聊天记录中的最终定义（来源：`/root/.local/state/herdr-core/default/files/t29/ChatGPT-_______-20261222-1155.md`）

- 智能层级 L1–L9，共 32 个细分能力项：
  - L1 信息智能（3）：信息识别/语义理解/结构理解
  - L2 执行智能（3）：简单规则执行/组合规则执行/条件判断与工具调用
  - L3 初级编程智能（2）：基础代码生成/局部工程实现
  - L4 算法智能（3）：问题抽象/算法设计/算法泛化
  - L5 编排智能（5）：任务分解/工作流设计/任务派发/协调纠错/综合交付
  - L6 规划智能（5）：宏观架构设计/长期规划/持久运行/自主维护/架构演进
  - L7 主动智能（5）：自发发现/自发评定/自发执行/自发验证/持续改进
  - L8 突破性智能（3）：方法突破/知识突破/前沿突破
  - L9 超越智能（3）：专家群体超越/持续前沿突破/领域级超越
- 数据集范围：8 套正式评测集，共 501 题；L9 仅保留定义、暂不评测；最高可授予 L8。
  - L1–L4 各 100 题（及格 90，错 10）
  - L5 50 题（及格 45，错 5）
  - L6 30 题（及格 27，错 3）
  - L7 20 题（及格 18，错 2）
  - L8 1 题（及格 1，错 0）
- 规则：D1 严格逐级累积；D2 每级独立数据集；D3 重大突破；D4 一次考试制；D5 整卷 90% 及格；L1–L7 的 26 项能力必考；L8 的 3 种突破可替代；无待核；平台异常独立记录。
- 领域固定 20% 分布在聊天后期已取消，`domain` 仅作为可选背景标签；从 L3 起以 Coding 为统一载体。

## 已知缺口

- 聊天中原始 10 个上游基准清单与 501 条候选索引未在本地找回。
- 因此本次只建立规范、配额、注册表、评分函数与目录骨架；`tasks/l1`–`tasks/l9` 仅含占位 README，不含正式题目/答案。

## 已执行步骤与验证

1. 删除 `/root/konghayao/intelligence-bench` 旧目录并重建空目录；
2. 写入 `README.md`、两份 RFC（L 定义与数据集规范）、`registry.json`、`configs/exam-default.json`；
3. 写入 `scoring/`、`scripts/validate_registry.py`、`tests/test_scoring.py`、`agents/`、`examples/task-template/`、`tasks/l1`–`tasks/l9` 占位说明；
4. `git init -b main`（未提交、未配置远程）；
5. 验证：
   - `python3 -B scripts/validate_registry.py` → `OK: 8 datasets, 501 questions, 29 active capabilities, 32 capability definitions; highest awardable L8, L9 reserved`
   - `python3 -B -m unittest discover -s tests -v` → 4 tests OK
