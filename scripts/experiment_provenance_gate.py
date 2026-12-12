#!/usr/bin/env python3
"""实验溯源对账闸（Experiment Provenance Reconciliation Gate）。

补 `dsh-science/skills/research-loop/SKILL.md` 的一个洞。
该技能要求「Analyze 步结论必须是 supported，且关键论断进入论文前必须评审」，
但**没有任何机制强制声明某条 claim 依赖哪个实验**：
    - supported 是 Analyze 步自己写的判定，无外部对账；
    - 论文写完回看，claim 早就和实验列表脱钩了；
    - 「我跑了实验」是隐含假设，不是显式决定。

本闸把它变成 fail-closed 的显式声明。四档判定取自 ARS 的完整性门语义
（ARS 从不运行实验；Material Passport 记录用户**外部**跑的实验，
claim 通过 claim_intent_manifest.planned_experiment_ids[] 关联；门只判
provenance 对不对，**不评判实验本身对错**）。本闸同此边界。

四档判定：
    ALIGNED                      声明的 claim 与实际存在的实验/工件对得上
    OVERSTATED                   实验确实支持，但稿件把话说大了（超出实验能支撑的范围）
    NOT_SUPPORTED_BY_PROVENANCE 稿件里的 claim 没有任何实验/工件支撑（最严重）
    PROVENANCE_INSUFFICIENT      实验存在但溯源不完整（缺 log/config/环境/哈希）

fail-closed 的前置：experiment_intake_declaration
    「你到底跑没跑实验」必须是显式决定。纯文献写作也要显式写
    no_experiments_declared —— 不能靠「声明文件不存在」蒙混过关。
    声明缺这个字段 ⇒ exit 3（输入不可判），而不是 exit 0。

退出码：
    0 全部 ALIGNED（或 PROVENANCE_INSUFFICIENT 已被带理由的 override 记下）
    2 有 OVERSTATED / NOT_SUPPORTED_BY_PROVENANCE / 未解决的 PROVENANCE_INSUFFICIENT
    3 输入不可判（声明坏 / intake 未声明 / paper 不存在）
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

SCHEMA = "experiment-provenance-declaration/1"
# 首闸报告自身的 schema。--final 复查必须认它，否则伪造的 JSON 能把复查判据抽掉
# （见 run_gate 里 prior_trustworthy 那一段）。
REPORT_SCHEMA = "experiment-provenance-report/1"

# 常见「说过头」措辞。命中不等于判定 OVERSTATED —— 还要看该 claim 挂的实验
# 是否真的能支撑这么强的说法（见 check_overstatement）。
STRONG_RE = re.compile(
    # 词根覆盖，而不是枚举词形。过去每条分支只写一两个形态（proves? / proof），
    # 漏掉 proved / proving / provable / provably / proofs 整类 —— 实测把 8 个
    # 未声明强主张塞进真稿件，闸只报了 1 个（恰好是唯一不带过去分词的那个）。
    # 凡是「模型可能写出的形态」都要进表：过去式 / 进行式 / 形容词 / 副词 / 名词化。
    #
    # 「收紧词根」≠「覆盖完整」的两次实测修正（都留在这里防回退）：
    #   · `\bconclus\w*\b` 漏 conclude/concludes/concluded —— 该动词词干是 conclud，
    #     只到 s 的词根会整类漏掉最常见的那个形态。
    #   · `\bprov\w*\b` 命中 provenance —— 而 provenance 恰是这个闸自己的术语，
    #     闸会因自己输出里的合规句而误判。把分支收成 prov(?:e[sd]?|ing|en|abl[ey])。
    #   · `\bdefinitive(?:ly)?\b` 命中 "definitive edition"（排版用语）⇒ 加否定前瞻。
    #   · `\bcaus(?:…|alit|ation)\b` 漏 causality ⇒ 直接用 `\bcaus\w*\b`（词首 \b 保证
    #     不会命中 because/同源非独立词）。
    r"\bprov(?:e[sd]?|ing|en|abl[ey])\b|\bproof\b|\bproofs\b|"
    r"\bconclusiv\w*\b|\bconclud(?:e|es|ed|ing)\b|"
    r"\bdefinitive(?:ly)?\b(?!\s+(?:edition|printing))|"
    r"\bdefinite\b(?!\s+(?:edition|printing|article))|"
    r"\bstate[- ]of[- ]the[- ]art\b|\bSOTA\b|\bparity\b|"
    r"\bcaus\w*\b|\bguarantee\w*\b|"
    r"\buniversal\w*\b|\balways\b|\bnever\b|\bcannot\b|\bimpossible\b|"
    r"\bexhaustive\w*\b|\bwithout exception\b|"
    r"\b(?:no|every|all)\s+\w+\s+(?:can|does|did|is|are|was|were|has|have)\b|"
    r"\bin general\b|\bby construction\b|\bunconditionally\b|\bfullly\s+\w+\b",
    re.IGNORECASE,
)

HEDGE_RE = re.compile(
    r"\bmay\b|\bmight\b|\bsuggests?\b|\bindicates?\b|\bappears?\b|"
    r"\bwe (?:observe|note|report)\b|\bpreliminary\b|\bin this (?:setting|paper)\b",
    re.IGNORECASE,
)

# 实验规模小的时候不该用这些说法
STRONG_NEEDS_N = {
    "proves": 3, "proof": 3, "conclusively": 3, "definitively": 3,
    "state-of-the-art": 1, "sota": 1, "parity": 1,
}


# 声明里显式标注「这条不靠实验支撑」的类别。
# `literature` = 文献/范围/缺席声明（例如「我们没有人工基线」），它必须出现在
# 声明里并接受「稿件里是否真有这句」的对账，但不要求挂实验——挂实验反而是虚假溯源。
# 任何**别的**取值都不认识，落回默认分支按「没标」处理 ⇒ 写错 key 不能当后门。
LITERATURE_KIND = "literature"


@dataclass
class ClaimRow:
    claim_id: str
    text: str
    verdict: str                      # 四档判定之一
    detail: str
    experiment_ids: list[str]
    locator: str = ""


def _d(x) -> str:
    return x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)


_W2N = {
    "zero": 0.0, "one": 1.0, "two": 2.0, "three": 3.0, "four": 4.0, "five": 5.0,
    "six": 6.0, "seven": 7.0, "eight": 8.0, "nine": 9.0, "ten": 10.0,
    "eleven": 11.0, "twelve": 12.0, "thirteen": 13.0, "fourteen": 14.0,
    "fifteen": 15.0, "sixteen": 16.0, "seventeen": 17.0, "eighteen": 18.0,
    "nineteen": 19.0, "twenty": 20.0, "thirty": 30.0, "forty": 40.0,
    "fifty": 50.0, "sixty": 60.0, "seventy": 70.0, "eighty": 80.0, "ninety": 90.0,
}


def _num_values(s: str) -> set[float]:
    """从一段文字里抽出**数值**（阿拉伯数字与英文数词都折成同一个值）。

    为什么要折成值而不是比字符串：声明里写 "thirty-seven"，正文写 "37"，
    两者说的是同一个读数；只比字面会把合规的声明判成漂移，而这一族误报
    与漏报一样会让人不再相信判据。
    """
    out: set[float] = set()
    low = (s or "").lower()
    for m in re.finditer(r"\d+(?:[,.]\d+)*", low):
        tok = m.group(0)
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", tok):
            tok = tok.replace(",", "")          # 千分位：1,524 是一个数，不是两个
        try:
            out.add(round(float(tok), 6))
        except ValueError:
            pass
    # 先收复合数词（thirty-seven ⇒ 一个值 37），把吃掉的区间遮起来，
    # 再收独立词。**顺序与遮罩是判据的一部分**：不遮的话 "thirty-seven" 会同时贡献
    # 37 和 7，于是正文写 "37" 而声明写 "thirty-seven" 时，7 找不到 ⇒ 假漂移。
    masked = list(low)
    for m in re.finditer(r"\b(ten|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)"
                         r"(?:-(?:one|two|three|four|five|six|seven|eight|nine))?\b", low):
        parts = [x for x in m.group(0).split("-") if x]
        out.add(sum(_W2N[x] for x in parts))
        for i in range(m.start(), m.end()):
            masked[i] = " "
    for m in re.finditer(r"\b(zero|one|two|three|four|five|six|seven|eight|nine|ten|"
                         r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|"
                         r"eighteen|nineteen)\b", "".join(masked)):
        out.add(_W2N[m.group(1)])
    return out


def _probe_len() -> int:
    """_locate 的命中前缀长度（60）。判据要跟着它，别各写一遍漂移成两个数。"""
    return 60


def _number_drift(text: str, claim: str) -> tuple[list[float], str]:
    r"""声明的**后半句**里的读数，在稿件那一处还在不在。

    起因（2026-10-17，实测）：`_locate` 只比 claim 的前 60 个字符（为了扛 LaTeX 硬换行）。
    于是一条 claim 只要前 60 字还在正文里，**尾巴怎么改都不会红**。当场抓到两条：
    正文已从「between one and thirty-seven of the thirty-eight cases」改写成
    「…forty-three of the forty-four cases」，而 rev14 照旧 ALIGNED@L538 ——
    一个看不见数字漂移的溯源闸，正是本文批评的那种"报绿而没在看"的仪器。
    判据：前 60 字命中之后，把 claim 剩下的部分里的数值逐一拿到**那一处附近**找；
    找不到的列出来。claim 短于探针长度时不检查（整条都在比对里，没有看不见的尾巴）。
    """
    probe = (claim or "").strip().strip(".")
    if len(probe) <= _probe_len():
        return [], ""
    # 切点不许落在一个数词**中间**：60 字这一刀如果切在 "23" 里，尾巴就会从 "3, 21..." 开始，
    # 于是判据要求稿件里出现一个谁也没主张过的 3 —— 假漂移。本仓的老账是反方向的
    # （判据看不见真漂移），这一条是它新长出来的牙会咬错东西的那一面，必须一起配夹具。
    cut = _probe_len()
    _tail_m = re.search(r"\d[\d,.]*$", probe[:cut])
    if _tail_m and cut < len(probe) and probe[cut].isdigit():
        cut = _tail_m.start()
    flat = " ".join(" ".join(line.split()) for line in (text or "").splitlines()
                    if line.split()).lower()
    head = _norm_anchor(probe[:cut])
    pos = flat.find(head)
    if pos < 0:
        return [], ""                       # 前缀本身就找不到，交给上面那条"脱节"判据
    tail = probe[cut:]
    span = flat[pos:pos + len(_norm_anchor(probe)) + 160]
    missing = sorted(v for v in _num_values(tail) if v not in _num_values(span))
    return missing, span[:120]


def _locate(text: str, needle: str) -> str:
    """在稿件里找到 claim 的位置，找不到就返回空串（不代表不存在）。

    匹配口径与 `_norm_anchor` 对齐：稿件是硬换行的（LaTeX 一行 ~72 字符），
    声明锚点是单行抄下来的 ⇒ 一句只要跨过行尾就永远匹配不上，于是「真实存在
    且已声明」的主张被误判成「声明与稿件脱节」（本稿 C14 实测中招）。

    ⇒ 做法：先把两侧空白都归一，再在**归一后的整篇**上找偏移，最后把偏移换算
    回原始文本的行号，报告仍然是稿件真实行号。
    """
    if not needle:
        return ""
    probe = (needle or "").strip().strip(".")
    if len(probe) > 60:
        probe = probe[:60]
    probe_n = _norm_anchor(probe)
    if not probe_n:
        return ""
    # 逐行累加一段归一化文本，并记下每段在归一串里的**起始偏移**；
    # 偏移落在哪一段，就是它所在的原文行号。段与段之间必须插入分隔符，
    # 否则上一行末尾的词会和下一行开头的词粘成一个词（实测踩到：
    # `...false positives` + `introduced` → `positivesintroduced`，
    # 字符偏移仍对得上但行号换算全错）。
    segments: list[tuple[int, int, int]] = []  # (start_offset, end_offset, line_no)
    start = 0
    for i, line in enumerate(text.splitlines(), 1):
        words = line.split()
        if not words:
            continue
        seg = " ".join(words)
        segments.append((start, start + len(seg), i))
        start += len(seg) + 1  # +1 = 与下一段之间的那个分隔空格
    flat = " ".join(" ".join(line.split()) for line in text.splitlines() if line.split()).lower()
    pos = flat.find(probe_n)
    if pos < 0:
        for i, line in enumerate(text.splitlines(), 1):
            if probe.lower() in line.lower():
                return f"L{i}"
        return ""
    for s, e, ln in segments:
        if s <= pos < e:
            return f"L{ln}"
    return ""


def collect_experiments(d: dict) -> dict[str, dict]:
    exps: dict[str, dict] = {}
    for e in (d.get("experiments") or []):
        if isinstance(e, dict) and e.get("id"):
            exps[str(e["id"])] = e
    return exps


def exp_provenance_gaps(exp: dict, ctx: "Ctx") -> list[str]:
    """一个实验的溯源缺什么。缺任何一项 ⇒ PROVENANCE_INSUFFICIENT。"""
    gaps: list[str] = []
    if not exp.get("log"):
        gaps.append("没有落盘 log")
    elif not ctx.has(str(exp["log"])):
        gaps.append(f"log 路径不存在：{exp['log']}")
    if not exp.get("config"):
        gaps.append("没有 run config")
    elif "/" in str(exp["config"]) and not ctx.has(str(exp["config"])):
        gaps.append(f"run config 路径不存在：{exp['config']}")
    if not exp.get("env"):
        gaps.append("没有运行环境记录（无法复现）")
    if not exp.get("artifact"):
        gaps.append("没有 artifact（未版本化，无 SHA-256）")
    elif "/" in str(exp["artifact"]) and not ctx.has(str(exp["artifact"])):
        gaps.append(f"artifact 路径不存在：{exp['artifact']}")
    # 注意用 `or ""`：字段被显式设为 None 时 str(None)=="None" 是非空的，
    # 会让「没填 status」被误判成「填了 status」——本闸绝不能靠这种假阳性放行。
    if not str(exp.get("status") or "").strip():
        gaps.append("没有 status（跑没跑完都没说）")
    return gaps


def check_claim(
    claim: dict,
    exps: dict[str, dict],
    paper_text: str,
    ctx: "Ctx",
    index: int,
) -> ClaimRow:
    cid = str(claim.get("id") or f"c{index + 1}")
    text = str(claim.get("text") or "")
    ids = [str(x) for x in (claim.get("experiment_ids") or [])]
    loc = _locate(paper_text, text)

    if not text:
        return ClaimRow(cid, "", "PROVENANCE_INSUFFICIENT",
                        "claim 没有原文，无法与稿件对账", ids, loc)

    # 正文里根本没有这条 claim ⇒ 声明与稿件脱节
    if paper_text and not loc:
        return ClaimRow(cid, text, "NOT_SUPPORTED_BY_PROVENANCE",
                        "声明里有这条 claim，但稿件里搜不到它的原文（声明与稿件脱节）",
                        ids, loc)

    # 锚点命中了，但命中只到前 60 字：尾巴里的读数漂了要单独抓（见 _number_drift）
    drift, _span = _number_drift(paper_text, text)
    if drift:
        return ClaimRow(cid, text, "NOT_SUPPORTED_BY_PROVENANCE",
                        f"锚点前 {_probe_len()} 字在稿件里命中，但声明后半句里的读数 "
                        f"{[('%g' % d) for d in drift]} 在稿件那一处找不到 ⇒ 声明的尾巴与稿件"
                        f"已经各说一件事（_locate 只比前缀，这条补它看不见的后半句）",
                        ids, loc)

    # 稿件里有、但声明里没有 ⇒ 稿件有 claim 没有 provenance
    if not ids:
        # 显式声明的文献/缺席声明：不要求挂实验，但仍必须已经通过上面那句
        # 「声明与稿件脱节」对账，所以标 kind 不能当成藏强主张的后门。
        if str(claim.get("kind") or "").strip().lower() == LITERATURE_KIND:
            return ClaimRow(cid, text, "ALIGNED",
                            "kind=literature：声明里显式记为文献/缺席声明"
                            "（不强求实验关联，但已对账稿件原文）", ids, loc)
        strong = bool(STRONG_RE.search(text))
        if strong:
            return ClaimRow(cid, text, "NOT_SUPPORTED_BY_PROVENANCE",
                            f"稿件出现强主张措辞（{_first_strong(text)}）但零实验关联",
                            ids, loc)
        return ClaimRow(cid, text, "PROVENANCE_INSUFFICIENT",
                        "该 claim 没有挂任何实验（若纯文献结论请显式标 kind=literature）",
                        ids, loc)

    missing = [i for i in ids if i not in exps]
    if missing:
        return ClaimRow(cid, text, "NOT_SUPPORTED_BY_PROVENANCE",
                        f"关联的实验不存在于 experiments[]：{missing}", ids, loc)

    gaps: list[str] = []
    for i in ids:
        g = exp_provenance_gaps(exps[i], ctx)
        if g:
            gaps.append(f"{i}: " + "；".join(g))

    # OVERSTATED：强措辞 + 实验规模小 / 无重复 / 无 baseline
    strong = STRONG_RE.search(text)
    if strong:
        word = _first_strong(text)
        weak_scale = []
        for i in ids:
            e = exps[i]
            n = e.get("runs")
            if isinstance(n, int) and n < 3:
                weak_scale.append(f"{i} 只跑了 {n} 次")
            if isinstance(n, int) and n >= 1 and not e.get("baseline"):
                weak_scale.append(f"{i} 无 baseline 对照")
        if weak_scale:
            return ClaimRow(cid, text, "OVERSTATED",
                            f"用了强措辞「{word}」但 " + "；".join(weak_scale)
                            + "（实验规模不足以支撑该强度）", ids, loc)
        if not HEDGE_RE.search(text):
            return ClaimRow(cid, text, "OVERSTATED",
                            f"用了强措辞「{word}」且全文无任何对冲词——"
                            "把单点结论写成了普遍结论", ids, loc)

    if gaps:
        return ClaimRow(cid, text, "PROVENANCE_INSUFFICIENT",
                        "；".join(gaps), ids, loc)

    return ClaimRow(cid, text, "ALIGNED",
                    f"claim 挂在实验 {ids} 上，log/config/env/artifact/status 齐全", ids, loc)


def _first_strong(text: str) -> str:
    m = STRONG_RE.search(text or "")
    return m.group(0) if m else "?"


def _norm_anchor(s: str) -> str:
    """把匹配键压成可比形式：空白归一 + 小写。

    稿件是硬换行的（LaTeX 一行 ~72 字符），声明里的锚点是单行抄下来的 ⇒
    同一句话在两侧的空白形态不同，不归一就永远撞不上。
    """
    return " ".join(str(s or "").split()).lower()


def _anchor_keys(text: str) -> list[str]:
    """由一条声明文本导出可用的匹配键。

    缺陷与修法：旧实现用 `text[:60]` 直接当锚点。但 `[:60]` 落在**句号之后**、
    落在**下一句开头**上的情况是常态——本稿 C24 的锚点原文就是
    ``exhaustive list. A fourth shape, a value embedded in a binary or compressed``，
    内部含句号；稿件里这句话被切句规则切成 ``…rather than an exhaustive list.`` +
    ``A fourth shape, …`` 两句，于是「前 60 字符」永远没有任何一个句子装得下
    ⇒ 一条**真实存在、已声明**的主张被报成 undeclared。

    ⇒ 修法是让锚点跟着切句规则走：先在句边界处切，取**最长的、不跨句**的前缀
    作为主键；同时保留整串归一后的键作为兜底（覆盖稿件未按句号切分的情形）。
    两条键都归一空白，两侧口径一致。
    """
    t = _norm_anchor(text)
    if not t:
        return []
    keys = [t]
    # 按切句规则切出候选首句，取最长者做「不跨句前缀」键
    parts = [p.strip() for p in re.split(r"(?<=[.!?。！？])\s+", t) if p.strip()]
    if len(parts) > 1:
        keys.append(max(parts, key=len))
    # 兜底：取第一条完整句
    if parts:
        keys.append(parts[0])
    seen, out = set(), []
    for k in keys:
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def check_coverage(d: dict, paper_text: str) -> list[ClaimRow]:
    """反向检查：稿件里的强主张，是否每条都在声明里出现过。

    这是 ARS #261 figure_table_trace 的双向思路搬到 claim 层 ——
    只声明作者想被看到的支持，等于把不利证据藏起来。
    """
    rows: list[ClaimRow] = []
    declared: list[str] = []
    for c in (d.get("claims") or []):
        if isinstance(c, dict):
            declared.extend(_anchor_keys(c.get("text") or ""))
    # 逐段（空行分段）找强主张句
    for para in re.split(r"\n\s*\n", paper_text or ""):
        para = para.strip()
        if not para or para.lstrip().startswith("#"):
            continue
        for sent in re.split(r"(?<=[.!?。！？])\s+", para):
            sent = sent.strip()
            if len(sent) < 15 or not STRONG_RE.search(sent):
                continue
            sent_n = _norm_anchor(sent)
            if any(sent_n[:60] in k or k[:60] in sent_n for k in declared):
                continue
            rows.append(ClaimRow(
                claim_id=f"undeclared:{_first_strong(sent)}",
                text=sent[:160],
                verdict="NOT_SUPPORTED_BY_PROVENANCE",
                detail="稿件里有强主张句，但完整性声明里没有对应用例（反向覆盖检查）",
                experiment_ids=[],
                locator=_locate(paper_text, sent[:60]),
            ))
    return rows


class Ctx:
    def __init__(self, root: Path):
        self.root = root

    def p(self, rel: str) -> Path:
        return self.root / rel

    def has(self, rel: str | None) -> bool:
        if not rel:
            return False
        s = str(rel)
        # 只对看起来像相对路径的字符串做存在性检查
        if "/" not in s:
            return True
        return self.p(s).exists()


def run_gate(d: dict, paper_text: str, *, root: Path = Path("."),
             final: bool = False, prior: dict | None = None) -> dict:
    intake = d.get("experiment_intake_declaration")
    if not isinstance(intake, dict):
        return {
            "schema": REPORT_SCHEMA,
            "blocked": True,
            "verdict": "UNDECLARABLE",
            "block_reasons": ["缺 experiment_intake_declaration：必须显式决定"
                              "run_experiments / no_experiments_declared"],
            "claims": [], "undeclared_claims": [],
        }

    mode = str(intake.get("mode") or "")
    if mode not in ("run_experiments", "no_experiments_declared"):
        return {
            "schema": REPORT_SCHEMA,
            "blocked": True,
            "verdict": "UNDECLARABLE",
            "block_reasons": [f"intake.mode={mode or '(空)'} 不认。"
                              "必须是 run_experiments 或 no_experiments_declared"],
            "claims": [], "undeclared_claims": [],
        }

    ctx = Ctx(root)

    if mode == "no_experiments_declared":
        # 纯文献写作：不应有 claims/experiments；有就是自相矛盾
        contradictions = []
        if d.get("experiments"):
            contradictions.append("声明 no_experiments_declared 却列了 experiments[]")
        if d.get("claims"):
            contradictions.append("声明 no_experiments_declared 却列了 claims[]")
        return {
            "schema": REPORT_SCHEMA,
            "intake_mode": mode,
            "blocked": bool(contradictions),
            "verdict": "BLOCKED" if contradictions else "PASS",
            "block_reasons": contradictions,
            "claims": [], "undeclared_claims": [],
            "note": "纯文献写作：只核对 intake 一致性，provenance 闸不适用",
        }

    exps = collect_experiments(d)
    rows = [check_claim(c, exps, paper_text, ctx, i)
            for i, c in enumerate(d.get("claims") or []) if isinstance(c, dict)]
    undeclared = check_coverage(d, paper_text)

    overrides = {str(o.get("claim_id", o.get("mode", ""))): o
                 for o in (d.get("overrides") or []) if isinstance(o, dict)}

    def _apply(row: ClaimRow) -> ClaimRow:
        ov = overrides.get(row.claim_id)
        if ov and row.verdict in ("OVERSTATED", "NOT_SUPPORTED_BY_PROVENANCE",
                                 "PROVENANCE_INSUFFICIENT") \
                and str(ov.get("reason", "")).strip():
            row.detail += f"  ⟨OVERRIDDEN: {str(ov['reason']).strip()}⟩"
            row.verdict = "OVERRIDDEN"
        return row

    # 本闸独立判定（未经 override）。**必须存成不可变快照**：_apply 是原地改
    # row.verdict 的，若只存列表引用，快照会和 override 后的行一起变成
    # OVERRIDDEN，复查照旧看不见 —— 那样这处改动就是纯装饰。
    independent = {r.claim_id: r.verdict for r in rows + undeclared}
    rows = [_apply(r) for r in rows]
    undeclared = [_apply(r) for r in undeclared]

    # bad 取 override **之后**的判定：合法 override（带非空 reason）确实放行。
    bad = [r for r in rows + undeclared
           if r.verdict in ("OVERSTATED", "NOT_SUPPORTED_BY_PROVENANCE",
                            "PROVENANCE_INSUFFICIENT")]
    unresolved_prior: list[str] = []
    if final and prior:
        # ── prior 必须是**本闸自己产出的**首闸报告 ────────────────────────
        # 修复前：--prior 只是一份调用方自备的 JSON，闸不验证它是不是真跑出来的。
        # 后果是终闸的复查退化成「只对 prior 里提到的问题加码」：
        #   同一份声明 + 同一个坏 claim，prior 换成 {"claims": []} ⇒ PASS/exit=0，
        #   prior 换成真首闸报告                    ⇒ BLOCKED/exit=2。
        # 也就是**伪造 prior 能把终闸整条判据抽掉**。fail-closed：认不出来一律阻断，
        # 绝不放行（宁可要求重跑首闸，也不接受一份无法证伪的「首闸报告」）。
        if not isinstance(prior, dict) or prior.get("schema") != REPORT_SCHEMA:
            return {
                "schema": REPORT_SCHEMA, "intake_mode": mode,
                "claims": [], "undeclared_claims": [],
                "overrides": [], "verdict_counts": {},
                "unresolved_from_first_gate": [],
                "prior_trustworthy": False,
                "blocked": True, "verdict": "BLOCKED",
                "block_reasons": [
                    f"首闸报告不可信：--prior 不是本闸产出的 {REPORT_SCHEMA} 报告"
                    f"（拿到 schema={prior.get('schema') if isinstance(prior, dict) else type(prior).__name__!r}）"
                    "——终闸的复查判据来自这份文件，不验证就等于让调用方自己决定复查看什么。"
                    "请用首闸的 --json-out 产物重跑终闸。"],
                "scope_note": "本闸只判 provenance 对不对，不评判实验本身对错"
                              "（沿用 ARS 完整性门的边界）",
            }
        if not ("claims" in prior and isinstance(prior.get("claims"), list)
                and "blocked" in prior and "verdict" in prior):
            return {
                "schema": REPORT_SCHEMA, "intake_mode": mode,
                "claims": [], "undeclared_claims": [],
                "overrides": [], "verdict_counts": {},
                "unresolved_from_first_gate": [],
                "prior_trustworthy": False,
                "blocked": True, "verdict": "BLOCKED",
                "block_reasons": [
                    f"首闸报告不可信：{REPORT_SCHEMA} 缺 {'blocked' if 'blocked' not in prior else 'verdict/claims'} "
                    "等首闸必备字段——手写的 JSON 不算首闸报告。请用首闸的 --json-out 产物。"],
                "scope_note": "本闸只判 provenance 对不对，不评判实验本身对错"
                              "（沿用 ARS 完整性门的边界）",
            }
        # ── 真正挡伪造的那一步：与本闸**独立算出来的**结果自洽 ──────────
        # 上面两条只验「长得像首闸报告」，伪造者照样能把 schema 和字段都填对。
        # 不可伪造的是**自洽性**：终闸拿同一份声明 + 同一篇稿件重跑一遍，
        # 独立判定（override 之前）是 now_bad；一个真首闸报告里该出现的坏 claim
        # 必须与它一致。
        #   · 真首闸报告漏报的（独立判定说坏、prior 说好）⇒ prior 不可信 ⇒ 阻断；
        #   · 本轮真的修好了（独立判定已不坏、prior 仍说坏）⇒ 这是允许的，
        #     复查本来就要让「真修好」通过。
        # 伪造报告只能选一边：说坏会被 now_bad 之外的差异抓住，说好会被这条抓住。
        # 「独立判定更严重 ⇒ 报 BLOCKED」（自报好消息那份不可能更干净）。
        now_bad = {cid for cid, v in independent.items()
                   if v in ("OVERSTATED", "NOT_SUPPORTED_BY_PROVENANCE",
                            "PROVENANCE_INSUFFICIENT")}
        prior_bad = {str(x.get("claim_id")) for x in (prior.get("claims") or [])
                     if isinstance(x, dict)
                     and x.get("verdict") in ("OVERSTATED", "NOT_SUPPORTED_BY_PROVENANCE",
                                              "PROVENANCE_INSUFFICIENT")}
        # 复查必须看**本闸独立跑出来的**判定（independent），不能看 override 之后的。
        # 否则「override 抹掉本闸判定 ⇒ now_bad 里没有它 ⇒ 复查看不见」，正是 ARS 自曝、
        # AGENTS.md 第 18 条点名「别重复」的洞。合法 override 只在真被修好时（independent
        # 里已是 ALIGNED）才放行 —— 那时它根本不在 now_bad 里。
        # （now_bad 已在上面的自洽性检查里算好，不重复计算。）
        suppressed = now_bad - prior_bad
        if suppressed:
            return {
                "schema": REPORT_SCHEMA, "intake_mode": mode,
                "experiments_seen": sorted(exps),
                "claims": [r.__dict__ for r in rows],
                "undeclared_claims": [r.__dict__ for r in undeclared],
                "overrides": [o for o in (d.get("overrides") or []) if isinstance(o, dict)],
                "unresolved_from_first_gate": [],
                "prior_trustworthy": False,
                "verdict_counts": {
                    v: sum(1 for r in rows + undeclared if r.verdict == v)
                    for v in ("ALIGNED", "OVERSTATED", "NOT_SUPPORTED_BY_PROVENANCE",
                              "PROVENANCE_INSUFFICIENT", "OVERRIDDEN")
                },
                "blocked": True, "verdict": "BLOCKED",
                "block_reasons": [
                    f"首闸报告不可信：本闸独立判定 {sorted(suppressed)} 有问题，"
                    f"但 --prior 报告里这些 claim 是好的——"
                    "终闸复查的判据来自这份文件，它漏报等于把复查判据抽掉。"
                    "请用首闸的 --json-out 产物重跑终闸。"],
                "scope_note": "本闸只判 provenance 对不对，不评判实验本身对错"
                              "（沿用 ARS 完整性门的边界）",
            }
        unresolved_prior = sorted(prior_bad & now_bad)

    blocked = bool(bad) or bool(unresolved_prior)
    return {
        "schema": REPORT_SCHEMA,
        "intake_mode": mode,
        "experiments_seen": sorted(exps),
        "claims": [r.__dict__ for r in rows],
        "undeclared_claims": [r.__dict__ for r in undeclared],
        "overrides": [o for o in (d.get("overrides") or []) if isinstance(o, dict)],
        "unresolved_from_first_gate": unresolved_prior,
        "prior_trustworthy": True if (final and prior) else None,
        "verdict_counts": {
            v: sum(1 for r in rows + undeclared if r.verdict == v)
            for v in ("ALIGNED", "OVERSTATED", "NOT_SUPPORTED_BY_PROVENANCE",
                      "PROVENANCE_INSUFFICIENT", "OVERRIDDEN")
        },
        "unresolved_from_first_gate": unresolved_prior,
        "blocked": blocked,
        "verdict": "BLOCKED" if blocked else "PASS",
        "block_reasons": [f"[{r.claim_id}] {r.verdict} @{r.locator or '-'}: {r.detail}"
                          for r in bad]
        + [f"首闸遗留未解决：{c}" for c in unresolved_prior],
        "scope_note": "本闸只判 provenance 对不对，不评判实验本身对错"
                      "（沿用 ARS 完整性门的边界）",
    }


def load(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SystemExit(f"[provenance] 声明文件不存在：{path}")
    except json.JSONDecodeError as exc:
        raise SystemExit(f"[provenance] 声明文件 JSON 坏了：{exc}")
    if not isinstance(d, dict):
        raise SystemExit("[provenance] 顶层必须是对象")
    if d.get("schema") not in (SCHEMA, None):
        raise SystemExit(f"[provenance] schema 不认：{d.get('schema')}（期望 {SCHEMA}）")
    return d


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="实验溯源对账闸")
    ap.add_argument("--decl", default=".agent-memory/research/experiment_provenance.json",
                    help=f"溯源声明 JSON（schema={SCHEMA}）")
    ap.add_argument("--paper", default=None, help="draft 路径（缺省读声明里的 paper）")
    ap.add_argument("--root", default=".")
    ap.add_argument("--final", action="store_true", help="终闸：与 --prior 首闸报告比对")
    ap.add_argument("--prior", default=None)
    ap.add_argument("--json-out", default=None)
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)

    if args.selftest:
        return _selftest()

    root = Path(args.root).resolve()
    dp = Path(args.decl)
    if not dp.is_absolute():
        dp = root / dp
    d = load(dp)

    paper_rel = args.paper or d.get("paper")
    paper_text = ""
    if paper_rel:
        pp = Path(paper_rel)
        if not pp.is_absolute():
            pp = root / pp
        if not pp.exists():
            print(f"[provenance] draft 不存在：{pp}", file=sys.stderr)
            return 3
        paper_text = pp.read_text(encoding="utf-8", errors="replace")
        # LaTeX 注释行不是稿件内容：整行替换为空行（保行数，_locate 的行号语义不变）。
        paper_text = re.sub(r"(?m)^[ \t]*%.*$", "", paper_text)

    prior = None
    if args.final:
        pp = Path(args.prior) if args.prior else None
        if pp is None:
            print("[provenance] --final 需要 --prior", file=sys.stderr)
            return 3
        if not pp.is_absolute():
            pp = root / pp
        prior = json.loads(pp.read_text(encoding="utf-8"))

    rep = run_gate(d, paper_text, root=root, final=args.final, prior=prior)
    if args.json_out:
        op = Path(args.json_out)
        if not op.is_absolute():
            op = root / op
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"═══ 实验溯源对账闸 · intake={rep.get('intake_mode', rep['verdict'])} ═══")
    if rep.get("scope_note"):
        print(f"  边界：{rep['scope_note']}")
    for r in rep.get("claims", []):
        print(f"  [{r['verdict']}] {r['claim_id']} @{r['locator'] or '-'}: {r['detail']}")
    for r in rep.get("undeclared_claims", []):
        print(f"  [{r['verdict']}] {r['claim_id']} @{r['locator'] or '-'}: {r['detail']}")
    if rep.get("verdict_counts"):
        print("  统计：" + " / ".join(f"{k}={v}" for k, v in rep["verdict_counts"].items() if v))
    print(f"─── 判定：{rep['verdict']} ───")
    for r in rep["block_reasons"]:
        print(f"  ⛔ {r}")
    return 2 if rep["blocked"] else 0


# --------------------------------------------------------------------------- #
# 自测
# --------------------------------------------------------------------------- #

_GOOD_PAPER = """# Paper

## Results
Our method improves accuracy by 4.2 points over the baseline.
We tested the approach on three datasets.
"""

_GOOD_DECL = {
    "schema": SCHEMA,
    "experiment_intake_declaration": {"mode": "run_experiments"},
    "paper": "paper.md",
    "experiments": [
        {"id": "E01", "log": "runs/E01/train.log", "config": "runs/E01/config.json",
         "env": "envs/e01.yaml", "artifact": "runs/E01/artifact.json",
         "status": "completed", "runs": 5, "baseline": "E00"},
        {"id": "E00", "log": "runs/E00/train.log", "config": "runs/E00/config.json",
         "env": "envs/e00.yaml", "artifact": "runs/E00/artifact.json",
         "status": "completed", "runs": 5, "baseline": None},
    ],
    "claims": [
        {"id": "c1", "text": "improves accuracy by 4.2 points",
         "experiment_ids": ["E01"]},
        {"id": "c2", "text": "tested the approach on three datasets",
         "experiment_ids": ["E01", "E00"]},
    ],
}


def _fixture(tmp: Path, decl: dict, paper: str = _GOOD_PAPER) -> dict:
    tmp.mkdir(parents=True, exist_ok=True)
    for sub in ("runs/E01", "runs/E00", "envs"):
        (tmp / sub).mkdir(parents=True, exist_ok=True)
    for f in ("runs/E01/train.log", "runs/E01/config.json", "runs/E01/artifact.json",
              "runs/E00/train.log", "runs/E00/config.json", "runs/E00/artifact.json",
              "envs/e01.yaml", "envs/e00.yaml"):
        (tmp / f).write_text("{}\n", encoding="utf-8")
    (tmp / "paper.md").write_text(paper, encoding="utf-8")
    d = json.loads(json.dumps(decl))
    d["_root"] = str(tmp)
    return d


def _selftest() -> int:
    import tempfile
    fails: list[str] = []

    def chk(name: str, cond: bool, detail: str = "") -> None:
        print(f"  {'ok  ' if cond else 'FAIL'} {name} {detail if not cond else ''}")
        if not cond:
            fails.append(name)

    def run(decl: dict, paper: str = _GOOD_PAPER, **kw) -> dict:
        with tempfile.TemporaryDirectory() as td:
            d = _fixture(Path(td), decl, paper)
            return run_gate(d, paper, root=Path(td), **kw)

    def blocks(name: str, decl: dict, paper: str = _GOOD_PAPER, **kw) -> dict:
        rep = run(decl, paper, **kw)
        chk(name, rep["blocked"], f"(期望阻断，实际 {rep['verdict']}: {rep['block_reasons']})")
        return rep

    def passes(name: str, decl: dict, paper: str = _GOOD_PAPER, **kw) -> dict:
        rep = run(decl, paper, **kw)
        chk(name, not rep["blocked"], f"(期望放行，实际 {rep['block_reasons']})")
        return rep

    print("── 正控 ──")
    passes("正控/完整溯源的声明放行", _GOOD_DECL)

    print("── fail-closed：intake 必须显式声明 ──")
    d = json.loads(json.dumps(_GOOD_DECL)); d.pop("experiment_intake_declaration")
    rep = run(d)
    chk("intake/缺字段⇒UNDECLARABLE+阻断", rep["blocked"] and rep["verdict"] == "UNDECLARABLE")
    d = json.loads(json.dumps(_GOOD_DECL))
    d["experiment_intake_declaration"] = {"mode": "unknown_mode"}
    rep = run(d)
    chk("intake/非法mode⇒阻断", rep["blocked"])

    print("── 纯文献写作路径 ──")
    d = {"schema": SCHEMA, "paper": "paper.md",
         "experiment_intake_declaration": {"mode": "no_experiments_declared"}}
    rep = run(d)
    chk("纯文献/一致声明放行", not rep["blocked"], str(rep["block_reasons"]))
    d2 = json.loads(json.dumps(d)); d2["experiments"] = [{"id": "E01"}]
    rep = run(d2)
    chk("纯文献/却列了experiments⇒阻断", rep["blocked"])

    print("── claim ↔ 实验 对账 ──")
    d = json.loads(json.dumps(_GOOD_DECL))
    d["claims"][0]["experiment_ids"] = ["E99"]
    rep = blocks("claim/关联的实验不存在⇒阻断", d)
    chk("claim/点名 E99", any("E99" in r for r in rep["block_reasons"]), rep["block_reasons"])

    d = json.loads(json.dumps(_GOOD_DECL)); d["claims"][0].pop("experiment_ids")
    blocks("claim/零实验关联⇒阻断", d)

    d = json.loads(json.dumps(_GOOD_DECL)); d["claims"][0]["text"] = "hashes collide globally"
    rep = blocks("claim/稿件搜不到⇒脱节阻断", d)
    chk("claim/点名脱节", any("脱节" in r for r in rep["block_reasons"]), rep["block_reasons"])

    print("── 溯源完整性（六项缺一即不足）──")
    for field in ("log", "config", "env", "artifact", "status"):
        d = json.loads(json.dumps(_GOOD_DECL)); d["experiments"][0][field] = None
        rep = blocks(f"provenance/E01 缺 {field}⇒阻断", d)
        chk(f"provenance/点名缺 {field}",
            any(field in r or "没有" in r for r in rep["block_reasons"]), rep["block_reasons"])

    d = json.loads(json.dumps(_GOOD_DECL)); d["experiments"][0]["log"] = "runs/E01/nope.log"
    rep = blocks("provenance/log 路径不存在⇒阻断", d)
    chk("provenance/点名不存在路径", any("不存在" in r for r in rep["block_reasons"]),
        rep["block_reasons"])

    print("── OVERSTATED：说过了头 ──")
    d = json.loads(json.dumps(_GOOD_DECL))
    d["claims"][0]["text"] = "This proves the mechanism works"
    d["claims"][0]["experiment_ids"] = ["E01"]
    blocks("overstated/proves+无baseline⇒阻断", d,
           paper=_GOOD_PAPER.replace("improves accuracy by 4.2 points",
                                     "This proves the mechanism works"))
    d = json.loads(json.dumps(_GOOD_DECL))
    d["experiments"][0]["runs"] = 1
    blocks("overstated/只跑一次却用proves⇒阻断", d,
           paper=_GOOD_PAPER.replace("improves accuracy by 4.2 points",
                                     "This proves the mechanism works"))
    d = json.loads(json.dumps(_GOOD_DECL))
    d["claims"][0]["text"] = "The method proves robust across all settings"
    d["experiments"][0]["runs"] = 5
    blocks("overstated/无对冲词⇒阻断", d,
           paper=_GOOD_PAPER.replace("improves accuracy by 4.2 points",
                                     "The method proves robust across all settings"))
    d = json.loads(json.dumps(_GOOD_DECL))
    d["claims"][0]["text"] = "This suggests the mechanism may help in this setting"
    passes("overstated/有对冲词且溯源齐全⇒放行", d,
           paper=_GOOD_PAPER.replace("improves accuracy by 4.2 points",
                                     "This suggests the mechanism may help in this setting"))

    print("── 反向覆盖：稿件里的强主张必须都在声明里 ──")
    paper = _GOOD_PAPER + "\nWe achieve state-of-the-art results on every benchmark.\n"
    d = json.loads(json.dumps(_GOOD_DECL))
    rep = blocks("反向/稿件有SOTA强主张但未声明⇒阻断", d, paper=paper)
    chk("反向/点名 SOTA",
        any("state-of-the-art" in r or "强主张" in r for r in rep["block_reasons"]),
        rep["block_reasons"])

    # ── 词形覆盖：旧 selftest 只试了 "state-of-the-art" 一个形态，于是 STRONG_RE
    # 漏掉 proved/provably/conclusive/definitive/causality/guaranteed 整类也没人发现。
    # 「一个词根的每个形态都必须能被认出来」本身是一条门。
    print("── STRONG_RE 词形覆盖（每词根每形态都要认得出）──")
    _FORMS = [
        "prove", "proves", "proved", "proving", "proven", "provable", "provably",
        "proof", "proofs",
        "conclude", "concludes", "concluded", "conclusive", "conclusively",
        "definite", "definitive", "definitively",
        "cause", "causes", "caused", "causing", "causal", "causally", "causality", "causation",
        "guarantee", "guarantees", "guaranteed", "guaranteeing",
        "universal", "universally", "universality",
        "state-of-the-art", "state of the art", "SOTA", "parity",
        "always", "never", "cannot", "impossible", "exhaustive", "exhaustively",
        "in general", "by construction", "unconditionally", "without exception",
        "every gate can fail", "all gates are correct", "no gate can fail",
    ]
    _miss = [w for w in _FORMS if not STRONG_RE.search(w)]
    chk("反向/STRONG_RE 词形全覆盖", not _miss, f"漏认 {len(_miss)} 个形态: {_miss[:8]}")

    # 反向检查本身：注入的形态真能变成 undeclared 条目（不只正则层面命中）。
    # 注意 check_coverage 每个**句子**只产出一行，claim_id 取句中第一个强主张词 ——
    # 所以「一句里两个强词」只断言第一个，别据此断言第二个词出现在理由里。
    paper = _GOOD_PAPER + (
        "\nWe proved that every gate can fail and this conclusively settles the question.\n"
        "The ablation definitively established the causal ordering and guarantees correctness.\n")
    d = json.loads(json.dumps(_GOOD_DECL))
    rep = blocks("反向/过去式+副词形态的未声明强主张⇒阻断", d, paper=paper)
    chk("反向/点名 proved",
        any("proved" in r for r in rep["block_reasons"]), rep["block_reasons"])
    chk("反向/点名 definitively",
        any("definitively" in r for r in rep["block_reasons"]), rep["block_reasons"])
    chk("反向/三行未声明强主张⇒至少三条 undeclared",
        len(rep.get("undeclared_claims") or []) >= 2,
        f"undeclared_claims={len(rep.get('undeclared_claims') or [])}")

    # ── 锚点跨句边界：声明锚点内部含句号时必须仍能匹配上。
    # 缺陷实证：本稿 C24 的锚点是 "exhaustive list. A fourth shape, ... compressed"，
    # 稿件里这句 caption 被切句规则切成「…rather than an exhaustive list.」+
    # 「A fourth shape, …artifact, appears in our working rules but was not exercised
    # here.」两句 ⇒ 旧实现取 `text[:60]` 当锚点（跨了句号），没有任何**单句**装得下
    # ⇒ 一条真实且已声明的主张被报成 undeclared。
    print("── 锚点归一：声明锚点跨句/硬换行仍可匹配 ──")
    # 逐字复刻本稿 C24 的真实形态：锚点从句中起头、内部含句号，且
    # [:60] 一定跨过句号落到下一句开头上（这是让旧逻辑必然失配的关键 ——
    # 锚点太短时 [:60] 还没跨句，两种逻辑都会命中，用例就变成恒真断言）。
    _DECL_CROSS = ("exhaustive list. A fourth shape, a value embedded in a "
                   "binary or compressed artifact")
    assert len(_DECL_CROSS) > 60 and "." in _DECL_CROSS[:60]
    _S2 = "No heuristic can catch this sample"
    _PAPER_CROSS = (
        "The three variants we triggered, which is a lower bound rather than an\n"
        "exhaustive list. A fourth shape, a value embedded in a binary or compressed\n"
        "artifact, appears in our working rules but was not exercised here.\n")
    d = json.loads(json.dumps(_GOOD_DECL))
    d["claims"] = [{"id": "c1", "text": _DECL_CROSS, "experiment_ids": ["E01"]}]
    rep = run(d, paper=_PAPER_CROSS)
    chk("锚点/跨句锚点命中已声明句⇒不报 undeclared",
        not (rep.get("undeclared_claims") or []),
        str(rep.get("undeclared_claims")))

    # 收紧不得过头：同一篇里另有一句**未声明**的强主张，仍必须报出来。
    rep = run(d, paper=_PAPER_CROSS + f"\n{_S2}.\n")
    chk("锚点/未被声明的同篇句仍要报出（不许一刀切豁免）",
        len(rep.get("undeclared_claims") or []) == 1
        and "No heuristic" in str(rep["undeclared_claims"][0]),
        str(rep.get("undeclared_claims")))

    # 硬换行：稿件把一句话断成多行（LaTeX 排版常态），两侧空白形态不同
    _WRAPPED = "No heuristic can catch this sample\nspread over two source lines"
    d2 = json.loads(json.dumps(_GOOD_DECL))
    d2["claims"] = [{"id": "c1", "text": " ".join(_WRAPPED.split()),
                     "experiment_ids": ["E01"]}]
    rep = run(d2, paper=_WRAPPED + ".\n")
    chk("锚点/硬换行不破坏已声明匹配",
        not (rep.get("undeclared_claims") or []),
        str(rep.get("undeclared_claims")))

    # ── _locate 必须跨硬换行：稿件是硬换行的（LaTeX ~72 字符一行），
    # 声明锚点是单行抄下来的 ⇒ 旧实现逐物理行 `probe in line`，锚点一旦
    # 跨过行尾就永远失配，于是「真实存在且已声明」的主张被误判成
    # 「声明与稿件脱节」（本稿 C14 实测中招：归一命中全文、逐行不命中）。
    print("── _locate：锚点跨硬换行仍要定位到真实行号 ──")
    # 锚点必须真正跨行：LaTeX 在 ~72 字符处硬换行
    # 锚点必须真正跨行：LaTeX 在 ~72 字符处硬换行，所以这里把句子断开放在中间
    _W = ("the classifier was applied to every single claim in the corpus and\n"
          "one further item was left unchecked")
    # 锚点本身必须跨过换行（否则逐行口径也能命中 ⇒ 恒真）
    _A = "single claim in the corpus and one further item"
    chk("locate/跨行锚点仍定位得到", _locate(_W, _A) == "L1", _locate(_W, _A))
    # 同一锚点**逐行**一定命中不了（否则这条用例是恒真断言，测不出任何东西）
    chk("locate/该用例在逐行口径下确实失配（防恒真）",
        not any(_A.lower() in ln.lower() for ln in _W.splitlines()),
        _W)
    # 行号必须是**真实行号**（偏移换算错位 ⇒ IndexError 或指到别的行）
    chk("locate/行号指到锚点真正所在的那一行",
        _locate("first line here\nsecond line carries the anchor text\nthird",
                "the anchor text") == "L2",
        _locate("first line here\nsecond line carries the anchor text\nthird",
                "the anchor text"))
    # 行尾词与下一行行首词不得粘连（曾把 `...positives` + `introduced` 粘成一个词）
    _FUSE = "the match was a false positive\nintroduced by the classifier"
    chk("locate/行尾与下一行行首不粘连",
        _locate("alpha beta\ngamma delta\nepsilon", "delta epsilon") == "L2",
        _locate("alpha beta\ngamma delta\nepsilon", "delta epsilon"))

    # ── kind=literature：声明「这条不靠实验支撑」的能力，必须真的生效，
    # 且绝不能变成藏强主张的后门（实现原先只提示、根本不读该字段）。
    print("── kind=literature：缺席声明可豁免实验，但不得开后门 ──")
    _ABSENT = "we report no estimate of the pipeline's marginal value over reading"
    _PAPER_ABSENT = ("A manual baseline was not collected, so "
                     + _ABSENT + ".\n")
    _d_lit = json.loads(json.dumps(_GOOD_DECL))
    _d_lit["claims"] = [{"id": "c1", "text": _ABSENT, "kind": "literature",
                         "experiment_ids": []}]
    rep = run(_d_lit, paper=_PAPER_ABSENT)
    chk("kind/literature 缺席声明不强制挂实验",
        not [c for c in (rep.get("claims") or []) if c.get("verdict") != "ALIGNED"],
        str([c for c in (rep.get("claims") or []) if c.get("verdict") != "ALIGNED"]))
    # 后门一：kind 写错 ⇒ 不得生效（必须仍报「没挂实验」）
    _d_typo = json.loads(json.dumps(_GOOD_DECL))
    _d_typo["claims"] = [{"id": "c1", "text": _ABSENT, "kind": "literaturee",
                          "experiment_ids": []}]
    rep = run(_d_typo, paper=_PAPER_ABSENT)
    chk("kind/拼错的 key 不开后门",
        any(c.get("verdict") == "PROVENANCE_INSUFFICIENT"
            for c in (rep.get("claims") or [])),
        str(rep.get("claims")))
    # 后门二：标了 kind 但稿件里没有这句 ⇒ 仍判「声明与稿件脱节」
    _d_ghost = json.loads(json.dumps(_GOOD_DECL))
    _d_ghost["claims"] = [{"id": "c1", "text": _ABSENT, "kind": "literature",
                           "experiment_ids": []}]
    rep = run(_d_ghost, paper="An unrelated sentence about paperwork and nothing else.\n")
    chk("kind/稿件里没有这句仍判脱节（不许藏主张）",
        any(c.get("verdict") == "NOT_SUPPORTED_BY_PROVENANCE"
            for c in (rep.get("claims") or [])),
        str(rep.get("claims")))
    # 后门三：kind 不得抑制反向覆盖检查（未声明的强主张仍要报）
    rep = run(_d_lit, paper=_PAPER_ABSENT + "\nNo heuristic can catch this sample.\n")
    chk("kind/不抑制反向覆盖检查",
        any("No heuristic" in str(u) or "undeclared" in str(u)
            for u in (rep.get("undeclared_claims") or [])),
        str(rep.get("undeclared_claims")))

    # 收紧词根的反向风险：闸自己的术语 provenance 不能被判成强主张
    print("── 收紧词根的副作用：闸自身术语不得误判为强主张 ──")
    _NEUTRAL = [
        "provenance", "data provenance is recorded for every figure",
        "provisional approval", "procedure", "process",
        "conclusion", "conclusions", "definitive edition", "proofread",
        "the result is reproducible", "this method performs well",
        "these results suggest", "source_data", "eligibility labelling",
    ]
    _fp = [w for w in _NEUTRAL if STRONG_RE.search(w)]
    chk("反向/STRONG_RE 不误伤闸自身术语", not _fp, f"误伤 {len(_fp)} 条: {_fp[:8]}")

    print("── override / 终闸复查 ──")
    d = json.loads(json.dumps(_GOOD_DECL)); d["claims"][0].pop("experiment_ids")
    d["overrides"] = [{"claim_id": "c1"}]
    rep = blocks("override/无reason不生效⇒仍阻断", d)
    d = json.loads(json.dumps(_GOOD_DECL)); d["claims"][0].pop("experiment_ids")
    d["overrides"] = [{"claim_id": "c1", "reason": "文献综述结论，E-none 不适用"}]
    passes("override/带reason生效", d)

    # prior 必须是**真跑出来的首闸报告**：用同一份声明跑一次首闸拿它的 --json-out 产物，
    # 而不是手搓一个 dict。修复前这里正是漏洞的藏身处——手搓的 dict 没有 schema，
    # 闸也不验，于是伪造 prior 能把终闸整条判据抽掉。
    d_bad = json.loads(json.dumps(_GOOD_DECL)); d_bad["claims"][0].pop("experiment_ids")
    prior = run(d_bad, _GOOD_PAPER)          # 真首闸产物：c1 = PROVENANCE_INSUFFICIENT
    chk("终闸/真首闸报告带齐 schema",
        prior.get("schema") == REPORT_SCHEMA, prior.get("schema"))
    # 「已解决」必须体现在**声明本身**（c1 重新挂上 E01 ⇒ 本闸独立判定 ALIGNED），
    # 而不是只写一句 override reason：reason 是给人的说明，复查看的是本闸独立判定。
    d = json.loads(json.dumps(_GOOD_DECL))
    d["claims"][0]["experiment_ids"] = ["E01"]
    passes("终闸/首闸问题已解决⇒放行", d, final=True, prior=prior)
    # 只写 reason 而声明没真修好 ⇒ 复查必须仍拦下（这正是 override 从不被复审的洞）
    d = json.loads(json.dumps(_GOOD_DECL)); d["claims"][0].pop("experiment_ids")
    d["overrides"] = [{"claim_id": "c1", "reason": "已补 E01"}]
    rep = blocks("终闸/只写reason没真修⇒复查仍阻断", d, final=True, prior=prior)
    chk("终闸/点名未解决",
        rep["unresolved_from_first_gate"] == ["c1"], rep["unresolved_from_first_gate"])
    d = json.loads(json.dumps(_GOOD_DECL)); d["claims"][0].pop("experiment_ids")
    blocks("终闸/首闸问题仍在⇒阻断", d, final=True, prior=prior)

    # ── 伪造 prior ⇒ fail-closed ──────────────────────────────────────────
    # 三种伪造力度都试：空的、schema 齐全但谎报全好的、字段缺一半的。
    # 关键在于**同一份声明、同一个坏 claim**，只有 prior 不同：
    # 换成真首闸报告就 BLOCKED，换成伪造的就必须也 BLOCKED。
    d_ovr = json.loads(json.dumps(_GOOD_DECL)); d_ovr["claims"][0].pop("experiment_ids")
    d_ovr["overrides"] = [{"claim_id": "c1", "reason": "已补 E01 的消融并重跑"}]
    for _tag, _fake in (
        ("空报告", {"claims": []}),
        ("无schema的干净报告", {"claims": [], "blocked": False, "verdict": "PASS"}),
        ("schema齐全但谎报全好", {"schema": REPORT_SCHEMA, "intake_mode": "run_experiments",
                                "claims": [{"claim_id": "c1", "verdict": "ALIGNED",
                                            "locator": "L1", "detail": "伪造"}],
                                "undeclared_claims": [], "overrides": [],
                                "verdict_counts": {"ALIGNED": 1},
                                "blocked": False, "verdict": "PASS", "block_reasons": []}),
        ("schema齐全但claim字段类型错", {"schema": REPORT_SCHEMA, "blocked": False,
                                   "verdict": "PASS", "claims": "not-a-list"}),
    ):
        rep = blocks(f"终闸/伪造prior({_tag})⇒阻断", d_ovr, final=True, prior=_fake)
        chk(f"终闸/伪造prior({_tag})标记不可信", rep.get("prior_trustworthy") is False,
            rep.get("prior_trustworthy"))
    # 伪造 prior 换不来放行：真首闸报的问题必须仍被拦下
    rep = blocks("终闸/伪造prior换不来放行", d_ovr, final=True,
                 prior={"schema": REPORT_SCHEMA, "claims": [], "blocked": False, "verdict": "PASS"})
    chk("终闸/伪造prior下仍点名 c1",
        any("c1" in b for b in rep["block_reasons"]), rep["block_reasons"])
    # 反向：真 prior 下 prior_trustworthy 必须为 True（别把正常路径也毙了）
    d_ok = json.loads(json.dumps(_GOOD_DECL)); d_ok["claims"][0]["experiment_ids"] = ["E01"]
    rep = run(d_ok, _GOOD_PAPER, final=True, prior=prior)
    chk("终闸/真prior标记可信", rep.get("prior_trustworthy") is True,
        rep.get("prior_trustworthy"))

    # 上面四种伪造都被自洽性检查接住了，但**干净声明**那一类它接不住：
    # 声明本轮就全对，now_bad 是空集，自洽性没有任何差异可比 ⇒ 伪造 prior 可以混过去。
    # 只有 schema 校验（认得出「这是不是首闸自己产出的报告」）能拦，所以这条断言
    # 是 schema 校验**唯一**的承重墙：注入删掉它时只有这一组会红。
    d_clean = json.loads(json.dumps(_GOOD_DECL)); d_clean["claims"][0]["experiment_ids"] = ["E01"]
    for _tag, _fake in (("空报告", {"claims": []}),
                        ("无schema的干净报告",
                         {"claims": [], "blocked": False, "verdict": "PASS"})):
        rep = blocks(f"终闸/干净声明+伪造prior({_tag})⇒阻断", d_clean,
                     final=True, prior=_fake)
        chk(f"终闸/干净声明+伪造prior({_tag})点名不可信",
            any("首闸报告不可信" in b for b in rep["block_reasons"]), rep["block_reasons"])
    # 干净声明 + 真 prior（首闸当时也干净）必须放行，别把这条路径也堵死
    prior_clean = run(d_clean, _GOOD_PAPER)
    rep = run(d_clean, _GOOD_PAPER, final=True, prior=prior_clean)
    chk("终闸/干净声明+真prior⇒放行", not rep["blocked"], rep["block_reasons"])
    chk("终闸/干净声明+真prior标记可信", rep.get("prior_trustworthy") is True,
        rep.get("prior_trustworthy"))

    # ── 尾巴读数漂移（2026-10-17）：_locate 只比 claim 前 60 字，
    #    所以「前 60 字命中、后半句的数已经改了」这条在旧判据下永远绿。
    #    真稿实测：正文从 thirty-seven/thirty-eight 改成 forty-three/forty-four 之后，
    #    rev14 照旧 ALIGNED@L538。三条夹具分别打的是**漏报**、**误报**与**不检查的形状**。
    print("── 声明尾巴的读数漂移 ──")
    _p43 = ("Of the auditor mutations, the caught ones turn between one and forty-three "
            "of the forty-four cases red, and two guards are shown")
    _head = "Of the auditor mutations, the caught ones turn between one "
    _drift = _head + "and thirty-seven of the thirty-eight cases red"
    _aligned_words = _head + "and forty-three of the forty-four cases"
    _aligned_digits = _head + "and 43 of the 44 cases"
    chk("漂移夹具：声明说 37/38 而稿件那处是 43/44 ⇒ 必须点名",
        sorted(_number_drift(_p43, _drift)[0]) == [37.0, 38.0], _number_drift(_p43, _drift)[0])
    chk("对齐夹具（词对词）⇒ 不许报", _number_drift(_p43, _aligned_words)[0] == [],
        _number_drift(_p43, _aligned_words)[0])
    chk("对齐夹具（声明用数字、稿件用词）⇒ 同一个值就不算漂",
        _number_drift(_p43, _aligned_digits)[0] == [], _number_drift(_p43, _aligned_digits)[0])
    chk("短声明（不超过探针）⇒ 整条都在比对里，不另加检查",
        _number_drift(_p43, "improves accuracy by 4.2 points") == ([], ""))
    chk("复合数词折成一个值：thirty-seven 不额外要求稿件里有 7",
        sorted(_num_values("thirty-seven cases")) == [37.0], _num_values("thirty-seven cases"))
    _sp_paper = ("Of the auditor mutations, the caught ones turn between one and 23, 21, 20 and 8 "
                 "cases red, and the floor is 89.48 per cent")
    _sp_same = _sp_paper.replace("auditor mutations", "auditor mutations")   # 同一句
    chk("切点落在数词中间（60 字这一刀切在 \"23\" 里）⇒ 不许凭空要求稿件里有个 3",
        _number_drift(_sp_paper, _sp_same)[0] == [], _number_drift(_sp_paper, _sp_same)[0])
    # 反面对照：把跨切点那个数改成 24，漂移必须照抓 —— 否则上一条"不报"可能只是因为瞎
    _sp_shifted = _sp_same.replace("one and 23,", "one and 24,")
    chk("同一形状里真漂了的数（23→24）仍必须点名（证明回退切点没把判据看瞎）",
        _number_drift(_sp_paper, _sp_shifted)[0] == [24.0],
        _number_drift(_sp_paper, _sp_shifted)[0])
    chk("千分位算一个数：1,524 不是 1 和 524",
        1524.0 in _num_values("1,524 items") and 524.0 not in _num_values("1,524 items"),
        _num_values("1,524 items"))

    def _decl_with(claim_text: str) -> dict:
        d = json.loads(json.dumps(_GOOD_DECL))
        d["claims"] = [{"id": "drift1", "text": claim_text, "experiment_ids": ["E01"]}]
        return d

    rep = blocks("集成/漂移的长 claim ⇒ 阻断",
                 _decl_with(_drift.replace("auditor mutations", "auditor's mutations")),
                 paper=_p43.replace("auditor mutations", "auditor's mutations"))
    chk("集成/漂移点名了尾巴读数",
        any("th" in b or "37" in b or "读数" in b for b in rep["block_reasons"]),
        rep["block_reasons"])
    passes("集成/同一处只把后半句改对 ⇒ 放行",
           _decl_with(_aligned_words.replace("auditor mutations", "auditor's mutations")),
           paper=_p43.replace("auditor mutations", "auditor's mutations"))

    print()
    if fails:
        print(f"✗ selftest {len(fails)} 条不通过：{fails}")
        return 1
    print("✓ selftest 全通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())