# M1 端到端验收脚本

对应项目计划里的 M1 验收清单（第 6 节）。目的很单一：**用可重复执行的方式判断「链路是否真的闭合」**，而不是靠演示截图。

- 只依赖 Python 3.8+ 标准库，无第三方包，单文件即可运行。
- 输入是一份「运行导出文件」，不是数据库连接 —— 验收脚本不关心实现，只检查导出的数据是否满足契约。
- 输出控制台结论 + 可选 JSON / Markdown 报告，退出码可被 CI 直接使用。

```bash
python3 verify/run_acceptance.py --export run_export.json
python3 verify/run_acceptance.py --export run_a.json --compare run_b.json \
        --md-out report.md --json-out report.json
```

退出码：`0` 全部通过 · `1` 存在失败项 · `2` 验收未完成（缺少验证条件，如没有复跑样本）。

## 一、6 条检查与判定口径

| 编号 | 检查 | 判据 | 失败含义 |
|---|---|---|---|
| A1 | 链路跑通 | 7 个阶段（ingest / parse / extract / ontology / summary / review / index）全部完成；每条三元组有批次、模型标识与版本、至少一个可解析来源；偏移落在分块文本内；层与状态组合合法；待审数据必须有摘要 | 数据模型或写入链路不成立，后续检查无意义 |
| A2 | 溯源命中 | 从主图按固定种子抽 20 条，每条来源的 `quote` 必须能在对应 chunk 文本中命中，命中率须为 100% | 出处定位不可信，"能点回原文"就是假的 |
| A3 | 隔离有效 | 驳回数据不在主干层、不在主图查询结果中；审核记录含人/时间/理由；主图查询结果里不允许出现非 approved 数据 | 脏数据已经污染主图 |
| A4 | 反向验证 | 存在"先通过、后作废"的记录；作废后有理由、已移入隔离区、不在主图查询结果中 | 出了问题无法反查、无法止损 |
| A5 | 质量基线 | 计算抽取 P/R/F1、审核通过率、单条审核耗时中位数、摘要忠实度均分；**阈值全空时只记录不判定**；但"摘要出现原文没有的内容"属硬性失败 | 基线缺失或摘要编造 |
| A6 | 可复现 | 与 `--compare` 指向的第二次运行比对：输入清单哈希、模型标识与版本、提示词版本、随机种子、三元组指纹全部一致 | 结论不可复现，等于没有结论 |

两条与 D6 相关的约定：

- `thresholds` 里所有键默认 `null`。**D6 未确认前，A5 只输出「已记录」**，不产生通过/不通过。
- 唯一不受阈值影响的硬性项是摘要编造（`metrics.summary_hallucination_hits > 0` 直接失败），因为它验证的是"有没有原文依据"，不是"够不够好"。

## 二、导出文件契约（`m1-export/1`）

```jsonc
{
  "schema_version": "m1-export/1",
  "run": {
    "run_id": "run-20241201-001",
    "created_at": "2024-12-01T16:00:00+08:00",
    "input_manifest_sha256": "…",   // 同一批输入的唯一指纹，用于复现比对
    "model_id": "platform-llm",     // 平台模型标识
    "model_version": "2024-11",     // 必须锁定，模型漂移会让结论失效
    "prompt_version": "extract-v0.3",
    "seed": 42,
    "stages": [{"name": "ingest", "status": "done"}]   // 7 个阶段
  },
  "documents": [{
    "doc_id": "doc-001", "title": "…", "version": "v1.0", "format": "pdf", "sha256": "…",
    "chunks": [{
      "chunk_id": "doc-001#c0001", "page": 3,
      "char_start": 0, "char_end": 60,   // 分块在原文中的位置
      "text": "…"
    }]
  }],
  "triples": [{
    "triple_id": "t-0001",
    "subject": "…", "predicate": "…", "object": "…",
    "layer": "main | candidate | quarantine",
    "status": "approved | rejected | pending | voided",
    "confidence": 0.9,
    "batch_id": "b-01", "model_id": "…", "model_version": "…",
    "sources": [{
      "doc_id": "doc-001", "chunk_id": "doc-001#c0001", "page": 3,
      "char_start": 0, "char_end": 14,
      "quote": "锂离子电池的能量密度"      // 必须在 chunk.text 中真实出现
    }],
    "review": [{"action": "approve", "actor": "reviewer-01", "at": "…",
                "reason": "…", "duration_seconds": 35}],
    "summary": "大模型生成的通俗复述",
    "created_at": "…"
  }],
  "main_view": {                      // 主干层查询的实际返回，作为 A3/A4 的判据
    "query": "MATCH (t:Triple {layer:'main', status:'approved'}) …",
    "triple_ids": ["t-0001"]
  },
  "metrics": {
    "gold": {"true_positive": 46, "false_positive": 6, "false_negative": 9},
    "summary_scores": [4, 5, 4],
    "summary_hallucination_hits": 0
  },
  "thresholds": {"precision": null, "recall": null, "f1": null,
                 "trace_hit_rate": null, "approval_rate": null, "summary_faithfulness": null}
}
```

层与状态的合法组合（A1 强制校验）：

| layer | 允许的 status | 含义 |
|---|---|---|
| `main` | `approved` | 审核通过、参与推理与问答 |
| `candidate` | `pending` / `rejected` | 待审 / 已驳回但留档 |
| `quarantine` | `voided` / `pending` | 已作废 / 存疑隔离 |

## 三、自测：先证明脚本本身是有效的

样例数据由脚本自己生成（不占仓库体积、不依赖真实系统），其中一份是通过样例，另一份在它之上注入了 8 处缺陷：

```bash
# 1) 生成样例
python3 verify/run_acceptance.py --make-fixtures /tmp/m1fx

# 2) 通过样例：应得 5 通过 + 1 记录，退出码 0
python3 verify/run_acceptance.py --export /tmp/m1fx/m1_sample_pass.json \
        --compare /tmp/m1fx/m1_sample_pass.json

# 3) 缺陷样例：应得 5 项失败（无来源、偏移越界、驳回进主图、作废仍在主图、模型版本漂移），退出码 1
python3 verify/run_acceptance.py --export /tmp/m1fx/m1_sample_fail.json \
        --compare /tmp/m1fx/m1_sample_pass.json

# 4) 不给 --compare 时 A6 判为「未完成」，退出码 2
python3 verify/run_acceptance.py --export /tmp/m1fx/m1_sample_pass.json
```

改动脚本后必须重跑 2~4 步：**通过样例仍全绿、缺陷样例仍被抓到**，否则说明检查被改坏了。

## 四、接到真实系统上的方式

1. 在 M1 的实现里加一个导出命令（例如 `python -m app.export --run-id … --out run_export.json`），按上面的契约输出即可，验收脚本不需要改。
2. `main_view.triple_ids` 必须是**真实执行主干层查询**的结果，不要从 `triples` 里推导 —— 否则 A3/A4 就变成了自证。
3. `metrics.gold` 来自金标集比对，`duration_seconds` 需要审核页埋点，`summary_scores` 来自人工评分；这三项缺失时 A5 会显示 `n/a`，不算失败，但也不算验收完成。
4. A4 需要一条真实的人为构造记录：把一条错误三元组审核通过，再按来源批次反查并作废。没有这条记录时 A4 判 `SKIP`。

## 五、已知限制

- 当前没有 M1 系统，仓库里的样例是**构造数据**，只用于验证脚本自身的正确性，不代表任何真实抽取质量。
- 脚本不校验多模态解析质量（扫描件、复杂表格），这部分按计划归 P1-01 单独记录基线。
- A2 只验证"引用文本能在分块中命中"，不判断语义是否等价；语义判断留给人工审核环节。
