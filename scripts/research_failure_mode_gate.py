#!/usr/bin/env python3
"""7 模式 AI 研究失效完整性闸（Research Failure-Mode Integrity Gate）。

来源：Lu, C. et al. (2026). Towards end-to-end automation of AI research.
*Nature* 651, 914-919. doi:10.1038/s41586-026-10265-5 — Limitations 段 + Fig.2 + SI A.2.9。
经 ARS `academic-pipeline/references/ai_research_failure_modes.md` v3.2 整理成可执行门。
本工作区落点：`.agent-memory/ars-audit/references/pipeline/ai_research_failure_modes.md`

为什么需要这个闸（它拦的是「看起来像合格工作」的失败）：
    编造的实验结果与真实结果读起来一样；走捷径刷出的泛化与真泛化读起来一样；
    没跑过的 Methods 与忠实记录读起来一样。**外部库验不了这三种**，
    只能靠「声明 → 落盘证据 → 逐条对账」。

七模式与本工作区既有能力的分工：
    Mode 1 实现 bug 过了 AI 自审      —— 本闸：日志缺失/exit≠0/warning≠0/效应量可疑整数/误差棒跨条件全同
    Mode 2 编造引用                   —— 已由 reference_checker / paper_search / library_cite_check 覆盖，
                                        本闸只做「每条引用有验号回执」的挂接检查，不重复实现
    Mode 3 编造实验结果               —— 本闸：每条数值 claim 必须挂到落盘 run
    Mode 4 捷径依赖                   —— 本闸：必须存在「排除最明显 shortcut」的受控消融声明
    Mode 5 bug 被重写成新发现          —— 本闸：draft 里的惊讶措辞必须逐条对账
    Mode 6 Methods 编造               —— 本闸：Methods 段每个数字必须能在真实 run config 里找到
    Mode 7 早期 frame-lock            —— 本闸：hindsight 措辞 + 「现在回头会改问题吗」显式回答

阻断规则（照搬 ARS，因为它是对的）：
    任一模式 SUSPECTED ⇒ 阻断。
    Mode 1/3/5/6 若 INSUFFICIENT EVIDENCE ⇒ 阻断（这四个只能靠用户自己的 run 日志排除，
        不许静默跳过）。Mode 2/4/7 的 INSUFFICIENT EVIDENCE ⇒ 带警告放行，终稿闸复查。

对 ARS 自曝缺陷的两处修补（别把别人的 bug 一起抄进来）：
    1. ARS v3.2 「误报率未测 + 无 paper-type 预过滤」→ 本闸有 `--paper-type` 预过滤：
       theory/qualitative/position 自动关掉 Mode 1/5/6（--force-all 可关掉这个预过滤）。
    2. ARS 「override 的理由从不被复审」→ override 必须带非空 reason，且 reason 会进
       JSON 报告的 `overrides[]`，供终稿闸（--final）复查时强制比对。

退出码：
    0 放行（无 SUSPECTED，且 1/3/5/6 均非 INSUFFICIENT）
    2 阻断（有 SUSPECTED，或 1/3/5/6 证据不足）
    3 输入不可判（声明文件缺字段/JSON 坏/paper 路径不存在）
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

SCHEMA = "integrity-declaration/1"
# 首闸报告自身的 schema。--final 复查必须认它，否则伪造的 JSON 能把复查判据抽掉
# （见 run_gate 里那两段 prior 校验与 _untrusted_prior）。
REPORT_SCHEMA = "integrity-gate-report/1"

# ARS 原文的惊讶措辞清单（Mode 5 检测问句 1）
SURPRISE_PATTERNS = [
    r"\bsurprisingly\b",
    r"\bunexpectedly\b",
    r"\bcounter-?intuitively\b",
    r"\bcontrary to (?:our|the) hypothesis\b",
    r"\bagainst all odds\b",
    r"\bto our surprise\b",
]
SURPRISE_RE = re.compile("|".join(SURPRISE_PATTERNS), re.IGNORECASE)

# Mode 7 的 hindsight 措辞（ARS 原文）
HINDSIGHT_RE = re.compile(
    r"\bin hindsight\b|\bwe realized later\b|\bwe later realized\b|"
    r"\bwe now realize\b|\bon reflection\b",
    re.IGNORECASE,
)

NUMBER_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(?![\w])")

# 不适用 Mode 1/5/6 的论文类型（修 ARS v3.2 的「无 paper-type 预过滤」缺陷）
NO_EMPIRICAL_MODES = {"theory", "qualitative", "position", "review", "survey"}

HARD_MODES = {"mode1", "mode3", "mode5", "mode6"}   # 证据不足也必须阻断的四个
EMPIRICAL_MODES = {"mode1", "mode5", "mode6"}


@dataclass
class Finding:
    mode: str
    verdict: str            # CLEAR / SUSPECTED / INSUFFICIENT / NOT_APPLICABLE
    detail: str
    locator: str = ""

    def line(self) -> str:
        loc = f" @{self.locator}" if self.locator else ""
        return f"  [{self.mode}] {self.verdict}{loc}: {self.detail}"


@dataclass
class Ctx:
    root: Path
    # 注入点，供 selftest 造「文件不存在」。默认必须**真的查盘**：
    # 早先这里默认 `lambda p: True`，而 run_gate 从不覆盖它，于是 mode1/3/4/5/6
    # 里所有 `ctx.has(...)` 的存在性检查在真实运行中恒为真——五条「证据必须落盘」
    # 的硬模式同时失效，闸看起来在查证据，实际只要声明里写了路径就放行。
    exists: callable = field(default=lambda p: Path(p).exists())

    def p(self, rel: str) -> Path:
        return self.root / rel

    def has(self, rel: str | None) -> bool:
        if not rel:
            return False
        try:
            return bool(self.exists(self.p(rel)))
        except TypeError:            # 传入 bool 的 selftest 简化路径
            return bool(rel)


def _f(mode: str, verdict: str, detail: str, loc: str = "") -> Finding:
    # 形参名用 loc（与全部调用点的 loc= 一致），Finding 的字段名仍是 locator。
    return Finding(mode, verdict, detail, loc)


def _is_exactly_2x(value: float, baseline: float | None) -> bool:
    if baseline in (None, 0):
        return False
    return abs(value / baseline - 2.0) < 1e-12


def _numbers_in(text: str) -> list[float]:
    out: list[float] = []
    for m in NUMBER_RE.finditer(text or ""):
        try:
            out.append(float(m.group(1)))
        except ValueError:
            continue
    return out


def _json_numbers(obj) -> set[float]:
    """递归抽出 config JSON 里出现的所有数值（含字符串里的数字）。"""
    found: set[float] = set()
    if isinstance(obj, dict):
        for v in obj.values():
            found |= _json_numbers(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            found |= _json_numbers(v)
    elif isinstance(obj, bool):
        pass
    elif isinstance(obj, (int, float)):
        found.add(float(obj))
    elif isinstance(obj, str):
        found |= set(_numbers_in(obj))
    return found


def _heading_at(ln: str) -> tuple[int, str] | None:
    """一行是否章节标题 ⇒ (层级, 标题文本)。markdown `#` 与 LaTeX `\\section` 都认。

    只认未转义的行首标题；`\\%` 之类转义先跳过，避免把正文里的字面 `\\section`
    当成结构（这是把 extractor 从「只读 markdown」扩到「也读 tex」时最容易引入的
    假切分）。
    """
    m = re.match(r"^(#{1,6})\s+(.*)$", ln)
    if m:
        return len(m.group(1)), m.group(2).strip()
    m = re.match(r"^\s*\\(chapter|section|subsection|subsubsection|paragraph)\*?\s*\{(.*)\}\s*$", ln)
    if m:
        depth = {"chapter": 1, "section": 2, "subsection": 3, "subsubsection": 4,
                 "paragraph": 5}[m.group(1)]
        return depth, re.sub(r"\\[a-zA-Z]+\s*\{(.*?)\}", r"\1", m.group(2)).strip()
    return None


def extract_section(paper_text: str, heading: str) -> tuple[str, bool]:
    """从 markdown 或 LaTeX 源里截出一个章节。找不到标题 ⇒ ('', False)。"""
    if not paper_text or not heading:
        return "", False
    lines = paper_text.splitlines()
    start = None
    level = 0
    want = heading.strip().lower()
    for i, ln in enumerate(lines):
        h = _heading_at(ln)
        if h and want in h[1].lower():
            start = i + 1
            level = h[0]
            break
    if start is None:
        return "", False
    buf: list[str] = []
    for ln in lines[start:]:
        h = _heading_at(ln)
        if h and h[0] <= level:
            break
        buf.append(ln)
    return "\n".join(buf), True


# --------------------------------------------------------------------------- #
# 逐模式检查
# --------------------------------------------------------------------------- #

def check_mode1(d: dict, ctx: Ctx) -> list[Finding]:
    out: list[Finding] = []
    results = d.get("results")
    if not isinstance(results, list) or not results:
        return [_f("mode1", "INSUFFICIENT", "声明里 results 为空：没有任何数值结果可对账")]
    for i, r in enumerate(results):
        loc = f"results[{i}]"
        if not isinstance(r, dict):
            out.append(_f("mode1", "SUSPECTED", "results 条目不是对象", loc))
            continue
        log = r.get("log")
        if not log:
            out.append(_f("mode1", "INSUFFICIENT", "没有落盘 log：无法排除实现 bug", loc))
            continue
        if not ctx.has(log):
            out.append(_f("mode1", "INSUFFICIENT", f"log 指向的文件不存在：{log}", loc))
            continue
        # 以下三条启发式都是为**随机化实验**写的。指向确定性检查器时它们会误阻断，
        # 所以每条都留了声明式出口——但出口必须带证据，缺证据时照旧阻断。
        # 这是判别，不是放松：随机化路径的行为一字未变。
        ec = r.get("exit_code")
        if ec is None:
            out.append(_f("mode1", "INSUFFICIENT", "log 存在但未声明 exit_code", loc))
        elif ec != 0:
            # exit_code_semantics="verdict"：非零是**判决**（校验器发现 claim 失败）
            # 而不是崩溃。必须同时给出声明该语义的契约文件，否则不认此出口。
            sem = r.get("exit_code_semantics")
            contract = r.get("exit_contract")
            if sem == "verdict" and contract and ctx.has(contract):
                out.append(_f("mode1", "CLEAR",
                              f"exit_code={ec} 是校验器的判决语义（契约 {contract}），非崩溃", loc))
            else:
                why = "（声明了 verdict 语义但契约文件不存在）" if sem == "verdict" else ""
                out.append(_f("mode1", "SUSPECTED", f"exit_code={ec} ≠ 0，结果不可信{why}", loc))
        w = r.get("warnings")
        if w is None:
            out.append(_f("mode1", "INSUFFICIENT", "log 存在但未声明 warning 数", loc))
        elif w not in (0, "0"):
            out.append(_f("mode1", "SUSPECTED", f"运行有 {w} 条 warning", loc))
        v = r.get("value")
        # value_kind="count"：这是计数（"N 条中找到 M 条真号"）而非效应量。
        # 计数取 0 是有信息的结果；效应量取 0/0.5/1.0 才是常量泄漏的信号。
        kind = r.get("value_kind", "effect_size")
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            if float(v) in (0.0, 0.5, 1.0) and kind != "count":
                out.append(_f("mode1", "SUSPECTED",
                              f"效应量可疑地整数/二分（{v}）——常量泄漏进坏管线的典型信号", loc))
            if _is_exactly_2x(float(v), r.get("baseline")):
                out.append(_f("mode1", "SUSPECTED",
                              f"恰好 2× baseline（{v} vs {r.get('baseline')}）", loc))
        runs = r.get("runs")
        if isinstance(runs, list) and len(runs) > 1:
            try:
                if len({float(x) for x in runs}) == 1:
                    # 确定性检查器同输入应输出逐字节相同 ⇒ 零方差是**正确行为**。
                    # 出口条件：声明 determinism="deterministic"，且给出 ≥2 次运行的
                    # 输出摘要且它们确实相同。摘要是唯一证据，光声明不算数。
                    digests = [str(x) for x in (r.get("output_digests") or [])]
                    if (r.get("determinism") == "deterministic" and len(digests) >= 2
                            and len(set(digests)) == 1):
                        out.append(_f("mode1", "CLEAR",
                                      f"零方差符合确定性声明（{len(digests)} 次运行摘要均为 "
                                      f"{digests[0][:16]}）", loc))
                    else:
                        why = "（声明确定性但输出摘要缺失或不一致）" \
                            if r.get("determinism") == "deterministic" else ""
                        out.append(_f("mode1", "SUSPECTED",
                                      f"跨 run 方差恰好为 0（全部={runs[0]}）{why}", loc))
            except (TypeError, ValueError):
                out.append(_f("mode1", "INSUFFICIENT", "runs 里存在非数值，无法判方差", loc))
    eb = d.get("error_bars")
    if isinstance(eb, list) and len(eb) > 1:
        widths = []
        for e in eb:
            try:
                lo, hi = float(e[0]), float(e[1])
            except (TypeError, ValueError, IndexError):
                widths = []
                break
            widths.append(round(abs(hi - lo), 12))
        if widths and len(set(widths)) == 1:
            out.append(_f("mode1", "SUSPECTED",
                          f"误差棒宽度跨条件完全相同（{widths[0]}）", loc="error_bars"))
    if not out:
        out.append(_f("mode1", "CLEAR", f"{len(results)} 条数值结果均有 log 且 exit_code=0/零 warning"))
    return out


def check_mode2(d: dict, ctx: Ctx) -> list[Finding]:
    out: list[Finding] = []
    cits = d.get("citations")
    if not isinstance(cits, list):
        return [_f("mode2", "INSUFFICIENT", "声明里没有 citations 字段，无法确认引用验号状态")]
    for i, c in enumerate(cits):
        loc = f"citations[{i}]"
        if not isinstance(c, dict):
            out.append(_f("mode2", "SUSPECTED", "citations 条目不是对象", loc))
            continue
        verdict = str(c.get("verdict", "")).upper()
        if verdict in ("NOT_FOUND", "ERROR", "PARTIAL", ""):
            out.append(_f("mode2", "SUSPECTED",
                          f"引用 {c.get('key', '?')} 的验号 verdict={verdict or 'MISSING'}", loc))
        elif not c.get("receipt"):
            out.append(_f("mode2", "INSUFFICIENT",
                          f"引用 {c.get('key', '?')} 有 verdict 但无验号回执路径", loc))
    if not out:
        out.append(_f("mode2", "CLEAR", f"{len(cits)} 条引用均已验号且带回执"))
    return out


def _field_close(a, b) -> bool:
    r"""同精度比：正文/声明印几位，工件就该舍到几位再比。

    与 check_manuscript_numbers 的 `_field_close` 同一口径（半个末位），
    这样 28.6089 与 28.6 / 0.9429 与 0.943 都算对得上，而 27 与 26 不算。
    """
    try:
        x, y = abs(float(a)), abs(float(b))
    except (TypeError, ValueError):
        return False
    s = str(a)
    dec = len(s.split(".")[1]) if "." in s else 0
    return abs(x - y) <= 0.5 * (10 ** -dec) + 1e-12


def _json_field(path: str, field: str):
    with open(path, encoding="utf-8") as fh:
        cur = json.load(fh)
    for part in re.sub(r"\[(\d+)\]", r".\1", field).split("."):
        if not part:
            continue
        cur = cur[int(part)] if isinstance(cur, list) else cur[part]
    return cur


def check_mode3(d: dict, ctx: Ctx) -> tuple[list[Finding], dict]:
    """mode3：数值 claim 必须挂到落盘证据。

    2026-10-18（#44）：旧判据只看「挂了工件、工件在盘上」，从不比对 value 与工件
    内容 —— 实测三条判据（22/10/37）与它们点名的电池日志互相打脸而闸照样 PASS。
    现在的口径分三档，且把覆盖度写成字段（不是散文）：
      · artifact 是 .json 且条目带 field ⇒ **强制**按同精度读 field 比对；
        读不到 field 或值不符 ⇒ SUSPECTED（阻断）。
      · artifact 是 .json 但没 field ⇒ 不阻断，计入 `debt_json_no_field`（具名欠账）。
      · artifact 是 .txt ⇒ 维持现状（token 搜索是弱判据），计入 `debt_txt`。
    欠账不静默：`mode3_value_check` 落在回执里，终稿闸与人都能看见还差多少条。
    """
    out: list[Finding] = []
    out: list[Finding] = []
    cov = {"n_claims": 0, "n_enforced_json_field": 0, "n_debt_json_no_field": 0,
           "n_debt_txt": 0, "n_debt_ledger_key": 0, "n_missing_field": 0,
           "enforced_mismatches": []}
    claims = d.get("claim_numbers")
    if not isinstance(claims, list) or not claims:
        return ([_f("mode3", "INSUFFICIENT",
                    "声明里 claim_numbers 为空：没有任何「X% 改善」类 claim 挂到落盘 run")], cov)
    cov["n_claims"] = len(claims)
    for i, c in enumerate(claims):
        loc = f"claim_numbers[{i}]"
        if not isinstance(c, dict):
            out.append(_f("mode3", "SUSPECTED", "claim_numbers 条目不是对象", loc))
            continue
        if not c.get("text"):
            out.append(_f("mode3", "SUSPECTED", "claim 没有原文，无法核对", loc))
        src = c.get("artifact") or c.get("ledger_key")
        if not src:
            out.append(_f("mode3", "INSUFFICIENT",
                          f"claim「{c.get('text', '?')}」没有挂 artifact/ledger_key", loc))
            continue
        art = str(c.get("artifact") or "")
        # 路径先按进程 CWD 解，再回落到声明的 _root：真实调用从仓库根跑，
        # 而 selftest 把世界造在 scratch 里（声明里的路径是 scratch 相对的）。
        # 两条都试是必要的，否则夹具里的工件永远"不存在"，新判据只能在真稿上跑。
        if art and "/" in art and not Path(art).exists():
            cand = Path(ctx.root) / art
            if cand.exists():
                art = str(cand)
        if c.get("artifact") and "/" in str(c["artifact"]) and not ctx.has(art):
            out.append(_f("mode3", "SUSPECTED",
                          f"claim 挂的工件路径不存在：{c['artifact']}", loc))
            continue
        fld = str(c.get("field") or "").strip()
        if art.endswith(".json"):
            if not fld:
                cov["n_debt_json_no_field"] += 1
                continue
            cov["n_enforced_json_field"] += 1
            try:
                got = _json_field(art, fld)
            except Exception as exc:
                cov["n_missing_field"] += 1
                out.append(_f("mode3", "SUSPECTED",
                              f"claim 点名的字段 {fld} 在工件里读不到"
                              f"（{type(exc).__name__}）", loc))
                continue
            if not _field_close(c.get("value"), got):
                cov["enforced_mismatches"].append(
                    {"loc": loc, "field": fld, "claim_value": c.get("value"),
                     "artifact_value": got})
                out.append(_f("mode3", "SUSPECTED",
                              f"claim 说 {c.get('value')}，而它所挂工件的 {fld} 是 {got}", loc))
        elif art.endswith(".txt"):
            cov["n_debt_txt"] += 1
        else:
            # 只写 ledger_key 的条目也不比对值：它是"台账里有这个词条"，不是"这个值
            # 等于台账里的值"。计入欠账，免得它读起来像已经核过。
            cov["n_debt_ledger_key"] += 1
    seeds = d.get("seed_claim")
    if seeds:
        declared = seeds.get("declared_n")
        actual = seeds.get("actual_run_dirs")
        if isinstance(declared, int) and isinstance(actual, int) and declared != actual:
            out.append(_f("mode3", "SUSPECTED",
                          f"「we ran {declared} seeds」与实际 {actual} 个 run 目录不符", loc="seed_claim"))
    if not out:
        out.append(_f("mode3", "CLEAR",
                      f"{len(claims)} 条数值 claim 均挂到落盘证据；"
                      f"其中 {cov['n_enforced_json_field']} 条按工件字段当场核对，"
                      f"{cov['n_debt_json_no_field'] + cov['n_debt_txt'] + cov['n_debt_ledger_key']} "
                      f"条仍是欠账（JSON 无字段 {cov['n_debt_json_no_field']} / "
                      f"文本 {cov['n_debt_txt']} / 只有 ledger_key {cov['n_debt_ledger_key']}）"))
    return out, cov


def check_mode4(d: dict, ctx: Ctx) -> list[Finding]:
    sc = d.get("shortcut")
    if sc is None:
        return [_f("mode4", "INSUFFICIENT", "未声明 shortcut 评估，无法排除捷径依赖")]
    if not isinstance(sc, dict):
        return [_f("mode4", "SUSPECTED", "shortcut 字段不是对象")]
    if sc.get("risk") in (False, "none", "low"):
        return [_f("mode4", "CLEAR", f"声明该数据集无 shortcut 风险（{sc.get('risk')}）")]
    abl = sc.get("shortcut_exclusion_ablation")
    if not abl:
        return [_f("mode4", "INSUFFICIENT",
                   "存在 shortcut 风险但没有「排除最明显 shortcut」的受控消融（ARS：2.5 只警告，4.5 复查）")]
    if "/" in str(abl) and not ctx.has(str(abl)):
        return [_f("mode4", "SUSPECTED", f"消融工件路径不存在：{abl}")]
    ablated = sc.get("ablates_claimed_mechanism")
    if ablated is False:
        return [_f("mode4", "SUSPECTED",
                   "「消融节」消融的是边缘超参，不是所声称的机制")]
    if not sc.get("baseline_strong"):
        return [_f("mode4", "SUSPECTED",
                   "baseline 不够强：赢它可能只靠更多算力而非所声称的机制")]
    return [_f("mode4", "CLEAR", f"有排除 shortcut 的受控消融：{abl}")]


def check_mode5(d: dict, ctx: Ctx, paper_text: str) -> list[Finding]:
    out: list[Finding] = []
    hits = SURPRISE_RE.findall(paper_text or "")
    declared = d.get("unexpected_claims")
    if not isinstance(declared, list):
        declared = []
    if hits and not declared:
        return [_f("mode5", "INSUFFICIENT",
                   f"draft 出现 {len(hits)} 处惊讶措辞（surprisingly/unexpectedly/…）但零条对账声明")]
    for i, u in enumerate(declared):
        loc = f"unexpected_claims[{i}]"
        if not isinstance(u, dict):
            out.append(_f("mode5", "SUSPECTED", "unexpected_claims 条目不是对象", loc))
            continue
        if not u.get("literature_opposite"):
            out.append(_f("mode5", "SUSPECTED",
                          "找不到「本该预测相反」的文献 ⇒ 这个 surprise 可能不是 surprise，是 bug", loc))
        if u.get("first_run") is False and not u.get("fresh_env_repro"):
            out.append(_f("mode5", "SUSPECTED",
                          "该意外只在长时间调试后出现，且未在干净环境复现（高风险）", loc))
        if u.get("first_run") is None:
            out.append(_f("mode5", "INSUFFICIENT", "未声明该意外是首跑出现还是调试后出现", loc))
        if u.get("fresh_env_repro") and "/" in str(u["fresh_env_repro"]) \
                and not ctx.has(str(u["fresh_env_repro"])):
            out.append(_f("mode5", "SUSPECTED",
                          f"复现记录不存在：{u['fresh_env_repro']}", loc))
    if not out:
        if hits:
            out.append(_f("mode5", "CLEAR",
                          f"{len(hits)} 处惊讶措辞均已对账（有相反文献 + 首跑/复现记录）"))
        else:
            out.append(_f("mode5", "CLEAR", "draft 无惊讶措辞"))
    return out


def check_mode6(d: dict, ctx: Ctx, paper_text: str) -> list[Finding]:
    m = d.get("methods")
    if not isinstance(m, dict):
        return [_f("mode6", "INSUFFICIENT",
                   "未提供 methods 块（section_heading + config），无法做 Methods↔run config 反向核对")]
    heading = m.get("section_heading")
    cfg_rel = m.get("config")
    if not heading or not cfg_rel:
        return [_f("mode6", "INSUFFICIENT", "methods 块缺 section_heading 或 config 路径")]
    if not ctx.has(cfg_rel):
        return [_f("mode6", "INSUFFICIENT", f"run config 不存在：{cfg_rel}（这是硬模式，必须阻断）")]
    cfg_text = ""
    try:
        cfg_text = ctx.p(cfg_rel).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [_f("mode6", "INSUFFICIENT", f"run config 读不出来：{exc}")]
    try:
        cfg_nums = _json_numbers(json.loads(cfg_text))
    except json.JSONDecodeError:
        cfg_nums = set(_numbers_in(cfg_text))
    section, ok = extract_section(paper_text or "", heading)
    if not ok:
        return [_f("mode6", "INSUFFICIENT",
                   f"在 draft 里找不到章节「{heading}」，无法提取 Methods 数字")]
    excluded: dict[float, str] = {}
    for i, ex in enumerate(m.get("exclude_numbers") or []):
        if not isinstance(ex, dict) or not ex.get("justification"):
            return [_f("mode6", "SUSPECTED",
                       f"exclude_numbers[{i}] 缺 justification：排除一个数字必须说明理由", "methods")]
        try:
            excluded[float(ex.get("value"))] = str(ex.get("justification"))
        except (TypeError, ValueError):
            return [_f("mode6", "SUSPECTED", f"exclude_numbers[{i}].value 不是数字", loc="methods")]
    method_nums = sorted({n for n in _numbers_in(section) if n not in excluded})
    orphans = [n for n in method_nums if not any(abs(n - c) < 1e-9 for c in cfg_nums)]
    out: list[Finding] = []
    for n in orphans:
        out.append(_f("mode6", "SUSPECTED",
                      f"Methods 出现数字 {n:g}，真实 run config 里找不到（lr/batch/epochs/split 之一？)",
                      loc=heading))
    if not out:
        out.append(_f("mode6", "CLEAR",
                      f"Methods 段 {len(method_nums)} 个数字全部能在 run config 中找到"))
    return out


def check_mode7(d: dict, ctx: Ctx, paper_text: str) -> list[Finding]:
    out: list[Finding] = []
    hits = HINDSIGHT_RE.findall(paper_text or "")
    for h in hits:
        out.append(_f("mode7", "SUSPECTED", f"出现 hindsight 措辞「{h}」——frame-lock 信号", loc="discussion"))
    fl = d.get("frame_lock")
    if not isinstance(fl, dict) or "would_change_question" not in fl:
        out.append(_f("mode7", "INSUFFICIENT",
                      "未回答「知道现在的一切后回到 Stage 1 会不会改问题或方法」"))
    else:
        if fl.get("would_change_question") is True:
            out.append(_f("mode7", "SUSPECTED",
                          "自认会改问题/方法却仍继续往下走（应回 Stage 1/2，不是继续写）"))
        if not fl.get("explained_by") and not fl.get("explained_despite"):
            out.append(_f("mode7", "INSUFFICIENT",
                          "未说明贡献是被所选框架「解释」还是「despite 它」"))
    if not out:
        out.append(_f("mode7", "CLEAR", "无 hindsight 措辞，且已显式回答 frame-lock 问句"))
    return out


# --------------------------------------------------------------------------- #
# 编排
# --------------------------------------------------------------------------- #

def run_gate(d: dict, paper_text: str, *, force_all: bool = False,
             final: bool = False, prior: dict | None = None) -> dict:
    ctx = Ctx(root=Path(d.get("_root", ".")))
    ptype = str(d.get("paper_type", "")).lower()
    disabled = set() if (force_all or not ptype) else (EMPIRICAL_MODES & set())
    if not force_all and ptype in NO_EMPIRICAL_MODES:
        disabled = set(EMPIRICAL_MODES)

    findings: list[Finding] = []
    findings += check_mode1(d, ctx)
    findings += check_mode2(d, ctx)
    m3_findings, m3_cov = check_mode3(d, ctx)
    findings += m3_findings
    findings += check_mode4(d, ctx)
    findings += check_mode5(d, ctx, paper_text)
    findings += check_mode6(d, ctx, paper_text)
    findings += check_mode7(d, ctx, paper_text)

    for f in findings:
        if f.mode in disabled:
            f.verdict = "NOT_APPLICABLE"
            f.detail = f"[{ptype} 类型预过滤] {f.detail}"

    overrides = {str(o.get("mode", "")).lower(): o for o in (d.get("overrides") or [])
                 if isinstance(o, dict)}
    # 本闸独立判定（未经 override）。**必须先存快照**：下面那轮循环是原地改
    # f.verdict 的，若复查回头读 findings 里的同一批对象，它们已经全变成
    # OVERRIDDEN，首闸的 SUSPECTED/INSUFFICIENT 就彻底看不见了 ——
    # 正是 ARS 自曝、AGENTS.md 第 18 条点名「别重复」的洞。
    independent = {f.mode: f.verdict for f in findings}
    for f in findings:
        ov = overrides.get(f.mode)
        if ov and f.verdict in ("SUSPECTED", "INSUFFICIENT") and str(ov.get("reason", "")).strip():
            f.detail += f"  ⟨OVERRIDDEN: {str(ov['reason']).strip()}⟩"
            f.verdict = "OVERRIDDEN"

    suspected = [f for f in findings if f.verdict == "SUSPECTED"]
    insufficient = [f for f in findings if f.verdict == "INSUFFICIENT"]
    blocking_insufficient = [f for f in insufficient if f.mode in HARD_MODES]

    unresolved_prior: list[str] = []
    if final and prior:
        # ── prior 必须是**本闸自己产出的**首闸报告（与另两闸同一条纪律）────
        # 修复前 --prior 只是一份调用方自备的 JSON，闸不验证它是不是真跑出来的。
        # 实测：同一份声明、同一个 mode4 INSUFFICIENT（消融工件路径被清空），
        #   prior 换成真首闸 --json-out ⇒ BLOCKED / exit=2；
        #   prior 换成 {"schema":"integrity-gate-report/1","findings":[],…} ⇒ PASS / exit=0。
        # 也就是**伪造 prior 能把终闸整条复查判据抽掉**。fail-closed：认不出来一律阻断。
        if not isinstance(prior, dict) or prior.get("schema") != REPORT_SCHEMA:
            return _untrusted_prior(
                f"--prior 不是本闸产出的 {REPORT_SCHEMA} 报告（拿到 schema="
                f"{prior.get('schema') if isinstance(prior, dict) else type(prior).__name__!r}）")
        if not (isinstance(prior.get("findings"), list) and "blocked" in prior
                and "verdict" in prior):
            return _untrusted_prior(
                f"{REPORT_SCHEMA} 缺首闸必备字段——手写的 JSON 不算首闸报告。"
                "请用首闸的 --json-out 产物。")
        now_bad = {m for m, v in independent.items()
                   if v in ("SUSPECTED", "INSUFFICIENT")}
        prior_sus = {str(x.get("mode")) for x in (prior.get("findings") or [])
                     if isinstance(x, dict) and x.get("verdict") in ("SUSPECTED", "INSUFFICIENT")}
        # 自洽性：独立判定说有、prior 说是好 —— 就是伪造者抽掉判据留下的痕迹。
        # 反方向（独立判定已好、prior 仍说坏）是合法的「本轮真修好」，复查本就该放行。
        suppressed = now_bad - prior_sus
        if suppressed:
            return _untrusted_prior(
                f"本闸独立判定 {sorted(suppressed)} 有问题，但 --prior 报告里它们是好的"
                "——终闸复查的判据来自这份文件，它漏报等于把复查判据抽掉。"
                "请用首闸的 --json-out 产物重跑终闸。")
        unresolved_prior = sorted(prior_sus & now_bad)

    blocked = bool(suspected) or bool(blocking_insufficient) or bool(unresolved_prior)
    return {
        "schema": REPORT_SCHEMA,
        "schema_decl": SCHEMA,
        "paper_type": ptype or "(未声明)",
        "disabled_modes": sorted(disabled),
        "findings": [f.__dict__ for f in findings],
        "overrides": [o for o in (d.get("overrides") or []) if isinstance(o, dict)],
        "mode3_value_check": m3_cov,
        "unresolved_from_first_gate": unresolved_prior,
        "prior_trustworthy": True if (final and prior) else None,
        "blocked": blocked,
        "block_reasons": (
            [f"mode {f.mode}: {f.detail}" for f in suspected + blocking_insufficient]
            + [f"首闸遗留未解决：{m}" for m in unresolved_prior]
        ),
        "verdict": "BLOCKED" if blocked else "PASS",
    }


def _untrusted_prior(why: str) -> dict:
    """--final 拿到的 prior 不是本闸产出的首闸报告 ⇒ fail-closed 阻断。

    绝不「忽略它按没有 prior 跑」：那等于让调用方删掉复查判据就换到一次放行。
    也不在 findings 上做手脚：直接返回空 findings 的 BLOCKED 报告，
    这样「本闸独立判定」这条路径根本走不到，override 也没机会把它翻回 PASS。
    """
    return {
        "schema": REPORT_SCHEMA,
        "schema_decl": SCHEMA,
        "paper_type": "(未判定：prior 不可信)",
        "disabled_modes": [],
        "findings": [], "overrides": [], "unresolved_from_first_gate": [],
        "prior_trustworthy": False,
        "blocked": True,
        "block_reasons": [f"首闸报告不可信：{why}"],
        "verdict": "BLOCKED",
    }


def load_decl(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SystemExit(f"[gate] 声明文件不存在：{path}")
    except json.JSONDecodeError as exc:
        raise SystemExit(f"[gate] 声明文件 JSON 坏了：{exc}")
    if not isinstance(d, dict):
        raise SystemExit("[gate] 声明文件顶层必须是对象")
    if d.get("schema") not in (SCHEMA, None):
        raise SystemExit(f"[gate] schema 不认：{d.get('schema')}（期望 {SCHEMA}）")
    return d


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="7 模式 AI 研究失效完整性闸")
    ap.add_argument("--decl", default=".agent-memory/research/integrity_declaration.json",
                    help="完整性声明 JSON（schema=%s）" % SCHEMA)
    ap.add_argument("--paper", default=None,
                    help="draft 路径（缺省读声明里的 paper 字段）")
    ap.add_argument("--root", default=".", help="相对路径的根目录（默认当前目录）")
    ap.add_argument("--force-all", action="store_true",
                    help="关掉 paper-type 预过滤（7 模式全开）")
    ap.add_argument("--final", action="store_true",
                    help="终稿闸：与 --prior 首闸报告比对，遗留 SUSPECTED 直接阻断")
    ap.add_argument("--prior", default=None, help="首闸报告 JSON（--final 时用）")
    ap.add_argument("--json-out", default=None, help="把报告写到该路径")
    ap.add_argument("--selftest", action="store_true", help="非空性反证自测")
    args = ap.parse_args(argv)

    if args.selftest:
        return _selftest()

    root = Path(args.root).resolve()
    decl_path = Path(args.decl)
    if not decl_path.is_absolute():
        decl_path = root / decl_path
    d = load_decl(decl_path)
    d["_root"] = str(root)

    paper_rel = args.paper or d.get("paper")
    paper_text = ""
    if paper_rel:
        pp = Path(paper_rel)
        if not pp.is_absolute():
            pp = root / pp
        if not pp.exists():
            print(f"[gate] draft 不存在：{pp}", file=sys.stderr)
            return 3
        paper_text = pp.read_text(encoding="utf-8", errors="replace")
    elif not args.force_all:
        print("[gate] 既没给 --paper 也没在声明里给 paper 字段：Mode 5/6/7 无法检查", file=sys.stderr)
        return 3

    prior = None
    if args.final:
        pp = Path(args.prior) if args.prior else None
        if pp is None:
            print("[gate] --final 需要 --prior 首闸报告路径", file=sys.stderr)
            return 3
        if not pp.is_absolute():
            pp = root / pp
        prior = json.loads(pp.read_text(encoding="utf-8"))

    rep = run_gate(d, paper_text, force_all=args.force_all, final=args.final, prior=prior)
    if args.json_out:
        op = Path(args.json_out)
        if not op.is_absolute():
            op = root / op
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"═══ 7 模式完整性闸 · paper_type={rep['paper_type']} ═══")
    if rep["disabled_modes"]:
        print(f"  预过滤关闭：{', '.join(rep['disabled_modes'])}")
    for f in rep["findings"]:
        print(f"  [{f['mode']}] {f['verdict']}"
              f"{' @' + f['locator'] if f['locator'] else ''}: {f['detail']}")
    if rep["unresolved_from_first_gate"]:
        print("  首闸遗留未解决：" + ", ".join(rep["unresolved_from_first_gate"]))
    print(f"─── 判定：{rep['verdict']} ───")
    for r in rep["block_reasons"]:
        print(f"  ⛔ {r}")
    return 2 if rep["blocked"] else 0


# --------------------------------------------------------------------------- #
# 自测：每个模式都注入一次违规，必须 exit≠0（AGENTS.md 第 7 条）
# --------------------------------------------------------------------------- #

_GOOD_PAPER = """# Paper

## Methods
We trained with learning rate 0.001 and batch size 32 for 10 epochs on a dataset of 5000 samples.

## Results
Accuracy improved by 12%.

## Discussion
The result is consistent with prior work.
"""

_GOOD_DECL = {
    "schema": SCHEMA,
    "paper_type": "empirical",
    "results": [{"claim": "acc", "value": 0.83, "baseline": 0.61, "log": "logs/run1.log",
                 "exit_code": 0, "warnings": 0, "runs": [0.83, 0.84, 0.82]}],
    "error_bars": [[0.80, 0.86], [0.58, 0.63]],
    "citations": [{"key": "lu2026", "verdict": "found", "receipt": "receipts/lu2026.json"}],
    "claim_numbers": [{"text": "12% improvement", "value": 12, "ledger_key": "q3.total_cost"}],
    "shortcut": {"risk": "high", "shortcut_exclusion_ablation": "runs/abl_color.csv",
                 "ablates_claimed_mechanism": True, "baseline_strong": True},
    "unexpected_claims": [],
    "methods": {"section_heading": "Methods", "config": "runs/config.json"},
    "frame_lock": {"would_change_question": False, "explained_by": "framing explains the result"},
}


def _fixture(tmp: Path, decl: dict, paper: str = _GOOD_PAPER) -> dict:
    tmp.mkdir(parents=True, exist_ok=True)
    (tmp / "logs").mkdir(exist_ok=True)
    (tmp / "runs").mkdir(exist_ok=True)
    (tmp / "receipts").mkdir(exist_ok=True)
    (tmp / "logs" / "run1.log").write_text("exit 0\n", encoding="utf-8")
    (tmp / "logs" / "run1.txt").write_text("a text carrier\n", encoding="utf-8")
    (tmp / "runs" / "config.json").write_text(
        json.dumps({"lr": 0.001, "batch_size": 32, "epochs": 10, "dataset_size": 5000}),
        encoding="utf-8")
    (tmp / "receipts" / "lu2026.json").write_text("{}", encoding="utf-8")
    (tmp / "runs" / "abl_color.csv").write_text("x\n", encoding="utf-8")
    # 干净复现记录：Mode5 的正例引用 runs/repro1.json 与 runs/r.json。
    # 这两个文件必须真的落盘——Ctx.exists 修好之前，凡是被引用的路径都恒判「存在」，
    # 于是这两条 selftest 是靠一个死门才通过的。fixture 不建文件＝正控失效。
    (tmp / "runs" / "repro1.json").write_text("{}", encoding="utf-8")
    (tmp / "runs" / "r.json").write_text("{}", encoding="utf-8")
    # 可选：声明里用 `_artifacts` 兜住"要真造出来的工件"，值就是文件内容。
    # 没有它，mode3 的字段比对夹具只能靠 runs/config.json 里那几个超参，
    # 读不出"值不符"这一类。
    for rel, payload in (decl.get("_artifacts") or {}).items():
        fp = tmp / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(json.dumps(payload), encoding="utf-8")
    (tmp / "paper.md").write_text(paper, encoding="utf-8")
    d = json.loads(json.dumps(decl))
    d["_root"] = str(tmp)
    d["paper"] = "paper.md"
    return d


def _selftest() -> int:
    import tempfile
    fails: list[str] = []

    def chk(name: str, cond: bool, detail: str = "") -> None:
        if cond:
            print(f"  ok   {name}")
        else:
            print(f"  FAIL {name} {detail}")
            fails.append(name)

    def blocks(name: str, decl: dict, paper: str = _GOOD_PAPER, **kw) -> dict:
        """断言「必须阻断」并返回报告。**kw 透传给 run_gate** —— 终闸复查
        （final/prior）的阻断断言也走这里，否则伪造 prior 那种场景没法写成一条断言。"""
        with tempfile.TemporaryDirectory() as td:
            d = _fixture(Path(td), decl, paper)
            rep = run_gate(d, paper, **kw)
        chk(name, rep["blocked"], f"(期望阻断，实际 {rep['verdict']})")
        return rep

    def passes(name: str, decl: dict, paper: str = _GOOD_PAPER) -> dict:
        with tempfile.TemporaryDirectory() as td:
            d = _fixture(Path(td), decl, paper)
            rep = run_gate(d, paper)
        chk(name, not rep["blocked"], f"(期望放行，实际 {rep['block_reasons']})")
        return rep

    def run_only(decl: dict, paper: str = _GOOD_PAPER, **kw) -> dict:
        """只跑闸、不做断言——用于「软模式该走哪条路」这类需要自己断言的检查。"""
        with tempfile.TemporaryDirectory() as td:
            d = _fixture(Path(td), decl, paper)
            return run_gate(d, paper, **kw)

    print("── 正控：干净声明必须放行 ──")
    base = passes("正控/干净声明放行", _GOOD_DECL)

    print("── 逐模式注入违规，必须阻断 ──")
    d = json.loads(json.dumps(_GOOD_DECL)); d["results"][0].pop("log")
    blocks("Mode1/无落盘log→阻断(硬)", d)

    d = json.loads(json.dumps(_GOOD_DECL)); d["results"][0]["exit_code"] = 1
    blocks("Mode1/exit≠0→阻断", d)

    d = json.loads(json.dumps(_GOOD_DECL)); d["results"][0]["value"] = 0.5
    blocks("Mode1/效应量正好0.5→阻断", d)

    d = json.loads(json.dumps(_GOOD_DECL)); d["results"][0]["baseline"] = 0.415
    blocks("Mode1/恰好2×baseline→阻断", d)

    d = json.loads(json.dumps(_GOOD_DECL)); d["results"][0]["runs"] = [0.83, 0.83, 0.83]
    blocks("Mode1/跨run方差为0→阻断", d)

    # ── 确定性检查器的三条出口：带证据才放行，缺证据必须照旧阻断 ──
    d = json.loads(json.dumps(_GOOD_DECL)); d["results"][0]["exit_code"] = 1
    d["results"][0]["exit_code_semantics"] = "verdict"
    blocks("Mode1/声明verdict语义但无契约文件→阻断(硬)", d)

    d = json.loads(json.dumps(_GOOD_DECL)); d["results"][0]["exit_code"] = 1
    d["results"][0]["exit_code_semantics"] = "verdict"
    d["results"][0]["exit_contract"] = "nope/does-not-exist.md"
    blocks("Mode1/契约文件不存在→阻断", d)

    d = json.loads(json.dumps(_GOOD_DECL)); d["results"][0]["runs"] = [0.83, 0.83, 0.83]
    d["results"][0]["determinism"] = "deterministic"
    blocks("Mode1/声明确定性但无输出摘要→阻断(硬)", d)

    d = json.loads(json.dumps(_GOOD_DECL)); d["results"][0]["runs"] = [0.83, 0.83, 0.83]
    d["results"][0]["determinism"] = "deterministic"
    d["results"][0]["output_digests"] = ["a" * 64, "b" * 64]
    blocks("Mode1/确定性摘要互不相同→阻断", d)

    d = json.loads(json.dumps(_GOOD_DECL)); d["results"][0]["value"] = 0.0
    d["results"][0]["value_kind"] = "count"
    passes("Mode1/计数型value=0→放行(有信息的结果)", d)

    d = json.loads(json.dumps(_GOOD_DECL)); d["error_bars"] = [[0.80, 0.86], [0.80, 0.86]]
    blocks("Mode1/误差棒跨条件全同→阻断", d)

    d = json.loads(json.dumps(_GOOD_DECL)); d["citations"][0]["verdict"] = "not_found"
    blocks("Mode2/引用未验号→阻断", d)

    d = json.loads(json.dumps(_GOOD_DECL)); d["claim_numbers"][0].pop("ledger_key")
    blocks("Mode3/claim未挂证据→阻断(硬)", d)

    d = json.loads(json.dumps(_GOOD_DECL))
    d["seed_claim"] = {"declared_n": 5, "actual_run_dirs": 3}
    blocks("Mode3/seed数与run目录不符→阻断", d)

    # ── mode3 的值-工件比对（2026-10-18，#44）────────────────────────────
    # 旧判据只看"挂了工件且在盘上"：三条数值判据与它们点名的电池日志互相打脸
    # 而闸照样 PASS。下面四格钉住新口径的两个方向与两条欠账。
    d = json.loads(json.dumps(_GOOD_DECL))
    d["_artifacts"] = {"evidence/sum.json": {"single_caught": 27}}
    d["claim_numbers"] = [{"text": "27 of 27 caught", "value": 27,
                           "artifact": "evidence/sum.json", "field": "single_caught"}]
    rep = run_only(d)
    cov = rep.get("mode3_value_check") or {}
    chk("Mode3/JSON+field 值相符→放行且计为已核",
        not rep["blocked"] and cov.get("n_enforced_json_field") == 1, json.dumps(cov))
    d2 = json.loads(json.dumps(d)); d2["claim_numbers"][0]["value"] = 26
    rep = run_only(d2)
    chk("Mode3/值与工件字段不符→阻断",
        rep["blocked"] and any("single_caught" in f["detail"]
                               for f in rep["findings"] if f["verdict"] == "SUSPECTED"),
        f"blocked={rep['blocked']}")
    d3 = json.loads(json.dumps(d)); d3["claim_numbers"][0].pop("field")
    rep = run_only(d3)
    cov3 = rep.get("mode3_value_check") or {}
    chk("Mode3/JSON 无 field→放行但计欠账",
        not rep["blocked"] and cov3.get("n_debt_json_no_field") == 1, json.dumps(cov3))
    d4 = json.loads(json.dumps(d))
    d4["claim_numbers"][0]["artifact"] = "logs/run1.txt"
    d4["claim_numbers"][0].pop("field")
    rep = run_only(d4)
    cov4 = rep.get("mode3_value_check") or {}
    chk("Mode3/.txt 工件→放行但计欠账",
        not rep["blocked"] and cov4.get("n_debt_txt") == 1, json.dumps(cov4))
    d5 = json.loads(json.dumps(d)); d5["claim_numbers"][0]["field"] = "no_such_field"
    rep = run_only(d5)
    chk("Mode3/field 读不到→阻断", rep["blocked"], f"blocked={rep['blocked']}")

    d = json.loads(json.dumps(_GOOD_DECL)); d["shortcut"].pop("shortcut_exclusion_ablation")
    rep = run_only(d)
    chk("Mode4/无排除shortcut消融→软模式只警告不放行阻断", rep["verdict"] == "PASS", rep["verdict"])
    chk("Mode4/但必须留下 INSUFFICIENT 记录",
        any(f["mode"] == "mode4" and f["verdict"] == "INSUFFICIENT" for f in rep["findings"]))
    # prior 必须是**真跑出来的首闸报告**（--json-out 产物），不是手搓的 dict。
    # 修复前这里正是漏洞的藏身处：手搓 dict 没有 schema，闸也不验，
    # 于是伪造 prior 能把终闸整条复查判据抽掉。
    prior4 = run_only(d)
    chk("Mode4/真首闸报告带齐 schema", prior4.get("schema") == REPORT_SCHEMA,
        prior4.get("schema"))
    chk("Mode4/终闸能把它变成阻断", run_only(d, final=True, prior=prior4)["blocked"])
    # override 不能让复查看不见首闸的问题：只写一句 reason 而声明本身没真修好，
    # --final --prior 仍必须拦下（ARS 自曝的洞，AGENTS.md 第 18 条点名不许重复）。
    d_ovr = json.loads(json.dumps(d))
    d_ovr["overrides"] = [{"mode": "mode4", "reason": "评审意见，已人工核对无捷径"}]
    rep = run_only(d_ovr, final=True, prior=prior4)
    chk("Mode4/override reason 抹不掉终闸复查", rep["blocked"], rep["verdict"])
    chk("Mode4/复查点名 mode4", rep["unresolved_from_first_gate"] == ["mode4"],
        rep["unresolved_from_first_gate"])
    chk("Mode4/真prior标记可信", rep.get("prior_trustworthy") is True,
        rep.get("prior_trustworthy"))
    # 真被修好（消融补回来了）时，独立判定已非 INSUFFICIENT，复查自然放行。
    # 注意方向：prior 仍说坏、但本闸独立判定已好 —— 这是**合法**的「本轮真修好」，
    # 自洽性检查只拦「独立判定更严重」那一侧，放它过。
    d_fixed = json.loads(json.dumps(_GOOD_DECL))
    rep = run_only(d_fixed, final=True, prior=prior4)
    chk("Mode4/真补上消融⇒复查不误拦", not rep["unresolved_from_first_gate"],
        rep["unresolved_from_first_gate"])

    # ── 伪造 prior ⇒ fail-closed ──────────────────────────────────────────
    d_clean_ovr = json.loads(json.dumps(_GOOD_DECL)); d_clean_ovr["overrides"] = [
        {"mode": "mode4", "reason": "评审意见，已人工核对无捷径"}]
    d_mode4_ovr = json.loads(json.dumps(d))
    d_mode4_ovr["overrides"] = [{"mode": "mode4", "reason": "评审意见，已人工核对无捷径"}]
    for _tag, _fake in (
        ("空报告", {"findings": []}),
        ("无schema的干净报告", {"findings": [], "blocked": False, "verdict": "PASS"}),
    ):
        # 干净声明：自洽性检查无差异可比，只有 schema 校验能拦（它是承重墙）
        rep = blocks(f"终闸/干净声明+伪造prior({_tag})⇒阻断", d_clean_ovr,
                     final=True, prior=_fake)
        chk(f"终闸/干净声明+伪造prior({_tag})标记不可信",
            rep.get("prior_trustworthy") is False, rep.get("prior_trustworthy"))
        # 有 mode4 问题的声明：光靠 schema 校验也能拦（谎报全好那档由自洽性检查接住）
        rep = blocks(f"终闸/有mode4+伪造prior({_tag})⇒阻断", d_mode4_ovr,
                     final=True, prior=_fake)
        chk(f"终闸/有mode4+伪造prior({_tag})标记不可信",
            rep.get("prior_trustworthy") is False, rep.get("prior_trustworthy"))
    # schema 齐全但谎报全好：now_bad 有 mode4、prior 说好 ⇒ 自洽性检查接住。
    # 这一档 schema 校验放它过（长得完全像首闸报告），只有自洽性能拦。
    rep = blocks("终闸/有mode4+伪造prior(schema齐全但谎报全好)⇒阻断", d_mode4_ovr,
                 final=True, prior={"schema": REPORT_SCHEMA, "findings": [
                     {"mode": "mode4", "verdict": "CLEAR", "detail": "伪造", "locator": ""}],
                     "overrides": [], "unresolved_from_first_gate": [],
                     "blocked": False, "verdict": "PASS", "block_reasons": []})
    chk("终闸/有mode4+伪造prior(schema齐全但谎报全好)标记不可信",
        rep.get("prior_trustworthy") is False, rep.get("prior_trustworthy"))
    # 干净声明 + 真 prior（首闸当时也干净）必须放行，别把这条路径堵死
    rep = run_only(d_clean_ovr, final=True, prior=run_only(_GOOD_DECL))
    chk("终闸/干净声明+真prior⇒放行", not rep["blocked"], rep["verdict"])
    chk("终闸/干净声明+真prior标记可信", rep.get("prior_trustworthy") is True,
        rep.get("prior_trustworthy"))

    d = json.loads(json.dumps(_GOOD_DECL)); d["shortcut"]["ablates_claimed_mechanism"] = False
    blocks("Mode4/消融的不是所声称机制→阻断", d)

    d = json.loads(json.dumps(_GOOD_DECL)); d["shortcut"]["baseline_strong"] = False
    blocks("Mode4/baseline不够强→阻断", d)

    d = json.loads(json.dumps(_GOOD_DECL))
    blocks("Mode5/惊讶措辞零对账→阻断(硬)", d,
           paper=_GOOD_PAPER + "\nSurprisingly, accuracy improved.\n")
    d = json.loads(json.dumps(_GOOD_DECL))
    d["unexpected_claims"] = [{"trigger": "surprisingly", "first_run": True}]
    blocks("Mode5/无相反文献→阻断", d,
           paper=_GOOD_PAPER + "\nSurprisingly, accuracy improved.\n")
    d = json.loads(json.dumps(_GOOD_DECL))
    d["unexpected_claims"] = [{"trigger": "surprisingly", "first_run": False,
                               "literature_opposite": "Wang 2026 预测相反"}]
    blocks("Mode5/调试后出现且未干净复现→阻断", d,
           paper=_GOOD_PAPER + "\nSurprisingly, accuracy improved.\n")
    d = json.loads(json.dumps(_GOOD_DECL))
    d["unexpected_claims"] = [{"trigger": "surprisingly", "first_run": True,
                               "literature_opposite": "Wang 2026 预测相反",
                               "fresh_env_repro": "runs/repro1.json"}]
    rep = passes("Mode5/已对账的惊讶措辞放行", d,
                 paper=_GOOD_PAPER + "\nSurprisingly, accuracy improved.\n")

    d = json.loads(json.dumps(_GOOD_DECL)); d["methods"]["config"] = "runs/nope.json"
    blocks("Mode6/run config不存在→阻断(硬)", d)

    d = json.loads(json.dumps(_GOOD_DECL)); d["methods"]["section_heading"] = "不存在章"
    blocks("Mode6/找不到Methods章→阻断(硬)", d)

    d = json.loads(json.dumps(_GOOD_DECL))
    rep = blocks("Mode6/Methods数字不在config→阻断", d,
                 paper=_GOOD_PAPER.replace("batch size 32", "batch size 64"))
    chk("Mode6/精确点名 64", any("64" in r for r in rep["block_reasons"]), rep["block_reasons"])

    d = json.loads(json.dumps(_GOOD_DECL))
    d["methods"]["exclude_numbers"] = [{"value": 12}]
    blocks("Mode6/排除数字缺justification→阻断", d,
           paper=_GOOD_PAPER.replace("for 10 epochs", "for 12 epochs"))

    d = json.loads(json.dumps(_GOOD_DECL))
    d["methods"]["exclude_numbers"] = [{"value": 12, "justification": "脚注编号/版本号，非超参"}]
    passes("Mode6/带justification的排除放行", d,
           paper=_GOOD_PAPER.replace("for 10 epochs", "for 12 epochs"))

    d = json.loads(json.dumps(_GOOD_DECL))
    blocks("Mode7/hindsight措辞→阻断", d,
           paper=_GOOD_PAPER + "\nIn hindsight, we should have used a larger model.\n")
    d = json.loads(json.dumps(_GOOD_DECL))
    d["frame_lock"] = {"would_change_question": True, "explained_by": "x"}
    blocks("Mode7/自认会改问题仍继续→阻断", d)
    d = json.loads(json.dumps(_GOOD_DECL)); d.pop("frame_lock")
    rep = run_only(d)
    chk("Mode7/未回答frame-lock问句→软模式只警告", rep["verdict"] == "PASS", rep["verdict"])
    chk("Mode7/但必须留下 INSUFFICIENT 记录",
        any(f["mode"] == "mode7" and f["verdict"] == "INSUFFICIENT" for f in rep["findings"]))
    chk("Mode7/终闸能把它变成阻断",
        run_only(d, final=True, prior={"findings": [
            {"mode": "mode7", "verdict": "INSUFFICIENT"}]})["blocked"])

    print("── 机制修补：paper-type 预过滤（ARS v3.2 缺的那块）──")
    d = json.loads(json.dumps(_GOOD_DECL)); d["paper_type"] = "theory"
    d["results"][0].pop("log")
    with tempfile.TemporaryDirectory() as td:
        dd = _fixture(Path(td), d, _GOOD_PAPER)
        rep = run_gate(dd, _GOOD_PAPER)
    chk("预过滤/theory 关掉 mode1", not rep["blocked"], rep["block_reasons"])
    chk("预过滤/标记为 NOT_APPLICABLE",
        any(f["mode"] == "mode1" and f["verdict"] == "NOT_APPLICABLE" for f in rep["findings"]))
    with tempfile.TemporaryDirectory() as td:
        dd = _fixture(Path(td), d, _GOOD_PAPER)
        rep2 = run_gate(dd, _GOOD_PAPER, force_all=True)
    chk("预过滤/--force-all 能强行全开", rep2["blocked"], "force_all 应无视 paper_type")

    print("── 机制修补：override 必须带 reason，且终闸复查遗留 ──")
    d = json.loads(json.dumps(_GOOD_DECL)); d["citations"][0]["verdict"] = "not_found"
    d["overrides"] = [{"mode": "mode2"}]      # 无 reason
    rep = blocks("override/无reason不生效→仍阻断", d)
    d = json.loads(json.dumps(_GOOD_DECL)); d["citations"][0]["verdict"] = "not_found"
    d["overrides"] = [{"mode": "mode2", "reason": "已用 S2 API 复核为真，本次是同名不同篇"}]
    passes("override/带reason生效", d)

    prior = {
        "findings": [
            {"mode": "mode5", "verdict": "SUSPECTED", "detail": "首闸发现"},
            {"mode": "mode4", "verdict": "CLEAR", "detail": ""},
        ]
    }
    d = json.loads(json.dumps(_GOOD_DECL))
    d["unexpected_claims"] = [{"trigger": "x", "first_run": True,
                               "literature_opposite": "Wang 2026", "fresh_env_repro": "runs/r.json"}]
    with tempfile.TemporaryDirectory() as td:
        dd = _fixture(Path(td), d, _GOOD_PAPER + "\nSurprisingly, x.\n")
        rep = run_gate(dd, _GOOD_PAPER + "\nSurprisingly, x.\n", final=True, prior=prior)
    chk("终闸/首闸SUSPECTED被本轮覆盖→已解决", not rep["unresolved_from_first_gate"],
        str(rep["unresolved_from_first_gate"]))

    d = json.loads(json.dumps(_GOOD_DECL)); d.pop("unexpected_claims")
    with tempfile.TemporaryDirectory() as td:
        dd = _fixture(Path(td), d, _GOOD_PAPER + "\nSurprisingly, x.\n")
        rep = run_gate(dd, _GOOD_PAPER + "\nSurprisingly, x.\n", final=True, prior=prior)
    chk("终闸/首闸SUSPECTED仍未解决→阻断", rep["blocked"], str(rep["block_reasons"]))

    print("── 解析层 ──")
    # Ctx.exists 早先默认恒真，run_gate 又不覆盖它 ⇒ 真实运行里所有
    # `ctx.has(...)` 存在性检查都是死门。钉死它：未注入时必须真的查盘。
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        (tdp / "real.log").write_text("x\n", encoding="utf-8")
        chk("Ctx/默认走真实查盘(存在)", Ctx(root=tdp).has("real.log"))
        chk("Ctx/默认走真实查盘(不存在)", not Ctx(root=tdp).has("ghost.log"))
    chk("Methods章节抽取",
        _numbers_in(extract_section(_GOOD_PAPER, "Methods")[0]) == [0.001, 32, 10, 5000],
        str(_numbers_in(extract_section(_GOOD_PAPER, "Methods")[0])))
    chk("章节不存在返回False", extract_section(_GOOD_PAPER, "Nope")[1] is False)
    chk("config数字递归",
        _json_numbers({"a": {"b": [1, "2.5"]}}) == {1.0, 2.5})
    chk("bool不当数字", _json_numbers({"a": True}) == set())

    print()
    if fails:
        print(f"✗ selftest {len(fails)}/{len(fails)} 条不通过：{fails}")
        return 1
    print("✓ selftest 全通过（1/3/5/6 硬模式每条都注入过违规且当场阻断；"
          "2/4/7 软模式验证了「只警告 → 终闸复查才阻断」两段路径）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
