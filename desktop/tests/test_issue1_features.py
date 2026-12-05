"""Issue #1 专项测试：繁简中文输出锁定、优先使用阿拉伯数字、术语表高召回低误报纠错。"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import numpy as np
import pytest

from umless import app as app_mod
from umless import asr, config, i18n, metrics, prompts, sounds, textfix
from umless.app import Pipeline
from umless.llm import Polisher
from umless.ui.mock_api import MockApi
from umless.webapi import Api


class _MockLLM(BaseHTTPRequestHandler):
    last_request: dict = {}
    reply = "好的"
    status = 200

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _MockLLM.last_request = body
        payload = {"choices": [{"message": {"role": "assistant", "content": _MockLLM.reply}}]}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(_MockLLM.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


@pytest.fixture(scope="module")
def llm_url():
    server = HTTPServer(("127.0.0.1", 0), _MockLLM)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("UMLESS_HOME", str(tmp_path))
    monkeypatch.delenv("UMLESS_LLM_API_KEY", raising=False)
    monkeypatch.setattr(sounds, "play", lambda *a: False)
    _MockLLM.status = 200
    _MockLLM.reply = "好的"
    yield tmp_path
    i18n.set_language("zh")


class _FakeASR:
    name = "fake"

    def __init__(self, text: str):
        self.text = text

    def transcribe(self, samples, sample_rate):
        return self.text


# ================================================================ 1. 配置与接口校验


def test_polish_format_config_defaults_and_resilience(tmp_path):
    cfg = config.load()
    assert cfg.polish.chinese_script == "auto"
    assert cfg.polish.arabic_numerals is False

    # 手改写了非法值时回退到默认，不阻断启动
    (tmp_path / "config.toml").write_text(
        '[polish]\nintensity = "bogus"\nchinese_script = "martian"\narabic_numerals = "yes"\n',
        encoding="utf-8",
    )
    reloaded = config.load()
    assert reloaded.polish.intensity == "moderate"
    assert reloaded.polish.chinese_script == "auto"
    assert reloaded.polish.arabic_numerals is False


def test_api_and_mock_polish_validation_and_parity(tmp_path):
    api = Api()
    try:
        mock = MockApi()
        assert mock.get_settings()["config"]["polish"] == api.get_settings()["config"]["polish"]

        for target in (api, mock):
            res = target.save_settings({"polish": {"chinese_script": "traditional", "arabic_numerals": True}})
            assert res["config"]["polish"]["chinese_script"] == "traditional"
            assert res["config"]["polish"]["arabic_numerals"] is True
            for bad in (
                {"polish": {"chinese_script": "zh-tw"}},
                {"polish": {"arabic_numerals": "true"}},
                {"polish": {"arabic_numerals": 1}},
                {"polish": "traditional"},
            ):
                with pytest.raises(ValueError):
                    target.save_settings(bad)

        # 验证落盘到 config.toml 并能由新进程重新加载
        toml_text = (tmp_path / "config.toml").read_text(encoding="utf-8")
        assert 'chinese_script = "traditional"' in toml_text
        assert "arabic_numerals = true" in toml_text
        reloaded = config.load()
        assert reloaded.polish.chinese_script == "traditional"
        assert reloaded.polish.arabic_numerals is True
    finally:
        api._close()


# ================================================================ 2. 繁简中文确定性转换


@pytest.mark.parametrize(
    ("src", "expected"),
    [
        ("皇后在后面理发，发现头发很干净，干部在吃饼干。", "皇后在後面理髮，發現頭髮很乾淨，幹部在吃餅乾。"),
        ("系统里的关系表和手表都在这里，距离十公里。", "系統裡的關係表和手錶都在這裡，距離十公里。"),
        ("我明天去医院复查，恢复之后再答复你。", "我明天去醫院複查，恢復之後再答覆你。"),
        ("我们在微信群里讨论起床时间，不要转成异体字。", "我們在微信群裡討論起床時間，不要轉成異體字。"),
        # 已经是正确的繁体词（含"萬里""皇太后"）再次转换必须幂等，不能把"萬里"误改为"萬裡"
        ("萬里無雲的天空下，皇太后在看程式碼 useMemo。", "萬里無雲的天空下，皇太后在看程式碼 useMemo。"),
    ],
)
def test_traditional_chinese_conversion_and_idempotence(src, expected):
    out = textfix.convert_chinese_script(src, "traditional")
    assert out == expected
    assert textfix.convert_chinese_script(out, "traditional") == expected


def test_simplified_chinese_conversion_from_tw_and_hk_variants():
    src = "系統裡的關係表、手錶與衞生間都在這裏，乾隆年間的乾清宮保存完好。"
    out = textfix.convert_chinese_script(src, "simplified")
    assert out == "系统里的关系表、手表与卫生间都在这里，乾隆年间的乾清宫保存完好。"
    assert textfix.convert_chinese_script(out, "simplified") == out


# ================================================================ 3. 阿拉伯数字转换与成语保护


@pytest.mark.parametrize(
    ("src", "expected"),
    [
        ("密码是一二三四五六，验证码零八二九", "密码是123456，验证码0829"),
        ("电话是幺三八零零一三八零零零", "电话是13800138000"),
        ("一共准备了三个方案，二十五页文档，预算两万五千元", "一共准备了3个方案，25页文档，预算25000元"),
        ("第一点是预算，第二点是排期，第十二章已写完", "第1点是预算，第2点是排期，第12章已写完"),
        ("准确率从百分之七十二提升到百分之九十八点五，快了三点五倍", "准确率从72%提升到98.5%，快了3.5倍"),
        ("二零二六年十月十二日下午三点半在三楼三零二室开会", "2026年10月12日下午3点半在3楼302室开会"),
        ("下午三点零五分开始，大约十分钟结束", "下午3点05分开始，大约10分钟结束"),
        ("一、二、三，开始测试", "1、2、3，开始测试"),
        ("早餐花了三块五，身高一米八，月薪一万二", "早餐花了3块5，身高1米8，月薪12000"),
        ("身高一米七五左右，买了三块五花肉", "身高1米75左右，买了3块五花肉"),
        ("八零后和零零后都在用", "80后和00后都在用"),
        # 版本号、多点序列与 IPv4
        ("当前版本是零点三点一，下个版本零点四点零", "当前版本是0.3.1，下个版本0.4.0"),
        ("Python 三点十二点一和 Ubuntu 二十四点零四点一", "Python 3.12.1和 Ubuntu 24.04.1"),
        ("本机一二七点零点零点一，网关一九二点一六八点零点一", "本机127.0.0.1，网关192.168.0.1"),
        # 大数、口语简写、百分比与复合数碰撞修复
        ("总预算两亿五千万，一亿零一万备用，三万五千八百已付", "总预算250000000，100010000备用，35800已付"),
        ("先付十二万五，尾款一万一，再加三千二百五，一亿零五百", "先付125000，尾款11000，再加3250，100000500"),
        ("转化率从百分之一涨到百分之一点五，最终百分之一百一定达标", "转化率从1%涨到1.5%，最终100%一定达标"),
        ("五月一日到十月一日共二十一个人，按了二十一下，水烧到一百度", "5月1日到10月1日共21个人，按了21下，水烧到100度"),
        ("下午一点一刻在二十字以内回复，耗电一度电", "下午1点一刻在20字以内回复，耗电1度电"),
    ],
)
def test_arabic_numerals_conversions(src, expected):
    out = textfix.convert_chinese_numerals(src)
    assert out == expected
    assert textfix.convert_chinese_numerals(out) == expected


@pytest.mark.parametrize(
    "unchanged",
    [
        "我们一定要一起去统一一下这个零散的方案，万一有问题一般也能一直改。",
        "一模一样的设计，不要三心二意，也别搞得五花八门、乱七八糟。",
        "千方百计做到万无一失，百里挑一的方案，千万不要大意。",
        "下周三或星期五开会，大年初一放假，正月和腊月最忙。",
        "大概两三天能好，挑三四个重点、五六十条数据、十几二十个样本，三五天后再看一看、试一试、想一想。",
        "第一时间同步给第三方，我一个人晚一点再进一步优化一部分代码，十分感谢。",
        "他八成是忘了，零零散散记了一些，我们一一对应核查。",
        "其中三分之一到四分之三的样本属于千分之五的异常，这也是原因之一。",
        "股价一度暴跌，他一本正经地一个个检查下一个模块，年复一年，绝不胡说八道。",
        "版本号从一升到二，一点一点积累，在十字路口用百度查长三角地图，万分感谢。",
    ],
)
def test_arabic_numerals_never_corrupts_idioms_and_fixed_words(unchanged):
    assert textfix.convert_chinese_numerals(unchanged) == unchanged


def test_glossary_terms_protected_from_numeral_conversion():
    out = textfix.format_output(
        "买了三包三只松鼠和两瓶五粮液，手机是一加",
        glossary=["三只松鼠", "五粮液", "一加"],
        arabic_numerals=True,
    )
    assert out == "买了3包三只松鼠和2瓶五粮液，手机是一加"


# ================================================================ 4. 术语表纠错触发（英文、混杂、同音/近音）


@pytest.mark.parametrize(
    ("src", "glossary", "expected"),
    [
        # 驼峰拆分、连字符、空格、大小写
        ("我在 GIT HUB 和 git-hub 上看 VSCODE 与 NODE JS，还有 use_memo", ["GitHub", "VS Code", "Node.js", "useMemo"],
         "我在 GitHub 和 GitHub 上看 VS Code 与 Node.js，还有 useMemo"),
        # 英文近音拼写误识
        ("今天用 CLOUD COD 和 get hub 调 kubernetis", ["Claude Code", "GitHub", "Kubernetes"],
         "今天用 Claude Code 和 GitHub 调 Kubernetes"),
        # 中英混杂谐音音译（含 V->维/威 与繁体输入）
        ("用派 torch 和迪普 seek 跑模型，再用克劳德 code 和维斯 code 改脚本",
         ["PyTorch", "DeepSeek", "Claude Code", "VS Code"],
         "用PyTorch 和DeepSeek 跑模型，再用Claude Code 和VS Code 改脚本"),
        ("用維斯 code 和麥 SQL 寫泰普 script", ["VS Code", "MySQL", "TypeScript"],
         "用VS Code 和MySQL 寫TypeScript"),
        # 中文同音与平翘舌/前后鼻音/鼻边音近音
        ("磁表和尺表的纠错，还有题示词、提示尺、通意千问、密等性、路棒性、努棒性",
         ["词表", "提示词", "通义千问", "幂等性", "鲁棒性"],
         "词表和词表的纠错，还有提示词、提示词、通义千问、幂等性、鲁棒性、鲁棒性"),
        # 繁体术语在简体识别下触发并保留用户偏好的繁体字形（台積電 vs 臺積電）
        ("台机店和磁表都已经加进去了", ["台積電", "詞表"], "台積電和詞表都已经加进去了"),
        # 显式映射语法（含源词同音/近音纠错）
        ("把克劳德和威信接口连起来，再改磁表和尺表", ["克劳德 -> Claude", "威信 => 微信", "詞表 -> 術語表"],
         "把Claude和微信接口连起来，再改術語表和術語表"),
    ],
)
def test_glossary_high_recall_triggers(src, glossary, expected):
    out = textfix.apply_glossary(src, glossary)
    assert out == expected
    assert textfix.apply_glossary(out, glossary) == expected


def test_traditional_glossary_variants_preserved_in_format_output():
    # 台湾常用"台"字词、港式繁体字形与显式同简异体映射在繁体输出下均保留用户原写法
    out = textfix.format_output(
        "我们在台北和台大测试雨音十别，去启德机场和大众银行，放在抽屉里，磁表和 chat gpt 都正常。",
        glossary=["台北", "台大", "語音識別", "啓德機場", "大衆銀行", "抽屜裏", "詞表 -> 術語表", "ChatGPT"],
        chinese_script="traditional",
        arabic_numerals=True,
    )
    assert out == "我們在台北和台大測試語音識別，去啓德機場和大衆銀行，放在抽屜裏，術語表和 ChatGPT 都正常。"
    assert (
        textfix.format_output(
            out,
            glossary=["台北", "台大", "語音識別", "啓德機場", "大衆銀行", "抽屜裏", "詞表 -> 術語表", "ChatGPT"],
            chinese_script="traditional",
            arabic_numerals=True,
        )
        == out
    )
    # 显式异体映射：如用户偏好"台北"而非"臺北"
    assert (
        textfix.format_output("明天去臺北出差，准备三个方案", glossary=["臺北 -> 台北"], chinese_script="traditional", arabic_numerals=True)
        == "明天去台北出差，準備3個方案"
    )


def test_glossary_avoids_false_positives():
    # 英文正常复数/派生词和无关短语不应被强改；中文高频动词/虚词/量词+英文名词不应误判为音译前缀
    text = (
        "We saw two pythons, get her some water, 看 code 和跑 torch 脚本，"
        "为 chat 场景设计提示词，买 SQL 教程，改一行 code，这是事实，全力以赴试试。"
    )
    glossary = ["Python", "GitHub", "Claude Code", "PyTorch", "WeChat", "MySQL", "VS Code", "浙师", "时事", "权立"]
    assert textfix.apply_glossary(text, glossary) == text


def test_qwen3_asr_receives_glossary_hotwords(tmp_path, monkeypatch):
    model_dir = tmp_path / "models" / "sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25"
    model_dir.mkdir(parents=True)
    captured: dict = {}

    class FakeSherpa:
        class OfflineRecognizer:
            @staticmethod
            def from_qwen3_asr(**kwargs):
                captured.update(kwargs)
                return SimpleNamespace()

    monkeypatch.setitem(sys.modules, "sherpa_onnx", FakeSherpa)
    cfg = config.ASRConfig(engine="qwen3_asr", model_dir=str(tmp_path / "models"))
    asr.create(cfg, lambda: ["Claude Code", "磁表 -> 詞表", "Claude Code"])
    assert captured["hotwords"] == "Claude Code,詞表"

    # Qwen3-ASR 的热词变化会触发 _asr_key 变化以热重载；SenseVoice 不必因词表重加载模型
    c1, c2 = config.Config(), config.Config()
    c1.asr.engine = c2.asr.engine = "qwen3_asr"
    c2.glossary_cfg.terms = ["Claude Code"]
    assert app_mod._asr_key(c1) != app_mod._asr_key(c2)

    c1.asr.engine = c2.asr.engine = "sensevoice"
    assert app_mod._asr_key(c1) == app_mod._asr_key(c2)


# ================================================================ 5. Pipeline、LLM 提示词、兜底与指标协同


def test_pipeline_enforces_script_numerals_and_glossary_with_and_without_llm(llm_url):
    cfg = config.load()
    cfg.llm.base_url = llm_url
    cfg.polish.chinese_script = "traditional"
    cfg.polish.arabic_numerals = True
    cfg.glossary_cfg.terms = ["Claude Code", "詞表", "台積電"]

    # 1) LLM 开启，但小模型回复里仍漏了简体字、中文数字和未规范的术语大小写
    _MockLLM.reply = "我在 claude code 里准备了三个磁表方案，准确率百分之九十五，台积电也在用。"
    res = Pipeline(cfg, engine=_FakeASR("嗯我在 CLOUD COD 里准备了三个磁表方案准确率百分之九十五台积电也在用")).process(
        np.zeros(1600, np.float32), 16000
    )
    sys_prompt = _MockLLM.last_request["messages"][0]["content"]
    user_msg = _MockLLM.last_request["messages"][1]["content"]
    assert "輸出字體：繁體中文" in sys_prompt
    assert "优先使用阿拉伯数字" in sys_prompt
    assert "术语表（最高优先级纠错）" in sys_prompt
    # 送给 LLM 前已把明确的术语误识纠正，减轻小模型负担
    assert "Claude Code" in user_msg and "詞表" in user_msg
    # 最终输出确定性兜底为繁体 + 阿拉伯数字 + 精确术语写法
    assert res.output_text == "我在 Claude Code 裡準備了3個詞表方案，準確率95%，台積電也在用。"
    assert res.polished_text == res.output_text

    # 2) LLM 报错退回原文：polished_text 仍为 None，但 output_text 依然完成繁转换、数字转换与术语纠错
    _MockLLM.status = 500
    res_err = Pipeline(cfg, engine=_FakeASR("嗯准备了三个磁表方案，密码一二三四五六")).process(
        np.zeros(1600, np.float32), 16000
    )
    assert res_err.polished_text is None
    assert res_err.error and "LLM 润色失败" in res_err.error
    assert res_err.raw_text == "嗯准备了三个磁表方案，密码一二三四五六"
    assert res_err.output_text == "嗯準備了3個詞表方案，密碼123456"

    # 3) LLM 关闭：同样对输出生效
    cfg.llm.enabled = False
    res_off = Pipeline(cfg, engine=_FakeASR("设置固定的提示词，测试二十五次")).process(
        np.zeros(1600, np.float32), 16000
    )
    assert res_off.polished_text is None and res_off.llm_ms is None
    assert res_off.output_text == "設置固定的提示詞，測試25次"


def test_metrics_accurate_when_raw_simplified_and_polished_traditional():
    raw = "嗯，我觉得这个方案其实挺好的，然后那个文件我已经发给你了。"
    polished = Polisher.__new__(Polisher)  # 直接测转换后的繁体润色稿
    trad_polished = textfix.convert_chinese_script("我觉得这个方案其实挺好的，那个文件我已经发给你了。", "traditional")
    m = metrics.analyze(raw, trad_polished, duration_s=5.0)
    # "这个"、"其实"、"那个" 在润色稿中保留了语义（变为繁体"這個""其實""那個"），绝不能误判为被删掉的口癖
    assert m["fillers"] == {"嗯": 1, "然后": 1}
    assert m["filler_count"] == 2
    assert m["correction_count"] == 0
    assert m["repeat_count"] == 0


def test_build_messages_optional_clauses():
    base_msgs = prompts.build_messages("你好", [])
    assert "输出字体" not in base_msgs[0]["content"]
    assert "輸出字體" not in base_msgs[0]["content"]
    assert "阿拉伯数字" not in base_msgs[0]["content"]
    assert "术语表（最高优先级纠错）" not in base_msgs[0]["content"]

    trad_msgs = prompts.build_messages(
        "你好",
        ["磁表 -> 詞表", "GitHub"],
        scene="code",
        intensity="faithful",
        chinese_script="traditional",
        arabic_numerals=True,
    )
    content = trad_msgs[0]["content"]
    assert prompts.SCRIPT_RULES["traditional"] in content
    assert prompts.NUMERALS_ARABIC in content
    assert "詞表（误识：磁表）、GitHub" in content
