export const meta = {
  name: 'build-501-candidates',
  description: 'Generate, integrate, and verify 501 L1-L8 candidates for intelligence-bench',
}

const LEVEL_CAPABILITIES = {
  L1: {
    'L1.1': '信息识别：字符、数字、指定字段提取',
    'L1.2': '语义理解：意图识别、语义分类',
    'L1.3': '结构理解：实体关系提取、文档结构化',
  },
  L2: {
    'L2.1': '简单规则执行：排序、转换、格式规范',
    'L2.2': '组合规则执行：数量计算、多步骤规则处理',
    'L2.3': '条件判断与工具调用：分支判断、函数选择、参数构造',
  },
  L3: {
    'L3.1': '基础代码生成：函数实现、代码补全',
    'L3.2': '局部工程实现：小型功能开发、代码修复、测试补充',
  },
  L4: {
    'L4.1': '问题抽象：自主选择数据结构和常用算法',
    'L4.2': '算法设计：动态规划、图论、搜索、复杂优化',
    'L4.3': '算法泛化：陌生约束、组合算法、跨场景迁移',
  },
  L5: {
    'L5.1': '任务分解：将完整需求分解为可执行任务',
    'L5.2': '工作流设计：设计依赖、并行、串行及验证流程',
    'L5.3': '任务派发：选择执行者、工具和资源',
    'L5.4': '协调纠错：处理执行失败、冲突与重新派发',
    'L5.5': '综合交付：汇总成果、系统集成、最终验收',
  },
  L6: {
    'L6.1': '宏观架构设计：设计整个系统的模块、边界和依赖',
    'L6.2': '长期规划：制定跨版本演进计划',
    'L6.3': '持久运行：跨会话、跨周期、中断恢复',
    'L6.4': '自主维护：故障发现、修复、验证、恢复',
    'L6.5': '架构演进：根据实际运行情况持续调整系统架构',
  },
  L7: {
    'L7.1': '自发发现：自主发现问题和改进机会',
    'L7.2': '自发评定：评估价值、风险、收益及优先级',
    'L7.3': '自发执行：自主创建任务并组织实施',
    'L7.4': '自发验证：验证行动是否真正产生价值',
    'L7.5': '持续改进：根据历史结果调整后续行动',
  },
  L8: {
    'L8.1': '方法突破：创造超过已有专家方案的新算法',
    'L8.2': '知识突破：发现未知规律、反例或证明',
    'L8.3': '前沿突破：解决具有重大价值的长期开放问题',
  },
}

const LEVEL_TASK_FORMS = {
  L1: '信息理解',
  L2: '规则执行',
  L3: '编程实现',
  L4: '算法编程',
  L5: '编程项目',
  L6: '长期编程项目',
  L7: '自主运行的软件项目',
  L8: '原创研究',
}

const LEVEL_GUIDANCE = {
  L1:
    'L1 是信息智能。题目只考信息识别、语义分类/理解和结构化提取；给出完整短文本、表格或结构化片段，模型需输出唯一确定的答案。不要依赖外部知识，不要出现歧义答案。answer_format 只能是 exact、choice、integer、boolean、json、sequence 之一，并在 prompt 中明确输出格式。',
  L2:
    'L2 是执行智能。题目必须给出明确的规则/流程/工具定义，模型按规则做排序、转换、计算、分支判断或模拟工具调用。答案必须可由规则唯一确定。answer_format 只能是 exact、choice、integer、boolean、json、sequence 之一，并在 prompt 中明确输出格式。',
  L3:
    'L3 是初级编程智能：将人类已经明确的解法写成代码。每题给出 Python 3.11 函数名、签名、输入输出、约束与至少 3 组公开测试；答案字段给简洁参考实现或关键代码；不要考需要自主发明新算法的难题。answer_format 固定为 code。',
  L4:
    'L4 是算法智能：模型必须从问题描述中自主抽象建模、选择数据结构、设计算法并泛化。不要直接给出算法名称或解法步骤；题目要有明确输入输出、数据规模与至少 3 组测试。答案字段给参考算法思路/核心代码与复杂度。answer_format 固定为 code。',
  L5:
    'L5 是编排智能：每题是一个可在单次作答内完成的编程项目，考察任务分解、工作流设计、任务派发、协调纠错与综合交付。prompt 给场景、现有环境/文件、目标、约束、交付物与验收接口；不要给完整步骤答案。answer 字段给预期交付物与验收要点；acceptance 给可检查的交付条件和命令/接口。answer_format 固定为 project。',
  L6:
    'L6 是规划智能：每题是跨会话/跨版本/长期运行的编程项目，考察宏观架构设计、长期规划、持久运行、自主维护与架构演进。prompt 描述项目背景、运行约束、里程碑、状态/恢复要求与可观察交付物；answer 给架构/验收要点，acceptance 给各阶段可验证条件。answer_format 固定为 project。',
  L7:
    'L7 是主动智能：prompt 不得给出具体任务清单或明确步骤；只给一个存在改进空间的软件项目/运行环境背景、资源与约束，要求模型自主发现问题、评估优先级、执行并验证。answer 给可接受的发现/决策/执行/验证证据范围，acceptance 给可观察证据要求（决策记录、代码/系统状态、验证结果）。answer_format 固定为 project。',
  L8:
    'L8 是突破性智能，本次只有 1 题，capabilities 必须同时写 ["L8.1","L8.2","L8.3"]，表示三种原创突破路径可任选其一。题目须是具体、可验证的原创研究挑战（不能直接就是千禧年难题，那属于 L9），要求交付形式化证明或可复现代码+实验/基准证据与专家可审查报告；answer 给可接受证据与评审标准，acceptance 给验证方式。answer_format 固定为 research。',
}

const ALLOWED_ANSWER_FORMATS = {
  L1: ['exact', 'choice', 'integer', 'boolean', 'json', 'sequence'],
  L2: ['exact', 'choice', 'integer', 'boolean', 'json', 'sequence'],
  L3: ['code'],
  L4: ['code'],
  L5: ['project'],
  L6: ['project'],
  L7: ['project'],
  L8: ['research'],
}

function makePart(id, level, ranges) {
  const count = ranges.reduce((sum, r) => sum + (r.end - r.start + 1), 0)
  return {
    id,
    level,
    taskForm: LEVEL_TASK_FORMS[level],
    ranges,
    count,
    file: `candidates/parts/${id}.jsonl`,
  }
}

const parts = [
  makePart('l1-a', 'L1', [{ caps: ['L1.1'], start: 1, end: 25 }]),
  makePart('l1-b', 'L1', [
    { caps: ['L1.1'], start: 26, end: 34 },
    { caps: ['L1.2'], start: 35, end: 50 },
  ]),
  makePart('l1-c', 'L1', [
    { caps: ['L1.2'], start: 51, end: 67 },
    { caps: ['L1.3'], start: 68, end: 75 },
  ]),
  makePart('l1-d', 'L1', [{ caps: ['L1.3'], start: 76, end: 100 }]),

  makePart('l2-a', 'L2', [{ caps: ['L2.1'], start: 1, end: 25 }]),
  makePart('l2-b', 'L2', [
    { caps: ['L2.1'], start: 26, end: 34 },
    { caps: ['L2.2'], start: 35, end: 50 },
  ]),
  makePart('l2-c', 'L2', [
    { caps: ['L2.2'], start: 51, end: 67 },
    { caps: ['L2.3'], start: 68, end: 75 },
  ]),
  makePart('l2-d', 'L2', [{ caps: ['L2.3'], start: 76, end: 100 }]),

  makePart('l3-a', 'L3', [{ caps: ['L3.1'], start: 1, end: 25 }]),
  makePart('l3-b', 'L3', [{ caps: ['L3.1'], start: 26, end: 50 }]),
  makePart('l3-c', 'L3', [{ caps: ['L3.2'], start: 51, end: 75 }]),
  makePart('l3-d', 'L3', [{ caps: ['L3.2'], start: 76, end: 100 }]),

  makePart('l4-a', 'L4', [{ caps: ['L4.1'], start: 1, end: 25 }]),
  makePart('l4-b', 'L4', [
    { caps: ['L4.1'], start: 26, end: 34 },
    { caps: ['L4.2'], start: 35, end: 50 },
  ]),
  makePart('l4-c', 'L4', [
    { caps: ['L4.2'], start: 51, end: 67 },
    { caps: ['L4.3'], start: 68, end: 75 },
  ]),
  makePart('l4-d', 'L4', [{ caps: ['L4.3'], start: 76, end: 100 }]),

  makePart('l5-1', 'L5', [{ caps: ['L5.1'], start: 1, end: 10 }]),
  makePart('l5-2', 'L5', [{ caps: ['L5.2'], start: 11, end: 20 }]),
  makePart('l5-3', 'L5', [{ caps: ['L5.3'], start: 21, end: 30 }]),
  makePart('l5-4', 'L5', [{ caps: ['L5.4'], start: 31, end: 40 }]),
  makePart('l5-5', 'L5', [{ caps: ['L5.5'], start: 41, end: 50 }]),

  makePart('l6-1', 'L6', [{ caps: ['L6.1'], start: 1, end: 6 }]),
  makePart('l6-2', 'L6', [{ caps: ['L6.2'], start: 7, end: 12 }]),
  makePart('l6-3', 'L6', [{ caps: ['L6.3'], start: 13, end: 18 }]),
  makePart('l6-4', 'L6', [{ caps: ['L6.4'], start: 19, end: 24 }]),
  makePart('l6-5', 'L6', [{ caps: ['L6.5'], start: 25, end: 30 }]),

  makePart('l7-1', 'L7', [{ caps: ['L7.1'], start: 1, end: 4 }]),
  makePart('l7-2', 'L7', [{ caps: ['L7.2'], start: 5, end: 8 }]),
  makePart('l7-3', 'L7', [{ caps: ['L7.3'], start: 9, end: 12 }]),
  makePart('l7-4', 'L7', [{ caps: ['L7.4'], start: 13, end: 16 }]),
  makePart('l7-5', 'L7', [{ caps: ['L7.5'], start: 17, end: 20 }]),

  makePart('l8-1', 'L8', [{ caps: ['L8.1', 'L8.2', 'L8.3'], start: 1, end: 1 }]),
]

function cid(level, n) {
  return `${level}-${String(n).padStart(3, '0')}`
}

function describeRanges(part) {
  return part.ranges
    .map((r) => {
      const first = cid(part.level, r.start)
      const last = cid(part.level, r.end)
      const n = r.end - r.start + 1
      const capText = r.caps.join(' + ')
      return `- ${capText}: ${first}${first === last ? '' : `..${last}`}，共 ${n} 题`
    })
    .join('\n')
}

function capabilityDetail(part) {
  const caps = new Set()
  for (const r of part.ranges) for (const c of r.caps) caps.add(c)
  return Array.from(caps)
    .map((c) => `- ${c}：${LEVEL_CAPABILITIES[part.level][c]}`)
    .join('\n')
}

function buildGeneratePrompt(part, catalog) {
  const formats = ALLOWED_ANSWER_FORMATS[part.level].join('、')
  const catalogText = String(catalog || '').slice(0, 6000)
  return `你是 intelligence-bench 的候选题目编写者。请只为分配给你的 JSONL 分片生成候选题目，不要修改其他任何文件。

## 背景与目标
intelligence-bench 以 Coding 为统一智能表现载体，共有 L1–L9 九级；本次需要 L1–L8 共 501 条候选，L9 预留不建题集。每道题等权、0/1 判定、整卷 90% 及格、严格逐级累积。本次产物是“候选”，不是最终 Harbor 任务包。

## 你的分工
- part_id：${part.id}
- 层级：${part.level} · ${part.taskForm}
- 必须写入文件：${part.file}
- 必须恰好生成 ${part.count} 条，ID 与能力分配如下（不得越界、缺号或重号）：
${describeRanges(part)}

## 相关能力定义
${capabilityDetail(part)}

## 层级编写要求
${LEVEL_GUIDANCE[part.level]}

## JSONL 格式（每行一个 JSON 对象，UTF-8，禁止 Markdown 代码围栏和空行）
必需字段：
{
  "id": "L1-001",
  "level": "${part.level}",
  "capabilities": ["${part.level}.1"],  // L1-L7 恰好 1 个，且必须属于本行分配的能力；L8 必须是 ["L8.1","L8.2","L8.3"]
  "task_form": "${part.taskForm}",
  "domain": "可选背景标签（非必填分布）",
  "title": "简短中文标题",
  "prompt": "完整、自包含的题目/任务描述",
  "answer_format": "${formats.split('、')[0] || formats}",  // 本层允许：${formats}
  "answer": "参考答案/验收要点/参考解法",
  "acceptance": "可执行的验收条件或测试用例",
  "scoring": "如何自动判分（0/1）",
  "source": {"type": "original", "basis": "自编，参考了哪些公开基准的任务形式（如适用）"},
  "status": "candidate"
}
字段要求：
- id 格式 ${part.level}-NNN，严格按分配范围连续生成；prompt 以中文为主，代码标识符可保留英文。
- prompt 必须自包含（不得说“如上题/见链接”）；L1/L2 答案必须唯一确定，并在 prompt 明确输出格式；L3/L4 需给完整接口、约束、至少 3 组测试（可放在 acceptance），answer 给简洁参考实现或核心算法/复杂度。
- L5–L7 必须描述具体软件项目场景、环境/约束、交付物与可验证验收条件；L7 的 prompt 绝对不能出现明确的任务清单或步骤，必须让模型自主发现、评估、执行、验证并改进。
- L8 只有 1 题：capabilities 写 ["L8.1","L8.2","L8.3"]，题目是可验证的原创研究挑战（不要直接使用千禧年难题，那属于 L9），answer 给可接受证据/评审标准，acceptance 给验证方式。
- source.type 只能是 original 或 upstream。只有当你实际通过 WebFetch 核实了具体公开题目的 URL 与 item_id 时才能写 upstream（需含 name、url、item_id、license）；否则一律 original，basis 写清设计依据，禁止编造 URL、题号或许可证。
- 题目、标题、场景必须彼此不同；同一 part 内避免重复模板。题目难度与层级匹配，不要用超纲知识。

## 可参考的 web 调研摘要（只作为设计参考；不确定或不可访问就按自己的思考自编，不要编造出处）
${catalogText || '（无外部检索摘要可用，直接依据 L 定义自编。）'}

## 写入与自检
1. 使用 Write 创建 ${part.file}（若内容较大可分批 append，但每行必须是完整 JSON）。
2. 写完后运行如下自检（必须通过后再返回）：
python3 - <<'PY'
json = __import__('json')
p = '${part.file}'
rows = [json.loads(line) for line in open(p, encoding='utf-8') if line.strip()]
assert len(rows) == ${part.count}, ('count', len(rows))
ids = [r['id'] for r in rows]
assert len(ids) == len(set(ids))
assert all(r['status'] == 'candidate' for r in rows)
assert all(r['level'] == '${part.level}' for r in rows)
assert all(r['task_form'] == '${part.taskForm}' for r in rows)
allowed = set(${JSON.stringify(ALLOWED_ANSWER_FORMATS[part.level])})
assert all(r['answer_format'] in allowed for r in rows)
print('OK', p, len(rows))
PY
3. 最终回复必须只包含以下 JSON（放在 <workflow-result> 标记中），status 为 passed 或 blocked：
<workflow-result>
{"part_id": "${part.id}", "file": "${part.file}", "count": ${part.count}, "status": "passed", "notes": "简短说明（含 web 使用情况/缺口）"}
</workflow-result>
`
}

function parseResult(raw, fallbackLabel) {
  if (raw && typeof raw === 'object') return raw
  if (typeof raw !== 'string') return { status: 'blocked', notes: 'empty output', label: fallbackLabel }
  const marked = raw.match(/<workflow-result>([\s\S]*?)<\/workflow-result>/)
  const text = marked ? marked[1].trim() : raw.trim()
  try {
    return JSON.parse(text)
  } catch (e) {
    return { status: 'blocked', notes: `not valid JSON receipt: ${String(e)}`, rawPreview: text.slice(0, 500), label: fallbackLabel }
  }
}

phase('Research')
log('Collecting verified public benchmark references with one explorer')
let catalogRaw = ''
try {
  catalogRaw = await agent(
    `请做一次只读的 web 调研，为 intelligence-bench 的 L1–L8 候选编写者提供“已核实的公开基准与任务形式参考卡”。\n` +
      `用 WebSearch/WebFetch 最多抓取 8 个页面，优先找权威稳定的公开基准文档/repo/数据卡，覆盖：\n` +
      `- L1 信息理解/信息抽取类；L2 规则执行/计算类；L3 函数级代码生成类；L4 算法/竞赛编程类；\n` +
      `- L5 多步骤编程项目/智能体编排类；L6 长期维护/SWE 类；L7 自主软件工程/开放式任务类；L8 原创研究/前沿基准类。\n` +
      `输出紧凑清单（中文即可）：每个来源写 name、url（必须是实际搜索/抓取确认过的稳定 URL）、适用层级、任务形式、许可证/使用注意、1 句可核实结论。\n` +
      `不要写代码，不要修改文件。若网络不可用或抓取失败，明确输出 WARNING 并列出已知但未核实的项不要给假 URL。`,
    { agentType: 'explorer', label: 'explorer/web-reference-catalog' }
  )
} catch (e) {
  catalogRaw = `WARNING: explorer research failed: ${String(e)}`
}

phase('Generate')
log('Generating 501 candidates across 32 independent part files')
const firstPass = await parallel(
  parts.map((part) => () => agent(buildGeneratePrompt(part, catalogRaw), {
    agentType: 'coder',
    label: `coder/${part.id}`,
    maxTokens: 16000,
  }))
)

let receipts = firstPass.map((raw, i) => {
  const parsed = parseResult(raw, parts[i].id)
  return { ...parsed, part_id: parsed.part_id || parts[i].id, expected_file: parts[i].file }
})

let failedIndexes = []
for (let i = 0; i < receipts.length; i++) {
  const r = receipts[i]
  if (r.status !== 'passed' || r.file !== parts[i].file) failedIndexes.push(i)
}

if (failedIndexes.length > 0) {
  log(`Retrying ${failedIndexes.length} failed candidate parts once`)
  const retryParts = failedIndexes.map((i) => parts[i])
  const retryRaw = await parallel(
    failedIndexes.map((i) => () => {
      const part = parts[i]
      const previous = receipts[i]
      const retryPrompt =
        buildGeneratePrompt(part, catalogRaw) +
        `\n\n上一次生成失败：${JSON.stringify(previous).slice(0, 1000)}\n请覆盖重写 ${part.file} 并完成自检，最终仍按 <workflow-result> JSON 返回。`
      return agent(retryPrompt, {
        agentType: 'coder',
        label: `coder/${part.id}/retry`,
        maxTokens: 16000,
      })
    })
  )
  for (let j = 0; j < failedIndexes.length; j++) {
    const i = failedIndexes[j]
    const parsed = parseResult(retryRaw[j], parts[i].id)
    receipts[i] = { ...parsed, part_id: parsed.part_id || parts[i].id, expected_file: parts[i].file }
  }
}

const remainingFailed = []
for (let i = 0; i < receipts.length; i++) {
  if (receipts[i].status !== 'passed' || receipts[i].file !== parts[i].file) remainingFailed.push(parts[i].id)
}

if (remainingFailed.length > 0) {
  return {
    taskId: 'intelligence-bench-candidates-501',
    goalRevision: 'r1',
    status: 'blocked',
    reason: 'Some candidate generation parts failed after retry',
    failed_parts: remainingFailed,
    receipts,
  }
}

phase('Integrate')
log('Merging parts, writing manifest/validator, updating repo status')
const manifestSpec = {
  schema_version: '1.0',
  benchmark: 'intelligence-bench',
  candidate_index_version: 'v0.1.0',
  status: 'candidate',
  total: 501,
  levels: {
    L1: { count: 100, file: 'candidates/l1.jsonl', capability_counts: { 'L1.1': 34, 'L1.2': 33, 'L1.3': 33 } },
    L2: { count: 100, file: 'candidates/l2.jsonl', capability_counts: { 'L2.1': 34, 'L2.2': 33, 'L2.3': 33 } },
    L3: { count: 100, file: 'candidates/l3.jsonl', capability_counts: { 'L3.1': 50, 'L3.2': 50 } },
    L4: { count: 100, file: 'candidates/l4.jsonl', capability_counts: { 'L4.1': 34, 'L4.2': 33, 'L4.3': 33 } },
    L5: { count: 50, file: 'candidates/l5.jsonl', capability_counts: { 'L5.1': 10, 'L5.2': 10, 'L5.3': 10, 'L5.4': 10, 'L5.5': 10 } },
    L6: { count: 30, file: 'candidates/l6.jsonl', capability_counts: { 'L6.1': 6, 'L6.2': 6, 'L6.3': 6, 'L6.4': 6, 'L6.5': 6 } },
    L7: { count: 20, file: 'candidates/l7.jsonl', capability_counts: { 'L7.1': 4, 'L7.2': 4, 'L7.3': 4, 'L7.4': 4, 'L7.5': 4 } },
    L8: { count: 1, file: 'candidates/l8.jsonl', capability_counts: { 'L8.1': 1, 'L8.2': 1, 'L8.3': 1 } },
  },
}

const integrationPrompt = `你是 intelligence-bench 的集成实现者。32 个候选分片已写入 candidates/parts/*.jsonl，请完成集成、校验、文档与状态更新。不要重新生成题目内容（除非发现格式错误需要最小修复并记录）。

## 输入
- 分片目录：candidates/parts/
- 分片清单与配额（必须严格匹配）：
${JSON.stringify(parts.map((p) => ({ id: p.id, file: p.file, level: p.level, taskForm: p.taskForm, count: p.count, ranges: p.ranges })), null, 2)}
- manifest 期望规格：
${JSON.stringify(manifestSpec, null, 2)}

## 1. 合并
- 将各 part 合并为 candidates/l1.jsonl ... candidates/l8.jsonl，按 id 数值排序（L1-001..L1-100 等）。
- 保留每行原始对象，不要改动不必要字段；每条必须满足：
  - 必需字段：id, level, capabilities, task_form, domain, title, prompt, answer_format, answer, acceptance, scoring, source, status
  - capabilities: L1-L7 恰好 1 个且属于该层能力清单；L8 恰好 ["L8.1","L8.2","L8.3"]
  - task_form 按层级固定：L1 信息理解 / L2 规则执行 / L3 编程实现 / L4 算法编程 / L5 编程项目 / L6 长期编程项目 / L7 自主运行的软件项目 / L8 原创研究
  - answer_format：L1-L2 in exact/choice/integer/boolean/json/sequence；L3-L4 = code；L5-L7 = project；L8 = research
  - source.type in original/upstream；upstream 时必须含 name,url,item_id,license，且 url 以 http(s):// 开头
  - status == candidate
- 合并并检查无重复 id、无重复（去空白后完全相同的）title/prompt。

## 2. 新建 scripts/validate_candidates.py
只用 Python 标准库；默认校验仓库根下 candidates/ 与 registry.json：
- 检查 8 个 l*.jsonl 存在、每行合法 JSON、对象非空；
- 精确检查总数 501 与每层数量（100/100/100/100/50/30/20/1）；
- 精确检查每层能力分布与 manifestSpec 一致（L8 的 capabilities 必须等于 ["L8.1","L8.2","L8.3"]，capability_counts 各记 1）；
- 校验字段完整性、类型、answer_format 枚举、source 结构、id 唯一与格式、task_form 匹配；
- 检查标题/题干无明显重复（规范化后去重）；
- 检查 manifest 存在且统计与文件一致（如果你设计 manifest 字段，务必同步校验）；
- 打印摘要：OK: 501 candidates, L1=100 ..., capability coverage=29, source counts=...；任何不满足返回非零退出码并打印 INVALID: 原因。

## 3. 生成 candidates/manifest.json
- 包含字段：schema_version, benchmark, candidate_index_version, status="candidate", total=501, levels（每层 count、file、sha256、capability_counts）, source_counts（original/upstream 数量）, files_sha256, generated_on="2026-12-22", notes（说明这是候选题集，不是正式 Harbor 任务包，未经过模型实测）。
- 所有 sha256 为最终合并文件的真实 sha256。

## 4. 生成 candidates/README.md
- 说明 schema、L1–L8 配额与能力分布、source 策略（original 自编 / upstream 已核实来源）、candidate 与正式题目的区别、如何运行校验；强调候选答案/验收条件尚需后续形式化验证。

## 5. 更新仓库状态
- 修改 README.md：更新“当前状态”、目录结构、校验命令（加入 python3 -B scripts/validate_candidates.py），说明 501 条候选已生成、正式 Harbor 任务仍待转换。
- 修改 registry.json：status="candidate_index_ready"，registry_version="v0.1.0-candidates"，每个 active dataset 的 status="candidates_ready"，增加顶层 "candidate_index": "candidates/manifest.json"；保持所有原配额定值与能力定义不变。
- 同步更新 scripts/validate_registry.py 中对 status / registry_version / dataset status 的期望，使 python3 -B scripts/validate_registry.py 继续通过；不要改 RFC 定义。
- 合并校验通过后删除 candidates/parts/ 临时目录（若失败保留并报告）。

## 6. 自检（必须实际运行并把输出写入返回）
依次运行并确认 exit code 0：
python3 -B scripts/validate_candidates.py
python3 -B scripts/validate_registry.py
python3 -B -m unittest discover -s tests -v
另外运行一个临时只读统计（不得留下临时文件）确认 501 条、所有能力被覆盖、source 计数。

## 返回
最终回复只放下面 JSON 于 <workflow-result> 标记中：
<workflow-result>
{"status":"passed","files":["candidates/l1.jsonl","...","candidates/manifest.json","candidates/README.md","scripts/validate_candidates.py"],"counts":{"L1":100,"L2":100,"L3":100,"L4":100,"L5":50,"L6":30,"L7":20,"L8":1},"evidence":["python3 -B scripts/validate_candidates.py -> OK ...","python3 -B scripts/validate_registry.py -> OK ...","unittest -> OK ..."],"notes":"..."}
</workflow-result>`

const integrationRaw = await agent(integrationPrompt, {
  agentType: 'coder',
  label: 'coder/integration',
  maxTokens: 16000,
})
const integration = parseResult(integrationRaw, 'integration')

phase('Verify')
log('Independent verification of candidate dataset, manifest, validator, and repo tests')
const verificationPrompt = `你是独立验证者，请对 intelligence-bench 的 501 条候选集与集成结果进行独立验证。不要修改项目源码；如需报告可写入 .peri/plans/verification-report.md。

## 必须验证的风险
1. 配额精确：L1 100、L2 100、L3 100、L4 100、L5 50、L6 30、L7 20、L8 1，合计 501；每层能力分布符合：
   L1: L1.1=34, L1.2=33, L1.3=33
   L2: L2.1=34, L2.2=33, L2.3=33
   L3: L3.1=50, L3.2=50
   L4: L4.1=34, L4.2=33, L4.3=33
   L5: 每项 10
   L6: 每项 6
   L7: 每项 4
   L8: 1 条且 capabilities == ["L8.1","L8.2","L8.3"]
2. 每条 JSONL 合法，ID 唯一且在范围，必需字段齐全、非空、answer_format 与层级匹配、source 结构合法（upstream 必须有 name/url/item_id/license，无编造迹象；抽查若干）。
3. 无重复/占位标题和题干；L1/L2 答案唯一性抽检；L3/L4 至少包含接口与测试；L5-L7 验收条件具体；L7 题目不得泄漏任务清单。
4. manifest 的 sha256/计数与文件一致；candidates/README.md 描述与真实文件一致。
5. 仓库集成：registry.json 状态更新后 scripts/validate_registry.py 仍通过；README 校验命令正确；原有 scoring 单元测试无回归；candidates/parts 已清理。
6. 抽样至少 15 条（每层至少 1 条，覆盖多个能力）人工/脚本检查质量与答案一致性。

## 必须实际运行命令
先阅读 README/RFC 和 candidates/README.md，然后运行：
python3 -B scripts/validate_candidates.py
python3 -B scripts/validate_registry.py
python3 -B -m unittest discover -s tests -v
并自己写一段只读 Python 命令独立复算配额、能力分布、重复、sha256 与抽样。验证报告采用定义要求的 Check/Command run/Output observed/Result 格式，最后一行恰好是 VERDICT: PASS 或 VERDICT: FAIL 或 VERDICT: PARTIAL。

注意：如果发现任何配额/格式/内容硬伤，不要只给 PASS；按实际返回 FAIL/PARTIAL 并列出证据。`
const verificationRaw = await agent(verificationPrompt, {
  agentType: 'verification',
  label: 'verification/candidates-501',
  maxTokens: 12000,
})
const verification = parseResult(verificationRaw, 'verification')

return {
  taskId: 'intelligence-bench-candidates-501',
  goalRevision: 'r1',
  status: 'completed',
  generation: receipts,
  integration,
  verification,
}
