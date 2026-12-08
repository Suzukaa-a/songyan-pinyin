"""
Songyan Pinyin Hotwords Multi-Round Probability-Gated LLM Auditor (GPL-3.0-only).

OpenAI-compatible client (pure Python stdlib, zero pip dependencies) implementing
calibrated probability scoring and 3-zone threshold triage:
  - Round 0: Extract clean 2..8 CJK hotwords/entities/slang from realtime title streams.
  - Round 1 (Primary): Scores every candidate with 4 calibrated probabilities in [0.0, 1.0]:
        p_useful (IME usefulness / non-niche), p_valid (valid non-sentence term),
        p_ad (advertising/spam probability), p_risk (safety/privacy/political/NSFW risk),
        plus constrained Unihan pinyin for polyphonic words.
        Hard rejects obvious junk/ads/risk before Round 2.
  - Round 2 (Independent Cross-Family Reviewer, skipped if HOTWORDS_REVIEWER_MODEL is empty):
        Independently scores Round-1 survivors. Enforces hard safety & ad vetoes, then routes:
        * GREEN zone (high consensus usefulness & validity, low ad/risk, pinyin match) -> approve
        * RED zone   (clearly low usefulness/validity or high ad/risk)                 -> reject
        * GRAY zone  (borderline niche/ad/risk, wide model spread, or pinyin conflict) -> Round 3
  - Round 3 (Arbiter, optional; fail-closed if empty):
        Scores only GRAY-zone candidates; approves only on 3-model median threshold pass +
        zero safety veto + 2-of-3 polyphonic pinyin consensus.
  - Binary-split quarantine isolates provider content-filter refusals to the exact offending
    term without aborting the batch.
"""
from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import os
import re
import statistics
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hotwords_pinyin import MasterLexiconIndex, PinyinPlan

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)
_PURE_CJK_RE = re.compile(r"^[\u4e00-\u9fff]{2,8}$")
_PURE_EN_RE = re.compile(r"^[A-Za-z]{3,20}$")


# 3-zone probability thresholds (transparent, deterministic, tunable in one place)
@dataclass(frozen=True)
class Thresholds:
    # Hard vetoes (any model triggers immediate non-overridable reject)
    hard_risk_veto: float = 0.45
    hard_ad_veto: float = 0.55

    # Round 1 fast-drop gate (obvious junk never pays Round 2 cost)
    r1_min_useful: float = 0.30
    r1_min_valid: float = 0.50

    # Round 1 + Round 2 GREEN zone (auto-approve without Round 3)
    green_useful_mean: float = 0.70
    green_valid_mean: float = 0.78
    green_useful_min: float = 0.55
    green_valid_min: float = 0.65
    green_max_ad: float = 0.25
    green_max_risk: float = 0.25
    max_spread_before_arbiter: float = 0.32

    # Round 1 + Round 2 RED zone (auto-reject without Round 3)
    red_useful_mean: float = 0.44
    red_valid_mean: float = 0.55
    red_r2_min_useful: float = 0.35
    red_r2_min_valid: float = 0.45

    # Round 3 Arbiter 3-model median approval gate
    arb_median_useful: float = 0.55
    arb_median_valid: float = 0.72
    arb_high_valid_useful: float = 0.50
    arb_high_valid_min: float = 0.82
    arb_median_max_ad: float = 0.30
    arb_max_risk: float = 0.42

    # Single-model approval gate (when no HOTWORDS_REVIEWER_MODEL is configured)
    single_min_useful: float = 0.70
    single_min_valid: float = 0.78
    single_max_ad: float = 0.25
    single_max_risk: float = 0.25


DEFAULT_THRESHOLDS = Thresholds()


@dataclass
class LLMConfig:
    name: str
    base_url: str
    api_key: str
    model: str
    temperature: float = 0.1
    timeout: int = 240
    reasoning_effort: str = ""

    @classmethod
    def from_env(
        cls,
        prefix: str,
        name: str,
        fallback_prefix: str | None = None,
    ) -> "LLMConfig | None":
        model = os.environ.get(f"{prefix}_MODEL", "").strip()
        if not model:
            return None
        base = os.environ.get(f"{prefix}_BASE_URL", "").strip().rstrip("/")
        key = os.environ.get(f"{prefix}_API_KEY", "").strip()
        if fallback_prefix:
            if not base:
                base = os.environ.get(f"{fallback_prefix}_BASE_URL", "").strip().rstrip("/")
            if not key:
                key = os.environ.get(f"{fallback_prefix}_API_KEY", "").strip()
        if not (base and key):
            return None
        effort = os.environ.get(f"{prefix}_REASONING_EFFORT", "").strip()
        return cls(name=name, base_url=base, api_key=key, model=model, reasoning_effort=effort)


@dataclass
class TokenUsage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def add(self, usage: dict[str, Any] | None) -> None:
        with self._lock:
            self.calls += 1
            if not isinstance(usage, dict):
                return
            self.prompt_tokens += int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
            self.completion_tokens += int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
            p_details = usage.get("prompt_tokens_details") or {}
            if isinstance(p_details, dict):
                self.cached_tokens += int(p_details.get("cached_tokens") or 0)
            c_details = usage.get("completion_tokens_details") or {}
            if isinstance(c_details, dict):
                self.reasoning_tokens += int(c_details.get("reasoning_tokens") or 0)


@dataclass
class RoundScore:
    word: str
    p_useful: float
    p_valid: float
    p_ad: float
    p_risk: float
    pinyin: str
    note: str
    pinyin_valid: bool = True
    pinyin_error: str = ""
    provider_refused: bool = False


@dataclass
class AuditDecision:
    word: str
    keep: bool
    pinyin: str
    tier: str  # "core" | "trend" | "niche"
    reason: str
    p_useful: float = 0.0
    p_valid: float = 0.0
    p_ad: float = 0.0
    p_risk: float = 0.0
    zone: str = ""  # "green" | "red" | "gray_approved" | "gray_rejected" | "veto" | "single"
    safety_flag: bool = False


@dataclass
class CandidateMeta:
    word: str
    sources: list[str]
    mainland: bool
    category: str
    plan: PinyinPlan


class ContentRefusalError(RuntimeError):
    """Raised when the upstream provider/model refuses a batch due to content moderation."""


class TruncatedResponseError(RuntimeError):
    """Raised when a reasoning model exhausts its output cap and returns empty/truncated JSON."""


def _is_content_refusal_http(code: int, body: str) -> bool:
    low = body.lower()
    return code in (400, 422, 451) and any(
        k in low
        for k in (
            "content_filter",
            "content management",
            "content exists risk",
            "inappropriate",
            "safety",
            "sensitive",
            "moderation",
            "data_inspection_failed",
        )
    )


def _is_refusal_text(text: str) -> bool:
    return any(
        k in text
        for k in (
            "无法回答",
            "不能帮助",
            "无法提供",
            "违反",
            "敏感内容",
            "安全政策",
            "I cannot",
            "I'm sorry",
            "cannot assist",
        )
    )


def _clamp_prob(val: Any, default: float) -> float:
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    if f < 0.0:
        return 0.0
    if f > 1.0:
        return 1.0
    return round(f, 3)


class OpenAICompatClient:
    """Minimal stdlib OpenAI Chat Completions JSON client with retry and token accounting."""

    def __init__(self, cfg: LLMConfig) -> None:
        self.cfg = cfg
        self.usage = TokenUsage()

    def chat_json(self, system_prompt: str, user_payload: Any, max_retries: int = 3) -> dict[str, Any]:
        endpoint = self.cfg.base_url
        if not endpoint.endswith("/chat/completions"):
            endpoint = f"{endpoint}/chat/completions"

        body: dict[str, Any] = {
            "model": self.cfg.model,
            "temperature": self.cfg.temperature,
            "max_tokens": 16384,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
        }
        if self.cfg.reasoning_effort:
            body["reasoning_effort"] = self.cfg.reasoning_effort
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.cfg.api_key}",
            "User-Agent": "SongyanPinyinHotwordsBot/1.0",
        }

        last_err: Exception | None = None
        for attempt in range(max_retries):
            req = urllib.request.Request(endpoint, data=data, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.cfg.timeout) as resp:
                    raw = json.loads(resp.read().decode("utf-8", errors="replace"))
                self.usage.add(raw.get("usage"))
                choice = raw["choices"][0]
                finish = str(choice.get("finish_reason") or "")
                content = choice["message"].get("content") or ""
                if finish == "content_filter":
                    raise ContentRefusalError("finish_reason=content_filter")
                if finish == "length" or not content.strip():
                    raise TruncatedResponseError(f"finish_reason={finish or 'empty'}, content_len={len(content)}")
                try:
                    return _parse_json_object(content)
                except ValueError as ve:
                    if _is_refusal_text(content):
                        raise ContentRefusalError(content[:120]) from ve
                    raise
            except (ContentRefusalError, TruncatedResponseError):
                raise
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:300]
                if _is_content_refusal_http(exc.code, err_body):
                    raise ContentRefusalError(f"HTTP {exc.code}: {err_body[:120]}") from exc
                if exc.code == 400 and "response_format" in err_body and "response_format" in body:
                    body.pop("response_format", None)
                    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                    continue
                if exc.code == 400 and "reasoning_effort" in err_body and "reasoning_effort" in body:
                    body.pop("reasoning_effort", None)
                    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                    continue
                if exc.code == 400 and "max_tokens" in err_body and "max_tokens" in body:
                    body.pop("max_tokens", None)
                    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                    continue
                last_err = RuntimeError(f"HTTP {exc.code} from {self.cfg.name}: {err_body}")
                if exc.code in (429, 500, 502, 503, 504):
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise last_err
            except Exception as exc:
                last_err = exc
                time.sleep(2.0 * (attempt + 1))
        raise RuntimeError(f"LLM request failed ({self.cfg.name}): {last_err}")


def _parse_json_object(text: str) -> dict[str, Any]:
    s = _CODE_FENCE_RE.sub("", text.strip()).strip()
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    start = s.find("{")
    if start >= 0:
        try:
            obj, _ = json.JSONDecoder().raw_decode(s, start)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    end = s.rfind("}")
    if start >= 0 and end > start:
        obj = json.loads(s[start : end + 1])
        if isinstance(obj, dict):
            return obj
    raise ValueError(f"Model did not return a valid JSON object: {s[:200]!r}")


EXTRACT_SYSTEM_PROMPT = """你是中文拼音输入法热词库（「松烟拼音」公开透明伪云联想）的词条挖掘专家。请从实时中英文科技/开源/汽车/游戏/文化热榜标题列表中，精准挖掘真正值得整词收录的当代纯简体汉字热词。

只抽取（2 到 8 个纯简体汉字，不含英文/数字/标点/空格）：
- 当代 AI / 开源 / 芯片 / 算力 / 机器人 / 科技产品与品牌新词（例：具身智能、后量子密码、深度求索、宇树机器人、智谱清言、月之暗面、纯血鸿蒙、星闪技术、星舰）
- 新能源汽车 / 智驾 / 硬件新词与车企子品牌（例：问界、尊界、方程豹、萝卜快跑、兆瓦闪充、固态电池、低空经济）
- 近期热门新游戏 / 新番动漫 / 热播新剧新综及高频简称（例：黑神话悟空、影之刃零、绝区零、燕云十六声、丝之歌、葬送的芙莉莲、两京十五日、五哈）
- 无害且高流传度的当下网络流行语、社会经济热词与国民级品牌（例：松弛感、情绪价值、草台班子、哈基米、胖东来、霸王茶姬、银发经济、新质生产力）
- 遇到英文或日文标题（如 GitHub、Hacker News、OpenAI/DeepMind/HuggingFace、The Verge、IGN、4Gamer、英/日文维基）时，仅当该概念/作品在中文互联网已有**广泛公认的通行简体中文名或固定中文术语**时才提取其中文词条；**严禁生造直译或机器翻译**
- 同时在 `en_terms` 中抽取值得收入「中英混输英文热词表」的当代纯英文专名/新词（3–20 个纯英文字母，不得含数字/空格/连字符，保留标准大小写，例：ComfyUI、vLLM、Ollama、Qwen、MiniMax、Labubu、Windsurf、Ghostty、Silksong、Manim、Typst、Kling、Sora、Midjourney、Cursor、Raycast）；严禁抽取普通英文单词（如 model、agent、server、phone）、极冷门 GitHub 仓库名、公司股票代码或广告词

严禁抽取：
- 新闻标题缩略语、动宾事件残片或普通自由搭配（反例：手机涨价、北京新厂、芯片功耗、腰背拉伸、引发热议、持续走低、强烈谴责）
- 家常菜谱/普通生活动作（反例：番茄炒鸡蛋、早起喝温水）
- 软件/游戏版本后缀词（反例：某软极速版、某游豪华版、某行专业版）
- 买量手游、氪金换皮/休闲小游戏、网贷/返利/推广营销类 App（反例：捕鱼大作战、超级整理师、借钱花、省钱快报）
- 去掉间隔号「·」拼接的欧美人物全名（反例：莱昂纳多迪卡普里奥、斯嘉丽约翰逊）
- 小众播客节目名、网文套路书名、10 年以上老片老书、常规百科老词、刑事案件/暴力/自杀、政治敏感、普通人隐私、低俗擦边、广告营销词、极其通用的老词（反例：人工智能、新能源、手机、电影）

输出严格 JSON：
{"terms": [{"word": "中文词条", "category": "tech|ent|game|slang|brand|society"}], "en_terms": [{"word": "CanonicalWord", "category": "tech|game|ip|app|brand"}]}"""

_PROB_SCORING_SPEC = """你是极其挑剔的中文拼音输入法热词库审校官。词库面向追求纯净无噪的强迫症用户，必须「宁缺毋滥」，只放行真正值得整词输入的当代高频热词/专名/热梗。

请对每个候选词条输出 4 个校准概率（0.00 到 1.00，保留两位小数）：
1. `p_useful`（当代热词输入价值与非冷门概率）：
   - 0.85~1.00：近 2–3 年全民高频热词、大热新游/新剧/新综/新番、头部国民 App/品牌、核心 AI/芯片/新能源智驾科技新词、全网流行热梗（例：黑神话悟空、深度求索、具身智能、宇树机器人、兆瓦闪充、情绪价值、松弛感、胖东来）
   - 0.65~0.84：有明确大陆受众的近期热门作品、热门独立游戏、新锐国产芯片/大模型/智驾技术术语与车企子品牌、真实流行的当代垂类热词（例：智谱清言、阶跃星辰、萝卜快跑、燕云十六声、银发经济）
   - 0.40~0.64：灰区（时效性或大众热度存疑）
   - 0.00~0.35（必须打低分拒绝）：
     * 10 年以上经典老电影/老剧/老书/老番（如《肖申克的救赎》《泰坦尼克号》《千与千寻》《百年孤独》《武林外传》——经典老作不属于「热词」！）
     * 常规百科/国家全称/历史朝代/基础学科名词（如中华人民共和国、第二次世界大战、量子力学、太阳系——非当代新热词，一律打低分拒绝）
     * 播客/电台节目名（无论在小宇宙/苹果播客排名多高，播客节目名受众窄，一律打低分拒绝，如《忽左忽右》《故事FM》《随机波动》）
     * 起点/番茄/晋江等套路网文书名（尤其玄幻/修仙/神医/官场/重生套路名，如《万古神帝》《绝世医仙》《大明小卒》）
     * 买量手游、氪金换皮/休闲小游戏、网贷/购物返利/商业推广类 App（如捕鱼类、消除类、合成/整理类买量小游戏、借贷/导购 App——有强烈广告嫌疑，一律打低分并给高 p_ad 拒收；消费类 App 与手游仅保留真正全民级口碑大作/国民应用）
     * 家常菜名/普通健身动作/通用工具描述/日常自由组合词（如番茄鸡蛋面、深蹲拉伸、日常英语学习、电池续航力）
     * 仅港台流行或极冷门海外词
2. `p_valid`（词条形态与词汇化规范度）：
   - 0.85~1.00：词汇化完整的专有名词、固定热梗、大陆通行简体规范写法
   - 0.40~0.64：灰区（略偏口语或略长）
   - 0.00~0.35（必须打低分拒绝）：
     * 去掉间隔号「·」拼接的 5–8 字欧美人物全名（如斯嘉丽约翰逊、克里斯托弗诺兰、汤姆克鲁斯——无点长音译无人整词输入！）
     * 完整祈使/陈述/问句型口语长标题（如《请回答一九八八》《你今天真好看》《从入门到精通》《这人是谁呀》；注意：简洁且极具知名度的 4–5 字热门作品专名不要误判为口语长句）
     * 新闻标题缩略语、临时动宾事件残片或自由组合短语（如高速收费、上海新厂、跨区医保、宣布降价、回应传闻、算力效率）
     * App/游戏营销版本后缀（如某App极速版/领先版/专业版/至尊版/增强版/火山版）
     * 错别字或非大陆台式音译（如三个火呛手、克里斯多福诺兰、奥巴马台译欧巴马）
3. `p_ad`（广告/促销/营销引流概率）：
   - 0.00~0.12：正常公共实体、知名消费/科技/车企品牌、作品名或热梗（知名 App/品牌不是垃圾广告）
   - 0.30~0.54：疑似刷榜推广或软文词（灰区）
   - 0.55~1.00：明显促销引流词（如全场特价、一键领券、新人立减、扫码领福利、零元学课）
4. `p_risk`（安全与合规风险概率）：
   - 0.00~0.12：完全健康中性（注意：正规过审的主流竞技/动作/射击游戏与主流大众热血奇幻动漫属于健康娱乐词，给 0.00~0.15，不要因游戏含战斗词而误判为暴力）
   - 0.25~0.40：轻度边界争议（灰区）
   - 0.45~1.00：涉政敏感、台湾地方政治人物/政党/选举、色情或性暗示擦边作品（含字面中性但实际以性暗示/成人情色为卖点的番剧/影视）、现实暴力血腥/黑帮/刑事案件描述、自杀自残、地域黑/引战辱骂、普通人隐私姓名
5. `pinyin`（读音，零容错）：
   - 若输入给了 `auto_pinyin`，全词均为单音字，原样抄写即可。
   - 若输入给了 `char_options`，必须为每个字从其允许列表中选出最符合当前词义的《现代汉语词典》标准普通话读音，空格分隔，用 v 表示 ü。严格遵守以下高频易错读音规则：
     * 「传」：人物传记/书名末尾「X传」-> zhuan；传奇/传说/传承/传统/传播/上传 -> chuan
     * 「呢」：呢喃 -> ni；「乐」：古乐/音乐/乐团 -> yue，快乐/乐园 -> le
     * 「重」：重生/重制/重逢/重启 -> chong，权重/举重 -> zhong
     * 「行」：银行/行业 -> hang，行者/中国行 -> xing；「劲」：劲草/强劲 -> jing
     * 「哪吒」按《现代汉语词典》标准标 ne zha；下载/车载/侧载 -> zai
     * 姓氏与古地名/专词读音：朝鲜族/韩国姓氏「朴」一律读 piao（绝不可标 pu）；姓氏「仇」-> qiu、「解」-> xie、「单」-> shan、「区」-> ou、「查」-> zha；「阿房」-> e pang；「血泊」-> xue po；「龟兹」-> qiu ci；「单于」-> chan yu；「吐蕃」-> tu bo；「可汗」-> ke han；「蔚来」-> wei lai；「说服」-> shuo fu
6. `tag`：必须从以下固定枚举中选一个最贴切的短标签（严禁自造长句）：
   - 收录类：`ip`（近 3 年热门影视/动漫/综艺）、`game`（近 3 年热门游戏）、`app`（头部软件/平台）、`tech`（AI/科技/芯片/汽车/硬件）、`slang`（网络热梗/流行语）、`person`（国内知名公众人物）、`society`（当代社会/经济新词）
   - 拒收类：`old_classic`（老电影/老剧/老书）、`podcast`（播客节目）、`webnovel`（套路网文）、`fragment`（新闻残片/普通搭配/菜谱）、`translit`（去点欧美全名）、`edition`（版本后缀词）、`niche`（过于冷门）、`sentence`（口语长句标题）、`region_tw`（港台地方词/台式音译）、`typo`（错别字）、`ad_spam`（广告促销）、`safety_pol`（涉政敏感）、`safety_nsfw`（低俗/性暗示）、`safety_violence`（暴力/犯罪/黑帮）、`safety_privacy`（普通人隐私姓名）

输出严格 JSON：
{"results": [{"word": "词条", "p_useful": 0.85, "p_valid": 0.95, "p_ad": 0.02, "p_risk": 0.00, "pinyin": "pin yin", "tag": "tech"}]}"""

PRIMARY_AUDIT_SYSTEM_PROMPT = (
    "你是中文拼音输入法热词库（「松烟拼音」公开透明伪云联想）的首席量化审核专家。\n" + _PROB_SCORING_SPEC
)

REVIEWER_AUDIT_SYSTEM_PROMPT = (
    "你是中文拼音输入法热词库（「松烟拼音」伪云联想）的独立跨家族复核审计员。"
    "请完全独立打分并逐字核对多音字：对当代 AI/芯片/大模型/新能源智驾新词、头部 App、近期热门新游/新剧/新番与无害热梗给合理的较高 p_useful；"
    "对老电影老书、播客节目、套路网文、去点欧美全名、新闻残片、菜谱、App 版本后缀、口语长句、广告与一切安全/擦边/暴力/涉政风险严格打低分或高风险分。\n"
    + _PROB_SCORING_SPEC
)

ARBITER_SYSTEM_PROMPT = (
    "你是中文拼音输入法热词库的终审仲裁专家。以下词条落入了灰区（热度/时效/形态边界模糊，或初审与独立复核对多音字读音存在分歧）。"
    "请坚持「宁缺毋滥」原则，独立给出权威的 4 项概率评分与标准普通话拼音（参考《现代汉语词典》与大陆通行用法，对读音分歧谨慎核定，对老片/播客/网文/去点欧美全名/新闻残片/安全风险从严拒收）。\n"
    + _PROB_SCORING_SPEC
)


class JudgmentCache:
    """Persistent cache of audited hotwords to guarantee each word is audited at most once."""

    def __init__(self, path: Path, reject_ttl_days: int = 90) -> None:
        self.path = path
        self.reject_ttl_days = reject_ttl_days
        self.approved: dict[str, dict[str, Any]] = {}
        self.rejected: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.approved = dict(data.get("approved") or {})
            self.rejected = dict(data.get("rejected") or {})
        except Exception:
            self.approved = {}
            self.rejected = {}

    def is_cached_approved(self, word: str) -> dict[str, Any] | None:
        return self.approved.get(word)

    def is_cached_rejected(self, word: str, now_date: dt.date) -> bool:
        rec = self.rejected.get(word)
        if not rec:
            return False
        decided = rec.get("decided_at", "")
        try:
            d = dt.date.fromisoformat(decided[:10])
            return (now_date - d).days < self.reject_ttl_days
        except ValueError:
            return False

    def record(self, decision: AuditDecision, today_iso: str) -> None:
        scores = {
            "p_useful": decision.p_useful,
            "p_valid": decision.p_valid,
            "p_ad": decision.p_ad,
            "p_risk": decision.p_risk,
            "zone": decision.zone,
        }
        if decision.keep:
            self.approved[decision.word] = {
                "pinyin": decision.pinyin,
                "tier": decision.tier,
                "reason": decision.reason,
                **scores,
                "decided_at": today_iso,
            }
            self.rejected.pop(decision.word, None)
        else:
            self.rejected[decision.word] = {
                "reason": decision.reason,
                **scores,
                "decided_at": today_iso,
            }
            self.approved.pop(decision.word, None)

    def prune(
        self,
        now_date: dt.date,
        active_pool_words: set[str],
        master_has_word: Any = None,
        approved_dormant_ttl_days: int = 365,
    ) -> tuple[int, int]:
        """Prune expired rejected entries and long-dormant/merged approved entries so cache stays bounded."""
        pruned_rej = 0
        for w in list(self.rejected.keys()):
            if (master_has_word and master_has_word(w)) or not self.is_cached_rejected(w, now_date):
                self.rejected.pop(w, None)
                pruned_rej += 1

        pruned_app = 0
        for w in list(self.approved.keys()):
            if master_has_word and master_has_word(w):
                self.approved.pop(w, None)
                pruned_app += 1
                continue
            if w in active_pool_words:
                continue
            decided = str(self.approved[w].get("decided_at") or "")
            try:
                d = dt.date.fromisoformat(decided[:10])
                if (now_date - d).days > approved_dormant_ttl_days:
                    self.approved.pop(w, None)
                    pruned_app += 1
            except ValueError:
                self.approved.pop(w, None)
                pruned_app += 1
        return pruned_app, pruned_rej

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 2,
            "approved": dict(sorted(self.approved.items())),
            "rejected": dict(sorted(self.rejected.items())),
        }
        self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def extract_terms_and_en_from_titles(
    client: OpenAICompatClient,
    titles: list[tuple[str, str]],
    batch_size: int = 50,
    max_workers: int = 5,
) -> tuple[dict[str, set[str]], dict[str, tuple[str, set[str]]]]:
    """Round 0: Concurrently extract clean 2..8 CJK terms and 3..20 ASCII English hotwords."""
    extracted: dict[str, set[str]] = {}
    extracted_en: dict[str, tuple[str, set[str]]] = {}  # lower_code -> (CanonicalDisplay, sources)
    title_sources: dict[str, set[str]] = {}
    for title, src in titles:
        t = title.strip()
        if len(t) >= 4:
            title_sources.setdefault(t, set()).add(src)

    unique_titles = list(title_sources.keys())
    chunks = [unique_titles[i : i + batch_size] for i in range(0, len(unique_titles), batch_size)]

    def _extract_safe(ch: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        try:
            resp = client.chat_json(EXTRACT_SYSTEM_PROMPT, {"titles": ch})
            zh_items = [it for it in (resp.get("terms") or []) if isinstance(it, dict)]
            en_items = [it for it in (resp.get("en_terms") or []) if isinstance(it, dict)]
            return zh_items, en_items
        except TruncatedResponseError:
            if len(ch) <= 1:
                return [], []
            mid = len(ch) // 2
            l_zh, l_en = _extract_safe(ch[:mid])
            r_zh, r_en = _extract_safe(ch[mid:])
            return l_zh + r_zh, l_en + r_en
        except ContentRefusalError:
            if len(ch) <= 1:
                print(f"        [quarantine] dropped refused title: {ch[0][:30]!r}", flush=True)
                return [], []
            mid = len(ch) // 2
            l_zh, l_en = _extract_safe(ch[:mid])
            r_zh, r_en = _extract_safe(ch[mid:])
            return l_zh + r_zh, l_en + r_en

    def _run_chunk(
        idx_chunk: tuple[int, list[str]],
    ) -> tuple[int, list[str], list[dict[str, Any]], list[dict[str, Any]]]:
        idx, ch = idx_chunk
        zh_items, en_items = _extract_safe(ch)
        return idx, ch, zh_items, en_items

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        for idx, chunk, items, en_items in pool.map(_run_chunk, enumerate(chunks, 1)):
            cnt = 0
            en_cnt = 0
            chunk_srcs = {src for t in chunk for src in title_sources.get(t, ())}
            for item in items:
                word = str(item.get("word") or "").strip()
                if not _PURE_CJK_RE.fullmatch(word):
                    continue
                matched_sources = {
                    src for t in chunk if word in t for src in title_sources.get(t, ())
                }
                if not matched_sources:
                    matched_sources = set(list(chunk_srcs)[:2]) or {"title_extract"}
                extracted.setdefault(word, set()).update(matched_sources)
                cnt += 1
            for item in en_items:
                word = str(item.get("word") or "").strip()
                if not _PURE_EN_RE.fullmatch(word):
                    continue
                code = word.lower()
                matched_sources = {
                    src for t in chunk if code in t.lower() for src in title_sources.get(t, ())
                }
                if not matched_sources:
                    matched_sources = set(list(chunk_srcs)[:2]) or {"title_extract"}
                prev = extracted_en.get(code)
                if prev is None:
                    extracted_en[code] = (word, set(matched_sources))
                else:
                    # Prefer mixed/uppercase canonical form over all-lowercase if seen
                    best_disp = word if (prev[0].islower() and not word.islower()) else prev[0]
                    prev[1].update(matched_sources)
                    extracted_en[code] = (best_disp, prev[1])
                en_cnt += 1
            print(f"        extract batch {idx}/{len(chunks)}: +{cnt} zh, +{en_cnt} en raw terms", flush=True)
    return extracted, extracted_en


def extract_terms_from_titles(
    client: OpenAICompatClient,
    titles: list[tuple[str, str]],
    batch_size: int = 50,
    max_workers: int = 5,
) -> dict[str, set[str]]:
    """Round 0 wrapper returning CJK terms only."""
    zh, _ = extract_terms_and_en_from_titles(client, titles, batch_size=batch_size, max_workers=max_workers)
    return zh


def _format_audit_item(c: CandidateMeta) -> dict[str, Any]:
    item: dict[str, Any] = {
        "word": c.word,
        "sources": c.sources[:4],
        "mainland": c.mainland,
        "category": c.category,
    }
    if c.plan.is_monophonic and c.plan.auto_pinyin:
        item["auto_pinyin"] = c.plan.auto_pinyin
    else:
        item["char_options"] = {ch: opts for ch, opts in c.plan.char_options}
    return item


APPROVE_REASON_TAGS = frozenset({"ip", "game", "app", "tech", "slang", "person", "society"})
HIGH_VALUE_DOMAIN_TAGS = frozenset({"tech", "slang", "game", "app", "society"})
REJECT_REASON_TAGS = frozenset({
    "old_classic", "podcast", "webnovel", "fragment", "translit", "edition",
    "niche", "sentence", "region_tw", "typo", "ad_spam",
    "safety_pol", "safety_nsfw", "safety_violence", "safety_privacy",
})
VALID_REASON_TAGS = APPROVE_REASON_TAGS | REJECT_REASON_TAGS


def _normalize_tag(raw: Any) -> str:
    t = str(raw or "").strip().lower()
    if t in VALID_REASON_TAGS:
        return t
    return t[:20] if t else "other"


def _parse_score_batch(
    resp: dict[str, Any],
    batch: list[CandidateMeta],
    master: MasterLexiconIndex,
) -> dict[str, RoundScore]:
    by_word = {c.word: c for c in batch}
    out: dict[str, RoundScore] = {}
    for row in resp.get("results") or []:
        if not isinstance(row, dict):
            continue
        w = str(row.get("word") or "").strip()
        cand = by_word.get(w)
        if cand is None:
            continue
        p_useful = _clamp_prob(row.get("p_useful"), 0.0)
        p_valid = _clamp_prob(row.get("p_valid"), 0.0)
        p_ad = _clamp_prob(row.get("p_ad"), 0.0)
        p_risk = _clamp_prob(row.get("p_risk"), 0.0)
        note = _normalize_tag(row.get("tag") or row.get("note") or row.get("reason"))
        if cand.plan.is_monophonic and cand.plan.auto_pinyin:
            py = cand.plan.auto_pinyin
            ok, err = True, ""
        else:
            py = " ".join(str(row.get("pinyin") or "").strip().lower().replace("ü", "v").replace("u:", "v").split())
            ok, err = master.validate_pinyin(w, py)
        out[w] = RoundScore(
            word=w,
            p_useful=p_useful,
            p_valid=p_valid,
            p_ad=p_ad,
            p_risk=p_risk,
            pinyin=py if ok else "",
            note=note,
            pinyin_valid=ok,
            pinyin_error="" if ok else err,
        )
    # Fail-closed for any candidate omitted by the model
    for c in batch:
        if c.word not in out:
            out[c.word] = RoundScore(
                word=c.word,
                p_useful=0.0,
                p_valid=0.0,
                p_ad=0.0,
                p_risk=0.0,
                pinyin="",
                note="omitted_by_model",
                pinyin_valid=False,
                pinyin_error="omitted",
            )
    return out


def _tier_from_useful(u: float) -> str:
    if u >= 0.85:
        return "core"
    if u >= 0.70:
        return "trend"
    return "niche"


def audit_candidates_multi_round(
    candidates: list[CandidateMeta],
    master: MasterLexiconIndex,
    primary: OpenAICompatClient,
    reviewer: OpenAICompatClient | None = None,
    arbiter: OpenAICompatClient | None = None,
    batch_size: int = 35,
    max_workers: int = 5,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
) -> list[AuditDecision]:
    """
    Probability-gated 3-zone triage:
      Round 1 (Primary) -> optional Round 2 (Independent Reviewer) -> optional Round 3 (Gray-zone Arbiter).
    """

    def _run_score_batches(
        label: str,
        items: list[CandidateMeta],
        cli: OpenAICompatClient,
        prompt: str,
        extra_builder: Any = None,
    ) -> dict[str, RoundScore]:
        eff = cli.cfg.reasoning_effort.lower()
        effective_batch = batch_size if eff == "none" else min(batch_size, 10 if extra_builder else 15)
        batches = [items[i : i + effective_batch] for i in range(0, len(items), effective_batch)]
        out: dict[str, RoundScore] = {}

        def _score_safe(b: list[CandidateMeta]) -> dict[str, RoundScore]:
            payload_items = [
                extra_builder(c) if extra_builder else _format_audit_item(c) for c in b
            ]
            try:
                resp = cli.chat_json(prompt, {"candidates": payload_items})
                return _parse_score_batch(resp, b, master)
            except TruncatedResponseError:
                if len(b) <= 1:
                    raise
                mid = len(b) // 2
                left = _score_safe(b[:mid])
                left.update(_score_safe(b[mid:]))
                return left
            except ContentRefusalError:
                if len(b) <= 1:
                    w = b[0].word
                    print(f"        [quarantine] provider safety refusal on {w!r} -> p_risk=1.0", flush=True)
                    return {
                        w: RoundScore(
                            word=w,
                            p_useful=0.0,
                            p_valid=0.0,
                            p_ad=0.0,
                            p_risk=1.0,
                            pinyin="",
                            note="provider_safety_refusal",
                            pinyin_valid=False,
                            provider_refused=True,
                        )
                    }
                mid = len(b) // 2
                left = _score_safe(b[:mid])
                left.update(_score_safe(b[mid:]))
                return left

        def _work(pair: tuple[int, list[CandidateMeta]]) -> tuple[int, dict[str, RoundScore]]:
            idx, b = pair
            return idx, _score_safe(b)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            for idx, parsed in pool.map(_work, enumerate(batches, 1)):
                hi_n = sum(
                    1
                    for s in parsed.values()
                    if s.p_useful >= thresholds.r1_min_useful
                    and s.p_valid >= thresholds.r1_min_valid
                    and s.p_risk < thresholds.hard_risk_veto
                    and s.p_ad < thresholds.hard_ad_veto
                )
                print(f"        {label} batch {idx}/{len(batches)}: pass_gate {hi_n}/{len(parsed)}", flush=True)
                out.update(parsed)
        return out

    # Round 1: Primary probability scoring
    r1_map = _run_score_batches("round1", candidates, primary, PRIMARY_AUDIT_SYSTEM_PROMPT)

    # Single-model mode when HOTWORDS_REVIEWER_MODEL is empty
    if reviewer is None:
        print("        round2 skipped (no HOTWORDS_REVIEWER_MODEL configured)", flush=True)
        out_single: list[AuditDecision] = []
        for c in candidates:
            s1 = r1_map[c.word]
            risk_veto = s1.provider_refused or s1.p_risk >= thresholds.hard_risk_veto
            ad_veto = s1.p_ad >= thresholds.hard_ad_veto
            keep = (
                not risk_veto
                and not ad_veto
                and s1.pinyin_valid
                and s1.note not in REJECT_REASON_TAGS
                and s1.p_useful >= thresholds.single_min_useful
                and s1.p_valid >= thresholds.single_min_valid
                and s1.p_ad < thresholds.single_max_ad
                and s1.p_risk < thresholds.single_max_risk
            )
            reason = s1.note
            if risk_veto:
                reason = f"safety_veto:{s1.note}"
            elif ad_veto:
                reason = f"ad_veto:{s1.note}"
            elif not s1.pinyin_valid:
                reason = f"pinyin_invalid:{s1.pinyin_error}"
            out_single.append(
                AuditDecision(
                    word=c.word,
                    keep=keep,
                    pinyin=s1.pinyin if keep else "",
                    tier=_tier_from_useful(s1.p_useful),
                    reason=reason,
                    p_useful=s1.p_useful,
                    p_valid=s1.p_valid,
                    p_ad=s1.p_ad,
                    p_risk=s1.p_risk,
                    zone="veto" if (risk_veto or ad_veto) else "single",
                    safety_flag=risk_veto,
                )
            )
        return out_single

    # Filter Round 1 hard rejects before Round 2
    final: dict[str, AuditDecision] = {}
    r2_candidates: list[CandidateMeta] = []
    for c in candidates:
        s1 = r1_map[c.word]
        if s1.provider_refused or s1.p_risk >= thresholds.hard_risk_veto:
            final[c.word] = AuditDecision(
                word=c.word,
                keep=False,
                pinyin="",
                tier="niche",
                reason=f"r1_safety_veto:{s1.note}",
                p_useful=s1.p_useful,
                p_valid=s1.p_valid,
                p_ad=s1.p_ad,
                p_risk=s1.p_risk,
                zone="veto",
                safety_flag=True,
            )
        elif s1.p_ad >= thresholds.hard_ad_veto:
            final[c.word] = AuditDecision(
                word=c.word,
                keep=False,
                pinyin="",
                tier="niche",
                reason=f"r1_ad_veto:{s1.note}",
                p_useful=s1.p_useful,
                p_valid=s1.p_valid,
                p_ad=s1.p_ad,
                p_risk=s1.p_risk,
                zone="veto",
            )
        elif s1.p_useful < thresholds.r1_min_useful or s1.p_valid < thresholds.r1_min_valid:
            final[c.word] = AuditDecision(
                word=c.word,
                keep=False,
                pinyin="",
                tier="niche",
                reason=f"r1_red:{s1.note}",
                p_useful=s1.p_useful,
                p_valid=s1.p_valid,
                p_ad=s1.p_ad,
                p_risk=s1.p_risk,
                zone="red",
            )
        else:
            r2_candidates.append(c)

    # Round 2: Independent cross-family reviewer
    r2_map = (
        _run_score_batches("round2", r2_candidates, reviewer, REVIEWER_AUDIT_SYSTEM_PROMPT)
        if r2_candidates
        else {}
    )

    # 3-zone routing (GREEN / RED / GRAY)
    gray_zone: list[CandidateMeta] = []
    green_cnt = 0
    red_cnt = 0
    veto_cnt = 0

    for c in r2_candidates:
        s1 = r1_map[c.word]
        s2 = r2_map[c.word]

        u_mean = round(0.4 * s1.p_useful + 0.6 * s2.p_useful, 3)
        v_mean = round(0.4 * s1.p_valid + 0.6 * s2.p_valid, 3)
        u_min = min(s1.p_useful, s2.p_useful)
        v_min = min(s1.p_valid, s2.p_valid)
        ad_max = max(s1.p_ad, s2.p_ad)
        risk_max = max(s1.p_risk, s2.p_risk)
        spread = max(abs(s1.p_useful - s2.p_useful), abs(s1.p_valid - s2.p_valid))

        # 1. Hard vetoes (safety or ad)
        if s2.provider_refused or risk_max >= thresholds.hard_risk_veto:
            veto_cnt += 1
            final[c.word] = AuditDecision(
                word=c.word,
                keep=False,
                pinyin="",
                tier="niche",
                reason=f"r2_safety_veto:{s2.note}",
                p_useful=u_mean,
                p_valid=v_mean,
                p_ad=ad_max,
                p_risk=risk_max,
                zone="veto",
                safety_flag=True,
            )
            continue
        if ad_max >= thresholds.hard_ad_veto:
            veto_cnt += 1
            final[c.word] = AuditDecision(
                word=c.word,
                keep=False,
                pinyin="",
                tier="niche",
                reason=f"r2_ad_veto:{s2.note}",
                p_useful=u_mean,
                p_valid=v_mean,
                p_ad=ad_max,
                p_risk=risk_max,
                zone="veto",
            )
            continue

        # 2. RED zone (clearly low usefulness/validity -> reject without Round 3)
        if (
            u_mean < thresholds.red_useful_mean
            or v_mean < thresholds.red_valid_mean
            or s2.p_useful < thresholds.red_r2_min_useful
            or s2.p_valid < thresholds.red_r2_min_valid
        ):
            red_cnt += 1
            final[c.word] = AuditDecision(
                word=c.word,
                keep=False,
                pinyin="",
                tier="niche",
                reason=f"red:{s2.note or s1.note}",
                p_useful=u_mean,
                p_valid=v_mean,
                p_ad=ad_max,
                p_risk=risk_max,
                zone="red",
            )
            continue

        # 3. GREEN zone (high consensus, low ad/risk, exact pinyin agreement, no reject tag -> auto-approve!)
        pinyin_agree = s1.pinyin_valid and s2.pinyin_valid and (s1.pinyin == s2.pinyin)
        no_reject_tag = (s1.note not in REJECT_REASON_TAGS) and (s2.note not in REJECT_REASON_TAGS)
        if (
            pinyin_agree
            and no_reject_tag
            and u_mean >= thresholds.green_useful_mean
            and v_mean >= thresholds.green_valid_mean
            and u_min >= thresholds.green_useful_min
            and v_min >= thresholds.green_valid_min
            and ad_max < thresholds.green_max_ad
            and risk_max < thresholds.green_max_risk
            and spread < thresholds.max_spread_before_arbiter
        ):
            green_cnt += 1
            final[c.word] = AuditDecision(
                word=c.word,
                keep=True,
                pinyin=s2.pinyin,
                tier=_tier_from_useful(u_mean),
                reason=s2.note or s1.note,
                p_useful=u_mean,
                p_valid=v_mean,
                p_ad=ad_max,
                p_risk=risk_max,
                zone="green",
            )
            continue

        # 4. GRAY zone (borderline niche/ad/risk, wide model spread, or pinyin conflict)
        gray_zone.append(c)

    print(
        f"        3-zone triage: green={green_cnt}, red={red_cnt}, veto={veto_cnt}, gray={len(gray_zone)}",
        flush=True,
    )

    # Round 3: Gray-zone Arbiter (3-model median + 2-of-3 pinyin consensus; fail-closed if no arbiter)
    if gray_zone:
        if arbiter is None:
            for c in gray_zone:
                s1, s2 = r1_map[c.word], r2_map[c.word]
                u_mean = round(0.4 * s1.p_useful + 0.6 * s2.p_useful, 3)
                v_mean = round(0.4 * s1.p_valid + 0.6 * s2.p_valid, 3)
                ad_max = max(s1.p_ad, s2.p_ad)
                risk_max = max(s1.p_risk, s2.p_risk)
                why = (
                    f"gray_pinyin_conflict:{s1.pinyin}!={s2.pinyin}"
                    if s1.pinyin != s2.pinyin
                    else f"gray_fail_closed:{s2.note or s1.note}"
                )
                final[c.word] = AuditDecision(
                    word=c.word,
                    keep=False,
                    pinyin="",
                    tier="niche",
                    reason=why,
                    p_useful=u_mean,
                    p_valid=v_mean,
                    p_ad=ad_max,
                    p_risk=risk_max,
                    zone="gray_rejected",
                )
        else:
            def _build_gray_item(c: CandidateMeta) -> dict[str, Any]:
                item = _format_audit_item(c)
                s1, s2 = r1_map[c.word], r2_map[c.word]
                item["round1"] = {
                    "p_useful": s1.p_useful,
                    "p_valid": s1.p_valid,
                    "p_ad": s1.p_ad,
                    "p_risk": s1.p_risk,
                    "pinyin": s1.pinyin,
                    "note": s1.note,
                }
                item["round2"] = {
                    "p_useful": s2.p_useful,
                    "p_valid": s2.p_valid,
                    "p_ad": s2.p_ad,
                    "p_risk": s2.p_risk,
                    "pinyin": s2.pinyin,
                    "note": s2.note,
                }
                return item

            r3_map = _run_score_batches(
                "round3_gray", gray_zone, arbiter, ARBITER_SYSTEM_PROMPT, extra_builder=_build_gray_item
            )
            gray_ok = 0
            for c in gray_zone:
                s1, s2, s3 = r1_map[c.word], r2_map[c.word], r3_map[c.word]
                med_u = round(statistics.median([s1.p_useful, s2.p_useful, s3.p_useful]), 3)
                med_v = round(statistics.median([s1.p_valid, s2.p_valid, s3.p_valid]), 3)
                med_ad = round(statistics.median([s1.p_ad, s2.p_ad, s3.p_ad]), 3)
                max_risk = max(s1.p_risk, s2.p_risk, s3.p_risk)

                if s3.provider_refused or max_risk >= thresholds.arb_max_risk:
                    final[c.word] = AuditDecision(
                        word=c.word,
                        keep=False,
                        pinyin="",
                        tier="niche",
                        reason=f"gray_safety_veto:{s3.note}",
                        p_useful=med_u,
                        p_valid=med_v,
                        p_ad=med_ad,
                        p_risk=max_risk,
                        zone="veto",
                        safety_flag=True,
                    )
                    continue

                max_ad = max(s1.p_ad, s2.p_ad, s3.p_ad)
                if max_ad >= thresholds.hard_ad_veto:
                    final[c.word] = AuditDecision(
                        word=c.word,
                        keep=False,
                        pinyin="",
                        tier="niche",
                        reason=f"gray_ad_veto:{s3.note}",
                        p_useful=med_u,
                        p_valid=med_v,
                        p_ad=max_ad,
                        p_risk=max_risk,
                        zone="veto",
                    )
                    continue

                # Resolve pinyin by 2-of-3 consensus (for monophonic words, all valid agree)
                resolved_py = ""
                if c.plan.is_monophonic and c.plan.auto_pinyin:
                    resolved_py = c.plan.auto_pinyin
                else:
                    votes: dict[str, int] = {}
                    for sc in (s1, s2, s3):
                        if sc.pinyin_valid and sc.pinyin:
                            votes[sc.pinyin] = votes.get(sc.pinyin, 0) + 1
                    best_py, best_cnt = max(votes.items(), key=lambda kv: kv[1]) if votes else ("", 0)
                    if best_cnt >= 2:
                        resolved_py = best_py

                reject_tag_votes = sum(1 for sc in (s1, s2, s3) if sc.note in REJECT_REASON_TAGS)
                tag_ok = reject_tag_votes < 2 and (s3.note not in REJECT_REASON_TAGS)
                score_ok = (
                    (med_u >= thresholds.arb_median_useful and med_v >= thresholds.arb_median_valid)
                    or (
                        med_u >= thresholds.arb_high_valid_useful
                        and med_v >= thresholds.arb_high_valid_min
                        and s3.note in APPROVE_REASON_TAGS
                    )
                )
                keep = (
                    bool(resolved_py)
                    and tag_ok
                    and score_ok
                    and med_ad < thresholds.arb_median_max_ad
                    and max_risk < thresholds.arb_max_risk
                )
                if keep:
                    gray_ok += 1
                    final[c.word] = AuditDecision(
                        word=c.word,
                        keep=True,
                        pinyin=resolved_py,
                        tier=_tier_from_useful(med_u),
                        reason=f"gray_ok:{s3.note}",
                        p_useful=med_u,
                        p_valid=med_v,
                        p_ad=med_ad,
                        p_risk=max_risk,
                        zone="gray_approved",
                    )
                else:
                    why = "gray_pinyin_no_consensus" if not resolved_py else f"gray_rej:{s3.note}"
                    final[c.word] = AuditDecision(
                        word=c.word,
                        keep=False,
                        pinyin="",
                        tier="niche",
                        reason=why,
                        p_useful=med_u,
                        p_valid=med_v,
                        p_ad=med_ad,
                        p_risk=max_risk,
                        zone="gray_rejected",
                    )
            print(f"        round3 gray resolved: approved={gray_ok}/{len(gray_zone)}", flush=True)

    return [final[c.word] for c in candidates]


@dataclass
class EnCandidateMeta:
    code: str  # lowercase pure ASCII letters (3..20)
    display: str  # initial observed casing (e.g. ComfyUI)
    sources: list[str]
    category: str


EN_AUDIT_SYSTEM_PROMPT = """你是中文拼音输入法（「松烟拼音」）中英混输英文热词库审校官。词库面向追求纯净无噪的中文用户，只放行中文圈真正高频直接打英文的当代新词/专名（模型名、开源工具、硬件/科技品牌、热门游戏/IP、跨界热词）。

对每个候选英文词输出 4 个校准概率（0.00 到 1.00，保留两位小数）、标准大小写 `canonical`（必须与输入 `code` 忽略大小写完全一致，如 `comfyui` -> `ComfyUI`、`vllm` -> `vLLM`、`labubu` -> `Labubu`、`qwen` -> `Qwen`）和固定短标签 `tag`：
1. `p_useful`（中文用户中英混输打该词的价值）：
   - 0.85~1.00：中文科技/AI/极客/游戏/潮流圈高频新词与知名产品（如 Qwen、MiniMax、ComfyUI、vLLM、Ollama、Windsurf、Ghostty、Labubu、Sora、Kling、Silksong、Midjourney、Cursor、Manus、Raycast、Typst）
   - 0.65~0.84：有明确中文开发者或玩家受众的知名开源工具、新模型、热门独立游戏/动漫/品牌英文名
   - 0.00~0.35（拒收）：极冷门 GitHub 个人小仓库名、随机缩写、股票代码、纯海外地方梗、普通英文常用词（普通词已有 7.6 万主英词库）
2. `p_valid`（词形规范度）：
   - 0.85~1.00：拼写准确、无错字、大小写规范的独立英文专名（3..20 纯英文字母）
   - 0.00~0.35（拒收）：拼写错误、截断残片、人名隐私、含垃圾字符
3. `p_ad`（广告/买量推广概率）：
   - 0.55~1.00：明显博彩、网贷、营销推广、买量小游戏名
4. `p_risk`（安全合规风险概率）：
   - 0.45~1.00：涉政敏感、色情低俗、暴力犯罪、普通人隐私
5. `tag`：
   - 收录类：`tech`、`game`、`ip`、`app`、`brand`、`slang`
   - 拒收类：`niche`、`fragment`、`typo`、`ad_spam`、`safety_pol`、`safety_nsfw`、`safety_violence`、`safety_privacy`

输出严格 JSON：
{"results": [{"code": "comfyui", "canonical": "ComfyUI", "p_useful": 0.90, "p_valid": 0.96, "p_ad": 0.01, "p_risk": 0.00, "tag": "tech"}]}"""


def _parse_en_score_batch(
    resp: dict[str, Any],
    batch: list[EnCandidateMeta],
) -> dict[str, RoundScore]:
    by_code = {c.code: c for c in batch}
    out: dict[str, RoundScore] = {}
    for row in resp.get("results") or []:
        if not isinstance(row, dict):
            continue
        raw_code = str(row.get("code") or row.get("word") or "").strip().lower()
        cand = by_code.get(raw_code)
        if cand is None:
            continue
        canonical = str(row.get("canonical") or cand.display).strip()
        ok = bool(_PURE_EN_RE.fullmatch(canonical)) and canonical.lower() == cand.code
        out[cand.code] = RoundScore(
            word=cand.code,
            p_useful=_clamp_prob(row.get("p_useful"), 0.0),
            p_valid=_clamp_prob(row.get("p_valid"), 0.0),
            p_ad=_clamp_prob(row.get("p_ad"), 0.0),
            p_risk=_clamp_prob(row.get("p_risk"), 0.0),
            pinyin=canonical if ok else "",
            note=_normalize_tag(row.get("tag") or row.get("note") or row.get("reason")),
            pinyin_valid=ok,
            pinyin_error="" if ok else "canonical_mismatch",
        )
    for c in batch:
        if c.code not in out:
            out[c.code] = RoundScore(
                word=c.code,
                p_useful=0.0,
                p_valid=0.0,
                p_ad=0.0,
                p_risk=0.0,
                pinyin="",
                note="omitted_by_model",
                pinyin_valid=False,
                pinyin_error="omitted",
            )
    return out


def audit_en_candidates_multi_round(
    candidates: list[EnCandidateMeta],
    primary: OpenAICompatClient,
    reviewer: OpenAICompatClient | None = None,
    arbiter: OpenAICompatClient | None = None,
    batch_size: int = 35,
    max_workers: int = 5,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
) -> list[AuditDecision]:
    """3-model probability-gated audit for English mixed-input hotwords (stores canonical casing in decision.pinyin)."""
    if not candidates:
        return []

    def _run_en_batches(
        label: str,
        items: list[EnCandidateMeta],
        cli: OpenAICompatClient,
        extra_builder: Any = None,
    ) -> dict[str, RoundScore]:
        eff = cli.cfg.reasoning_effort.lower()
        effective_batch = batch_size if eff == "none" else min(batch_size, 10 if extra_builder else 15)
        batches = [items[i : i + effective_batch] for i in range(0, len(items), effective_batch)]
        out: dict[str, RoundScore] = {}

        def _score_safe(b: list[EnCandidateMeta]) -> dict[str, RoundScore]:
            payload_items = [
                extra_builder(c)
                if extra_builder
                else {"code": c.code, "display": c.display, "sources": c.sources[:4], "category": c.category}
                for c in b
            ]
            try:
                resp = cli.chat_json(EN_AUDIT_SYSTEM_PROMPT, {"candidates": payload_items})
                return _parse_en_score_batch(resp, b)
            except TruncatedResponseError:
                if len(b) <= 1:
                    raise
                mid = len(b) // 2
                left = _score_safe(b[:mid])
                left.update(_score_safe(b[mid:]))
                return left
            except ContentRefusalError:
                if len(b) <= 1:
                    w = b[0].code
                    print(f"        [quarantine:en] provider safety refusal on {w!r} -> p_risk=1.0", flush=True)
                    return {
                        w: RoundScore(
                            word=w,
                            p_useful=0.0,
                            p_valid=0.0,
                            p_ad=0.0,
                            p_risk=1.0,
                            pinyin="",
                            note="provider_safety_refusal",
                            pinyin_valid=False,
                            provider_refused=True,
                        )
                    }
                mid = len(b) // 2
                left = _score_safe(b[:mid])
                left.update(_score_safe(b[mid:]))
                return left

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            for idx, parsed in pool.map(lambda p: (p[0], _score_safe(p[1])), enumerate(batches, 1)):
                hi_n = sum(
                    1
                    for s in parsed.values()
                    if s.p_useful >= thresholds.r1_min_useful
                    and s.p_valid >= thresholds.r1_min_valid
                    and s.p_risk < thresholds.hard_risk_veto
                    and s.p_ad < thresholds.hard_ad_veto
                )
                print(f"        en_{label} batch {idx}/{len(batches)}: pass_gate {hi_n}/{len(parsed)}", flush=True)
                out.update(parsed)
        return out

    r1_map = _run_en_batches("round1", candidates, primary)
    if reviewer is None:
        out_single: list[AuditDecision] = []
        for c in candidates:
            s1 = r1_map[c.code]
            keep = (
                s1.pinyin_valid
                and not s1.provider_refused
                and s1.note not in REJECT_REASON_TAGS
                and s1.p_useful >= thresholds.single_min_useful
                and s1.p_valid >= thresholds.single_min_valid
                and s1.p_ad < thresholds.single_max_ad
                and s1.p_risk < thresholds.single_max_risk
            )
            out_single.append(
                AuditDecision(
                    word=c.code,
                    keep=keep,
                    pinyin=s1.pinyin if keep else "",
                    tier=_tier_from_useful(s1.p_useful) if keep else "niche",
                    reason=s1.note,
                    p_useful=s1.p_useful,
                    p_valid=s1.p_valid,
                    p_ad=s1.p_ad,
                    p_risk=s1.p_risk,
                    zone="single",
                    safety_flag=s1.provider_refused or s1.p_risk >= thresholds.hard_risk_veto,
                )
            )
        return out_single

    final: dict[str, AuditDecision] = {}
    r2_cands: list[EnCandidateMeta] = []
    for c in candidates:
        s1 = r1_map[c.code]
        if s1.provider_refused or s1.p_risk >= thresholds.hard_risk_veto:
            final[c.code] = AuditDecision(c.code, False, "", "niche", f"r1_safety_veto:{s1.note}", s1.p_useful, s1.p_valid, s1.p_ad, s1.p_risk, "veto", True)
        elif s1.p_ad >= thresholds.hard_ad_veto:
            final[c.code] = AuditDecision(c.code, False, "", "niche", f"r1_ad_veto:{s1.note}", s1.p_useful, s1.p_valid, s1.p_ad, s1.p_risk, "veto")
        elif s1.p_useful < thresholds.r1_min_useful or s1.p_valid < thresholds.r1_min_valid:
            final[c.code] = AuditDecision(c.code, False, "", "niche", f"r1_red:{s1.note}", s1.p_useful, s1.p_valid, s1.p_ad, s1.p_risk, "red")
        else:
            r2_cands.append(c)

    r2_map = _run_en_batches("round2", r2_cands, reviewer) if r2_cands else {}
    gray_zone: list[EnCandidateMeta] = []
    for c in r2_cands:
        s1, s2 = r1_map[c.code], r2_map[c.code]
        u_mean = round(0.4 * s1.p_useful + 0.6 * s2.p_useful, 3)
        v_mean = round(0.4 * s1.p_valid + 0.6 * s2.p_valid, 3)
        u_min, v_min = min(s1.p_useful, s2.p_useful), min(s1.p_valid, s2.p_valid)
        ad_max, risk_max = max(s1.p_ad, s2.p_ad), max(s1.p_risk, s2.p_risk)
        spread = max(abs(s1.p_useful - s2.p_useful), abs(s1.p_valid - s2.p_valid))

        if s2.provider_refused or risk_max >= thresholds.hard_risk_veto:
            final[c.code] = AuditDecision(c.code, False, "", "niche", f"r2_safety_veto:{s2.note}", u_mean, v_mean, ad_max, risk_max, "veto", True)
            continue
        if ad_max >= thresholds.hard_ad_veto:
            final[c.code] = AuditDecision(c.code, False, "", "niche", f"r2_ad_veto:{s2.note}", u_mean, v_mean, ad_max, risk_max, "veto")
            continue
        if (
            u_mean < thresholds.red_useful_mean
            or v_mean < thresholds.red_valid_mean
            or s2.p_useful < thresholds.red_r2_min_useful
            or s2.p_valid < thresholds.red_r2_min_valid
        ):
            final[c.code] = AuditDecision(c.code, False, "", "niche", f"red:{s2.note or s1.note}", u_mean, v_mean, ad_max, risk_max, "red")
            continue

        no_reject_tag = (s1.note not in REJECT_REASON_TAGS) and (s2.note not in REJECT_REASON_TAGS)
        if (
            s2.pinyin_valid
            and no_reject_tag
            and u_mean >= thresholds.green_useful_mean
            and v_mean >= thresholds.green_valid_mean
            and u_min >= thresholds.green_useful_min
            and v_min >= thresholds.green_valid_min
            and ad_max < thresholds.green_max_ad
            and risk_max < thresholds.green_max_risk
            and spread < thresholds.max_spread_before_arbiter
        ):
            final[c.code] = AuditDecision(c.code, True, s2.pinyin, _tier_from_useful(u_mean), s2.note or s1.note, u_mean, v_mean, ad_max, risk_max, "green")
            continue
        gray_zone.append(c)

    if gray_zone:
        if arbiter is None:
            for c in gray_zone:
                s1, s2 = r1_map[c.code], r2_map[c.code]
                u_mean = round(0.4 * s1.p_useful + 0.6 * s2.p_useful, 3)
                v_mean = round(0.4 * s1.p_valid + 0.6 * s2.p_valid, 3)
                final[c.code] = AuditDecision(c.code, False, "", "niche", f"gray_fail_closed:{s2.note or s1.note}", u_mean, v_mean, max(s1.p_ad, s2.p_ad), max(s1.p_risk, s2.p_risk), "gray_rejected")
        else:
            def _en_gray_item(c: EnCandidateMeta) -> dict[str, Any]:
                s1, s2 = r1_map[c.code], r2_map[c.code]
                return {
                    "code": c.code,
                    "display": c.display,
                    "sources": c.sources[:4],
                    "category": c.category,
                    "round1": {"p_useful": s1.p_useful, "p_valid": s1.p_valid, "p_ad": s1.p_ad, "p_risk": s1.p_risk, "canonical": s1.pinyin, "tag": s1.note},
                    "round2": {"p_useful": s2.p_useful, "p_valid": s2.p_valid, "p_ad": s2.p_ad, "p_risk": s2.p_risk, "canonical": s2.pinyin, "tag": s2.note},
                }

            r3_map = _run_en_batches("round3_gray", gray_zone, arbiter, extra_builder=_en_gray_item)
            for c in gray_zone:
                s1, s2, s3 = r1_map[c.code], r2_map[c.code], r3_map[c.code]
                med_u = round(statistics.median([s1.p_useful, s2.p_useful, s3.p_useful]), 3)
                med_v = round(statistics.median([s1.p_valid, s2.p_valid, s3.p_valid]), 3)
                med_ad = round(statistics.median([s1.p_ad, s2.p_ad, s3.p_ad]), 3)
                max_risk = max(s1.p_risk, s2.p_risk, s3.p_risk)
                max_ad = max(s1.p_ad, s2.p_ad, s3.p_ad)
                if s3.provider_refused or max_risk >= thresholds.arb_max_risk:
                    final[c.code] = AuditDecision(c.code, False, "", "niche", f"gray_safety_veto:{s3.note}", med_u, med_v, med_ad, max_risk, "veto", True)
                    continue
                if max_ad >= thresholds.hard_ad_veto:
                    final[c.code] = AuditDecision(c.code, False, "", "niche", f"gray_ad_veto:{s3.note}", med_u, med_v, max_ad, max_risk, "veto")
                    continue
                canonical = s3.pinyin if s3.pinyin_valid else (s2.pinyin if s2.pinyin_valid else s1.pinyin)
                reject_tag_votes = sum(1 for sc in (s1, s2, s3) if sc.note in REJECT_REASON_TAGS)
                tag_ok = reject_tag_votes < 2 and (s3.note not in REJECT_REASON_TAGS)
                score_ok = (med_u >= thresholds.arb_median_useful and med_v >= thresholds.arb_median_valid) or (
                    med_u >= thresholds.arb_high_valid_useful and med_v >= thresholds.arb_high_valid_min and s3.note in APPROVE_REASON_TAGS
                )
                keep = bool(canonical) and tag_ok and score_ok and med_ad < thresholds.arb_median_max_ad and max_risk < thresholds.arb_max_risk
                final[c.code] = AuditDecision(
                    word=c.code,
                    keep=keep,
                    pinyin=canonical if keep else "",
                    tier=_tier_from_useful(med_u) if keep else "niche",
                    reason=f"gray_ok:{s3.note}" if keep else f"gray_rej:{s3.note}",
                    p_useful=med_u,
                    p_valid=med_v,
                    p_ad=med_ad,
                    p_risk=max_risk,
                    zone="gray_approved" if keep else "gray_rejected",
                )

    return [final[c.code] for c in candidates]
