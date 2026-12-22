# intelligence-bench

**v0.1 试跑版** · 501 道有标准答案的英文文本题 · 50 道分层试跑题 · 仅依赖 Python 3.10 或更新版本的标准库

这份快照可以直接在本地运行。题集从 **BIG-Bench Hard 的 10 个子任务**重新抽取。两份 RFC 是重建提案。此前所述「10 个独立基准」的原始索引和 RFC 尚未找回，本版单独命名，不与旧版成绩合并。没有预置任何模型成绩。

## 先做离线检查

在仓库根目录执行。题目和判分所需内容已随仓库提供，无需访问外网、下载数据或配置 API 密钥。

```bash
python3 -B tools/dataset.py
python3 -B -m unittest discover -s tests -v
```

应显示 501 题、50 道试跑题、10 个任务、5 个暂定分层。校验通过后，使用本机已经启动的 OpenAI 兼容推理服务。下面以 Qwen3.5-9B 为例。

## 先跑 5 题，再补到 50 题

```bash
BASE=http://127.0.0.1:8000/v1
curl -fsS "$BASE/models"
MODEL=Qwen/Qwen3.5-9B
OUT=runs/qwen35-9b-bf16.jsonl
TAG=bw1000-bf16-local-v1

python3 bench.py run --base-url "$BASE" --model "$MODEL" --tag "$TAG" --split pilot --limit 5 --out "$OUT"
python3 bench.py run --base-url "$BASE" --model "$MODEL" --tag "$TAG" --split pilot --out "$OUT"
python3 bench.py score --split pilot --out "$OUT"
```

把 MODEL 改为服务实际返回的 ID。用 TAG 标出权重与镜像版本、推理配置。若服务需要密钥，把已有环境变量的名称传给 `--api-key-env`，勿将密钥写入命令或仓库。每个模型和配置各用一个结果文件。只有已完成题才会跳过，失败原因见终端和逐题日志。

## 补齐全量

保持上述变量不变。501 题包含 50 道试跑题，只需再跑 451 道。仅评分时不需模型在线。

```bash
python3 bench.py run --base-url "$BASE" --model "$MODEL" --tag "$TAG" --split full --out "$OUT"
python3 bench.py score --split full --out "$OUT" > runs/qwen35-9b-bf16.summary.json
```

先看 `overall.counts` 和 `coverage` 检查漏题、格式错误与截断，再看 `by_source`、`by_tier`。准确率的分母含未完成题。分层是任务结构假设，未经实证校准。结果及模型目录默认不入库。

## 文件与来源

- [题目与答案](data/items.jsonl) · [固定版本与哈希](data/manifest.json) · [来源、变更与许可](NOTICE.md)
- [RFC 0001 · 题集与能力分组](docs/rfc/0001-data.md)
- [RFC 0002 · 推理、判分与验收](docs/rfc/0002-evaluation.md)
- [本地执行与评分](bench.py) · [数据校验和重建](tools/dataset.py)

需要复查上游抽样时，在已检出指定提交的 BIG-Bench-Hard 目录旁使用 `python3 -B tools/dataset.py --source-dir /path/to/BIG-Bench-Hard/bbh`。该命令按原文件重算并核对已冻结的数据，不覆盖不同的旧文件。

**仅供评测，请勿将题目、答案或模型评测日志用于训练。**
