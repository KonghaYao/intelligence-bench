# intelligence-bench 501 条候选题独立验证报告（修复复核）

- 验证对象：`/root/konghayao/intelligence-bench` 的 `candidates/`（L1–L8 共 501 条）、`candidates/manifest.json`、`candidates/README.md`、`registry.json`、校验脚本与 `tests/`，重点复核 L2-058、L3-066 两处硬伤修复及候选索引一致性。
- 验证方式：只读检查；未修改任何候选、manifest、registry、脚本、tests 或 README；仅覆盖写入本验证报告。所有复算与断言均使用独立 `python3 -B` 脚本；L3/L4 代码在 `python3 -I` 隔离子进程中执行，pytest/unittest 类题目在 `tempfile.TemporaryDirectory()` 临时目录中验证。
- 历史环境说明：当前 git 分支仍无任何提交（`git log` 返回 `fatal: your current branch 'main' does not have any commits yet`），无法用 git diff 审计“仅改动两题”的声明；采用独立全量结构校验、manifest SHA-256、每层抽样、全量 L3/L4 测试回归和文件时间戳辅助核对。

## 验证结果

### Check: 候选索引结构校验脚本
**Command run:**
```
cd /root/konghayao/intelligence-bench && python3 -B scripts/validate_candidates.py
```
**Output observed:**
```
OK: 501 candidates, L1=100, L2=100, L3=100, L4=100, L5=50, L6=30, L7=20, L8=1, capability coverage=29, source counts=original=501 upstream=0
```
**Result: PASS**

### Check: 注册表与配额一致性校验脚本
**Command run:**
```
cd /root/konghayao/intelligence-bench && python3 -B scripts/validate_registry.py
```
**Output observed:**
```
OK: 8 datasets, 501 questions, 29 active capabilities, 32 capability definitions; highest awardable L8, L9 reserved
```
**Result: PASS**

### Check: scoring 单元测试无回归
**Command run:**
```
cd /root/konghayao/intelligence-bench && python3 -B -m unittest discover -s tests -v
```
**Output observed:**
```
test_final_level_requires_contiguous_passes (test_scoring.LevelScoringTests) ... ok
test_invalid_counts_raise (test_scoring.LevelScoringTests) ... ok
test_pass_count_matches_registry_quotas (test_scoring.LevelScoringTests) ... ok
test_pass_threshold_uses_exact_integer_math (test_scoring.LevelScoringTests) ... ok

----------------------------------------------------------------------
Ran 4 tests in 0.000s

OK
```
**Result: PASS**

### Check: 独立复算配额、能力分布、ID 顺序、必填字段、source 与 manifest SHA-256
**Command run:**
```
cd /root/konghayao/intelligence-bench && python3 -B - <<'PY'
import json, hashlib, pathlib, re, collections
root=pathlib.Path('candidates')
m=json.loads((root/'manifest.json').read_text(encoding='utf-8'))
reg=json.loads(pathlib.Path('registry.json').read_text(encoding='utf-8'))
order=['L1','L2','L3','L4','L5','L6','L7','L8']
expected_counts={'L1':100,'L2':100,'L3':100,'L4':100,'L5':50,'L6':30,'L7':20,'L8':1}
expected_caps={
 'L1':{'L1.1':34,'L1.2':33,'L1.3':33},'L2':{'L2.1':34,'L2.2':33,'L2.3':33},
 'L3':{'L3.1':50,'L3.2':50},'L4':{'L4.1':34,'L4.2':33,'L4.3':33},
 'L5':{'L5.1':10,'L5.2':10,'L5.3':10,'L5.4':10,'L5.5':10},
 'L6':{'L6.1':6,'L6.2':6,'L6.3':6,'L6.4':6,'L6.5':6},
 'L7':{'L7.1':4,'L7.2':4,'L7.3':4,'L7.4':4,'L7.5':4},
 'L8':{'L8.1':1,'L8.2':1,'L8.3':1}}
req=['id','level','capabilities','task_form','domain','title','prompt','answer_format','answer','acceptance','scoring','source','status']
allrows=[]; all_ok=True
for lvl in order:
    raw=(root/f'l{lvl[1]}.jsonl').read_bytes()
    rows=[json.loads(x) for x in raw.decode('utf-8').splitlines()]
    allrows+=rows
    sha=hashlib.sha256(raw).hexdigest()
    lv=m['levels'][lvl]
    caps=collections.Counter(c for r in rows for c in r['capabilities'])
    ids_ok=[r['id'] for r in rows]==[f'{lvl}-{i:03d}' for i in range(1,expected_counts[lvl]+1)]
    reg_ds=next(d for d in reg['datasets'] if d['level']==lvl)
    ok=(len(rows)==expected_counts[lvl]==lv['count'] and sha==lv['sha256']==m['files_sha256'][lv['file']]
        and dict(caps)==expected_caps[lvl]==lv['capability_counts'] and ids_ok
        and reg_ds['count']==expected_counts[lvl] and reg_ds['capabilities']==list(expected_caps[lvl]))
    all_ok &= ok
    print(f'{lvl}: n={len(rows)} manifest_count={lv["count"]} caps={dict(caps)} caps_match={dict(caps)==lv["capability_counts"]} sha_match={sha==lv["sha256"]==m["files_sha256"][lv["file"]]} ids_sequential={ids_ok}')
print(f'total={len(allrows)} manifest_total={m["total"]} unique_ids={len({r["id"] for r in allrows})} all_levels_ok={all_ok}')
print('required_fields_nonempty=', all(all(k in r and r[k] is not None and not (isinstance(r[k],str) and not r[k].strip()) and not (isinstance(r[k],(list,dict)) and not r[k]) for k in req) for r in allrows))
print('status_all_candidate=', all(r['status']=='candidate' for r in allrows))
print('source_counts=', dict(collections.Counter(r['source']['type'] for r in allrows)), 'basis_nonempty=', all(isinstance(r['source'].get('basis'),str) and r['source']['basis'].strip() for r in allrows))
print('manifest_source_counts=', m['source_counts'])
PY
```
**Output observed:**
```
L1: n=100 manifest_count=100 caps={'L1.1': 34, 'L1.2': 33, 'L1.3': 33} caps_match=True sha_match=True ids_sequential=True
L2: n=100 manifest_count=100 caps={'L2.1': 34, 'L2.2': 33, 'L2.3': 33} caps_match=True sha_match=True ids_sequential=True
L3: n=100 manifest_count=100 caps={'L3.1': 50, 'L3.2': 50} caps_match=True sha_match=True ids_sequential=True
L4: n=100 manifest_count=100 caps={'L4.1': 34, 'L4.2': 33, 'L4.3': 33} caps_match=True sha_match=True ids_sequential=True
L5: n=50 manifest_count=50 caps={'L5.1': 10, 'L5.2': 10, 'L5.3': 10, 'L5.4': 10, 'L5.5': 10} caps_match=True sha_match=True ids_sequential=True
L6: n=30 manifest_count=30 caps={'L6.1': 6, 'L6.2': 6, 'L6.3': 6, 'L6.4': 6, 'L6.5': 6} caps_match=True sha_match=True ids_sequential=True
L7: n=20 manifest_count=20 caps={'L7.1': 4, 'L7.2': 4, 'L7.3': 4, 'L7.4': 4, 'L7.5': 4} caps_match=True sha_match=True ids_sequential=True
L8: n=1 manifest_count=1 caps={'L8.1': 1, 'L8.2': 1, 'L8.3': 1} caps_match=True sha_match=True ids_sequential=True
total=501 manifest_total=501 unique_ids=501 all_levels_ok=True
required_fields_nonempty= True
status_all_candidate= True
source_counts= {'original': 501} basis_nonempty= True
manifest_source_counts= {'original': 501, 'upstream': 0}
```
**Result: PASS**（总数 501 与分层配额、能力分布、唯一且连续的 ID、13 个必填字段非空、status 全 candidate、source 全 original 且 basis 非空、8 个 JSONL 的 SHA-256 与 manifest 的 `levels.*.sha256` / `files_sha256` 完全一致，均独立复算通过。）

### Check: L2-058 独立复算与 answer/acceptance/scoring 一致性
**Command run:**
```
cd /root/konghayao/intelligence-bench && python3 -B - <<'PY'
import json, pathlib, re
rows=[json.loads(l) for l in pathlib.Path('candidates/l2.jsonl').read_text(encoding='utf-8').splitlines()]
r=[x for x in rows if x['id']=='L2-058'][0]
normal, high, limited = 137, 24, 5
high += normal // 10; normal %= 10
limited += high // 5; high %= 5
kept_limited = 1; remaining = limited - kept_limited
fragments = remaining * 3; chests = fragments // 7; fragments %= 7
expected={"normal":normal,"high":high,"limited":kept_limited,"fragments":fragments,"chests":chests}
ans=json.loads(r['answer'])
wrong=re.compile(r'fragments\s*[=:]\s*4\b|chests\s*[=:]\s*2\b',re.I)
print('recomputed=', expected)
print('candidate_answer=', ans, 'match=', ans==expected)
print('acceptance=', r['acceptance'])
print('acceptance_has_all_values=', all(f'{k}={v}' in r['acceptance'] for k,v in expected.items()))
print('scoring=', r['scoring'])
print('wrong_value_hits=', [k for k in ('answer','acceptance','scoring') if wrong.search(r[k])])
PY
```
**Output observed:**
```
recomputed= {'normal': 7, 'high': 2, 'limited': 1, 'fragments': 5, 'chests': 4}
candidate_answer= {'normal': 7, 'high': 2, 'limited': 1, 'fragments': 5, 'chests': 4} match= True
acceptance= 解析输出 JSON 后，normal=7、high=2、limited=1、fragments=5、chests=4，且顶层仅含这五个键。
acceptance_has_all_values= True
scoring= JSON 可解析且五个字段均与参考答案完全一致得 1 分，否则 0 分。
wrong_value_hits= []
```
**Result: PASS**（完整复算：137 普通币→13 高级币+7 普通币；24+13=37 高级币→7 限定币+2 高级币；5+7=12 限定币保留 1 枚，剩余 11 枚×3=33 碎片；33=7×4+5，即普通宝箱 4、碎片 5。当前 answer、acceptance 均写 `{"normal":7,"high":2,"limited":1,"fragments":5,"chests":4}`，scoring 引用“参考答案”且不再含 `fragments=4`/`chests=2` 错误值。）

### Check: L3-066 参考实现逐条执行 prompt 公开测试与 acceptance 补充断言
**Command run:**
```
cd /root/konghayao/intelligence-bench && python3 -B - <<'PY'
import json, pathlib, subprocess, sys, tempfile, re
rows=[json.loads(l) for l in pathlib.Path('candidates/l3.jsonl').read_text(encoding='utf-8').splitlines()]
r=[x for x in rows if x['id']=='L3-066'][0]
harness=r['answer']+'''

assert top_k_words("a b a c b a", 2) == [("a", 3), ("b", 2)]
assert top_k_words("B a b", 1) == [("b", 2)]
assert top_k_words("hello_world hello", 5) == [("hello", 2), ("world", 1)]
assert top_k_words("", 3) == []
try:
    top_k_words("a b", 0); raise AssertionError("expected ValueError")
except ValueError: pass
assert top_k_words("b2b b2b a1", 2) == [("b2b", 2), ("a1", 1)]
assert top_k_words("A a A", 5) == [("a", 3)]
assert top_k_words("!!! ---", 2) == []
try:
    top_k_words("a", True); raise AssertionError("expected ValueError")
except ValueError: pass
try:
    top_k_words(123, 2); raise AssertionError("expected TypeError")
except TypeError: pass
print("public_tests_5=OK supplementary_tests_5=OK B_a_b_result=", top_k_words("B a b", 1))
'''
with tempfile.TemporaryDirectory() as td:
    p=subprocess.run([sys.executable,'-I','-c',harness],capture_output=True,text=True,cwd=td,timeout=20)
    print('exit=',p.returncode)
    print(p.stdout.strip())
    if p.stderr: print('stderr=',p.stderr.strip())
print('prompt_correct_expectation=', 'top_k_words("B a b", 1) == [("b", 2)]' in r['prompt'])
print('old_wrong_expectation_present=', any(x in r['prompt']+r['acceptance']+r['scoring'] for x in ['[("a", 1)]', "[('a', 1)]"]))
print('acceptance_mentions_public_tests=', '公开测试 5 组' in r['acceptance'])
print('scoring_mentions_public_and_supplementary=', '公开测试' in r['scoring'] and '补充断言' in r['scoring'])
PY
```
**Output observed:**
```
exit= 0
public_tests_5=OK supplementary_tests_5=OK B_a_b_result= [('b', 2)]
prompt_correct_expectation= True
old_wrong_expectation_present= False
acceptance_mentions_public_tests= True
scoring_mentions_public_and_supplementary= True
```
**Result: PASS**（prompt 5 组公开测试与 acceptance 5 组补充断言共 10 条全部在隔离进程执行通过；`top_k_words("B a b", 1)` 返回 `[('b', 2)]`，与修正后的题面一致；prompt/acceptance/scoring 不再出现旧错误期望 `[("a", 1)]`，且 acceptance/scoring 均明确要求运行公开测试与补充断言。）

### Check: 非预期改动、抽样关键字段、重复/占位题干与错误 ID 检查
**Command run:**
```
cd /root/konghayao/intelligence-bench && python3 -B - <<'PY'
import json, pathlib, re, collections
samples=['L1-001','L1-050','L1-100','L2-001','L2-034','L2-100','L3-001','L3-050','L3-066','L3-100','L4-001','L4-050','L4-100','L5-001','L5-025','L5-050','L6-001','L6-015','L6-030','L7-001','L7-005','L7-010','L7-020','L8-001']
by={}; allrows=[]
for fn in ['l1.jsonl','l2.jsonl','l3.jsonl','l4.jsonl','l5.jsonl','l6.jsonl','l7.jsonl','l8.jsonl']:
    for l in pathlib.Path('candidates',fn).read_text(encoding='utf-8').splitlines():
        r=json.loads(l); by[r['id']]=r; allrows.append(r)
empty=[]
for sid in samples:
    r=by[sid]
    if not all(str(r.get(k,'')).strip() and r.get(k) is not None for k in ('id','level','domain','title','prompt','acceptance','scoring','status')):
        empty.append(sid)
    assert r['id'].startswith(r['level']+'-') and r['source']['type']=='original' and r['source']['basis'].strip() and r['status']=='candidate'
print('sample_count=',len(samples),'per_level=',dict(collections.Counter(by[s]['level'] for s in samples)))
print('sample_ids=',','.join(samples))
print('sample_key_fields_nonempty_ok=', not empty)
def norm(s): return re.sub(r'\s+','',s).casefold()
print('dup_titles=', sum(1 for v in collections.Counter(norm(r['title']) for r in allrows).values() if v>1))
print('dup_prompts=', sum(1 for v in collections.Counter(norm(r['prompt']) for r in allrows).values() if v>1))
print('bad_ids=', [r['id'] for r in allrows if not re.fullmatch(r'L[1-8]-\d{3}', r['id']) or not r['id'].startswith(r['level']+'-')])
real_placeholder=re.compile(r'(待补充|待填写|占位题|placeholder|此处省略|^\s*(?:略|TODO)\s*$)', re.I)
print('real_placeholder_hits=', [(r['id'], r['title']) for r in allrows if real_placeholder.search(r['title']) or real_placeholder.search(r['prompt'])])
print('candidates_files=', sorted(p.name for p in pathlib.Path('candidates').iterdir()))
print('L3-041_title=', by['L3-041']['title'])
PY
```
**Output observed:**
```
sample_count= 24 per_level= {'L1': 3, 'L2': 3, 'L3': 4, 'L4': 3, 'L5': 3, 'L6': 3, 'L7': 4, 'L8': 1}
sample_ids= L1-001,L1-050,L1-100,L2-001,L2-034,L2-100,L3-001,L3-050,L3-066,L3-100,L4-001,L4-050,L4-100,L5-001,L5-025,L5-050,L6-001,L6-015,L6-030,L7-001,L7-005,L7-010,L7-020,L8-001
sample_key_fields_nonempty_ok= True
dup_titles= 0
dup_prompts= 0
bad_ids= []
real_placeholder_hits= []
candidates_files= ['README.md', 'l1.jsonl', 'l2.jsonl', 'l3.jsonl', 'l4.jsonl', 'l5.jsonl', 'l6.jsonl', 'l7.jsonl', 'l8.jsonl', 'manifest.json']
L3-041_title= 十六进制颜色转 RGB（严格格式校验）
```
**Result: PASS**（抽查 24 条、每层至少 2 条并覆盖首尾与中段；关键字段完整非空，无重复标题/题干、无错误 ID、无占位题；`candidates/` 目录仅保留 8 个 JSONL、manifest 与 README；L3-041 标题修复仍在。另对 L1-001/L1-050/L1-100/L2-001/L2-034/L2-100 逐条人工对照题面验证答案一致。）

补充文件时间戳与 L1/L2 解析检查：
```
stat -c '%y %n' candidates/l1.jsonl candidates/l2.jsonl candidates/l3.jsonl candidates/l4.jsonl candidates/l5.jsonl candidates/l6.jsonl candidates/l7.jsonl candidates/l8.jsonl candidates/manifest.json .peri/plans/verification-report.md | sort
```
**Output observed:**
```
2026-12-22 12:20:46.762131449 +0800 candidates/l1.jsonl
2026-12-22 12:20:46.778131445 +0800 candidates/l4.jsonl
2026-12-22 12:20:46.782131444 +0800 candidates/l5.jsonl
2026-12-22 12:20:46.786131443 +0800 candidates/l6.jsonl
2026-12-22 12:20:46.786131443 +0800 candidates/l7.jsonl
2026-12-22 12:20:46.786131443 +0800 candidates/l8.jsonl
2026-12-22 12:29:01.237990546 +0800 .peri/plans/verification-report.md
2026-12-22 12:31:07.017954704 +0800 candidates/l2.jsonl
2026-12-22 12:31:07.021954703 +0800 candidates/l3.jsonl
2026-12-22 12:31:07.021954703 +0800 candidates/manifest.json
```
L1/L2 答案可解析独立检查输出：
```
L1/L2 parse issues: []
sequence stored as JSON list ids: ['L2-081', 'L2-085', 'L2-093']
acceptance nonempty all 200: True
```
**Result: PASS**（在旧验证报告 12:29 之后仅 `candidates/l2.jsonl`、`candidates/l3.jsonl`、`candidates/manifest.json` 的 mtime 更新为 12:31，与修复范围一致；无 git 提交历史，该时间戳仅作辅助证据，不替代内容校验。）

### Check: L3/L4 全量公开断言回归与 L3 特殊题型 harness
**Command run:**
```
cd /root/konghayao/intelligence-bench && python3 -B - <<'PY'
# 提取 L3/L4 参考答案代码与 acceptance 中可执行公开断言，在 python3 -I 子进程中执行全部断言
# （L3 73 条含 assert，L4 100 条含 assert；完整脚本见本次会话记录）
PY
```
**Output observed:**
```
=== l3.jsonl: executed=73 passed=73 skipped=27 parse_fail=0 run_fail=0
=== l4.jsonl: executed=100 passed=100 skipped=0 parse_fail=0 run_fail=0
```
L3-051..075 bullet 公开测试复算输出：
```
L3-051..075 prompt-bullet executable check: executed 25 passed 23 failures 2
 FAIL: ('L3-067', ["NameError: name 'f' is not defined"], ...)
 FAIL: ('L3-070', ["ModuleNotFoundError: No module named 'pricing'"], '')
```
L3-067（自然语言公开测试）独立 harness、L3-070（pytest 测试文件）、L3-081/L3-089（unittest 变异测试）在临时目录的验证输出：
```
L3-067_HARNESS_OK
L3-070 ref: (0, '13 passed in 0.02s')
L3-070 mut A (rate 0.5): (1, '1 failed, 12 passed in 0.04s')
L3-070 mut B (ceil): (1, '2 failed, 11 passed in 0.04s')
L3-070 mut C (no invalid level error): (1, '3 failed, 10 passed in 0.04s')
L3-070 static import: True no skip: True
L3-070 test funcs: 7
L3-081 ref: (0, 'OK')
L3-081 A_no_lower: (1, 'FAILED (failures=4)')
L3-081 B_no_collapse: (1, 'FAILED (failures=2)')
L3-081 C_no_strip: (1, 'FAILED (failures=1)')
L3-089 ref: (0, 'OK')
L3-089 A_no_order: (1, 'FAILED (failures=1)')
L3-089 B_no_tail: (1, 'FAILED (failures=1)')
L3-089 C_m100: (1, 'FAILED (failures=2)')
```
**Result: PASS**（L3 73 条 assert 型与 L4 100 条 assert 型公开测试全部通过；L3-051..075 的 25 条中 23 条可直接执行断言通过，剩余 L3-067/070 为自然语言/pytest 题型，经独立临时目录 harness 验证通过；L3-081/L3-089 变异测试任务参考实现通过且各 3 个变异均至少 1 个测试失败，与旧报告基线一致。未发现 L3/L4 其他回归。）

### Check: 残留旧错误值/旧错误期望与 manifest notes
**Command run:**
```
cd /root/konghayao/intelligence-bench && grep -RnE 'fragments[^0-9]{0,4}=?[^0-9]{0,2}4|chests[^0-9]{0,4}=?[^0-9]{0,2}2' README.md registry.json candidates/ scripts/ tests/ scoring/ RFC/ 2>/dev/null; grep -RnF '[("a", 1)]' candidates/ 2>/dev/null; grep -RnF "[('a', 1)]" candidates/ 2>/dev/null; python3 -B -c "import json; m=json.load(open('candidates/manifest.json')); print(m['notes'])"
```
**Output observed:**
```
这是 intelligence-bench 的候选题集索引（501 条），不是正式 Harbor 任务包；候选答案与验收条件尚未经过形式化验证，也未经过模型实测。source 全部为自编原创（original=501，upstream=0）。整理时仅做一处最小修复：L3-041 原标题与 L3-024 重复（“十六进制颜色转 RGB”），已改为“十六进制颜色转 RGB（严格格式校验）”，其余题目字段未改动。 后续按独立验证报告修复两处内容硬伤：L2-058 修正 answer/acceptance 中 fragments=5、chests=4（scoring 保持通用表述不变）；L3-066 将公开测试 top_k_words(\"B a b\", 1) 的错误期望 [(\"a\", 1)] 修正为 [(\"b\", 2)]，acceptance 与 scoring 保持与公开测试一致。
```
（前两条 grep 无输出，即未在 README/registry/candidates/scripts/tests/scoring/RFC 发现旧错误值或旧错误期望。）
**Result: PASS**（manifest 的 `notes` 已同步记录两处修复，`total`/`levels`/`files_sha256`/`source_counts` 与实测一致；项目文件中无残留旧错误值或旧期望。）

## 非硬性质量风险（不影响本次 PASS）

- 参考函数名/近主题复用仍存在（与旧报告一致）：L3 有 20 个重复引用的函数名/49 个条目（如 `compare_versions`、`merge_intervals`、`moving_average`、`parse_duration`、`render_template`、`apply_discount`），L4 有 9 个/22 个条目（其中 `__init__`/`add`/`get`/`put` 为通用方法名；具体函数名如 `max_event_value`、`min_merge_cost`、`min_assignment_cost` 也有复用）。这些题目题干/标题均不重复且参考答案/公开断言可执行通过，属于候选集内容多样性优化项，不是硬性缺陷，建议后续去重或差异化。
- 仓库无 git 提交历史，无法从版本历史审计“仅修改两题”的声明；本次以全量结构/SHA-256 校验、24 条抽样、全量 L3/L4 断言回归和 mtime 辅助核对替代。

## 最终判定

修复后的 L2-058 与 L3-066 均通过独立复算与执行验证；501 条配额、能力分布、ID 顺序、必填字段、source、manifest SHA-256、校验脚本与单元测试全部通过；抽查与全量 L3/L4 回归未发现新的内容硬伤或非预期损坏。两处原有硬伤已验证消除，残留问题仅为非硬性的函数名/近主题复用质量风险。

VERDICT: PASS
