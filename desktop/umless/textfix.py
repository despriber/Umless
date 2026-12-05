"""识别结果与输出文本后处理：
1. fix_case：修正 SenseVoice 输出的全大写英文（spec/asr.md）。
2. apply_glossary：术语表纠错（大小写/分隔符/驼峰、英文近音拼写、中英混杂谐音、中文同音/近音词）。
3. convert_chinese_numerals：将口语数量、序号、小数、百分比与连续报数转为阿拉伯数字，保留成语与固定词。
4. convert_chinese_script：简繁中文确定性转换（基于 OpenCC s2tw / t2s 词表与单字表，幂等）。
5. format_output：统一串联术语纠错、数字转换与简繁转换（润色结果与无 LLM 兜底共用）。
"""

from __future__ import annotations

import functools
import itertools
import json
import re

from .config import PACKAGE_DIR

# 常见英文短词（≤3 个字母、小写）：全大写时按单词处理改成小写；不在表里的短词视为缩写保留大写
COMMON_WORDS = [
    "a", "ago", "ah", "all", "am", "an", "and", "any", "are", "as", "ask", "at",
    "bad", "be", "big", "but", "buy", "by", "can", "day", "did", "do", "few", "for",
    "get", "go", "got", "had", "has", "he", "her", "hey", "hi", "him", "his", "how",
    "if", "in", "is", "it", "its", "let", "lot", "man", "may", "me", "my", "new",
    "no", "nor", "not", "now", "of", "off", "oh", "old", "on", "one", "or", "our",
    "out", "own", "put", "run", "say", "see", "set", "she", "so", "the", "to", "too",
    "try", "two", "up", "us", "use", "was", "way", "we", "who", "why", "yes", "yet", "you",
]
_COMMON = frozenset(COMMON_WORDS)
SHORT_MAX = 3  # 不超过这个长度的全大写词才可能是缩写
CJK_MIN = 0x2E80  # 码点 ≥ 此值视为中文语境（汉字、全角标点、假名、谚文、emoji 等）

_WS = " \t\n\r\f\v"  # 只认 ASCII 空白
_WS_RUN = r"[ \t\n\r\f\v]+"
_SENTENCE_END = ".!?。！？"
_TOKEN = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)*")


# ================================================================ 基础字符工具与词库加载


def _is_ascii_letter(ch: str) -> bool:
    return ("A" <= ch <= "Z") or ("a" <= ch <= "z")


def _is_ascii_alnum(ch: str) -> bool:
    return _is_ascii_letter(ch) or "0" <= ch <= "9"


def _is_cjk(ch: str) -> bool:
    cp = ord(ch)
    return 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF or 0x20000 <= cp <= 0x2FA1F


@functools.lru_cache(maxsize=1)
def _zh_tables() -> dict:
    raw = json.loads((PACKAGE_DIR / "zh_data.json").read_text(encoding="utf-8"))
    s2t_c = dict(zip(raw["s2t_chars"][0], raw["s2t_chars"][1], strict=True))
    t2s_c = dict(zip(raw["t2s_chars"][0], raw["t2s_chars"][1], strict=True))

    def build_pmap(cmap: dict[str, str], diff: dict[str, str], guard: str) -> tuple[dict[str, str], int]:
        pmap = dict(diff)
        for g in guard.split(" "):
            if g:
                pmap[g] = "".join(cmap.get(c, c) for c in g)
        mlen = max((len(k) for k in pmap), default=1)
        return pmap, mlen

    s2t_p, s2t_max = build_pmap(s2t_c, raw["s2t_diff"], raw["s2t_guard"])
    t2s_p, t2s_max = build_pmap(t2s_c, raw["t2s_diff"], raw["t2s_guard"])

    char_pys: dict[str, tuple[str, ...]] = {}
    tmp_pys: dict[str, list[str]] = {}
    for syl, chars in raw["pinyin"].items():
        for ch in chars:
            tmp_pys.setdefault(ch, []).append(syl)
    for ch, syls in tmp_pys.items():
        char_pys[ch] = tuple(syls)

    return {
        "s2t_c": s2t_c,
        "s2t_p": s2t_p,
        "s2t_max": s2t_max,
        "t2s_c": t2s_c,
        "t2s_p": t2s_p,
        "t2s_max": t2s_max,
        "pys": char_pys,
    }


def to_simplified_char(ch: str) -> str:
    """单字繁转简（一对一码点映射，供指标规范化与术语比对使用）。"""
    if ord(ch) < 0x3400:
        return ch
    return _zh_tables()["t2s_c"].get(ch, ch)


def _to_simplified_chars(text: str) -> str:
    t2s_c = _zh_tables()["t2s_c"]
    return "".join(t2s_c.get(c, c) for c in text)


def _fmm_convert(text: str, cmap: dict[str, str], pmap: dict[str, str], mlen: int) -> str:
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ord(ch) < 0x3400:
            out.append(ch)
            i += 1
            continue
        for length in range(min(mlen, n - i), 1, -1):
            sub = text[i : i + length]
            if sub in pmap:
                out.append(pmap[sub])
                i += length
                break
        else:
            out.append(cmap.get(ch, ch))
            i += 1
    return "".join(out)


def convert_chinese_script(text: str, script: str = "auto") -> str:
    """简繁中文确定性转换：script 为 'auto' / 'simplified' / 'traditional'。"""
    if not text or script not in ("simplified", "traditional"):
        return text
    tb = _zh_tables()
    if script == "traditional":
        return _fmm_convert(text, tb["s2t_c"], tb["s2t_p"], tb["s2t_max"])
    return _fmm_convert(text, tb["t2s_c"], tb["t2s_p"], tb["t2s_max"])


# ================================================================ 1. SenseVoice 大小写修正（spec/asr.md）


def _glued(ch: str) -> bool:
    """紧贴单词的字符是数字、下划线或拉丁扩展字母：说明是型号 / 标识符 / 外文单词的一部分，不改大小写。"""
    return "0" <= ch <= "9" or ch == "_" or 0x80 <= ord(ch) <= 0x2FF


def _term_pattern(term: str) -> re.Pattern:
    # 多词术语：词与词之间可以是任意多个 ASCII 空白；只做 ASCII 大小写不敏感
    return re.compile(_WS_RUN.join(map(re.escape, re.split(_WS_RUN, term))), re.ASCII | re.IGNORECASE)


def _apply_glossary_case(text: str, glossary: list[str]) -> tuple[str, list[tuple[int, int]]]:
    """按 spec/asr.md 恢复大小写，返回新文本和被替换的区间（左闭右开）。"""
    terms = [g.strip(_WS) for g in glossary]
    terms = [g for g in terms if any(_is_ascii_letter(c) for c in g)]
    terms.sort(key=len, reverse=True)  # 长词优先；同长度保持原顺序
    spans: list[tuple[int, int]] = []
    for term in terms:
        pat = _term_pattern(term)
        pos = 0
        while (m := pat.search(text, pos)) is not None:
            s, e = m.span()
            ok = (s == 0 or not _is_ascii_alnum(text[s - 1])) and (e == len(text) or not _is_ascii_alnum(text[e]))
            if not ok or any(s < pe and ps < e for ps, pe in spans):
                pos = s + 1
                continue
            delta = len(term) - (e - s)
            text = text[:s] + term + text[e:]
            spans = [(ps + delta, pe + delta) if ps >= e else (ps, pe) for ps, pe in spans]
            spans.append((s, s + len(term)))
            pos = s + len(term)
    return text, spans


def _neighbor(text: str, i: int, step: int) -> str:
    """从下标 i 起按 step 方向跳过空白后的第一个字符；到头返回空串。"""
    while 0 <= i < len(text) and text[i] in _WS:
        i += step
    return text[i] if 0 <= i < len(text) else ""


def _in_cjk(text: str, s: int, e: int) -> bool:
    """单词孤立地夹在中文里（如"A 股""IT 部门"）：两侧都不是英文单词，且至少一侧是中文语境字符。"""
    left, right = _neighbor(text, s - 1, -1), _neighbor(text, e, 1)
    if (left and _is_ascii_letter(left)) or (right and _is_ascii_letter(right)):
        return False
    return any(c and ord(c) >= CJK_MIN for c in (left, right))


def _sentence_start(text: str, s: int) -> bool:
    prev = _neighbor(text, s - 1, -1)
    return prev == "" or prev in _SENTENCE_END


def _fix_word(text: str, s: int, e: int) -> str:
    w = text[s:e]
    if any("a" <= c <= "z" for c in w):
        return w  # 已有小写字母：模型或用户给出的大小写，不动
    if (s > 0 and _glued(text[s - 1])) or (e < len(text) and _glued(text[e])):
        return w
    if w == "I" or (w[0] == "I" and w[1] in "'’"):
        return "I" + w[1:].lower()  # I、I'm、I'll …
    plain = "'" not in w and "’" not in w
    if plain and len(w) <= SHORT_MAX and (w.lower() not in _COMMON or _in_cjk(text, s, e)):
        return w  # 缩写（GPU、API、OK），或夹在中文里的单个短词
    w = w.lower()
    return w[0].upper() + w[1:] if _sentence_start(text, s) else w


def fix_case(text: str, glossary: list[str]) -> str:
    """修正全大写英文：先按术语表恢复写法，再把普通单词改成小写、句首大写，缩写保留大写。"""
    if not any(_is_ascii_letter(c) for c in text):
        return text
    text, spans = _apply_glossary_case(text, glossary)
    out, last = [], 0
    for m in _TOKEN.finditer(text):
        s, e = m.span()
        if any(s < pe and ps < e for ps, pe in spans):
            continue  # 术语表替换出来的词
        out.append(text[last:s])
        out.append(_fix_word(text, s, e))
        last = e
    out.append(text[last:])
    return "".join(out)


# ================================================================ 2. 增强术语表纠错（apply_glossary）

# 常见中文虚词、代词、高频动词：绝不当作英文术语的音译前缀，也不在双字同音匹配中被覆盖
_CJK_STOP_CHARS = frozenset(
    "的了着过吗呢吧啊呀哦嗯呃不没很太更最都也还就才只刚正再又在是有"
    "我你他她它这那哪谁和与或把被用看写跑调装做学从到去来对给让比跟及等想能会要个为"
)
# 单字动词、形容词、量词：紧邻英文单词时（如"买 SQL""改 code""一行 code"）绝不视为单字音译前缀
_SINGLE_CJK_TRANSLIT_BLOCK = frozenset(
    "买卖拍排改开按向将由随带拿发加配建删查设转换分合存读导拉推切起停"
    "大小新旧好真假全半多少高低快慢长短行页条段块层种类次版"
)
# 双字常见词：避免当用户添加了某个双字同音专有名词时误改日常高频词
_COMMON_CJK_WORDS = frozenset({
    "不是", "就是", "这是", "那是", "也是", "还是", "只是", "都是", "全是", "真是", "正是", "可是", "但是",
    "因为", "所以", "可以", "可能", "没有", "已经", "自己", "我们", "你们", "他们", "她们", "它们", "大家",
    "什么", "怎么", "这么", "那么", "这个", "那个", "哪个", "一个", "一些", "一下", "一样", "一直", "一定",
    "一般", "一起", "其实", "知道", "觉得", "需要", "如果", "虽然", "或者", "而且", "然后", "不过", "时候",
    "地方", "问题", "事情", "工作", "时间", "现在", "今天", "明天", "昨天", "全力", "事实", "试试", "公事",
    "公式", "权利", "权力", "开始", "结束", "使用", "进行", "通过", "发现", "出现", "完成", "需要", "应该",
})
_PARTICLE_CHARS = frozenset("的了着过吗呢吧啊呀哦嗯呃")
_PRON_NEG_CHARS = frozenset("我你他她它这那哪谁不没")

_CAMEL_SPLIT = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_ASCII_WORD_SEQ = re.compile(r"[A-Za-z0-9]+(?:[ \t-]+(?=[A-Za-z0-9])[A-Za-z0-9]+)*")
_ASCII_SUBWORD = re.compile(r"[A-Za-z0-9]+")


def _parse_glossary(glossary: list[str]) -> list[tuple[str, str, bool]]:
    """解析术语表，返回 [(匹配源, 目标写法, 是否显式映射)]。支持 `错词 -> 正词` 与 `错词 => 正词`。"""
    entries: list[tuple[str, str, bool]] = []
    seen: set[tuple[str, str, bool]] = set()
    for raw in glossary:
        item = (raw or "").strip(_WS)
        if not item:
            continue
        explicit = False
        for sep in ("->", "=>"):
            if sep in item:
                left, right = item.split(sep, 1)
                left, right = left.strip(_WS), right.strip(_WS)
                if left and right:
                    right_exp = len(right) == 1 and _is_cjk(right)
                    for pair in ((left, right, True), (right, right, right_exp)):
                        if pair not in seen:
                            seen.add(pair)
                            entries.append(pair)
                    explicit = True
                break
        if not explicit:
            pair = (item, item, False)
            if pair not in seen:
                seen.add(pair)
                entries.append(pair)
    entries.sort(key=lambda x: (len(x[0]), x[2]), reverse=True)
    return entries


def _overlaps(s: int, e: int, spans: list[tuple[int, int]]) -> bool:
    return any(s < pe and ps < e for ps, pe in spans)


def _replace_span(
    text: str, s: int, e: int, target: str, spans: list[tuple[int, int]]
) -> tuple[str, list[tuple[int, int]]]:
    delta = len(target) - (e - s)
    text = text[:s] + target + text[e:]
    new_spans = [(ps + delta, pe + delta) if ps >= e else (ps, pe) for ps, pe in spans]
    new_spans.append((s, s + len(target)))
    return text, new_spans


def _split_term_parts(term: str) -> list[str]:
    """将英文或中英混合术语拆为子段（空格/连字符/点/下划线、驼峰边界、中英边界）。"""
    chunks = re.split(r"[ \t._-]+", term)
    parts: list[str] = []
    for chunk in chunks:
        if not chunk:
            continue
        # 按中英边界再切分
        runs = re.findall(r"[A-Za-z0-9+]+|[^A-Za-z0-9+]+", chunk)
        for run in runs:
            if _is_ascii_alnum(run[0]):
                parts.extend(p for p in _CAMEL_SPLIT.split(run) if p)
            else:
                parts.append(run)
    return parts


def _cjk_equiv_regex(s: str) -> str:
    """为中文片段生成简繁等价正则：每个汉字同时匹配其简体和常见繁体单字。"""
    tb = _zh_tables()
    t2s_c, s2t_c = tb["t2s_c"], tb["s2t_c"]
    rev: dict[str, list[str]] = _cjk_rev_map()
    out: list[str] = []
    for ch in s:
        if not _is_cjk(ch):
            out.append(re.escape(ch))
            continue
        simp = t2s_c.get(ch, ch)
        alts = {ch, simp, s2t_c.get(simp, simp), *rev.get(simp, ())}
        if len(alts) == 1:
            out.append(re.escape(ch))
        else:
            out.append("[" + "".join(re.escape(x) for x in sorted(alts)) + "]")
    return "".join(out)


@functools.lru_cache(maxsize=1)
def _cjk_rev_map() -> dict[str, tuple[str, ...]]:
    t2s_c = _zh_tables()["t2s_c"]
    rev: dict[str, list[str]] = {}
    for trad, simp in t2s_c.items():
        rev.setdefault(simp, []).append(trad)
    return {k: tuple(v) for k, v in rev.items()}


def _ascii_boundary_ok(text: str, s: int, e: int, src: str) -> bool:
    left_alnum = _is_ascii_alnum(src[0])
    right_alnum = _is_ascii_alnum(src[-1])
    if left_alnum and s > 0 and _is_ascii_alnum(text[s - 1]):
        return False
    if right_alnum and e < len(text) and _is_ascii_alnum(text[e]):
        return False
    return True


def _lev(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _en_init(ch: str) -> str:
    c = ch.lower()
    if c in ("c", "k", "q"):
        return "k"
    if c in ("v", "w"):
        return "v"
    return c


def _en_phonetic(word: str) -> str:
    """轻量英文语音骨架：归一化常见 ASR 元音/辅音混淆（如 claude/cloud -> klod, code/cod -> kod）。"""
    s = re.sub(r"[^a-z0-9]", "", word.lower())
    if not s:
        return ""
    s = re.sub(r"ph", "f", s)
    s = re.sub(r"ck", "k", s)
    s = re.sub(r"qu", "kw", s)
    s = re.sub(r"^kn", "n", s)
    s = re.sub(r"^wr", "r", s)
    s = re.sub(r"c(?=[eiy])", "s", s)
    s = s.replace("c", "k")
    s = re.sub(r"(?:au|aw|ou|ow)", "o", s)
    s = re.sub(r"(?:ea|ee|ie)", "i", s)
    s = re.sub(r"oo", "u", s)
    s = re.sub(r"([a-z])\1+", r"\1", s)
    if len(s) > 3 and s.endswith("e") and s[-2] not in "aeiou":
        s = s[:-1]
    return s


def _is_inflection(cand: str, base: str) -> bool:
    return cand in (base + "s", base + "es", base + "ed", base + "ing", base + "er")


def _fuzzy_py(syl: str) -> str:
    """汉语近音归一化：平翘舌 z/zh、c/ch、s/sh，鼻边音 n/l，前后鼻音 an/ang、en/eng、in/ing。"""
    if syl.startswith(("zh", "ch", "sh")):
        syl = syl[0] + syl[2:]
    elif syl.startswith("l"):
        syl = "n" + syl[1:]
    if syl.endswith("iang"):
        syl = syl[:-4] + "ian"
    elif syl.endswith("uang"):
        syl = syl[:-4] + "uan"
    elif syl.endswith("ang"):
        syl = syl[:-1]
    elif syl.endswith("eng"):
        syl = syl[:-1]
    elif syl.endswith("ing"):
        syl = syl[:-1]
    return syl


def _char_pys(ch: str) -> tuple[str, ...]:
    return _zh_tables()["pys"].get(ch, ())


def _pinyin_skeleton_for_en(syls: list[str]) -> str:
    """把中文音译音节压缩为与英文比较的语音骨架（如 ke+lao+de -> klod, pai -> pai, di+pu -> dip）。"""
    parts: list[str] = []
    for idx, s in enumerate(syls):
        # 辅音音译尾字/过渡字常带轻元音：克(ke)、德(de)、特(te)、普(pu)、布(bu)、夫(fu)、斯(si)、吉(ji)
        if idx < len(syls) - 1 or len(syls) > 1:
            if s in ("ke", "de", "te", "ge", "le", "se", "ze"):
                parts.append(s[0])
                continue
            if s in ("pu", "bu", "fu", "mu", "ku", "gu"):
                parts.append(s[0])
                continue
            if s in ("si", "zi", "ci"):
                parts.append(s[0])
                continue
        parts.append(s)
    joined = "".join(parts)
    joined = re.sub(r"ao", "o", joined)
    joined = re.sub(r"ou", "o", joined)
    joined = re.sub(r"ei", "e", joined)
    joined = re.sub(r"ui", "i", joined)
    return _en_phonetic(joined)


def _en_part_skeleton(en_part: str) -> set[str]:
    low = en_part.lower()
    skels = {_en_phonetic(low)}
    # 短前缀里的 y 常读作 /aɪ/（如 Py -> pai, My -> mai, Type -> taip）
    if "y" in low:
        skels.add(_en_phonetic(low.replace("y", "ai")))
        skels.add(_en_phonetic(low.replace("y", "i")))
    # v 在中文音译中常写作"维/威/微"（wei/we），如 VS -> 维斯 (wes)
    if "v" in low:
        skels.add(_en_phonetic(low.replace("v", "we")))
        skels.add(_en_phonetic(low.replace("v", "wei")))
    return skels


def _cjk_matches_en_prefix(cjk: str, en_part: str) -> bool:
    if not cjk or len(cjk) > 4:
        return False
    if len(cjk) == 1 and to_simplified_char(cjk[0]) in _SINGLE_CJK_TRANSLIT_BLOCK:
        return False
    for ch in cjk:
        if to_simplified_char(ch) in _CJK_STOP_CHARS:
            return False
    pys_opts = [_char_pys(ch)[:4] for ch in cjk]
    if any(not ps for ps in pys_opts):
        return False
    en_skels = _en_part_skeleton(en_part)
    e0 = _en_init(en_part[0])
    # 首辅音需吻合（g 音译可能是 g 或 j，如 Git -> 吉特；v 对应 w/v，如 VS -> 维斯）
    for pys_tuple in itertools.product(*pys_opts):
        zh_skel = _pinyin_skeleton_for_en(list(pys_tuple))
        if not zh_skel:
            continue
        z0 = _en_init(zh_skel[0])
        init_ok = (
            (e0 == z0)
            or (en_part[0].lower() == "g" and z0 in ("g", "j"))
            or (en_part[0].lower() == "v" and z0 == "v")
        )
        if init_ok and any(_lev(zh_skel, es) <= 1 for es in en_skels if es):
            return True
    return False


def _match_exact_or_split(
    text: str, src: str, target: str, explicit: bool, spans: list[tuple[int, int]]
) -> tuple[str, list[tuple[int, int]]]:
    """第 1 层：精确匹配、大小写不敏感匹配、分隔符/驼峰拆分连写匹配、中文简繁等价匹配。"""
    has_ascii = any(_is_ascii_letter(c) for c in src)
    has_cjk = any(_is_cjk(c) for c in src)

    patterns: list[re.Pattern] = []
    if has_ascii and not has_cjk:
        parts = _split_term_parts(src)
        alnum_len = sum(sum(1 for c in p if _is_ascii_alnum(c)) for p in parts)
        if len(parts) >= 2 and alnum_len >= 4:
            pat_str = r"[ \t._-]*".join(map(re.escape, parts))
            patterns.append(re.compile(pat_str, re.ASCII | re.IGNORECASE))
        patterns.append(_term_pattern(src))
    elif has_cjk and not has_ascii:
        if len(src) >= 2 or explicit:
            patterns.append(re.compile(_cjk_equiv_regex(src)))
    elif has_ascii and has_cjk:
        parts = _split_term_parts(src)
        seg_regexes = [_cjk_equiv_regex(p) if any(_is_cjk(c) for c in p) else re.escape(p) for p in parts]
        patterns.append(re.compile(r"[ \t._-]*".join(seg_regexes), re.IGNORECASE))

    for pat in patterns:
        pos = 0
        while (m := pat.search(text, pos)) is not None:
            s, e = m.span()
            if not _ascii_boundary_ok(text, s, e, src) or _overlaps(s, e, spans):
                pos = s + 1
                continue
            text, spans = _replace_span(text, s, e, target, spans)
            pos = s + len(target)
    return text, spans


def _match_fuzzy_english(
    text: str, src: str, target: str, spans: list[tuple[int, int]]
) -> tuple[str, list[tuple[int, int]]]:
    """第 2 层：英文近音/近形纠错（如 'CLOUD COD' -> 'Claude Code', 'get hub' -> 'GitHub'）。"""
    if any(_is_cjk(c) for c in src):
        return text, spans
    parts = [p for p in _split_term_parts(src) if any(_is_ascii_alnum(c) for c in p)]
    term_norm = "".join(c.lower() for p in parts for c in p if _is_ascii_alnum(c))
    if len(term_norm) < 5:
        return text, spans
    term_phon = _en_phonetic(term_norm)
    k_parts = len(parts)

    pos = 0
    while (m := _ASCII_WORD_SEQ.search(text, pos)) is not None:
        seq_s, seq_e = m.span()
        words = [( seq_s + wm.start(), seq_s + wm.end(), wm.group(0) ) for wm in _ASCII_SUBWORD.finditer(m.group(0))]
        replaced = False
        max_w = min(len(words), k_parts + 1)
        for i in range(len(words)):
            for wlen in range(max_w, 0, -1):
                if i + wlen > len(words):
                    continue
                ws, we = words[i][0], words[i + wlen - 1][1]
                if _overlaps(ws, we, spans) or not _ascii_boundary_ok(text, ws, we, src):
                    continue
                cand_words = [words[j][2] for j in range(i, i + wlen)]
                cand_norm = "".join(w.lower() for w in cand_words)
                if _is_inflection(cand_norm, term_norm):
                    continue
                if _en_init(cand_norm[0]) != _en_init(term_norm[0]):
                    continue
                if wlen == k_parts and k_parts >= 2:
                    if any(_en_init(cw[0]) != _en_init(tp[0]) for cw, tp in zip(cand_words, parts)):
                        continue
                dist = _lev(cand_norm, term_norm)
                pdist = _lev(_en_phonetic(cand_norm), term_phon)
                L = len(term_norm)
                ok = (
                    (L >= 5 and dist <= 1 and (L >= 6 or cand_norm[-1] == term_norm[-1] or pdist == 0))
                    or (L >= 8 and dist <= 2 and pdist <= 1)
                    or (L >= 9 and k_parts >= 2 and wlen == k_parts and dist <= 3 and pdist <= 1)
                )
                if ok:
                    text, spans = _replace_span(text, ws, we, target, spans)
                    pos = ws + len(target)
                    replaced = True
                    break
            if replaced:
                break
        if not replaced:
            pos = seq_e
    return text, spans


def _match_mixed_translit(
    text: str, src: str, target: str, spans: list[tuple[int, int]]
) -> tuple[str, list[tuple[int, int]]]:
    """第 3 层：中英混杂音译纠错（如 '派 torch' -> 'PyTorch', '克劳德 code' -> 'Claude Code'）。"""
    if any(_is_cjk(c) for c in src):
        return text, spans
    parts = [p for p in _split_term_parts(src) if any(_is_ascii_letter(c) for c in p)]
    total_len = sum(len(p) for p in parts)
    if len(parts) < 2 or total_len < 5:
        return text, spans
    # 取最后一段（或后几段）英文作为锚点，向前匹配 1~4 个汉字音译前缀
    en_tail = parts[-1]
    en_head = "".join(parts[:-1])
    if len(en_tail) < 3 or not en_head:
        return text, spans
    tail_pat = re.compile(re.escape(en_tail), re.ASCII | re.IGNORECASE)
    pos = 0
    while (m := tail_pat.search(text, pos)) is not None:
        ts, te = m.span()
        if (ts > 0 and _is_ascii_alnum(text[ts - 1])) or (te < len(text) and _is_ascii_alnum(text[te])):
            pos = ts + 1
            continue
        # 跳过左侧 ASCII 空白，检查紧邻的汉字
        j = ts
        while j > 0 and text[j - 1] in " \t":
            j -= 1
        matched_s = None
        for cjk_len in range(min(4, j), 0, -1):
            cs = j - cjk_len
            cjk_sub = text[cs:j]
            if not all(_is_cjk(c) for c in cjk_sub):
                continue
            if _overlaps(cs, te, spans):
                continue
            if _cjk_matches_en_prefix(cjk_sub, en_head):
                matched_s = cs
                break
        if matched_s is not None:
            text, spans = _replace_span(text, matched_s, te, target, spans)
            pos = matched_s + len(target)
        else:
            pos = te
    return text, spans


def _match_cjk_homophone(
    text: str, src: str, target: str, spans: list[tuple[int, int]]
) -> tuple[str, list[tuple[int, int]]]:
    """第 4 层：纯中文术语的同音 / 近音（平翘舌、前后鼻音、鼻边音）纠错。"""
    if not src or not all(_is_cjk(c) for c in src) or len(src) < 2:
        return text, spans
    m_len = len(src)
    src_simp = _to_simplified_chars(src)
    src_pys = [_char_pys(c) for c in src]
    if any(not p for p in src_pys):
        return text, spans
    src_fuzzy = [{_fuzzy_py(s) for s in p} for p in src_pys]

    i = 0
    while i <= len(text) - m_len:
        if _overlaps(i, i + m_len, spans):
            i += 1
            continue
        sub = text[i : i + m_len]
        if not all(_is_cjk(c) for c in sub):
            i += 1
            continue
        sub_simp = _to_simplified_chars(sub)
        if sub_simp == src_simp:
            if sub != target:
                text, spans = _replace_span(text, i, i + m_len, target, spans)
                i += len(target)
                continue
            spans.append((i, i + m_len))
            i += m_len
            continue
        if sub_simp in _COMMON_CJK_WORDS:
            i += 1
            continue

        exact_cnt = 0
        fuzzy_cnt = 0
        same_hanzi = 0
        blocked = False
        for k in range(m_len):
            sc, tc = sub_simp[k], src_simp[k]
            if sc == tc:
                same_hanzi += 1
                exact_cnt += 1
                fuzzy_cnt += 1
                continue
            if m_len == 2 and sc in _CJK_STOP_CHARS:
                blocked = True
                break
            if m_len >= 3 and k in (0, m_len - 1) and sc in _PARTICLE_CHARS:
                blocked = True
                break
            cp = _char_pys(sub[k])
            if not cp:
                blocked = True
                break
            if set(cp) & set(src_pys[k]):
                exact_cnt += 1
                fuzzy_cnt += 1
            elif {_fuzzy_py(s) for s in cp} & src_fuzzy[k]:
                fuzzy_cnt += 1
            else:
                blocked = True
                break

        if blocked:
            i += 1
            continue

        if m_len == 2:
            ok = (exact_cnt == 2) or (fuzzy_cnt == 2 and same_hanzi >= 1)
        else:
            pron_blocked = m_len == 3 and same_hanzi == 0 and any(c in _PRON_NEG_CHARS for c in sub_simp)
            ok = not pron_blocked and (
                exact_cnt == m_len or (fuzzy_cnt == m_len and exact_cnt >= m_len - 1 and same_hanzi >= 1)
            )

        if ok:
            text, spans = _replace_span(text, i, i + m_len, target, spans)
            i += len(target)
        else:
            i += 1
    return text, spans


def apply_glossary_with_spans(text: str, glossary: list[str]) -> tuple[str, list[tuple[int, int]]]:
    """应用增强术语表纠错，同时返回术语命中的区间（供后续数字/简繁步骤保护专有名词）。"""
    if not text or not glossary:
        return text, []
    entries = _parse_glossary(glossary)
    if not entries:
        return text, []
    spans: list[tuple[int, int]] = []
    # 先跑所有精确 / 拆分 / 简繁等价匹配，再跑近音 / 音译 / 同音模糊匹配，避免模糊匹配抢占精确词
    for src, target, explicit in entries:
        text, spans = _match_exact_or_split(text, src, target, explicit, spans)
    for src, target, _explicit in entries:
        text, spans = _match_fuzzy_english(text, src, target, spans)
        text, spans = _match_mixed_translit(text, src, target, spans)
        text, spans = _match_cjk_homophone(text, src, target, spans)
    return text, spans


def apply_glossary(text: str, glossary: list[str]) -> str:
    """应用增强术语表纠错。"""
    return apply_glossary_with_spans(text, glossary)[0]


# ================================================================ 3. 中文数字 → 阿拉伯数字（convert_chinese_numerals）

_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "兩": 2,
    "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_SEQ_DIGITS = {
    "零": "0", "〇": "0", "一": "1", "二": "2", "三": "3",
    "四": "4", "五": "5", "六": "6", "七": "7", "八": "8", "九": "9", "幺": "1",
}
_SMALL_UNITS = {"十": 10, "百": 100, "千": 1000}
_LARGE_UNITS = {"万": 10_000, "萬": 10_000, "亿": 100_000_000, "億": 100_000_000}
_NUM_CHARS = frozenset(_DIGITS) | frozenset(_SMALL_UNITS) | frozenset(_LARGE_UNITS)

# 含数字汉字但绝不能转为阿拉伯数字的固定词、成语与惯用语（简体基准，匹配前先把原串单字繁转简核对）
_FIXED_NUM_WORDS = (
    # 四字及多字成语/固定词
    "一模一样", "一心一意", "一生一世", "一言一行", "一举一动", "一点一滴", "一字一句", "一针一线", "一朝一夕",
    "一草一木", "一举两得", "一石二鸟", "一分为二", "一刀两断", "一来二去", "一清二楚", "一干二净", "一穷二白",
    "一五一十", "一呼百应", "一了百了", "一劳永逸", "一目十行", "一本万利", "一泻千里", "一日千里", "一言九鼎",
    "一成不变", "一知半解", "一见钟情", "一帆风顺", "一鸣惊人", "一气呵成", "一拍即合", "一目了然", "一视同仁",
    "一席之地", "一臂之力", "一技之长", "一败涂地", "一无所有", "一筹莫展", "一塌糊涂", "一日三餐", "一举多得",
    "一概而论", "一针见血", "一锤定音", "一鼓作气", "一尘不染", "一网打尽", "一脉相承", "一如既往", "一厢情愿",
    "一落千丈", "一步到位", "一步一步", "一点一点", "有一说一",
    "一本正经", "一笔勾销", "一笔带过", "一盘散沙", "一年一度", "一元复始", "冰山一角", "胡说八道", "三天两头", "六道轮回",
    "独一无二", "数一数二", "略知一二", "百里挑一", "万无一失", "万众一心", "九牛一毛", "九死一生", "十有八九",
    "八九不离十", "十拿九稳", "十全十美", "十面埋伏", "十万火急", "三七二十一", "三下五除二", "三心二意",
    "三言两语", "三番五次", "三令五申", "三长两短", "三头六臂", "三五成群", "乱七八糟", "七上八下", "七嘴八舌",
    "七手八脚", "七零八落", "七拼八凑", "四面八方", "四平八稳", "四通八达", "四分五裂", "四舍五入", "四海一家",
    "五花八门", "五颜六色", "五湖四海", "五光十色", "五体投地", "六神无主", "八仙过海", "九九八十一", "九霄云外",
    "百发百中", "百依百顺", "千方百计", "千军万马", "千变万化", "千差万别", "千辛万苦", "成千上万", "万紫千红",
    "千家万户", "千言万语", "千真万确", "千丝万缕",
    "第一时间", "第一人称", "第二人称", "第三人称", "第一印象", "第一要务", "第三世界", "第一桶金",
    # 三字与二字固定词
    "一会儿", "一下子", "一点儿", "一点点", "一辈子", "一瞬间", "一块儿", "一部分", "一系列", "一时间", "一团糟",
    "一个人", "一家人", "进一步", "下一步", "上一步", "退一步", "让一步", "下一个", "上一个", "前一个", "后一个",
    "一条龙", "一条心", "一根筋", "一杯羹", "一碗水", "老一套",
    "第一线", "第一手", "第三方", "第三者",
    "有一天", "有一点", "有一些", "有一阵", "二维码", "二进制", "三角形", "三明治", "零花钱", "零容忍", "零基础",
    "零距离",
    "一定", "一般", "一起", "一下", "一直", "一旦", "一共", "一律", "一致", "一再", "一带", "一面", "一边",
    "一些", "一切", "一样", "一同", "一齐", "一向", "一贯", "一流", "一味", "一概", "一并", "一举", "一经",
    "一连", "一旁", "一早", "一晚", "一生", "一时", "统一", "唯一", "单一", "专一", "不一",
    "如一", "合一", "逐一", "划一", "每一", "同一", "某一", "哪一", "另一", "这一", "那一",
    "二手", "二流", "三维", "三观", "三甲", "四季", "五官", "万能",
    "万物", "万事", "万幸", "百货", "百姓", "百科",
    "零散", "零食", "零件", "零售", "零钱", "零碎", "零星",
)
_FIXED_BY_LEN: dict[int, frozenset[str]] = {}
for _w in _FIXED_NUM_WORDS:
    _FIXED_BY_LEN.setdefault(len(_w), set()).add(_w)  # type: ignore[arg-type]
_FIXED_BY_LEN = {k: frozenset(v) for k, v in _FIXED_BY_LEN.items()}
_FIXED_MAX_LEN = max(_FIXED_BY_LEN)

# 正则保护（在简体单字归一化串 simp 上运行，长度与原串 1:1 相等）
_PROT_PATTERNS = [
    re.compile(r"(?:星期|周|礼拜)[一二三四五六日天]"),
    re.compile(r"初[一二三四五六七八九十]"),
    re.compile(r"(?:正月|腊月)"),
    re.compile(r"([\u4e00-\u9fff])一\1"),  # 看一看、试一试、想一想
    re.compile(r"([\u4e00-\u9fff])复一\1"),  # 年复一年、日复一日
    re.compile(r"(?<![零〇一二两三四五六七八九十百千万亿])一([^\u3007零一二两三四五六七八九十百千万亿\W])\1"),  # 一个个、一天天、一次次
    re.compile(r"十几二十"),
    re.compile(r"(?<![零〇一二三四五六七八九点第])一一(?![零〇一二三四五六七八九])"),
    re.compile(r"零零(?:散散|碎碎|星星|落落)"),
    re.compile(r"([零一二两三四五六七八九十百千万])\1([零一二两三四五六七八九十百千万])\2"),  # 三三两两、七七八八
    # 概数词：一两个、两三天、三四个、三五天、五六十、三四百（前后不紧贴数字、小数点或"第"）
    re.compile(
        r"(?<![零〇一二三四五六七八九点第])"
        r"(?:一两|两三|二三|三四|三五|四五|五六|六七|七八|八九)[十百千万亿]?"
        r"(?![零〇一二三四五六七八九])"
    ),
    # "十分"作副词（十分感谢、十分重要）：后接非"钟/秒"且前非"点/第/零~九"
    re.compile(r"(?<![零〇一二三四五六七八九点第])十分(?![钟秒])"),
    # "八成"作副词（八成是忘了）
    re.compile(r"八成(?=是|会|要|能|没|不)"),
    # 非"百分之"的分数读法保留汉字（三分之一、四分之三、千分之五、万分之一、百万分之一），不影响"百分之X -> X%"
    re.compile(
        r"(?:[零〇一二两三四五六七八九十千万亿][零〇一二两三四五六七八九十百千万亿]*"
        r"|[二两三四五六七八九]百|百[万亿][零〇一二两三四五六七八九十百千万亿]*)分之"
        r"[零〇一二两三四五六七八九十百千万亿]+(?:点[零〇一二三四五六七八九]+)?"
    ),
    re.compile(r"(?<!分)之一"),
    # 前接数词时属于复合数值（五千万、一万一、一万分、一百度、二十字），独立出现时保护固定词义
    re.compile(r"(?<![零〇一二两三四五六七八九十百])千万"),
    re.compile(r"(?<![零〇一二两三四五六七八九十百千])万一"),
    re.compile(r"(?<![零〇一二两三四五六七八九十百千])(?:万分(?!之)|万岁)"),
    re.compile(r"(?<![零〇一二两三四五六七八九十千])百度"),
    re.compile(r"(?<![零〇一二两三四五六七八九百千])(?:十字|十足|十全)"),
    re.compile(r"(?<![零〇一二两三四五六七八九十百千])一度(?!电)"),
    re.compile(r"(?<![零〇一二两三四五六七八九十百千])三角(?!钱|硬币)"),
]

_MULTI_UNITS = (
    "摄氏度", "平方米", "千米", "公里", "厘米", "毫米", "千克", "公斤", "毫升",
    "分钟", "小时", "钟头", "秒钟", "星期", "礼拜", "块钱", "个月", "个人", "点钟", "点半", "点一刻",
)
# 二~九、十 可直接搭配的单字量词/单位
_UNITS_2_TO_9 = frozenset(
    "个位名条件次遍趟场种类项款版期批组队套份张页本册篇章节目段行列层楼室栋座间台辆架艘支枝只双颗粒块元毛角倍"
    "米克斤吨升度岁年天周月日号点分秒人步包瓶盒袋杯碗盘罐箱桶根棵朵匹道门集首封句笔"
)
# "一" 更严格，避免误伤"一点/一段/一家/一人/一部/一日/一分/一道/一门/一口/一把/一声"等非计数固定搭配
_UNITS_FOR_ONE = frozenset(
    "个位名条件次遍趟项款版期批套份张页本册篇章行列层楼室栋座台辆架支只双颗元毛角倍米克斤吨升度岁年天周月秒"
    "包瓶盒袋杯碗盘罐箱桶根棵朵集首封句笔"
)
_UNITS_FOR_ZERO = frozenset("度分元秒次个条点")
_TIME_PREFIX = re.compile(r"(?:早上|早晨|上午|中午|下午|晚上|傍晚|凌晨|半夜|夜里)$")
_COLLOQ_SHORTHAND_UNITS = frozenset("块元米斤丈尺")


def _protected_mask(text: str, extra_spans: list[tuple[int, int]] | None = None) -> tuple[str, list[bool]]:
    """计算受保护的字符掩码，返回 (单字繁转简后的等长串 simp, mask)。"""
    simp = _to_simplified_chars(text)
    n = len(simp)
    mask = [False] * n
    for s, e in extra_spans or ():
        for k in range(max(0, s), min(n, e)):
            mask[k] = True
    for pat in _PROT_PATTERNS:
        for m in pat.finditer(simp):
            for k in range(m.start(), m.end()):
                mask[k] = True
    for i in range(n):
        for length in range(min(_FIXED_MAX_LEN, n - i), 1, -1):
            w = simp[i : i + length]
            if w in _FIXED_BY_LEN.get(length, ()):
                # "二十一个人""一百零一个人""二十一下""十一起"中的"一"是前接十/零的个位数，不能拆出固定词导致变成"20一个人"
                if length <= 3 and w[0] == "一" and i > 0 and not mask[i - 1] and simp[i - 1] in ("十", "零", "〇"):
                    continue
                for k in range(i, i + length):
                    mask[k] = True
                break
    return simp, mask


def _parse_section(sec: str) -> int | None:
    """解析万/亿以内的中文数值段（如 '三千零二十五' -> 3025, '十二' -> 12, '一百五' -> 150, '三千二百五' -> 3250）。"""
    if not sec or sec == "二百五":
        return None

    total = 0
    cur_digit: int | None = None
    has_unit = False
    last_unit: int | None = None
    zero_after_unit = False
    for ch in sec:
        if ch in _DIGITS:
            d = _DIGITS[ch]
            if d == 0:
                if cur_digit not in (None, 0):
                    return None
                cur_digit = 0
                if has_unit:
                    zero_after_unit = True
                continue
            if cur_digit not in (None, 0):
                return None  # 连续两个非零数字且无单位：不属于位值读法
            cur_digit = d
        elif ch in _SMALL_UNITS:
            u = _SMALL_UNITS[ch]
            if last_unit is not None and u >= last_unit:
                return None  # 单位必须严格递减
            has_unit = True
            if cur_digit is None:
                if u == 10 and total == 0:
                    total += 10
                else:
                    return None  # 裸"百/千"或"一百十"（应为"一百一十"）不合法
            elif cur_digit == 0:
                return None
            else:
                total += cur_digit * u
            cur_digit = None
            last_unit = u
            zero_after_unit = False
        else:
            return None
    if cur_digit == 0:
        return 0 if len(sec) == 1 else None
    if cur_digit is not None:
        # 口语简写：一百五 -> 150，两千五 -> 2500，三千二百五 -> 3250（若中间有"零"如"三千零五"则为 3005）
        if has_unit and not zero_after_unit and last_unit in (100, 1000):
            total += cur_digit * (last_unit // 10)
        else:
            total += cur_digit
    return total if (has_unit or len(sec) == 1) else None


def _parse_place_value(s: str) -> int | None:
    """解析完整中文位值整数（含万、亿，如 '两万五千' -> 25000, '一万二' -> 12000, '十二万五' -> 125000）。"""
    if not s:
        return None
    if len(s) == 1:
        if s in _DIGITS:
            return _DIGITS[s]
        return 10 if s == "十" else None
    # 不能以裸 百/千/万/亿 开头（只有 十 可以无系数开头）
    if s[0] not in _DIGITS and s[0] != "十":
        return None

    simp = s.replace("萬", "万").replace("億", "亿")
    total = 0
    rem = simp
    saw_yi = False
    if "亿" in rem:
        head, rem = rem.split("亿", 1)
        if not head or "亿" in rem:
            return None
        hv = _parse_place_value(head)
        if hv is None:
            return None
        total += hv * 100_000_000
        saw_yi = True
        # 口语简写：两亿五 -> 250000000，十二亿五 -> 1250000000
        if len(rem) == 1 and rem in _DIGITS and _DIGITS[rem] != 0:
            return total + _DIGITS[rem] * 10_000_000
    if "万" in rem:
        head, rem = rem.split("万", 1)
        if not head or "万" in rem:
            return None
        if saw_yi and head.startswith(("零", "〇")):
            head = head.lstrip("零〇")
            if not head:
                return None
        hv = _parse_section(head)
        if hv is None:
            return None
        total += hv * 10_000
        # 口语简写：一万二 -> 12000，十二万五 -> 125000
        if len(rem) == 1 and rem in _DIGITS and _DIGITS[rem] != 0:
            return total + _DIGITS[rem] * 1_000
    if rem:
        if rem in ("零", "〇"):
            return None
        if rem.startswith(("零", "〇")):
            rem = rem.lstrip("零〇")
            if not rem:
                return None
        rv = _parse_section(rem)
        if rv is None:
            return None
        total += rv
    return total


def _unit_follows(simp: str, pos: int, single_char: str | None = None) -> bool:
    """判断 simp[pos:] 是否紧跟合法的计数单位 / 量词。"""
    tail = simp[pos:]
    if not tail:
        return False
    for mu in _MULTI_UNITS:
        if tail.startswith(mu):
            return True
    u = tail[0]
    # 排除并非量词的双字词开头：节目/节日/节奏/节点/节省、月亮/月光/月饼、升级/升到、行动/行业等
    if u == "节" and tail.startswith(("节目", "节日", "节奏", "节点", "节省", "节制", "节能")):
        return False
    if u == "月" and tail.startswith(("月亮", "月光", "月球", "月饼", "月色", "月牙")):
        return False
    if u == "升" and tail.startswith(("升级", "升到", "升至", "升高", "升起", "升温", "升值", "升职", "升学", "升空", "升华")):
        return False
    if u == "行" and tail.startswith(("行业", "行为", "行动", "行政", "行李", "行情", "行驶")):
        return False
    if u == "度" and tail.startswith(("度过", "度假", "度量")):
        return False
    if u == "天" and tail.startswith(("天下", "天空", "天气", "天才", "天然", "天堂")):
        return False
    if u == "道" and tail.startswith(("道理", "道路", "道歉", "道德")):
        return False
    if u == "步" and tail.startswith(("步骤", "步行", "步调", "步伐")):
        return False
    if u == "人" and tail.startswith(("人生", "人类", "人民", "人间", "人物", "人才", "人工")):
        return False
    if u == "条" and tail.startswith("条件"):
        return False
    if u == "日" and (pos < 2 or simp[pos - 2] != "月") and not tail.startswith("日游"):
        return False
    if single_char == "零" or single_char == "〇":
        return u in _UNITS_FOR_ZERO
    if single_char == "一":
        if u == "点":
            before = simp[max(0, pos - 3) : pos - 1]
            return bool(_TIME_PREFIX.search(before)) or tail.startswith(("点钟", "点半", "点一刻"))
        if u in ("号", "日"):
            return True
        if u == "天" and pos >= 2 and simp[pos - 2] in "前头后":
            return False
        return u in _UNITS_FOR_ONE
    return u in _UNITS_2_TO_9


def _standalone_or_list(simp: str, prot: list[bool], s: int, e: int) -> bool:
    """整句就是单个数字，或处于逗号/顿号/空格分隔的连续报数列表中（如 '一、二、三'）。"""
    stripped = simp.strip(" \t\n\r,，、。！？!?；;：:")
    if stripped == simp[s:e]:
        return True
    sep = " \t,，、/"
    # 左侧或右侧隔分隔符紧邻另一个未受保护的数字；若分隔符为逗号则不能紧贴在汉字词句首尾（排除"从一升到二，三个月后"）
    j = s - 1
    if j >= 0 and simp[j] in sep:
        has_comma = False
        while j >= 0 and simp[j] in sep:
            has_comma = has_comma or (simp[j] in ",，")
            j -= 1
        if j >= 0 and not prot[j] and (simp[j] in _SEQ_DIGITS or simp[j].isdigit()):
            if not has_comma or e == len(simp) or not _is_cjk(simp[e]):
                return True
    j = e
    if j < len(simp) and simp[j] in sep:
        has_comma = False
        while j < len(simp) and simp[j] in sep:
            has_comma = has_comma or (simp[j] in ",，")
            j += 1
        if j < len(simp) and not prot[j] and (simp[j] in _SEQ_DIGITS or simp[j].isdigit()):
            if not has_comma or s == 0 or not _is_cjk(simp[s - 1]):
                return True
    return False


def _is_clock_dot(simp: str, num_start: int, dot_pos: int, int_val: int, frac_simp: str, after_frac: int) -> bool:
    """判断 `<int>点<digits>` 是否其实是钟点时间（如 '下午三点零五分'），而非小数。"""
    if after_frac < len(simp) and simp[after_frac] in "钟半刻整":
        return True
    if not (0 <= int_val <= 24):
        return False
    if len(frac_simp) == 2 and frac_simp[0] in ("零", "〇") and frac_simp[1] != "零":
        before = simp[max(0, num_start - 2) : num_start]
        if _TIME_PREFIX.search(before):
            return True
        if after_frac < len(simp) and simp[after_frac] == "分":
            return True
    return False


def _convert_num_run(simp: str, prot: list[bool], s: int, e: int) -> str | None:
    """将单个无保护的数字串 simp[s:e] 转为阿拉伯数字；不满足语境条件时返回 None（保留原样）。"""
    sub = simp[s:e]
    # 1) 纯数位串（连续报数 / 年份 / 编号 / 电话：如 一二三四五六、二零二六、四零四、零五、八零后）
    if all(c in _SEQ_DIGITS for c in sub):
        std_cnt = sum(1 for c in sub if c != "幺")
        if len(sub) >= 3 and std_cnt >= 2:
            return "".join(_SEQ_DIGITS[c] for c in sub)
        if len(sub) == 2 and std_cnt == 2 and ("零" in sub or "〇" in sub):
            return "".join(_SEQ_DIGITS[c] for c in sub)
        if (
            len(sub) == 2
            and std_cnt == 2
            and s >= 2
            and simp[s - 1] in _COLLOQ_SHORTHAND_UNITS
            and (simp[s - 2] in _NUM_CHARS or simp[s - 2].isdigit())
            and (e == len(simp) or not _is_cjk(simp[e]) or simp[e] in "的了呢吧啊呀左右高上下多")
        ):
            return "".join(_SEQ_DIGITS[c] for c in sub)

    # 2) 含十/百/千/万/亿的复合位值数，或单字数
    val = _parse_place_value(sub)
    if val is None:
        return None

    if len(sub) >= 2:
        # 复合位值数（十二、二十五、三百、两万五千）：本身已是明确数值
        return str(val)

    # 3) 单字（零~九、十）：必须满足明确的数值语境才转换，杜绝误改普通词汇
    ch = sub
    prev = simp[s - 1] if s > 0 else ""
    if prev == "第" and ch not in ("两", "零", "〇"):
        return str(val)
    if prev in ("点", "點") and s >= 2 and (simp[s - 2] in _NUM_CHARS or simp[s - 2].isdigit()):
        if e < len(simp) and simp[e] == "刻":
            return None
        return str(val)
    if ch == "十":
        if _unit_follows(simp, e, None) or _standalone_or_list(simp, prot, s, e):
            return "10"
        return None
    if _unit_follows(simp, e, ch) or _standalone_or_list(simp, prot, s, e):
        return str(val)
    # 口语单位简写尾数：三块五 -> 3块5，一米八 -> 1米8（排除"三块五花肉"等后接实词的情形）
    if (
        prev in _COLLOQ_SHORTHAND_UNITS
        and ch in "一二三四五六七八九"
        and s >= 2
        and (simp[s - 2] in _NUM_CHARS or simp[s - 2].isdigit())
        and (e == len(simp) or not _is_cjk(simp[e]) or simp[e] in "的了呢吧啊呀左右高上下多")
    ):
        return str(val)
    return None


def convert_chinese_numerals(text: str, protected_spans: list[tuple[int, int]] | None = None) -> str:
    """将口语中的数量、序号、小数、百分比与连续报数转为阿拉伯数字，保留成语与固定词语。"""
    if not text:
        return text
    simp, prot = _protected_mask(text, protected_spans)
    n = len(text)
    out: list[str] = []
    i = 0

    def match_num_end(start: int, seq_only: bool = False) -> int:
        j = start
        pool = _SEQ_DIGITS if seq_only else (_NUM_CHARS | {"幺"})
        while j < n and not prot[j] and simp[j] in pool:
            j += 1
        return j

    while i < n:
        if prot[i]:
            out.append(text[i])
            i += 1
            continue

        # 1. 百分比：百分之<整数或小数> -> <num>%
        if simp.startswith("百分之", i) and not any(prot[i : i + 3]):
            ns = i + 3
            if simp.startswith("百", ns) and (ns + 1 == n or prot[ns + 1] or simp[ns + 1] not in _NUM_CHARS):
                out.append("100%")
                i = ns + 1
                continue
            ne = match_num_end(ns)
            if ne > ns:
                iv = _parse_place_value(simp[ns:ne])
                if iv is not None:
                    if ne + 1 < n and not prot[ne] and simp[ne] == "点":
                        fe = match_num_end(ne + 1, seq_only=True)
                        fsub = simp[ne + 1 : fe]
                        if fsub and "幺" not in fsub:
                            fdigits = "".join(_SEQ_DIGITS[c] for c in fsub)
                            out.append(f"{iv}.{fdigits}%")
                            i = fe
                            continue
                    out.append(f"{iv}%")
                    i = ne
                    continue

        # 2. 多段点号序列（版本号/IPv4：零点三点一 -> 0.3.1，三点十二点一 -> 3.12.1）、小数或普通数字段
        if simp[i] in _NUM_CHARS or simp[i] == "幺":
            ne = match_num_end(i)
            if ne > i:
                if ne + 1 < n and not prot[ne] and simp[ne] == "点":
                    # 先尝试多段点号序列（至少两个"点"，如 0.3.1 / 3.12.1 / 192.168.0.1）
                    segs = [simp[i:ne]]
                    cur_e = ne
                    while cur_e + 1 < n and not prot[cur_e] and simp[cur_e] == "点":
                        nxt_e = match_num_end(cur_e + 1)
                        if nxt_e == cur_e + 1:
                            break
                        segs.append(simp[cur_e + 1 : nxt_e])
                        cur_e = nxt_e
                    if len(segs) >= 3 and not (cur_e < n and simp[cur_e] in "点钟半刻整"):
                        parsed_segs: list[str] = []
                        for idx_s, seg in enumerate(segs):
                            if "幺" in seg or (idx_s > 0 and ("两" in seg or "兩" in seg)):
                                break
                            if all(c in _SEQ_DIGITS for c in seg):
                                parsed_segs.append("".join(_SEQ_DIGITS[c] for c in seg))
                            else:
                                pv = _parse_place_value(seg)
                                if pv is None:
                                    break
                                parsed_segs.append(str(pv))
                        if len(parsed_segs) == len(segs):
                            out.append(".".join(parsed_segs))
                            i = cur_e
                            continue

                    # 单点小数 `<int>点<digits>`
                    iv = _parse_place_value(simp[i:ne])
                    if iv is not None:
                        fe = match_num_end(ne + 1, seq_only=True)
                        fsub = simp[ne + 1 : fe]
                        if (
                            fsub
                            and "幺" not in fsub
                            and not (fe < n and simp[fe] == "点")
                            and not _is_clock_dot(simp, i, ne, iv, fsub, fe)
                        ):
                            fdigits = "".join(_SEQ_DIGITS[c] for c in fsub)
                            out.append(f"{iv}.{fdigits}")
                            i = fe
                            continue

                conv = _convert_num_run(simp, prot, i, ne)
                if conv is not None:
                    out.append(conv)
                    i = ne
                    continue
                # 整段无法作为单一数值解析时（如"三百个人里有二十个"不会连在一起，但"二百五"等不转），原样保留整段
                out.append(text[i:ne])
                i = ne
                continue

        out.append(text[i])
        i += 1

    return "".join(out)


# ================================================================ 4. 统一输出格式化（format_output）


# 繁简共用字（OpenCC 一对多或异体合并字）：当术语中其余汉字为繁体时，不应因含此类字而判定为简体并改写
_TRAD_SHARED_CHARS = frozenset("台里后系余范谷舍卷云松板表面只杰恒占账")
# 台湾常用"台"字头专有名词：用户显式写入术语表时保留原写法，不强改为"臺"
_TW_TAI_TERMS = frozenset({"台北", "台中", "台南", "台大", "台塑", "台泥", "台新", "台啤", "台西"})


def format_output(
    text: str,
    glossary: list[str] | None = None,
    chinese_script: str = "auto",
    arabic_numerals: bool = False,
) -> str:
    """对润色结果或无 LLM 时的原始输出统一执行：术语纠错 → 阿拉伯数字转换 → 简繁转换。"""
    if not text:
        return text
    text, spans = apply_glossary_with_spans(text, glossary or [])
    if arabic_numerals:
        text = convert_chinese_numerals(text, protected_spans=spans)
        # 数字转换可能改变下标，若有术语表且后续需保护繁体专有写法，重新定位一次精确术语区间
        if chinese_script in ("simplified", "traditional") and glossary:
            _, spans = apply_glossary_with_spans(text, glossary)
    if chinese_script in ("simplified", "traditional"):
        if not spans:
            return convert_chinese_script(text, chinese_script)
        # 若用户在术语表里显式写了繁体专有名词（如"台積電""台北""啓德機場"）或同简字形映射（如"臺北 -> 台北"），
        # 在目标同为繁体时保留其原字形；若术语本身写的是简体（如"词表"）而目标是繁体，则正常转为"詞表"。
        s2t_c = _zh_tables()["s2t_c"]
        t2s_c = _zh_tables()["t2s_c"]
        explicit_variants = {
            right
            for src, right, exp in _parse_glossary(glossary or [])
            if exp and any(_is_cjk(c) for c in right) and _to_simplified_chars(src) == _to_simplified_chars(right)
        }
        out: list[str] = []
        last = 0
        for s, e in sorted(spans):
            if s < last:
                continue
            out.append(convert_chinese_script(text[last:s], chinese_script))
            seg = text[s:e]
            keep_trad = chinese_script == "traditional" and (
                seg in explicit_variants
                or seg in _TW_TAI_TERMS
                or (
                    any(c in t2s_c for c in seg)
                    and not any(c in s2t_c and c not in t2s_c and c not in _TRAD_SHARED_CHARS for c in seg)
                )
            )
            if keep_trad:
                out.append(seg)
            else:
                out.append(convert_chinese_script(seg, chinese_script))
            last = e
        out.append(convert_chinese_script(text[last:], chinese_script))
        return "".join(out)
    return text
