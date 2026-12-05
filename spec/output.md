# 输出格式化与增强术语纠错

> 参考实现：`desktop/umless/textfix.py`（`apply_glossary`、`convert_chinese_numerals`、`convert_chinese_script`、`format_output`）。词表与拼音数据见 [`zh_data.json`](zh_data.json)，黄金样例见 `cases/output/`。

与只在 SenseVoice 原始输出上运行的 `fix_case`（见 [`asr.md`](asr.md)）不同，`format_output` 作用于**最终输出给用户的文本**：
- 启用大模型润色时：先对逐字稿执行 `apply_glossary` 再送入润色提示词，并对模型返回结果执行 `format_output`（兜住模型漏改的术语、简体字或中文数字）；
- 关闭大模型或润色超时/失败时：直接对识别原文执行 `format_output` 作为 `output_text`（数据库中的 `raw_text` 与 `polished_text=null` 保持不变）。

## 1. 数据文件 `zh_data.json`

数据源自 OpenCC（Apache-2.0，`s2tw` 与 `t2s`）及 `pinyin-data`（MIT，BMP 汉字无调拼音）：

- `s2t_chars` / `t2s_chars`：`[fromChars, toChars]` 等长字符串，一对一单字映射，严格幂等。
- `s2t_diff` / `t2s_diff`：与单字逐字转换结果不同的多字词映射。
- `s2t_guard` / `t2s_guard`：空格分隔的分词保护词（目标值等于对自身做单字映射），保证前向最大匹配（FMM）与完整 OpenCC 词库 100% 等价且对已转换文本严格幂等。
- `pinyin`：`{无调音节: 汉字串}`，覆盖常用多音字（`kMandarin_8105`）及全部 BMP 繁简汉字主读音。

## 2. 执行顺序 `format_output(text, glossary, chinese_script, arabic_numerals)`

1. **`apply_glossary_with_spans(text, glossary)`**（增强术语表纠错，长词优先，已命中区间不重叠）：
   - 支持纯术语（`"Claude Code"`、`"詞表"`）与显式映射（`"错词 -> 正词"` 或 `"错词 => 正词"`，源词同样参与各层近音/音译/同音匹配）。
   - 第 1 层（精确 / 拆分 / 简繁等价）：英文忽略 ASCII 大小写并允许驼峰与分隔符拆合（`"GIT HUB"` / `"git-hub"` → `"GitHub"`，`"ClaudeCode"` → `"Claude Code"`）；中文按 `t2s_chars` 简繁等价匹配。
   - 第 2 层（英文近音拼写，字母数 ≥ 5）：基于语音骨架与编辑距离匹配近音误识（`"CLOUD COD"` → `"Claude Code"`，`"get hub"` → `"GitHub"`），排除复数/时态等正常屈折词形。
   - 第 3 层（中英混杂音译，字母数 ≥ 5 且多段）：英文尾段精确命中时，向前匹配 1–4 个非常用虚词汉字的拼音骨架（`"派 torch"` → `"PyTorch"`，`"克劳德 code"` → `"Claude Code"`，`"维斯 code"` → `"VS Code"`），排除单字高频动词/形容词/量词前缀。
   - 第 4 层（中文同音 / 近音，字数 ≥ 2）：跳过日常高频词与虚词覆盖，匹配无调拼音完全相同或至少一字同形且其余满足平翘舌（`z/zh`、`c/ch`、`s/sh`）、鼻边音（`n/l`）、前后鼻音（`an/ang`、`en/eng`、`in/ing`）近音的片段（`"磁表"` / `"尺表"` → `"词表"`，`"通意千问"` → `"通义千问"`）。
2. **`convert_chinese_numerals(text, protected_spans)`**（仅 `arabic_numerals == true` 时）：
   - 保护术语命中区间、星期（`周三`、`星期五`）、农历（`初一`、`正月`）、叠用（`看一看`、`一个个`、`年复一年`）、非百分数分数（`三分之一`、`千分之五`）、概数（`两三天`、`三四个`、`五六十`、`十几二十`）及成语/固定词（`一定`、`一般`、`一起`、`一下`、`一直`、`万一`、`统一`、`零散`、`第一时间`、`第三方`、`一本正经`、`胡说八道` 等）；当 `千万`、`万一`、`百度`、`十字` 等词前接数词构成复合数值（如 `两亿五千万`、`一万一`、`一百度`）或个位 `一` 前接 `十/零`（如 `二十一个人`）时不误触发保护。
   - 转换百分比（`百分之七十二` → `72%`、`百分之一百` → `100%`）、多段点号序列/版本号/IPv4（`零点三点一` → `0.3.1`、`三点十二点一` → `3.12.1`、`一二七点零点零点一` → `127.0.0.1`）、小数（`三点五` → `3.5`，区分钟点如 `下午三点零五分`、`下午一点一刻`）、连续报数/编号（`一二三四五六` → `123456`、`二零二六` → `2026`）、复合位值数与口语简写（`二十五` → `25`、`三万五千八百` → `35800`、`三千二百五` → `3250`、`十二万五` → `125000`、`身高一米七五` → `身高1米75`）以及带合法量词/序号/列表语境的单字数（`三个` → `3个`、`五月一日` → `5月1日`、`第一点` → `第1点`）。
3. **`convert_chinese_script(text, chinese_script)`**（仅 `simplified` 或 `traditional` 时）：
   - 按 `zh_data.json` 前向最大匹配转换；若术语表条目本身以繁体字书写（含台/港常见写法如 `"台積電"`、`"台北"`、`"啓德機場"`）或显式指定同简字形映射（如 `"臺北 -> 台北"`）且目标为 `traditional`，保留术语原字形。

## 3. 性质

- **幂等**：`format_output(format_output(x, g, s, n), g, s, n) == format_output(x, g, s, n)`（黄金样例逐条断言）。
