#!/usr/bin/env python3
"""图表溯源对账闸（Figure/Table Trace Reconciliation Gate）。

来源：ARS `academic-paper/references/vlm_figure_verification.md` 的 #261
`figure_table_trace[]` 块（已抓取于 .agent-memory/ars-audit/references/paper/）。

为什么需要它 —— 它拦的是一种**不同于"画错"的失败**：
    忠实渲染一张图（图上每个点都对）和「caption 的解释 follows 数据」是两件事；
    「正文用了这张图支撑它真正支撑的 claim」和「图被放进来了」也是两件事。
    前者错在数据，后者错在**叙事**——而叙事错，审稿人不会去看你的源数据。

六键（全部必填）：
    artifact_id                  工件标识，须能被 artifact_show / artifact_verify 解析
    source_data                  该图所依据的数据（artifact 名 或 落盘路径）
    transformation               只接受 {"script": ..., "hash": ...} 或精确人工推导指针
                                「computed manually」「see paper」= untraceable
    caption_claim                图题在断言什么（复合断言须先原子分解）
    supported_manuscript_claims  正文里真正靠这张工件支撑的 claim
    limitations                  该工件自身的限制；可为 [] 但触发具名 advisory

双向覆盖（这是本闸的核心，也是最容易被糊弄的地方）：
    forward  列出的每条 claim，正文必须真引用该工件
    reverse  正文对该工件的每处**实质性**使用，必须被某条列出覆盖
             —— 只声明作者想被看到的支持 = omission（把不利证据藏起来）
             纯结构性提及（如 "see Figure N for the architecture"）豁免，
             且**不得**被 padding 进 trace 来假装有覆盖

表格同规则。无 trace 的独立表格报 trace-unavailable，不当通过
（"没有 trace" 和 "trace 验证通过" 是两回事）。

退出码：
    0 全部 trace 通过（可能带具名 advisory）
    2 有 UNTRACEABLE / OMISSION / OVERSTATED_CAPTION / LIMITATION_DROPPED / UNRESOLVED_FIRST_GATE
    3 输入不可判（manifest 坏 / paper 不存在）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

SCHEMA = "figure-trace-manifest/1"
# 首闸报告自身的 schema。--final 复查必须认它，否则伪造的 JSON 能把复查判据抽掉
# （见 run_gate 里那两段 prior 校验与 _untrusted_prior）。
REPORT_SCHEMA = "figure-trace-report/1"

# 本闸不判视觉渲染（字号/双轴单位/配色/3D）——那是 modlens_read_image 的活儿，
# 规程在 SKILL_DOC。报告里必须显式指出这个分工，且文件不在时要说出"缺失"，
# 不能让读者以为规程已就位。
SKILL_DOC = ".agent-memory/research/figure_verification_skill.md"

REQUIRED_KEYS = ("artifact_id", "source_data", "transformation",
                 "caption_claim", "supported_manuscript_claims", "limitations")

# transformation 只接受这两种形态；其余（含自然语言"我算的"）一律 untraceable
UNTRACEABLE_PHRASES = (
    "computed manually", "computed by hand", "manually", "see paper",
    "see above", "see text", "详见论文", "手工计算", "见正文", "略",
)
TRACEABLE_PTR_RE = re.compile(
    r"^(?:artifact|artifacts)[:/]|"
    r"\.(?:py|ipynb|sh|r|R|m|jl|sql|scala|cpp|c|js|ts)$|"
    r"^runs?/|^\./|"
    r"^sha256:[0-9a-f]{8,}$",
    re.IGNORECASE,
)

# 结构性提及：提到图但不用它支撑任何断言 ⇒ 豁免 reverse 覆盖，且不得 padding 进 trace
STRUCTURAL_RE = re.compile(
    r"\bsee\s+(?:fig(?:ure)?|table)\s*[A-Z]?\d+"
    r"|\b(?:fig(?:ure)?|table)\s*[A-Z]?\d+\s+(?:shows|depicts|illustrates|summari[sz]es|outlines)\s+"
    r"(?:the|our)\s+(?:architecture|pipeline|framework|overview|workflow|setup|system)\b"
    r"|\bfor\s+(?:the\s+)?(?:architecture|pipeline|framework|overview)\b"
    r"|见(?:图|表)\s*[A-Z]?\d+|架构(?:图|如)",
    re.IGNORECASE,
)

STRONG_RE = re.compile(
    # 词根覆盖，不是枚举词形（与 experiment_provenance_gate 的 STRONG_RE 同源修复）：
    # 旧表漏掉 proved / proving / provable / provably / conclusive / definitive /
    # caused / causality / guaranteed —— 图注里写 "our ablation confirmed" 与
    # "our ablation confirms" 的风险等级相同，却只有后者能被认出来。
    #
    # 三处「收紧词根」的实测修正（与 provenance 闸同源，防回退）：
    #   · `\bconclus\w*\b` 漏 conclude family（词干是 conclud）。
    #   · `\bprov\w*\b` 命中 provenance / provisional —— 图注里的 "data provenance"
    #     是合规表述，不能因此判强主张；收成 prov(?:e[sd]?|ing|en|abl[ey])。
    #   · `\bdefinitive(?:ly)?\b` 命中 "definitive edition"（排版用语）。
    #   · `\bcaus(?:…|alit)\b` 漏 causality，故用 \bcaus\w*\b（此闸无 provenance 同源歧义）。
    r"\bprov(?:e[sd]?|ing|en|abl[ey])\b|\bproof\b|\bproofs\b|"
    r"\bconclusiv\w*\b|\bconclud(?:e|es|ed|ing)\b|"
    r"\bdefinitive(?:ly)?\b(?!\s+(?:edition|printing))|"
    r"\bdefinite\b(?!\s+(?:edition|printing|article))|"
    r"\bstate[- ]of[- ]the[- ]art\b|\bSOTA\b|\bparity\b|"
    r"\bcaus\w*\b|\bguarantee\w*\b|"
    r"\balways\b|\bnever\b|\bcannot\b|\bimpossible\b|\bexhaustive\w*\b|"
    r"\bour\s+\w+\s+(?:outperform\w*|surpass\w*|domin\w*)\b",
    re.IGNORECASE,
)
HEDGE_RE = re.compile(
    r"\bmay\b|\bmight\b|\bsuggests?\b|\bindicates?\b|\bappears?\b|"
    r"\bpreliminary\b|\bcorrelat\w+\b|\bassociat\w+\b|\bin this (?:setting|paper)\b",
    re.IGNORECASE,
)

CAPTION_VERBS_STRONG = re.compile(
    # 同理补词根：establish / confirmed / establishing / demonstrating 过去式与进行式
    # 都是模型会写的强动词形态，漏一个就等于该形态的强主张逃过溯源闸。
    # prov(?:e[sd]?|ing|en|abl[ey]) 同上：不收窄会把 "provenance" 判成强动词。
    r"\b(?:prov(?:e[sd]?|ing|en|abl[ey])|establish\w*|confirm\w*|"
    r"demonstrat\w+\s+unambiguously|"
    r"show\w*\s+that .{0,40}?(?:is|are) (?:the|optimal|best|only))\b",
    re.IGNORECASE,
)


@dataclass
class Trace:
    artifact_id: str
    verdict: str = "PASS"
    issues: list[str] = field(default_factory=list)
    advisories: list[str] = field(default_factory=list)
    covered: list[str] = field(default_factory=list)

    def bad(self, code: str, msg: str) -> None:
        self.issues.append(f"[{code}] {msg}")
        self.verdict = "UNTRACEABLE" if self.verdict == "PASS" else self.verdict

    def note(self, code: str, msg: str) -> None:
        self.advisories.append(f"[{code}] {msg}")

    def render(self) -> str:
        parts = [f"{self.artifact_id}: {self.verdict}"]
        for i in self.issues:
            parts.append(f"    ⛔ {i}")
        for a in self.advisories:
            parts.append(f"    ⚠ {a}")
        return "\n".join(parts)


class Ctx:
    def __init__(self, root: Path):
        self.root = root

    def p(self, rel: str) -> Path:
        return self.root / rel

    def has(self, rel: str | None) -> bool:
        if not rel:
            return False
        s = str(rel)
        if "/" not in s and "." not in s:
            return True           # 裸工件名，交给 artifact 解析器，不做文件检查
        return self.p(s).exists()


# --------------------------------------------------------------------------- #
# 原子分解：复合 caption_claim 必须先拆
# --------------------------------------------------------------------------- #

CONJ_RE = re.compile(r"\s+(?:and|but|while|whereas|，|；|、)\s+|;\s*")


def atomize(caption_claim: str) -> list[str]:
    """把复合断言拆成原子断言。拆不出来就返回原串（由调用方判为不可判）。"""
    s = (caption_claim or "").strip()
    if not s:
        return []
    parts = [p.strip(" .。") for p in CONJ_RE.split(s) if p and p.strip(" .。")]
    parts = [p for p in parts if len(p) >= 8]
    return parts or [s]


# --------------------------------------------------------------------------- #
# 真实 caption 抽取（LaTeX \caption{} / Markdown 图题）
# --------------------------------------------------------------------------- #
#
# 为什么需要它 —— 本闸原本只读 manifest 里的 caption_claim，**从不比对稿件
# 里真实的 \caption{}**。于是两条 trace 的 caption_claim 可以整段串台而闸
# 照样 PASS：闸验证的是「manifest 自己和自己对不对账」，不是「manifest 和
# 稿件对不对账」。真实缺陷（本仓真稿实测）：两条 figure_table_trace 曾共用
# 同一条 caption_claim（len=210，来自表 tab-grep-variants），而 tab-rate 的
# 真实 caption 是 len=184 那条。注入错误 caption 后闸仍 exit 0 —— 死门。

_CAPTION_CMD_RE = re.compile(r"\\(?:caption|figcaption|tablecaption)\s*\*?\s*\{")

# 同一浮动体内 \caption{} 与 \label{} 之间的最大跨度（字符数）。真实稿里两者
# 紧邻；留一点余量容纳浮动体参数与换行，但绝不允许跨到下一个浮动体。
_FLOAT_BLOCK_SPAN = 4000


def _read_braced(t: str, i: int) -> tuple[str, int]:
    """从 t[i]（应为 '{'）起按花括号配平读出正文，返回 (正文, 配平后的下一位置)。"""
    depth = 1
    j = i + 1
    while depth > 0 and j < len(t):
        if t[j] == "{":
            depth += 1
        elif t[j] == "}":
            depth -= 1
        j += 1
    body = t[i + 1:j - 1] if depth == 0 else t[i + 1:j]
    return body, j


def extract_real_captions(paper_text: str) -> list[str]:
    """抽出稿件里每一条真实 caption 的正文（不含命令与花括号）。"""
    return [c for _, c in extract_labeled_captions(paper_text)]


def extract_labeled_captions(paper_text: str) -> list[tuple[str, str]]:
    """按浮动体配对抽 (label, caption)，返回 label 为 "" 的条目也保留。

    为什么要配对而不是「拿 caption 文本去和稿件里所有 caption 比」——这是本轮
    踩到的关键陷阱：**串台后的 caption 仍然是稿件里真实存在的另一条 caption**，
    纯文本全等照样通过，闸于是对串台完全失明（首版实现就是这样，selftest 直接
    判它抓不到）。唯一能区分 tab:rate 与 tab:grep-variants 的，是这条 caption
    归属于哪个 \\label。
    """
    out: list[tuple[str, str]] = []
    t = str(paper_text or "")
    for m in _CAPTION_CMD_RE.finditer(t):
        body, end = _read_braced(t, m.end() - 1)
        if not body.strip():
            continue
        # 在本浮动体范围内就近找 \label{...}；找不到就归给下一个浮动体
        # （真稿里 \label 就在 \caption 之后一行，属正常写法）。
        window = t[end:end + _FLOAT_BLOCK_SPAN]
        lm = re.search(r"\\label\s*\{([^{}]+)\}", window)
        label = lm.group(1).strip() if lm else ""
        out.append((label, body))
    return out


def caption_matches_real(caption_claim: str, real_captions: list[str]) -> bool:
    """caption_claim 是否与稿件里某条真实 caption 文本一致（归一后全等）。

    仅用于「caption 文本是否存在于稿件」的弱校验；判串台必须用
    caption_matches_label —— 见 extract_labeled_captions 的说明。
    """
    claim = _norm_prose(caption_claim)
    if not claim:
        return False
    return any(_norm_prose(r) == claim for r in real_captions)


def _label_key(s: str) -> str:
    """label 规范化：LaTeX 习惯 tab:rate，manifest 习惯 tab-rate。

    两边命名约定不同就会让配对永远失配（真稿正是如此：稿件 \\label{tab:rate}
    vs manifest artifact_id=tab-rate）。统一成「小写 + 非字母数字全删」，
    使 tab:rate 与 tab-rate 等价；副作用是可容忍大小写与连字符差异。
    """
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def caption_matches_label(caption_claim: str, artifact_id: str,
                          labeled: list[tuple[str, str]]) -> bool | None:
    """caption_claim 是否与「artifact_id 这个 label 自己的」caption 一致。

    三态语义（供调用方区分「查得出」与「查不了」）：
      True  —— 该 label 有真实 caption，且与 caption_claim 全等
      False —— 该 label 有真实 caption，但与 caption_claim 不等（串台/陈旧）
      None  —— 该 label 在稿件里查不到对应 caption（稿件未 label / 非 LaTeX 稿）
    None 时调用方必须放行并记 advisory，绝不能当成通过：查不了 != 对上了。
    """
    claim = _norm_prose(caption_claim)
    key = _label_key(artifact_id)
    own = [c for lb, c in labeled if _label_key(lb) == key]
    if not own:
        return None
    return _norm_prose(own[0]) == claim


# --------------------------------------------------------------------------- #

def check_transformation(value, ctx: Ctx) -> tuple[bool, str]:
    if isinstance(value, dict):
        if value.get("script") and value.get("hash"):
            h = str(value["hash"])
            if not re.fullmatch(r"(?:sha256:)?[0-9a-f]{8,}", h, re.IGNORECASE):
                return False, f"transformation.hash 不是合法哈希：{h!r}"
            # 钉了 hash 却不比对的判据是装饰：它只保证"这里写着一串十六进制"，
            # 于是生成器改了几版、图是从哪一版来的，全都查不出来。
            # 10-13 实测：本仓三条表的钉值全部与盘上生成器不符，而闸一路 PASS；
            # 同一天 make_figures.py 被改了四次（图的可读性重排），钉值一次没跟上。
            sp = ctx.p(str(value["script"]))
            if not sp.exists():
                return False, (f"transformation.script 指向的生成器不在盘上："
                               f"{value['script']}（钉的 hash 无从比对，不算通过）")
            cur = hashlib.sha256(sp.read_bytes()).hexdigest()
            pin = re.sub(r"^sha256:", "", h, flags=re.I).lower()
            if not cur.startswith(pin):
                return False, (f"HASH_STALE：钉的 {pin[:12]}… 与盘上生成器 "
                               f"{cur[:12]}… 不符 ⇒ 这份产物不是这一版脚本生成的，"
                               "或钉值已随脚本改动过期")
            return True, ""
        return False, "transformation 字典必须同时有 script 和 hash"
    if not isinstance(value, str) or not value.strip():
        return False, "transformation 缺失或为空"
    v = value.strip()
    low = v.lower()
    for p in UNTRACEABLE_PHRASES:
        if p in low:
            return False, f"transformation={v!r} 是不可追溯表述（命中 {p!r}）"
    if TRACEABLE_PTR_RE.search(v):
        return True, ""
    return False, f"transformation={v!r} 既不是精确指针也不是 {{script, hash}}"


def find_citations(paper_text: str, needles: list[str]) -> list[str]:
    """把每条 needle（一条被声明的支撑句）定位到正文行号。

    这里踩过一次坑：早先版本试图靠 artifact_id 和 claim 的**关键词**去猜正文哪几行
    在用它，结果判据是「命中行数 > 声明条数」——正文只要多提一句就误报 omission，
    而正文恰好用 Figure 1 这种指代（不含 claim 里的任何词）时又一条都找不到。
    正确做法是逐句精确匹配：一条支撑句对应一行（或多行）真实使用，
    数量关系恒等，omission 的判据不该是计数，而是「有没有正文实质使用没被任何支撑句覆盖」。
    """
    hits: list[str] = []
    lines = (paper_text or "").splitlines()
    for n in needles:
        probe = (n or "").strip().strip(".").strip()
        if not probe:
            continue
        if len(probe) > 50:
            probe = probe[:50]
        pl = probe.lower()
        matched = False
        for i, line in enumerate(lines, 1):
            if pl and pl in line.lower():
                hits.append(f"L{i}")
                matched = True
        if not matched:
            hits.append("")     # 占位：该支撑句在正文里找不到（forward 检查会另外报错）
    return [h for h in hits if h]


def _tokens(needles: list[str]) -> set[str]:
    out: set[str] = set()
    for n in needles:
        n = (n or "").strip()
        if not n:
            continue
        out.add(n.lower())
        # "Figure 3" / "Table 2" / "图 3" 这类指代也算提到
        for m in re.finditer(r"\b(?:fig(?:ure)?|table)[\s]*[A-Z]?\d+\b|\b[图表]\s*\d+\b",
                             n, re.IGNORECASE):
            out.add(m.group(0).lower())
    return out


def _norm_prose(s: str) -> str:
    """空白归一：把 LaTeX 硬换行与多重空格压成单空格。

    动机（实测缺陷，非理论担忧）：limitations 的探针是「声明前 40 字符」，
    而 LaTeX 正文在 ~70 列处硬换行。一句限制只要跨过一次换行，探针里的
    单空格就永远匹配不上 raw text，于是 LIMITATION-DROPPED 对**真实存在
    于正文中的限制**误报。本仓真稿就踩中过：限制写在正文里，闸报它被藏起来。
    与 experiment_provenance_gate 的 _norm_anchor 同族修复。
    """
    return " ".join(str(s or "").split()).lower()


def check_one(trace: dict, paper_text: str, ctx: Ctx, declared_ids: set[str]) -> Trace:
    aid = str(trace.get("artifact_id") or "(缺 artifact_id)")
    t = Trace(artifact_id=aid)

    for k in REQUIRED_KEYS:
        if k not in trace:
            t.bad("KEY-MISSING", f"缺必填键 {k}（六键全部必填）")

    if aid not in declared_ids:
        t.bad("UNDECLARED", f"artifact_id={aid} 不在本 manifest 的 artifacts[] 声明里")

    for k in ("artifact_id", "source_data"):
        v = trace.get(k)
        if v and isinstance(v, str) and "/" in v and not ctx.has(v):
            t.bad("PATH-MISSING", f"{k} 指向的路径不存在：{v}")

    ok, why = check_transformation(trace.get("transformation"), ctx)
    if not ok:
        t.bad("UNTRACEABLE-TRANSFORM", why)

    caption = str(trace.get("caption_claim") or "")
    if not caption.strip():
        t.bad("EMPTY-CAPTION", "caption_claim 为空：图必须说明它在断言什么")
    else:
        atoms = atomize(caption)
        if len(atoms) > 1:
            t.note("CAPTION-COMPOSITE",
                   f"caption_claim 复合，已原子分解为 {len(atoms)} 条，需逐条判定：{atoms}")
        if CAPTION_VERBS_STRONG.search(caption) and not HEDGE_RE.search(caption):
            t.bad("OVERSTATED-CAPTION",
                  f"caption_claim 用强断言动词且无对冲：{caption!r}")
        if STRONG_RE.search(caption) and not HEDGE_RE.search(caption):
            t.bad("OVERSTATED-CAPTION",
                  f"caption_claim 含强主张措辞且全文无对冲词：{caption!r}")
        # caption_claim 必须与本 artifact 自己 label 的真实 \caption{} 对账。
        # 判串台的唯一有效判据是 label 配对：串台后的文本仍是稿件里真实存在的
        # 另一条 caption，纯文本比对对它完全失明。
        labeled = extract_labeled_captions(paper_text)
        if labeled:
            art = str(trace.get("artifact_id") or "").strip()
            matched = caption_matches_label(caption, art, labeled)
            if matched is True:
                # 绿灯本身必须自证：verdict 文件要能区分「配对查过了且对上」
                # 与「这段检查压根没跑」。只记通过不记查过，绿灯不可读。
                t.note("CAPTION-PAIRED",
                       f"caption_claim 已与稿件 label {art} 自己的 \\caption{{}} 对上")
            if matched is False:
                t.bad("CAPTION-MISMATCH",
                      f"artifact {art} 的 caption_claim 与稿件里该 label 自己的 "
                      f"\\caption{{}} 不一致（可能是把别的表的 caption 串到了本表）："
                      f"{caption[:90]!r}")
            elif matched is None:
                t.note("CAPTION-UNVERIFIED",
                       f"稿件里找不到 label {art} 对应的真实 caption，"
                       f"本次未能对账（稿件共 {len(labeled)} 条带 label 的 caption）")

    lim = trace.get("limitations")
    if lim is None:
        t.bad("KEY-MISSING", "缺必填键 limitations（可为 []，但不能缺）")
    elif not isinstance(lim, list):
        t.bad("BAD-LIMITATIONS", "limitations 必须是数组")
    else:
        if lim == []:
            t.note("FIGURE-LIMITATIONS-EMPTY",
                   "limitations 为空：若该工件确有已知限制（样本量/单数据集/无方差估计），"
                   "此处应列出")
        else:
            low = _norm_prose(paper_text)
            for l in lim:
                ls = str(l).strip()
                if not ls:
                    continue
                # limitation 必须出现在正文里（否则就是把它藏起来了）
                probe = _norm_prose(ls)[:40]
                if probe and probe not in low:
                    t.bad("LIMITATION-DROPPED",
                          f"limitations 声明了「{ls[:60]}」但正文里找不到它——"
                          "限制被藏起来了")

    claims = trace.get("supported_manuscript_claims")
    if not isinstance(claims, list):
        t.bad("BAD-CLAIMS", "supported_manuscript_claims 必须是数组")
        return t

    # forward：列出的每条 claim 必须真在正文里出现
    low_paper = _norm_prose(paper_text)
    for i, c in enumerate(claims):
        cs = str(c if isinstance(c, str) else (c or {}).get("text", "")).strip()
        if not cs:
            t.bad("EMPTY-CLAIM", f"supported_manuscript_claims[{i}] 为空")
            continue
        probe = _norm_prose(cs)[:50]
        if probe and probe not in low_paper:
            t.bad("FORWARD-UNSUPPORTED",
                  f"forward 检查：声明该工件支撑「{cs[:60]}」，但正文里找不到这句")

    # reverse：正文对该工件的每处实质使用必须被覆盖（否则是 omission）。
    # 判据不是计数，而是集合差：正文里提到该工件指代的实质行，
    # 是否每一行都被某条已声明的支撑句覆盖到。
    declared_claim_texts = [
        str(c if isinstance(c, str) else (c or {}).get("text", "")).strip()
        for c in claims
    ]
    declared_claim_texts = [c for c in declared_claim_texts if c]

    # 覆盖行号：按归一串的字符偏移回映射到物理行（探针跨行时逐行匹配会失配）
    line_spans: list[tuple[int, int, int]] = []   # (start, end, line_no)
    off = 0
    for i, line in enumerate((paper_text or "").splitlines(), 1):
        line_spans.append((off, off + len(line), i))
        off += len(line) + 1
    norm_paper = _norm_prose(paper_text)

    covered_line_nos: set[int] = set()
    for c in declared_claim_texts:
        probe = _norm_prose(c)[:50]
        if not probe:
            continue
        pos = norm_paper.find(probe)
        while pos != -1:
            for start, end, line_no in line_spans:
                if start <= pos <= end:
                    covered_line_nos.add(line_no)
                    break
            pos = norm_paper.find(probe, pos + 1)
    t.covered = sorted(f"L{i}" for i in covered_line_nos)

    label_pat = re.compile(r"\b(?:Table|Figure)\s*([A-Z]?\d+)\b|([图表])\s*(\d+)")
    # 该 trace 的工件指代：从 artifact_id 里解析（fig1-accuracy → figure 1 / 图1）
    aid_labels = {m0.group(0).lower().replace(" ", "")
                  for m0 in label_pat.finditer(aid)}
    aid_nums = set()
    for m0 in re.finditer(r"(?:fig|table|图|表)[-_ ]?([a-z]?\d+)", aid, re.IGNORECASE):
        aid_nums.add(m0.group(1).lower())
    # 支撑句里出现的图表指代也算（正文可能用 "Figure 1" 而不是 artifact 名）
    for c in declared_claim_texts:
        for m0 in label_pat.finditer(c):
            aid_labels.add(m0.group(0).lower().replace(" ", ""))
            aid_nums.add((m0.group(1) or f"{m0.group(2)}{m0.group(3)}").lower())

    uncovered: list[int] = []
    if aid_labels or aid_nums:
        for i, line in enumerate((paper_text or "").splitlines(), 1):
            if STRUCTURAL_RE.search(line):
                continue                  # 结构性提及豁免
            hit = False
            for m0 in label_pat.finditer(line):
                lb = (m0.group(1) or f"{m0.group(2)}{m0.group(3)}").lower()
                if lb in aid_nums or m0.group(0).lower().replace(" ", "") in aid_labels:
                    hit = True
                    break
            if not hit and aid in line:
                hit = True
            if hit and i not in covered_line_nos:
                uncovered.append(i)
    if uncovered:
        t.bad("OMISSION",
              f"reverse 检查：正文 L{uncovered[0]}（共 {len(uncovered)} 处）实质使用了 "
              f"{aid}，但没有任何声明的支撑句覆盖它"
              "——只声明作者想被看到的支持，等于把不利证据藏起来")

    # 结构性提及被 padding 进 trace ⇒ 假覆盖
    for i, c in enumerate(claims):
        cs = str(c if isinstance(c, str) else (c or {}).get("text", "")).strip()
        if cs and STRUCTURAL_RE.search(cs):
            t.bad("PADDED-STRUCTURAL",
                  f"supported_manuscript_claims[{i}]={cs[:50]!r} 是纯结构性提及"
                  "（如 see Figure N for the architecture），不得当作实质支持")

    return t


def run_gate(m: dict, paper_text: str, *, root: Path = Path("."),
             final: bool = False, prior: dict | None = None) -> dict:
    ctx = Ctx(root)
    # declared 只来自 manifest 的 artifacts[]。绝不能把 trace 自己的 artifact_id 也加进来
    # —— 那样每条 trace 都会自我声明通过，UNDECLARED 检查永远不触发（一条死门）。
    declared = set()
    for a in (m.get("artifacts") or []):
        if isinstance(a, dict) and a.get("artifact_id"):
            declared.add(str(a["artifact_id"]))
        elif isinstance(a, str):
            declared.add(a)

    traces = [t for t in (m.get("figure_table_trace") or []) if isinstance(t, dict)]
    results = [check_one(t, paper_text, ctx, declared) for t in traces]

    # 反向：正文里被实质使用的图表指代，是否都被某条 trace 覆盖。
    #
    # 这里曾经写错过一版：只按「artifact_id / caption_claim 里有没有 Figure 1 这个字面量」
    # 来配对，于是正文写 "As shown in Figure 1, ..." 而 trace 用的是 artifact 名
    # "fig1-accuracy" 时，整条正控都会被误报成 untraced。正确判据是**行归属**：
    # 一个指代只有在「正文有实质提及的行」且「没有任何 trace 覆盖这些行」时才算孤儿。
    orphans: list[Trace] = []
    label_pat = re.compile(r"\b(?:Table|Figure)\s*([A-Z]?\d+)\b|([图表])\s*(\d+)")
    substantive: dict[str, list[int]] = {}
    for i, line in enumerate((paper_text or "").splitlines(), 1):
        if STRUCTURAL_RE.search(line):
            continue                      # 结构性提及不算实质使用
        for m0 in label_pat.finditer(line):
            # 保留前缀：只存 "2" 会让 Table 2 和 Figure 2 混成同一个 label
            lb = (f"{m0.group(1)}" if m0.group(1) else f"{m0.group(2)}{m0.group(3)}").lower()
            substantive.setdefault(lb, []).append(i)

    covered_lines: set[int] = set()
    for r in results:
        for ln in r.covered:
            try:
                covered_lines.add(int(str(ln).lstrip("L")))
            except ValueError:
                continue

    for lb, lines in sorted(substantive.items()):
        if any(ln in covered_lines for ln in lines):
            continue                      # 已被某条 trace 覆盖
        ot = Trace(artifact_id=f"(untraced {lb})")
        ot.bad("TRACE-UNAVAILABLE",
               f"正文 L{lines[0]}（共 {len(lines)} 处）实质引用了图表 {lb}，"
               "但没有任何 figure_table_trace 覆盖它——"
               "「没有 trace」不等于「trace 通过」，须显式报告为 trace-unavailable")
        orphans.append(ot)

    unresolved_prior: list[str] = []
    if final and prior:
        # ── prior 必须是**本闸自己产出的**首闸报告（与另两闸同一条纪律）────
        # 修复前 --prior 只是一份调用方自备的 JSON，闸不验证它是不是真跑出来的。
        # 实测：同一份 manifest、同一个 source_data 指向不存在路径的 trace，
        #   prior 换成真首闸 --json-out ⇒ BLOCKED / exit=2；
        #   prior 换成 {"schema":"figure-trace-report/1","traces":[],…} ⇒ PASS / exit=0。
        # 也就是**伪造 prior 能把终闸整条复查判据抽掉**。fail-closed：认不出来一律阻断。
        if not isinstance(prior, dict) or prior.get("schema") != REPORT_SCHEMA:
            return _untrusted_prior(f"--prior 不是本闸产出的 {REPORT_SCHEMA} 报告"
                                    f"（拿到 schema="
                                    f"{prior.get('schema') if isinstance(prior, dict) else type(prior).__name__!r}）")
        if not (isinstance(prior.get("traces"), list) and "blocked" in prior
                and "verdict" in prior):
            return _untrusted_prior(
                f"{REPORT_SCHEMA} 缺首闸必备字段——手写的 JSON 不算首闸报告。"
                "请用首闸的 --json-out 产物。")
        # 真正挡伪造的是**自洽性**：本闸独立算出的 now_bad（override 之前）
        # 里，prior 漏报的 claim 就是伪造者抽掉判据留下的痕迹。
        # 说坏会被「本轮真修好」这条合法路径放行，说好会被这里抓住。
        now_bad = {r.artifact_id for r in results + orphans if r.verdict != "PASS"}
        prior_bad = {str(x.get("artifact_id")) for x in (prior.get("traces") or [])
                     if isinstance(x, dict) and x.get("verdict") != "PASS"}
        suppressed = now_bad - prior_bad
        if suppressed:
            return _untrusted_prior(
                f"本闸独立判定 {sorted(suppressed)} 有问题，但 --prior 报告里它们是好的"
                "——终闸复查的判据来自这份文件，它漏报等于把复查判据抽掉。"
                "请用首闸的 --json-out 产物重跑终闸。")
        unresolved_prior = sorted(prior_bad & now_bad)

    bad = [r for r in results + orphans if r.verdict != "PASS"]
    blocked = bool(bad) or bool(unresolved_prior)
    return {
        "schema": REPORT_SCHEMA,
        "traces": [{"artifact_id": r.artifact_id, "verdict": r.verdict,
                    "issues": r.issues, "advisories": r.advisories,
                    "covered_lines": r.covered} for r in results],
        "untraced": [r.render() for r in orphans],
        "overrides": [o for o in (m.get("overrides") or []) if isinstance(o, dict)],
        "unresolved_from_first_gate": unresolved_prior,
        "prior_trustworthy": True if (final and prior) else None,
        "blocked": blocked,
        "verdict": "BLOCKED" if blocked else "PASS",
        "block_reasons": [f"{r.artifact_id}: {i}" for r in bad for i in r.issues]
        + [f"首闸遗留未解决：{a}" for a in unresolved_prior],
        "note": "本闸只判溯源与叙事对不对；视觉渲染合规（10 条 checklist）见 "
                + (""
                   if (Path.cwd() / SKILL_DOC).exists()
                   else f"[缺失:{SKILL_DOC}] ")
                + SKILL_DOC,
    }


def _untrusted_prior(why: str) -> dict:
    """--final 拿到的 prior 不是本闸产出的首闸报告 ⇒ fail-closed 阻断。

    绝不「忽略它按没有 prior 跑」：那等于让调用方删掉复查判据就换到一次放行。
    """
    return {
        "schema": REPORT_SCHEMA,
        "traces": [], "untraced": [],
        "overrides": [], "unresolved_from_first_gate": [],
        "prior_trustworthy": False,
        "blocked": True,
        "verdict": "BLOCKED",
        "block_reasons": [f"首闸报告不可信：{why}"],
        "note": "本闸只判溯源与叙事对不对；视觉渲染合规见 " + SKILL_DOC,
    }


def _apply_overrides(rep: dict) -> None:
    """override 必须带非空 reason 才生效；理由进报告供终闸复查。

    注意：只往 issues 列表里追加文字是不够的——那不会改变 blocked 判定。
    verdict 必须在 run_gate 内部就地重算，否则任何绕过 main() 直接调 run_gate 的
    调用方（自测、其它脚本 import）都会看到一个「写了 override 但仍阻断」的矛盾报告。

    ⚠️ 本函数末尾会**无条件重算** blocked/verdict。run_gate 里 fail-closed 返回的
    「首闸报告不可信」（prior_trustworthy=False）必须在这里原样保住 —— 否则
    重算会把空 traces/空 untraced/空 unresolved 当成「什么都没问题」，
    把 BLOCKED 悄悄改回 PASS/block_reasons 里却还留着阻断理由（实测 exit=0）。
    这就是「统一的收尾函数」变成没有护栏的咽喉：它有权改一切，于是也必须
    显式知道哪些判定不许它碰。
    """
    if rep.get("prior_trustworthy") is False:
        return          # prior 不可信：判定已 fail-closed，不许 override 把它翻回 PASS
    overrides = [o for o in (rep.get("overrides") or []) if isinstance(o, dict)]
    by_id = {str(o.get("artifact_id", "")): o for o in overrides}
    for r in rep["traces"]:
        ov = by_id.get(r["artifact_id"])
        if ov and r["verdict"] != "PASS" and str(ov.get("reason", "")).strip():
            reason = str(ov["reason"]).strip()
            for i in r["issues"]:
                i += f"  ⟨OVERRIDDEN: {reason}⟩"
            r["verdict"] = "OVERRIDDEN"

    unresolved = [str(a) for a in (rep.get("unresolved_from_first_gate") or [])]
    rep["block_reasons"] = [
        b for b in rep["block_reasons"]
        if not b.startswith("首闸遗留未解决：")
    ]
    bad_traces = [r for r in rep["traces"] if r["verdict"] not in ("PASS", "OVERRIDDEN")]
    # 孤儿 trace 的 issues 以渲染字符串形式放在 untraced[] 里；它同样必须计入 blocked，
    # 否则「正文用了没 trace 的图」会只出现在报告里却不拦住任何东西。
    rep["blocked"] = bool(bad_traces) or bool(rep["untraced"]) or bool(unresolved)
    rep["block_reasons"] = [
        f"{r['artifact_id']}: {i}" for r in bad_traces for i in r["issues"]
    ] + rep["block_reasons"] + [
        f"首闸遗留未解决：{u}" for u in unresolved
    ]
    rep["verdict"] = "BLOCKED" if rep["blocked"] else "PASS"


def load(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SystemExit(f"[figtrace] manifest 不存在：{path}")
    except json.JSONDecodeError as exc:
        raise SystemExit(f"[figtrace] manifest JSON 坏了：{exc}")
    if not isinstance(d, dict):
        raise SystemExit("[figtrace] 顶层必须是对象")
    if d.get("schema") not in (SCHEMA, None):
        raise SystemExit(f"[figtrace] schema 不认：{d.get('schema')}（期望 {SCHEMA}）")
    return d


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="图表溯源对账闸")
    ap.add_argument("--manifest", default=".agent-memory/research/figure_trace.json",
                    help=f"trace manifest（schema={SCHEMA}）")
    ap.add_argument("--paper", default=None)
    ap.add_argument("--root", default=".")
    ap.add_argument("--final", action="store_true")
    ap.add_argument("--prior", default=None)
    ap.add_argument("--json-out", default=None)
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)

    if args.selftest:
        return _selftest()

    root = Path(args.root).resolve()
    mp = Path(args.manifest)
    if not mp.is_absolute():
        mp = root / mp
    m = load(mp)

    paper_rel = args.paper or m.get("paper")
    paper_text = ""
    if paper_rel:
        pp = Path(paper_rel)
        if not pp.is_absolute():
            pp = root / pp
        if not pp.exists():
            print(f"[figtrace] draft 不存在：{pp}", file=sys.stderr)
            return 3
        paper_text = pp.read_text(encoding="utf-8", errors="replace")

    prior = None
    if args.final:
        pp = Path(args.prior) if args.prior else None
        if pp is None:
            print("[figtrace] --final 需要 --prior", file=sys.stderr)
            return 3
        if not pp.is_absolute():
            pp = root / pp
        prior = json.loads(pp.read_text(encoding="utf-8"))

    rep = run_gate(m, paper_text, root=root, final=args.final, prior=prior)
    _apply_overrides(rep)

    if args.json_out:
        op = Path(args.json_out)
        if not op.is_absolute():
            op = root / op
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")

    print("═══ 图表溯源对账闸 ═══")
    print(f"  {rep['note']}")
    for r in rep["traces"]:
        print(f"  [{r['verdict']}] {r['artifact_id']}")
        for i in r["issues"]:
            print(f"      ⛔ {i}")
        for a in r["advisories"]:
            print(f"      ⚠ {a}")
    for u in rep["untraced"]:
        print(f"  {u}")
    if rep["unresolved_from_first_gate"]:
        print("  首闸遗留未解决：" + ", ".join(rep["unresolved_from_first_gate"]))
    print(f"─── 判定：{rep['verdict']} ───")
    for r in rep["block_reasons"]:
        print(f"  ⛔ {r}")
    return 2 if rep["blocked"] else 0


# --------------------------------------------------------------------------- #
# 自测
# --------------------------------------------------------------------------- #

_GOOD_PAPER = """# Paper

## Results
As shown in Figure 1, accuracy improves from 0.61 to 0.83 on the held-out split.
Figure 1 summarises the architecture.

## Limitations
The evaluation uses a single random seed.
"""

_GOOD_TRACE = {
    "artifact_id": "fig1-accuracy",
    "source_data": "runs/E01/metrics.json",
    "transformation": {"script": "scripts/plot_accuracy.py", "hash": "d4f65dd480b6"},
    "caption_claim": "The method improves accuracy on the held-out split",
    "supported_manuscript_claims": ["accuracy improves from 0.61 to 0.83"],
    "limitations": ["single random seed"],
}
_GOOD_MANIFEST = {
    "schema": SCHEMA,
    "paper": "paper.md",
    "artifacts": ["fig1-accuracy"],
    "figure_table_trace": [_GOOD_TRACE],
}


def _fixture(tmp: Path, manifest: dict, paper: str = _GOOD_PAPER) -> dict:
    tmp.mkdir(parents=True, exist_ok=True)
    (tmp / "runs" / "E01").mkdir(parents=True, exist_ok=True)
    (tmp / "scripts").mkdir(exist_ok=True)
    (tmp / "runs" / "E01" / "metrics.json").write_text("{}", encoding="utf-8")
    (tmp / "scripts" / "plot_accuracy.py").write_text("# plot\n", encoding="utf-8")
    (tmp / "s.py").write_text("# s\n", encoding="utf-8")
    (tmp / "paper.md").write_text(paper, encoding="utf-8")
    return json.loads(json.dumps(manifest))


def _selftest() -> int:
    import tempfile
    fails: list[str] = []

    def chk(name: str, cond: bool, detail: str = "") -> None:
        print(f"  {'ok  ' if cond else 'FAIL'} {name} {detail if not cond else ''}")
        if not cond:
            fails.append(name)

    def run(manifest: dict, paper: str = _GOOD_PAPER, **kw) -> dict:
        with tempfile.TemporaryDirectory() as td:
            m = _fixture(Path(td), manifest, paper)
            rep = run_gate(m, paper, root=Path(td), **kw)
            _apply_overrides(rep)
            return rep

    def blocks(name: str, manifest: dict, paper: str = _GOOD_PAPER, **kw) -> dict:
        rep = run(manifest, paper, **kw)
        chk(name, rep["blocked"], f"(期望阻断，实际 {rep['verdict']}: {rep['block_reasons']})")
        return rep

    def passes(name: str, manifest: dict, paper: str = _GOOD_PAPER, **kw) -> dict:
        rep = run(manifest, paper, **kw)
        chk(name, not rep["blocked"], f"(期望放行，实际 {rep['block_reasons']})")
        return rep

    print("── 正控 ──")
    passes("正控/六键齐全+双向覆盖通过", _GOOD_MANIFEST)

    print("── 六键必填 ──")
    for k in REQUIRED_KEYS:
        d = json.loads(json.dumps(_GOOD_MANIFEST)); d["figure_table_trace"][0].pop(k)
        rep = blocks(f"trace/缺 {k}⇒阻断", d)
        chk(f"trace/点名缺 {k}",
            any(f"缺必填键 {k}" in b for b in rep["block_reasons"]), rep["block_reasons"])

    print("── transformation 不可追溯 ──")
    for phrase in ("computed manually", "see paper", "手工计算", "略"):
        d = json.loads(json.dumps(_GOOD_MANIFEST))
        d["figure_table_trace"][0]["transformation"] = phrase
        rep = blocks(f"transform/{phrase!r}⇒阻断", d)
        chk(f"transform/点名 {phrase}",
            any("不可追溯" in b for b in rep["block_reasons"]), rep["block_reasons"])
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    d["figure_table_trace"][0]["transformation"] = {"script": "x.py"}
    blocks("transform/缺 hash⇒阻断", d)
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    d["figure_table_trace"][0]["transformation"] = {"script": "x.py", "hash": "zz"}
    blocks("transform/hash 非法⇒阻断", d)
    for good in ({"script": "s.py", "hash": "21933aa92f2e"}, "scripts/plot.py", "sha256:abcdef01"):
        d = json.loads(json.dumps(_GOOD_MANIFEST))
        d["figure_table_trace"][0]["transformation"] = good
        passes(f"transform/接受 {str(good)[:28]}", d)

    print("── 反向覆盖：omission 是核心 ──")
    paper = (_GOOD_PAPER
             + "\nFigure 1 also shows that training time drops by half.\n"
             + "Figure 1 confirms the model converges faster.\n")
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    rep = blocks("omission/正文多处实质使用但只声明1条⇒阻断", d, paper=paper)
    chk("omission/点名 OMISSION", any("OMISSION" in b for b in rep["block_reasons"]),
        rep["block_reasons"])

    print("── STRONG_RE / CAPTION_VERBS_STRONG 词形覆盖 ──")
    # 本闸旧 selftest 从未测过词形，于是漏掉 confirmed/conclusive/definitive/causality/
    # guaranteed/past-participle 整类也没人发现（与 experiment_provenance_gate 同源）。
    _FORMS = [
        "prove", "proves", "proved", "proving", "proven", "provable", "provably",
        "proof", "proofs",
        "conclude", "concludes", "concluded", "conclusive", "conclusively",
        "definite", "definitive", "definitively",
        "cause", "causes", "caused", "causing", "causal", "causally", "causality",
        "guarantee", "guarantees", "guaranteed", "guaranteeing",
        "state-of-the-art", "state of the art", "SOTA", "parity",
        "always", "never", "our method outperforms the baseline",
        "our method surpassed the baseline", "our method dominates all prior work",
    ]
    _miss = [w for w in _FORMS if not STRONG_RE.search(w)]
    chk("figure/STRONG_RE 词形全覆盖", not _miss, f"漏认 {len(_miss)} 个: {_miss[:8]}")

    _CAPS = [
        "establish", "establishes", "established", "establishing",
        "confirm", "confirms", "confirmed", "confirming",
        "proves", "proved", "proven",
        "demonstrates unambiguously", "demonstrating unambiguously",
        "shows that it is the best", "show that x is the only",
    ]
    _cmiss = [w for w in _CAPS if not CAPTION_VERBS_STRONG.search(w)]
    chk("figure/CAPTION_VERBS_STRONG 词形全覆盖", not _cmiss, f"漏认 {len(_cmiss)} 个: {_cmiss[:8]}")

    # 收紧词根的副作用：图注里的 provenance/provisional 是合规表述，不得误判强主张
    _NEUTRAL = ["provenance", "data provenance is recorded for every figure",
                "provisional approval", "procedure", "conclusion", "conclusions",
                "definitive edition", "proofread", "the result is reproducible"]
    _fp = [w for w in _NEUTRAL if STRONG_RE.search(w) or CAPTION_VERBS_STRONG.search(w)]
    chk("figure/不误伤图注合规用语", not _fp, f"误伤 {len(_fp)} 条: {_fp[:8]}")

    print("── 结构性提及：豁免 reverse，但不得 padding 进 trace ──")
    paper = "Figure 1 summarises the architecture.\n"
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    rep = run(d, paper)
    chk("结构/纯结构性提及不触发 omission",
        not any("OMISSION" in i for t in rep["traces"] for i in t["issues"]), rep["block_reasons"])
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    d["figure_table_trace"][0]["supported_manuscript_claims"] = [
        "see Figure 1 for the architecture"]
    rep = blocks("结构/padding 进 trace⇒阻断", d, paper=paper)
    chk("结构/点名 PADDED", any("PADDED" in b for b in rep["block_reasons"]),
        rep["block_reasons"])

    print("── forward：声明的 claim 必须真在正文 ──")
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    d["figure_table_trace"][0]["supported_manuscript_claims"] = ["accuracy reaches 0.99"]
    rep = blocks("forward/声明的支撑句正文里没有⇒阻断", d)
    chk("forward/点名 FORWARD-UNSUPPORTED",
        any("FORWARD-UNSUPPORTED" in b for b in rep["block_reasons"]), rep["block_reasons"])

    print("── limitations：空=advisory，藏起来=阻断 ──")
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    d["figure_table_trace"][0]["limitations"] = []
    rep = passes("limitations/空数组放行但留具名advisory", d)
    chk("limitations/具名 advisory 存在",
        any("FIGURE-LIMITATIONS-EMPTY" in a for t in rep["traces"] for a in t["advisories"]),
        str(rep["traces"]))
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    d["figure_table_trace"][0]["limitations"] = ["single random seed", "只测了一个数据集"]
    rep = blocks("limitations/声明的限制正文里没写⇒阻断", d)
    chk("limitations/点名 LIMITATION-DROPPED",
        any("LIMITATION-DROPPED" in b for b in rep["block_reasons"]), rep["block_reasons"])

    print("── LaTeX 硬换行：探针跨行时不得误报（真稿踩中过的缺陷）──")
    # 复刻真稿机制：LaTeX 在 ~70 列硬折行，换行点把限制句劈开，
    # 于是探针（声明前 40 字符）在 raw text 里必然失配 ⇒ LIMITATION-DROPPED 误报。
    _LATEX_LIM = ("The comparison covers titles only, not the substance of the papers "
                  "behind them.")
    assert _LATEX_LIM[:40] not in _GOOD_PAPER, "基线稿已含该限制，用例会退化成恒真断言"
    # 基线稿全文保留（manifest 其余声明句仍须成立），只把这句限制追加进去，
    # 并让折行点落在探针前 40 字符之内。
    _LATEX_PAPER = _GOOD_PAPER.rstrip("\n") + (
        "\nThe comparison covers titles only,\n"
        "not the substance of the papers behind them.\n")
    # 防恒真：探针在 raw 里必须**失配**，否则本用例测不到归一化的作用
    assert _LATEX_LIM[:40] not in _LATEX_PAPER, "探针在 raw 里仍命中，用例恒真"
    assert _LATEX_LIM[:40] in " ".join(_LATEX_PAPER.split()), "归一后仍不命中，用例设计错"
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    d["figure_table_trace"][0]["limitations"] = [_LATEX_LIM]
    rep = passes("limitations/限制在正文里但被 LaTeX 换行劈开⇒仍放行", d, paper=_LATEX_PAPER)
    chk("limitations/跨行限制不误报 LIMITATION-DROPPED",
        not any("LIMITATION-DROPPED" in b for b in rep["block_reasons"]), rep["block_reasons"])

    # forward：锚点必须真跨一次硬换行（基线稿那句不含 corpus，探针[:50] 落在 "corpus" 前，
    # 所以 raw 能命中——正是恒真陷阱）。这里改用 LaTeX 折行把探针劈开。
    _LATEX_CLAIM = "accuracy improves from 0.61 to 0.83 on the held-out split of the corpus"
    _probe = _LATEX_CLAIM[:50]
    assert _probe in _GOOD_PAPER, "基线稿含该探针前缀，改用折行制造失配"
    _LATEX_PAPER2 = _GOOD_PAPER.replace(
        "0.83 on the held-out split.",
        "0.83 on\nthe held-out split of the corpus.")
    assert _probe not in _LATEX_PAPER2, "forward 探针在 raw 里仍命中，用例恒真"
    assert _probe in " ".join(_LATEX_PAPER2.split()), "forward 归一后仍不命中"
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    d["figure_table_trace"][0]["supported_manuscript_claims"] = [_LATEX_CLAIM]
    rep = passes("forward/支撑句被 LaTeX 换行劈开⇒仍放行", d, paper=_LATEX_PAPER2)
    chk("forward/跨行支撑句不误报 FORWARD-UNSUPPORTED",
        not any("FORWARD-UNSUPPORTED" in b for b in rep["block_reasons"]), rep["block_reasons"])

    print("── caption 说过头 ──")
    for bad_cap in ("This figure proves the mechanism is optimal",
                    "Figure 1 establishes that our model is the best"):
        d = json.loads(json.dumps(_GOOD_MANIFEST))
        d["figure_table_trace"][0]["caption_claim"] = bad_cap
        d["figure_table_trace"][0]["supported_manuscript_claims"] = [
            "accuracy improves from 0.61 to 0.83"]
        rep = blocks(f"caption/{bad_cap[:34]}⇒阻断", d)
        chk(f"caption/点名 OVERSTATED（{bad_cap[:20]}）",
            any("OVERSTATED-CAPTION" in b for b in rep["block_reasons"]), rep["block_reasons"])
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    d["figure_table_trace"][0]["caption_claim"] = (
        "The method may improve accuracy on the held-out split")
    passes("caption/有对冲词放行", d)

    print("── 复合 caption 必须原子分解 ──")
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    d["figure_table_trace"][0]["caption_claim"] = (
        "The method improves accuracy on the held-out split and training time drops by half")
    rep = passes("caption/复合断言放行但留原子分解提醒", d)
    chk("caption/具名 CAPTION-COMPOSITE advisory",
        any("CAPTION-COMPOSITE" in a for t in rep["traces"] for a in t["advisories"]),
        str(rep["traces"]))

    print("── caption 必须与本 artifact 自己 label 的 \\caption{} 对账 ──")
    # 真实缺陷复刻：tab-rate 的 caption_claim 被填成 tab-grep-variants 那条。
    # 两条 caption 在稿件里都真实存在，所以纯文本比对看不见串台；只有按
    # \label 配对才能抓住。这正是本轮实现要证明的事。
    _CAP_A = "The three variants we triggered, which is a lower bound rather than a complete list."
    _CAP_B = "Full re-verification against the arXiv API."
    _TEX_PAPER = (
        "\\begin{table}[t]\n\\caption{" + _CAP_A + "}\n"
        "\\begin{tabular}{ll}\\toprule A & B \\\\\\midrule\\end{tabular}\n"
        "\\label{tab:grep-variants}\n\\end{table}\n\n"
        "\\begin{table}[t]\n\\caption{" + _CAP_B + "}\n"
        "\\begin{tabular}{lr}\\toprule Q & N \\\\\\midrule\\end{tabular}\n"
        "\\label{tab:rate}\n\\end{table}\n\n"
        "As shown in Figure 1, accuracy improves from 0.61 to 0.83 "
        "on the held-out split.\n\n"
        "## Limitations\nThe evaluation uses a single random seed.\n"
    )
    labeled = extract_labeled_captions(_TEX_PAPER)
    chk("caption/按 label 配对抽到 2 条 caption",
        [lb for lb, _ in labeled] == ["tab:grep-variants", "tab:rate"], str(labeled))
    chk("caption/自己 label 的 caption 判为对上",
        caption_matches_label(_CAP_A, "tab:grep-variants", labeled) is True)
    # 真稿约定：稿件用 tab:rate，manifest 用 tab-rate。必须能对上，否则
    # 真稿上会退化成 CAPTION-UNVERIFIED（查不了），串台又变成查不出来。
    chk("caption/真稿命名约定 tab:rate ≡ tab-rate 能对上",
        caption_matches_label(_CAP_B, "tab-rate", labeled) is True)
    chk("caption/跨约定串台仍判 False（真稿那一针）",
        caption_matches_label(_CAP_A, "tab-rate", labeled) is False)
    chk("caption/纯文本全等时纯文本判据也为真（证明必须靠 label 才能区分）",
        caption_matches_real(_CAP_A, extract_real_captions(_TEX_PAPER)))
    chk("caption/查不到 label⇒返回 None 而非 False",
        caption_matches_label(_CAP_A, "tab:no-such", labeled) is None)
    # 防恒真：两条 caption 互不相同，否则「串台」等于「照抄」，用例会退化
    assert _CAP_A != _CAP_B, "夹具里两条真实 caption 相同，串台用例退化"

    def _tr(art, cap):
        return {"artifact_id": art,
                "source_data": "runs/E01/metrics.json",
                "transformation": {"script": "scripts/plot_accuracy.py", "hash": "d4f65dd480b6"},
                "caption_claim": cap,
                "supported_manuscript_claims": ["accuracy improves from 0.61 to 0.83"],
                "limitations": ["single random seed"]}

    _BASE = {"schema": SCHEMA, "paper": "paper.md",
             "artifacts": ["tab:grep-variants", "tab:rate"]}
    _MIX = dict(_BASE, figure_table_trace=[_tr("tab:grep-variants", _CAP_A),
                                            _tr("tab:rate", _CAP_A)])          # 串台
    _FIXED = dict(_BASE, figure_table_trace=[_tr("tab:grep-variants", _CAP_A),
                                             _tr("tab:rate", _CAP_B)])         # 各自对上
    passes("caption/两条各自对上自己的真实 caption⇒放行", _FIXED, paper=_TEX_PAPER)
    rep = blocks("caption/串台⇒阻断", _MIX, paper=_TEX_PAPER)
    chk("caption/点名 CAPTION-MISMATCH",
        any("CAPTION-MISMATCH" in b for b in rep["block_reasons"]), rep["block_reasons"])
    chk("caption/串台时坏的那条 trace 自身判 UNTRACEABLE",
        any(t["verdict"] == "UNTRACEABLE" and t["artifact_id"] == "tab:rate"
            for t in rep["traces"]), str(rep["traces"]))
    chk("caption/对上的那条不受牵连",
        any(t["verdict"] == "PASS" and t["artifact_id"] == "tab:grep-variants"
            for t in rep["traces"]), str(rep["traces"]))
    _NOLAB = dict(_BASE, artifacts=["tab:ghost", "tab:rate"],
                figure_table_trace=[_tr("tab:ghost", _CAP_A),
                                    _tr("tab:rate", _CAP_B)])
    rep3 = passes("caption/稿件查不到该 label⇒放行但留 advisory", _NOLAB, paper=_TEX_PAPER)
    chk("caption/点名 CAPTION-UNVERIFIED（查不了≠对上了）",
        any("CAPTION-UNVERIFIED" in a for t in rep3["traces"] for a in t["advisories"]),
        str(rep3["traces"]))

    # 防恒真：把 label 配对整段摘掉，同一份串台 manifest 必须重新放行
    # （放行 = 这个检查确实在起作用，不是恒真的摆设）。
    _saved = extract_labeled_captions
    try:
        globals()["extract_labeled_captions"] = lambda _t: []
        passes("caption/[退化] 摘掉 label 配对后串台不再被拦", _MIX, paper=_TEX_PAPER)
        # 同一个退化下，绿灯不得与真跑一模一样——否则 verdict 文件无法区分
        # 「配对查过且对上」和「配对根本没跑」。
        _rep_gutted = run(_MIX, _TEX_PAPER)
        chk("caption/[退化] 摘掉配对后绿灯不得与真跑同形",
            not any("CAPTION-PAIRED" in a for t in _rep_gutted["traces"]
                    for a in t["advisories"]),
            str(_rep_gutted["traces"]))
    finally:
        globals()["extract_labeled_captions"] = _saved

    print("── 未声明 artifact / 路径不存在 ──")
    d = json.loads(json.dumps(_GOOD_MANIFEST)); d["artifacts"] = ["other-thing"]
    d["figure_table_trace"] = [dict(_GOOD_TRACE)]
    rep = blocks("undeclared/artifact_id 不在 artifacts[]⇒阻断", d)
    chk("undeclared/点名 UNDECLARED", any("UNDECLARED" in b for b in rep["block_reasons"]),
        rep["block_reasons"])
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    d["figure_table_trace"][0]["source_data"] = "runs/E01/nope.json"
    rep = blocks("path/source_data 不存在⇒阻断", d)
    chk("path/点名 PATH-MISSING", any("PATH-MISSING" in b for b in rep["block_reasons"]),
        rep["block_reasons"])

    print("── 无 trace 的图：trace-unavailable ≠ 通过 ──")
    paper = _GOOD_PAPER + "\nTable 2 reports the ablation results.\n"
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    rep = blocks("untraced/正文出现 Table 2 但无 trace⇒阻断", d, paper=paper)
    chk("untraced/点名 TRACE-UNAVAILABLE",
        any("TRACE-UNAVAILABLE" in b for b in rep["block_reasons"]), rep["block_reasons"])

    print("── override / 终闸复查 ──")
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    d["figure_table_trace"][0]["transformation"] = "computed manually"
    d["overrides"] = [{"artifact_id": "fig1-accuracy"}]
    rep = run(d)
    chk("override/无 reason 不生效⇒仍阻断", rep["blocked"])
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    d["figure_table_trace"][0]["transformation"] = "computed manually"
    d["overrides"] = [{"artifact_id": "fig1-accuracy", "reason": "一次性手工出图，已附推导"}]
    rep = run(d)
    chk("override/带 reason 生效", not rep["blocked"], str(rep["block_reasons"]))
    # prior 必须是**真跑出来的首闸报告**（--json-out 产物），不是手搓的 dict。
    # 修复前这里正是漏洞的藏身处：手搓 dict 没有 schema，闸也不验，
    # 于是伪造 prior 能把终闸整条复查判据抽掉。
    d_bad = json.loads(json.dumps(_GOOD_MANIFEST))
    d_bad["figure_table_trace"][0]["transformation"] = "see paper"
    prior = run(d_bad)
    chk("终闸/真首闸报告带齐 schema", prior.get("schema") == REPORT_SCHEMA, prior.get("schema"))
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    d["figure_table_trace"][0]["transformation"] = "see paper"
    rep = run(d, final=True, prior=prior)
    chk("终闸/首闸遗留仍在⇒阻断", rep["blocked"], str(rep["block_reasons"]))
    d = json.loads(json.dumps(_GOOD_MANIFEST))
    rep = run(d, final=True, prior=prior)
    chk("终闸/首闸问题已解决⇒放行", not rep["blocked"], str(rep["block_reasons"]))
    chk("终闸/真prior标记可信", rep.get("prior_trustworthy") is True, rep.get("prior_trustworthy"))

    # ── 伪造 prior ⇒ fail-closed（含 _apply_overrides 不得把它翻回 PASS）──
    d_ovr = json.loads(json.dumps(_GOOD_MANIFEST))
    d_ovr["figure_table_trace"][0]["transformation"] = "computed manually"
    d_ovr["overrides"] = [{"artifact_id": "fig1-accuracy", "reason": "一次性手工出图，已附推导"}]
    for _tag, _fake in (
        ("空报告", {"traces": []}),
        ("无schema的干净报告", {"traces": [], "blocked": False, "verdict": "PASS"}),
        ("schema齐全但谎报全好", {"schema": REPORT_SCHEMA, "traces": [
            {"artifact_id": "fig1-accuracy", "verdict": "PASS", "issues": [],
             "advisories": [], "covered_lines": [1]}],
            "untraced": [], "overrides": [], "unresolved_from_first_gate": [],
            "blocked": False, "verdict": "PASS", "block_reasons": []}),
    ):
        rep = blocks(f"终闸/伪造prior({_tag})⇒阻断", d_ovr, final=True, prior=_fake)
        chk(f"终闸/伪造prior({_tag})标记不可信", rep.get("prior_trustworthy") is False,
            rep.get("prior_trustworthy"))
    # **干净 manifest** + 伪造 prior：自洽性检查无差异可比，只有 schema 校验能拦。
    # 这条同时守住 _apply_overrides 那条护栏：它末尾会无条件重算 blocked，
    # 少了护栏时这里会「block_reasons 里有不可信理由、verdict 却是 PASS、exit=0」。
    d_clean = json.loads(json.dumps(_GOOD_MANIFEST))
    for _tag, _fake in (("空报告", {"traces": []}),
                        ("无schema的干净报告",
                         {"traces": [], "blocked": False, "verdict": "PASS"})):
        rep = blocks(f"终闸/干净manifest+伪造prior({_tag})⇒阻断", d_clean,
                     final=True, prior=_fake)
        chk(f"终闸/干净manifest+伪造prior({_tag})点名不可信",
            any("首闸报告不可信" in b for b in rep["block_reasons"]), rep["block_reasons"])
    # 干净 manifest + 真 prior（首闸当时也干净）必须放行
    rep = run(d_clean, final=True, prior=run(d_clean))
    chk("终闸/干净manifest+真prior⇒放行", not rep["blocked"], str(rep["block_reasons"]))

    print("── 解析层 ──")
    chk("原子分解/复合→2条",
        len(atomize("improves accuracy on the split and training time drops")) == 2,
        str(atomize("improves accuracy on the split and training time drops")))
    chk("原子分解/单一断言→1条", len(atomize("improves accuracy on the split")) == 1)
    chk("原子分解/空串→0条", atomize("") == [])
    chk("指代抽取 Figure/表",
        "figure 1" in _tokens(["Figure 1"]), str(_tokens(["Figure 1"])))

    print()
    if fails:
        print(f"✗ selftest {len(fails)} 条不通过：{fails}")
        return 1
    print("✓ selftest 全通过（含 omission 反向覆盖与 padding 结构提及两条核心路径）")
    return 0


if __name__ == "__main__":
    sys.exit(main())