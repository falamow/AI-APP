#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
M1 端到端验收执行器（LLM + KG 数据底座）

只依赖 Python 3.8+ 标准库，不需要安装任何第三方包，单文件即可运行。
输入是一份「运行导出文件」(run export)，即 M1 系统按固定契约导出的 JSON；
脚本对它执行 6 条验收检查，输出控制台结论 + 可选 JSON/Markdown 报告。

用法：
    python3 verify/run_acceptance.py --export run_export.json
    python3 verify/run_acceptance.py --export run_a.json --compare run_b.json
    python3 verify/run_acceptance.py --export run_export.json --md-out report.md --json-out report.json

退出码：
    0  全部通过
    1  存在失败项（需修复后重跑）
    2  验收未完成（例如缺少复跑样本、缺少必要的人为构造记录）

数据契约与每项检查的口径见 verify/README.md。
"""

import argparse
import hashlib
import json
import os
import random
import statistics
import sys
from datetime import datetime

SCHEMA_VERSION = "m1-export/1"
EXPECTED_STAGES = ["ingest", "parse", "extract", "ontology", "summary", "review", "index"]
LAYERS = {"main", "candidate", "quarantine"}
STATUSES = {"approved", "rejected", "voided", "pending"}

# 层与状态的合法组合（详见 README「层-状态一致性」）
LAYER_STATUS = {
    "main": {"approved"},
    "candidate": {"pending", "rejected"},
    "quarantine": {"voided", "pending"},
}


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------

def now_str():
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S%z")


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def norm(s):
    return (s or "").strip()


def result(check_id, name, status, summary, evidence=None, hint=None):
    return {
        "id": check_id,
        "name": name,
        "status": status,          # PASS / FAIL / SKIP / RECORDED
        "summary": summary,
        "evidence": evidence or [],
        "hint": hint or "",
    }


class Ctx:
    """把导出文件预处理成便于检查的结构。"""

    def __init__(self, exp, path):
        self.exp = exp
        self.path = path
        self.run = exp.get("run", {}) or {}
        self.documents = exp.get("documents", []) or []
        self.triples = exp.get("triples", []) or []
        self.metrics = exp.get("metrics", {}) or {}
        self.thresholds = exp.get("thresholds", {}) or {}

        self.doc_index = {d.get("doc_id"): d for d in self.documents}
        self.chunk_index = {}
        for d in self.documents:
            for c in d.get("chunks", []) or []:
                self.chunk_index[c.get("chunk_id")] = (d, c)

        self.triple_index = {t.get("triple_id"): t for t in self.triples}

        view = exp.get("main_view") or {}
        if isinstance(view, dict) and "triple_ids" in view:
            self.main_view = list(view.get("triple_ids") or [])
            self.main_view_source = "export.main_view"
        else:
            self.main_view = [t.get("triple_id") for t in self.triples
                              if t.get("layer") == "main" and t.get("status") == "approved"]
            self.main_view_source = "按 layer/status 推导"

    def fingerprint(self):
        rows = []
        for t in self.triples:
            rows.append("|".join([
                norm(t.get("triple_id")), norm(t.get("subject")),
                norm(t.get("predicate")), norm(t.get("object")),
                norm(t.get("layer")), norm(t.get("status")),
            ]))
        return sha256_text("\n".join(sorted(rows)))


def resolve_source(ctx, src):
    """把来源定位到具体 chunk，返回 (ok, chunk, err)。"""
    chunk_id = src.get("chunk_id")
    if not chunk_id:
        return False, None, "来源缺少 chunk_id"
    hit = ctx.chunk_index.get(chunk_id)
    if not hit:
        return False, None, "chunk_id=%s 在文档中不存在" % chunk_id
    _, chunk = hit
    text = chunk.get("text", "") or ""
    cs, ce = src.get("char_start"), src.get("char_end")
    if not isinstance(cs, int) or not isinstance(ce, int):
        return False, chunk, "来源缺少整型 char_start/char_end"
    if cs < 0 or ce <= cs:
        return False, chunk, "偏移非法：[%s, %s)" % (cs, ce)
    if ce > len(text):
        return False, chunk, "偏移越界：char_end=%d > chunk 长度 %d" % (ce, len(text))
    if src.get("doc_id") and chunk and src.get("doc_id") != ctx.doc_index.get(src.get("doc_id"), {}).get("doc_id"):
        return False, chunk, "来源 doc_id 与 chunk 所属文档不一致"
    return True, chunk, ""


# --------------------------------------------------------------------------
# 检查 1：链路跑通
# --------------------------------------------------------------------------

def check_pipeline(ctx):
    ev, errs = [], []

    if ctx.exp.get("schema_version") != SCHEMA_VERSION:
        errs.append("schema_version 应为 %s，实际为 %r" % (SCHEMA_VERSION, ctx.exp.get("schema_version")))

    stages = {s.get("name"): s.get("status") for s in (ctx.run.get("stages") or [])}
    missing = [s for s in EXPECTED_STAGES if stages.get(s) != "done"]
    if missing:
        errs.append("阶段未完成或缺失：%s" % ", ".join(missing))
    ev.append("阶段：%d/%d 完成（%s）" % (
        sum(1 for s in EXPECTED_STAGES if stages.get(s) == "done"), len(EXPECTED_STAGES), ", ".join(EXPECTED_STAGES)))

    if not ctx.documents:
        errs.append("没有文档记录")
    empty_doc = [d.get("doc_id") for d in ctx.documents if not (d.get("chunks") or [])]
    if empty_doc:
        errs.append("文档无分块：%s" % ", ".join(map(str, empty_doc)))
    if not ctx.triples:
        errs.append("没有三元组记录")
    ev.append("文档 %d 篇 / 分块 %d 个 / 三元组 %d 条" % (
        len(ctx.documents), len(ctx.chunk_index), len(ctx.triples)))

    for t in ctx.triples:
        tid = t.get("triple_id")
        if t.get("layer") not in LAYERS:
            errs.append("%s 层标识非法：%r" % (tid, t.get("layer")))
        if t.get("status") not in STATUSES:
            errs.append("%s 状态非法：%r" % (tid, t.get("status")))
        allowed = LAYER_STATUS.get(t.get("layer"), set())
        if allowed and t.get("status") not in allowed:
            errs.append("%s 层-状态不一致：layer=%s status=%s" % (tid, t.get("layer"), t.get("status")))
        for field in ("batch_id", "model_id", "model_version"):
            if not norm(t.get(field)):
                errs.append("%s 缺少 %s（无法追溯由哪次抽取、哪个模型产出）" % (tid, field))
        sources = t.get("sources") or []
        if not sources:
            errs.append("%s 没有来源（不可追溯）" % tid)
        for src in sources:
            ok, _, err = resolve_source(ctx, src)
            if not ok:
                errs.append("%s 来源无效：%s" % (tid, err))
        if t.get("layer") == "candidate" and t.get("status") == "pending" and not norm(t.get("summary")):
            errs.append("%s 待审但缺少 summary（审核人无法判断）" % tid)

    if errs:
        return result("A1", "链路跑通", "FAIL",
                      "导出存在 %d 处结构/追溯问题" % len(errs), ev + errs[:40],
                      "先修数据再谈准确率：链路不成立时，其余检查没有意义")
    return result("A1", "链路跑通", "PASS",
                  "%d 篇文档、%d 条三元组全部可追溯到原文位置" % (len(ctx.documents), len(ctx.triples)), ev)


# --------------------------------------------------------------------------
# 检查 2：溯源命中
# --------------------------------------------------------------------------

def check_trace(ctx, sample_size, seed):
    ids = [i for i in ctx.main_view if i in ctx.triple_index]
    if not ids:
        return result("A2", "溯源命中", "FAIL", "主图没有可用三元组，无法抽样", [], "先跑通 A1")
    rnd = random.Random(seed)
    picked = sorted(rnd.sample(ids, min(sample_size, len(ids))))

    hits, misses = 0, []
    for tid in picked:
        t = ctx.triple_index[tid]
        sources = t.get("sources") or []
        if not sources:
            misses.append("%s：无来源" % tid)
            continue
        ok_any = False
        problems = []
        for src in sources:
            ok, chunk, err = resolve_source(ctx, src)
            if not ok:
                problems.append(err)
                continue
            quote = norm(src.get("quote"))
            if not quote:
                problems.append("来源缺少 quote，无法验证原文位置")
                continue
            text = chunk.get("text", "") or ""
            if quote in text:
                ok_any = True
                break
            problems.append("quote 不在 chunk 文本中（可能定位错段落）")
        if ok_any:
            hits += 1
        else:
            misses.append("%s：%s" % (tid, "；".join(sorted(set(problems))) or "未知原因"))

    rate = hits / float(len(picked))
    detail = ["抽样 %d 条，命中 %d 条，命中率 %.1f%%（要求 100%%）" % (len(picked), hits, rate * 100),
              "抽样方式：seed=%d 的固定随机抽样，结果可复现" % seed]
    if misses:
        return result("A2", "溯源命中", "FAIL", "命中率未达 100%", detail + misses[:20],
                      "逐条修复后重跑；定位错误通常来自分块偏移计算或跨页拼接")
    return result("A2", "溯源命中", "PASS",
                  "%d/%d 条可点回原文并命中引用文本，命中率 100%%" % (hits, len(picked)), detail)


# --------------------------------------------------------------------------
# 检查 3：隔离有效
# --------------------------------------------------------------------------

def check_quarantine(ctx, sample_size, seed):
    rejected = [t for t in ctx.triples if t.get("status") == "rejected"]
    if not rejected:
        return result("A3", "隔离有效", "FAIL", "导出中没有被驳回的三元组，无法验证隔离",
                      [], "验收需要至少 10 条驳回记录；请用真实审核动作产生，不要伪造")
    rnd = random.Random(seed + 1)
    picked = rnd.sample(rejected, min(sample_size, len(rejected)))

    main_set = set(ctx.main_view)
    errs, ev = [], []
    for t in picked:
        tid = t.get("triple_id")
        if t.get("layer") == "main" or tid in main_set:
            errs.append("%s 被驳回却出现在主干层/主图查询结果中" % tid)
        if not (t.get("review") or []):
            errs.append("%s 没有审核记录" % tid)
            continue
        last = (t.get("review") or [])[-1]
        for f in ("actor", "at", "reason"):
            if not norm(last.get(f)):
                errs.append("%s 审核记录缺少 %s" % (tid, f))
        if last.get("action") not in ("reject", "rejected"):
            errs.append("%s 最后一条审核动作不是驳回：%r" % (tid, last.get("action")))

    bad_in_view = [tid for tid in ctx.main_view
                   if tid in ctx.triple_index and ctx.triple_index[tid].get("status") != "approved"]
    if bad_in_view:
        errs.append("主图查询结果包含非 approved 数据：%s" % ", ".join(bad_in_view[:10]))

    ev.append("驳回记录 %d 条，抽样 %d 条；主图可见 %d 条（来源：%s）" % (
        len(rejected), len(picked), len(ctx.main_view), ctx.main_view_source))
    if errs:
        return result("A3", "隔离有效", "FAIL", "存在 %d 处隔离失效" % len(errs), ev + errs[:20],
                      "驳回数据必须留在候选层并带审核理由，主干层只能有 approved")
    return result("A3", "隔离有效", "PASS",
                  "%d 条驳回数据均未进入主干层，且理由/审核人/时间可查" % len(picked), ev)


# --------------------------------------------------------------------------
# 检查 4：反向验证（误审通过可反查并作废）
# --------------------------------------------------------------------------

def check_void(ctx):
    voided = [t for t in ctx.triples if t.get("status") == "voided"]
    if not voided:
        return result("A4", "反向验证", "SKIP", "导出中没有作废记录，无法验证「误审通过后可反查并作废」",
                      [], "验收前需人为构造：把一条错误三元组审核通过，再按来源批次反查并作废")

    main_set = set(ctx.main_view)
    errs, ev = [], []
    for t in voided:
        tid = t.get("triple_id")
        actions = [r.get("action") for r in (t.get("review") or [])]
        if "approve" not in actions and "approved" not in actions:
            errs.append("%s 缺少「曾通过审核」的历史（应能证明它曾进入主干层）" % tid)
        if not any(a in ("void", "voided") for a in actions):
            errs.append("%s 缺少作废动作记录" % tid)
        last = (t.get("review") or [])[-1] if t.get("review") else {}
        if not norm(last.get("reason")):
            errs.append("%s 作废没有填写理由" % tid)
        if tid in main_set:
            errs.append("%s 已作废但仍出现在主图查询结果中" % tid)
        if t.get("layer") != "quarantine":
            errs.append("%s 作废后应移入隔离区，实际 layer=%s" % (tid, t.get("layer")))

    ev.append("作废记录 %d 条；审核历史：%s" % (
        len(voided), "；".join("%s→%s" % (t.get("triple_id"), [r.get("action") for r in (t.get("review") or [])])
                              for t in voided[:5])))
    if errs:
        return result("A4", "反向验证", "FAIL", "作废链路不完整", ev + errs[:20],
                      "作废必须是「可追溯的动作」而不是删除数据")
    return result("A4", "反向验证", "PASS",
                  "误审数据可反查、可作废，作废后不再出现在主图查询中", ev)


# --------------------------------------------------------------------------
# 检查 5：质量基线（D6 未定，只记录不判定）
# --------------------------------------------------------------------------

def check_baseline(ctx):
    m = ctx.metrics
    rows, errs = [], []

    gold = m.get("gold") or {}
    tp, fp, fn = gold.get("true_positive"), gold.get("false_positive"), gold.get("false_negative")
    if all(isinstance(x, int) for x in (tp, fp, fn)) and (tp + fp + fn) > 0:
        precision = tp / float(tp + fp) if (tp + fp) else 0.0
        recall = tp / float(tp + fn) if (tp + fn) else 0.0
        f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
        rows.append(("抽取 precision", "%.3f" % precision, "tp=%d fp=%d" % (tp, fp)))
        rows.append(("抽取 recall", "%.3f" % recall, "tp=%d fn=%d" % (tp, fn)))
        rows.append(("抽取 f1", "%.3f" % f1, "-"))
    else:
        rows.append(("抽取 P/R/F1", "n/a", "缺少金标集比对结果 metrics.gold"))

    approved = sum(1 for t in ctx.triples if t.get("status") == "approved")
    rejected = sum(1 for t in ctx.triples if t.get("status") == "rejected")
    if approved + rejected:
        rows.append(("审核通过率", "%.1f%%" % (100.0 * approved / (approved + rejected)),
                     "%d/%d，作废不计入" % (approved, approved + rejected)))
    else:
        rows.append(("审核通过率", "n/a", "没有审核记录"))

    durations = [r.get("duration_seconds") for t in ctx.triples for r in (t.get("review") or [])
                 if isinstance(r.get("duration_seconds"), (int, float))]
    if durations:
        rows.append(("单条审核耗时（中位数）", "%.1fs" % statistics.median(durations),
                     "样本 %d 条" % len(durations)))
    else:
        rows.append(("单条审核耗时", "n/a", "审核记录未埋点 duration_seconds"))

    scores = [s for s in (m.get("summary_scores") or []) if isinstance(s, (int, float))]
    if scores:
        rows.append(("摘要忠实度（均分）", "%.2f / 5" % (sum(scores) / float(len(scores))),
                     "人工评分 %d 条" % len(scores)))
    else:
        rows.append(("摘要忠实度", "n/a", "缺少人工评分"))

    halluc = m.get("summary_hallucination_hits")
    if isinstance(halluc, int) and halluc > 0:
        errs.append("摘要出现 %d 处「原文没有的内容」，按 P1-04 属硬性失败（与阈值无关）" % halluc)

    th = ctx.thresholds or {}
    over = []
    for key, val in th.items():
        if val is None:
            continue
        actual = dict((k, v) for k, v, _ in rows).get(key)
        try:
            if float(str(actual).replace("%", "").split()[0]) < float(val):
                over.append("%s 实测 %s < 阈值 %s" % (key, actual, val))
        except (TypeError, ValueError):
            continue
    if over:
        errs.append("低于已配置阈值：%s" % "；".join(over))

    ev = ["%s：%s（%s）" % (k, v, note) for k, v, note in rows]
    if errs:
        return result("A5", "质量基线", "FAIL", "基线存在硬性问题", ev + errs, "修复后重跑")
    if any(v is not None for v in th.values()):
        return result("A5", "质量基线", "PASS", "基线达标（已配置阈值）", ev)
    return result("A5", "质量基线", "RECORDED",
                  "已记录基线；D6 未定，阈值列全空，本项不作通过/不通过判定",
                  ev + ["thresholds 全部为 null → 只记录，不判定（D6 确认后再启用比对）"])


# --------------------------------------------------------------------------
# 检查 6：可复现
# --------------------------------------------------------------------------

def check_reproduce(ctx, compare_path):
    fp = ctx.fingerprint()
    if not compare_path:
        return result("A6", "可复现", "SKIP",
                      "未提供复跑样本，无法验证「换机重跑结果一致」",
                      ["本次指纹：%s" % fp[:16]],
                      "用 --compare 指向第二次运行的导出文件（同输入、同模型版本）")

    other = Ctx(load_json(compare_path), compare_path)
    fields = ["input_manifest_sha256", "model_id", "model_version", "prompt_version", "seed"]
    diffs = []
    for f in fields:
        a, b = ctx.run.get(f), other.run.get(f)
        if a != b:
            diffs.append("%s 不一致：%r vs %r" % (f, a, b))
    same_fp = fp == other.fingerprint()
    if not same_fp:
        a_ids = set(map(str, ctx.triple_index))
        b_ids = set(map(str, other.triple_index))
        diffs.append("三元组指纹不一致：共有 %d，仅 A 有 %d，仅 B 有 %d" % (
            len(a_ids & b_ids), len(a_ids - b_ids), len(b_ids - a_ids)))

    ev = ["A：%s" % os.path.basename(ctx.path), "B：%s" % os.path.basename(compare_path),
          "指纹 A=%s B=%s" % (fp[:16], other.fingerprint()[:16])]
    if diffs:
        return result("A6", "可复现", "FAIL", "两次运行结果不一致", ev + diffs,
                      "锁定模型版本/提示词/随机种子后重跑；若平台模型不可复现，需记录采样策略")
    return result("A6", "可复现", "PASS", "输入、模型版本与结果指纹完全一致", ev)


# --------------------------------------------------------------------------
# 报告
# --------------------------------------------------------------------------

def render_md(results, ctx, export_path, compare_path):
    icon = {"PASS": "✅ 通过", "FAIL": "❌ 失败", "SKIP": "⏭ 未完成", "RECORDED": "📝 仅记录"}
    lines = [
        "# M1 端到端验收报告",
        "",
        "- 导出文件：`%s`" % export_path,
        "- 复跑样本：`%s`" % (compare_path or "（未提供）"),
        "- run_id：`%s`" % (ctx.run.get("run_id") or "n/a"),
        "- 模型：`%s` / `%s`" % (ctx.run.get("model_id") or "n/a", ctx.run.get("model_version") or "n/a"),
        "- 生成时间：%s" % now_str(),
        "- 判定口径：D6 未确认前，所有数值阈值只记录不判定",
        "",
        "| # | 检查项 | 结果 | 说明 |",
        "|---|---|---|---|",
    ]
    for r in results:
        lines.append("| %s | %s | %s | %s |" % (r["id"], r["name"], icon.get(r["status"], r["status"]), r["summary"]))
    lines += ["", "## 明细", ""]
    for r in results:
        lines.append("### %s %s — %s" % (r["id"], r["name"], icon.get(r["status"], r["status"])))
        lines.append("")
        for e in r["evidence"]:
            lines.append("- %s" % e)
        if r.get("hint"):
            lines.append("")
            lines.append("> 处理建议：%s" % r["hint"])
        lines.append("")
    return "\n".join(lines)



# --------------------------------------------------------------------------
# 自测样例（构造数据，用来验证检查本身有效）
# --------------------------------------------------------------------------

_DOCS = [
    {"doc_id": "doc-001", "title": "动力电池技术路线白皮书（样例）", "version": "v1.0", "format": "pdf",
     "sha256": "a" * 64,
     "chunks": [
         {"chunk_id": "doc-001#c0001", "page": 3, "char_start": 0, "char_end": 60,
          "text": "锂离子电池的能量密度通常在 150 到 250 Wh/kg 之间，主要受正极材料体系影响。"},
         {"chunk_id": "doc-001#c0002", "page": 4, "char_start": 0, "char_end": 60,
          "text": "磷酸铁锂体系的循环寿命普遍在 3000 次以上，但低温性能相对受限。"},
     ]},
    {"doc_id": "doc-002", "title": "储能行业年度报告（样例）", "version": "v2.1", "format": "docx",
     "sha256": "b" * 64,
     "chunks": [
         {"chunk_id": "doc-002#c0001", "page": 1, "char_start": 0, "char_end": 58,
          "text": "2023 年全球储能新增装机约为 45 GWh，同比增长超过 90%。"},
         {"chunk_id": "doc-002#c0002", "page": 2, "char_start": 0, "char_end": 56,
          "text": "工商业储能的主要收入模式包括峰谷套利、需量管理与容量租赁。"},
     ]},
    {"doc_id": "doc-003", "title": "正极材料成本分析（样例）", "version": "v1.3", "format": "xlsx",
     "sha256": "c" * 64,
     "chunks": [
         {"chunk_id": "doc-003#c0001", "page": 1, "char_start": 0, "char_end": 54,
          "text": "三元正极材料的成本结构中，镍钴等金属原料占比超过 60%。"},
     ]},
]

_FACTS = [
    ("doc-001#c0001", "锂离子电池", "能量密度范围", "150-250 Wh/kg"),
    ("doc-001#c0001", "能量密度", "主要影响因素", "正极材料体系"),
    ("doc-001#c0002", "磷酸铁锂", "循环寿命", "3000 次以上"),
    ("doc-001#c0002", "磷酸铁锂", "低温性能", "相对受限"),
    ("doc-002#c0001", "全球储能", "2023 新增装机", "45 GWh"),
    ("doc-002#c0001", "全球储能", "同比增长", "超过 90%"),
    ("doc-002#c0002", "工商业储能", "收入模式", "峰谷套利"),
    ("doc-002#c0002", "工商业储能", "收入模式", "需量管理"),
    ("doc-002#c0002", "工商业储能", "收入模式", "容量租赁"),
    ("doc-003#c0001", "三元正极材料", "金属原料成本占比", "超过 60%"),
]


def _build_fixture():
    chunk = {}
    for d in _DOCS:
        for c in d["chunks"]:
            chunk[c["chunk_id"]] = c

    def src_of(cid, quote_len=14):
        text = chunk[cid]["text"]
        quote = text[:quote_len]
        return {"doc_id": cid.split("#")[0], "chunk_id": cid,
                "page": chunk[cid]["page"], "char_start": 0,
                "char_end": len(quote), "quote": quote}

    approved = []
    for i in range(1, 25):
        cid, s, p, o = _FACTS[(i - 1) % len(_FACTS)]
        approved.append({
            "triple_id": "t-%04d" % i, "subject": s, "predicate": p, "object": o,
            "layer": "main", "status": "approved", "confidence": 0.9,
            "batch_id": "b-01", "model_id": "platform-llm", "model_version": "2024-11",
            "sources": [src_of(cid)],
            "review": [{"action": "approve", "actor": "reviewer-01",
                        "at": "2024-12-01T10:%02d:00+08:00" % (i % 60),
                        "reason": "与原文一致", "duration_seconds": 35 + (i % 20)}],
            "summary": "原文指出：%s 的%s为 %s。" % (s, p, o),
            "created_at": "2024-12-01T09:00:00+08:00",
        })

    rejected = []
    for i in range(1, 11):
        cid, s, p, o = _FACTS[(i + 2) % len(_FACTS)]
        rejected.append({
            "triple_id": "r-%04d" % i, "subject": s, "predicate": p, "object": o + "（推断）",
            "layer": "candidate", "status": "rejected", "confidence": 0.41,
            "batch_id": "b-01", "model_id": "platform-llm", "model_version": "2024-11",
            "sources": [src_of(cid, 12)],
            "review": [{"action": "reject", "actor": "reviewer-02",
                        "at": "2024-12-01T11:%02d:00+08:00" % (i + 10),
                        "reason": "原文未直接表述该结论，属模型推断", "duration_seconds": 42}],
            "summary": "大模型认为：%s 的%s为 %s（原文未直接支持）。" % (s, p, o),
            "created_at": "2024-12-01T09:00:00+08:00",
        })

    pending = []
    for i in range(1, 4):
        cid, s, p, o = _FACTS[i]
        pending.append({
            "triple_id": "p-%04d" % i, "subject": s, "predicate": p, "object": o,
            "layer": "candidate", "status": "pending", "confidence": 0.77,
            "batch_id": "b-02", "model_id": "platform-llm", "model_version": "2024-11",
            "sources": [src_of(cid, 12)], "review": [],
            "summary": "原文说明：%s 与 %s 存在 %s 关系。" % (s, o, p),
            "created_at": "2024-12-01T09:00:00+08:00",
        })

    voided = [{
        "triple_id": "v-0001", "subject": "磷酸铁锂", "predicate": "能量密度", "object": "300 Wh/kg",
        "layer": "quarantine", "status": "voided", "confidence": 0.55,
        "batch_id": "b-01", "model_id": "platform-llm", "model_version": "2024-11",
        "sources": [src_of("doc-001#c0002", 12)],
        "review": [
            {"action": "approve", "actor": "reviewer-01", "at": "2024-12-01T10:05:00+08:00",
             "reason": "初步判断一致", "duration_seconds": 30},
            {"action": "void", "actor": "reviewer-01", "at": "2024-12-01T15:20:00+08:00",
             "reason": "复核发现原文为 3000 次循环寿命，非 300 Wh/kg，属抽取错误",
             "duration_seconds": 25},
        ],
        "summary": "大模型认为磷酸铁锂能量密度可达 300 Wh/kg（后经复核判定为错误）。",
        "created_at": "2024-12-01T09:00:00+08:00",
    }]

    return {
        "schema_version": SCHEMA_VERSION,
        "run": {
            "run_id": "run-20241201-001",
            "created_at": "2024-12-01T16:00:00+08:00",
            "input_manifest_sha256": "d" * 64,
            "model_id": "platform-llm", "model_version": "2024-11",
            "prompt_version": "extract-v0.3", "seed": 42,
            "stages": [{"name": n, "status": "done"} for n in EXPECTED_STAGES],
        },
        "documents": _DOCS,
        "triples": approved + rejected + pending + voided,
        "main_view": {
            "query": "MATCH (t:Triple {layer:'main', status:'approved'}) RETURN t.triple_id",
            "triple_ids": [t["triple_id"] for t in approved],
        },
        "metrics": {
            "gold": {"true_positive": 46, "false_positive": 6, "false_negative": 9},
            "summary_scores": [4, 5, 4, 5, 3, 4, 5, 4],
            "summary_hallucination_hits": 0,
        },
        "thresholds": {"precision": None, "recall": None, "f1": None,
                       "trace_hit_rate": None, "approval_rate": None, "summary_faithfulness": None},
    }


def _break_fixture(exp):
    """在通过样例上注入 8 处缺陷，用来证明检查确实会失败。"""
    triples = {t["triple_id"]: t for t in exp["triples"]}
    triples["t-0001"]["sources"] = []                          # A1/A2：无来源
    triples["t-0002"]["sources"][0]["char_end"] = 9999         # A1：偏移越界
    triples["r-0001"]["layer"] = "main"                        # A1/A3：驳回却在主干层
    triples["r-0002"]["review"][0]["reason"] = ""              # A3：驳回缺少理由
    triples["p-0001"]["summary"] = ""                          # A1：待审无摘要
    exp["main_view"]["triple_ids"].append("v-0001")            # A4：作废仍在主图
    triples["v-0001"]["review"] = [triples["v-0001"]["review"][1]]   # A4：缺少曾通过的历史
    exp["run"]["model_version"] = "2025-01"                    # A6：模型版本漂移
    exp["run"]["input_manifest_sha256"] = "e" * 64             # A6：输入不一致
    return exp


def make_fixtures(outdir):
    os.makedirs(outdir, exist_ok=True)
    good = _build_fixture()
    p1 = os.path.join(outdir, "m1_sample_pass.json")
    p2 = os.path.join(outdir, "m1_sample_fail.json")
    with open(p1, "w", encoding="utf-8") as f:
        json.dump(good, f, ensure_ascii=False, indent=2)
    bad = _break_fixture(json.loads(json.dumps(good)))
    with open(p2, "w", encoding="utf-8") as f:
        json.dump(bad, f, ensure_ascii=False, indent=2)
    return p1, p2


def main(argv=None):
    ap = argparse.ArgumentParser(description="M1 端到端验收执行器")
    ap.add_argument("--export", default=None, help="M1 运行导出文件（JSON）")
    ap.add_argument("--make-fixtures", default=None, metavar="DIR",
                    help="生成自测样例（pass/fail 两份）到指定目录后退出")
    ap.add_argument("--compare", default=None, help="第二次运行的导出文件，用于可复现检查")
    ap.add_argument("--trace-sample", type=int, default=20, help="溯源命中抽样条数（默认 20）")
    ap.add_argument("--quarantine-sample", type=int, default=10, help="隔离验证抽样条数（默认 10）")
    ap.add_argument("--seed", type=int, default=42, help="抽样随机种子（默认 42，保证可复现）")
    ap.add_argument("--json-out", default=None, help="输出 JSON 报告路径")
    ap.add_argument("--md-out", default=None, help="输出 Markdown 报告路径")
    args = ap.parse_args(argv)

    if args.make_fixtures:
        p1, p2 = make_fixtures(args.make_fixtures)
        print("已生成自测样例：")
        print("  %s" % p1)
        print("  %s" % p2)
        if not args.export:
            return 0

    if not args.export:
        print("缺少 --export（或使用 --make-fixtures 仅生成样例）", file=sys.stderr)
        return 2
    if not os.path.exists(args.export):
        print("找不到导出文件：%s" % args.export, file=sys.stderr)
        return 2

    ctx = Ctx(load_json(args.export), args.export)
    results = [
        check_pipeline(ctx),
        check_trace(ctx, args.trace_sample, args.seed),
        check_quarantine(ctx, args.quarantine_sample, args.seed),
        check_void(ctx),
        check_baseline(ctx),
        check_reproduce(ctx, args.compare),
    ]

    # 控制台输出
    icon = {"PASS": "[PASS]", "FAIL": "[FAIL]", "SKIP": "[SKIP]", "RECORDED": "[REC] "}
    print("=" * 68)
    print("M1 端到端验收  run_id=%s" % (ctx.run.get("run_id") or "n/a"))
    print("=" * 68)
    for r in results:
        print("%s %s %s" % (icon.get(r["status"], r["status"]), r["id"], r["name"]))
        print("       %s" % r["summary"])
        for e in r["evidence"][:6]:
            print("       - %s" % e)
        if r.get("hint"):
            print("       建议：%s" % r["hint"])
    print("-" * 68)

    fails = [r for r in results if r["status"] == "FAIL"]
    skips = [r for r in results if r["status"] == "SKIP"]
    if fails:
        code, verdict = 1, "未通过（%d 项失败）" % len(fails)
    elif skips:
        code, verdict = 2, "未完成（%d 项缺少验证条件）" % len(skips)
    else:
        code, verdict = 0, "通过"
    print("结论：%s   通过 %d / 记录 %d / 未完成 %d / 失败 %d" % (
        verdict, sum(1 for r in results if r["status"] == "PASS"),
        sum(1 for r in results if r["status"] == "RECORDED"), len(skips), len(fails)))

    if args.json_out:
        payload = {
            "generated_at": now_str(),
            "export": args.export,
            "compare": args.compare,
            "run_id": ctx.run.get("run_id"),
            "verdict": verdict,
            "exit_code": code,
            "checks": results,
        }
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print("JSON 报告：%s" % args.json_out)

    if args.md_out:
        with open(args.md_out, "w", encoding="utf-8") as f:
            f.write(render_md(results, ctx, args.export, args.compare))
        print("Markdown 报告：%s" % args.md_out)

    return code


if __name__ == "__main__":
    sys.exit(main())
