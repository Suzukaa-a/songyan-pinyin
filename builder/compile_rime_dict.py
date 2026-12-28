"""
Songyan Pinyin Rime Package Compiler (GPL-3.0-only).

Assembles a complete, self-contained, Android/iOS/Desktop-ready `songyan-pinyin` Rime package
from calibrated lexicon JSON files and the static schema sources under `schema/`:

  - Copies full Pinyin, three Double Pinyin layouts, Jyutping and the English dependency,
    `songyan_base.yaml`, `songyan_algebra.yaml`, `songyan_symbols.yaml`,
    `songyan_app_settings.yaml`, `default.yaml`, `manifest.yaml`,
    `songyan_pinyin.dict.yaml`, `songyan_en.dict.yaml`, `dicts/songyan_en.dict.yaml`,
    `lua/songyan_date.lua`, and `opencc/songyan_emoji.{json,txt}`.
  - Exports calibrated two-tier Chinese dictionaries (`W = clamp(c * f^alpha, 1, w_max)`),
    both enabled by default in `songyan_pinyin.dict.yaml`:
      - `dicts/songyan_base.dict.yaml`   (core lexicon: all single chars + high-frequency words/phrases)
      - `dicts/songyan_extend.dict.yaml` (extended lexicon: full minus base; users on low-RAM
                                          devices can comment out `- dicts/songyan_extend` and redeploy)
  - Preserves the commented `dicts/songyan_yue` slot in `songyan_pinyin.dict.yaml` for future
    toggleable Cantonese expansion.

Usage:
  python3 builder/compile_rime_dict.py \
      --lexicon path/to/v4_lexicon_standard.json \
      --base-lexicon path/to/v4_lexicon_lite.json \
      --out-dir dist/songyan-pinyin \
      --alpha 1.35 --w-max 10000000 \
      --edge-penalty -8.0 --no-model-edge-penalty -5.0
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SCHEMA_DIR = ROOT / "schema"


# High-frequency everyday function phrases whose component characters are so frequent
# individually that unsupervised PMI pruning can drop them (e.g. `是的` = `是` + `的`).
# Always ensure they exist in `dicts/songyan_base.dict.yaml` with clean weights.
ESSENTIAL_FUNCTION_PHRASES: list[tuple[str, str, int]] = [
    ("是的", "shi de", 50000),
    ("在的", "zai de", 4000),
    ("行的", "xing de", 2000),
    ("没的", "mei de", 1500),
    ("能的", "neng de", 1500),
]

# Legitimate spoken colloquial compounds and secondary-reading phrases kept usable
# even after demoting inflated single-character secondary heteronyms (`那/nei`, `的/di`, etc.).
ESSENTIAL_SPOKEN_COMPOUNDS: list[tuple[str, str, int]] = [
    ("那边", "nei bian", 150),
    ("那个", "nei ge", 300),
    ("那些", "nei xie", 200),
    ("那里", "nei li", 200),
    ("这边", "zhei bian", 200),
    ("这个", "zhei ge", 400),
    ("这些", "zhei xie", 200),
    ("这里", "zhei li", 200),
    ("哪个", "nei ge", 200),
    ("哪些", "nei xie", 150),
    ("哪里", "nei li", 150),
    ("的士", "di shi", 200),
    ("打的", "da di", 200),
    ("打的去", "da di qu", 40),
    ("打的回家", "da di hui jia", 30),
    ("打的回去", "da di hui qu", 15),
    ("得换", "dei huan", 20),
    ("说服", "shui fu", 1500),
    ("关卡", "guan ka", 1500),
    ("落枕", "lao zhen", 600),
    ("和稀泥", "huo xi ni", 600),
    ("单于", "chan yu", 400),
    ("行高", "hang gao", 1500),
    ("命令行", "ming ling hang", 1200),
    ("没收", "mo shou", 1500),
    ("出没", "chu mo", 1200),
    ("没落", "mo luo", 1000),
    ("了却", "liao que", 800),
    ("卡壳", "qia ke", 800),
    ("哨卡", "shao qia", 600),
    ("呢子", "ni zi", 600),
    ("阿谀", "e yu", 600),
]

# Only extend attested phrases. Replacing every 那 or 哪 would also introduce
# unrelated readings for place names and for the sentence-final particle 哪.
SPOKEN_FIRST_SYLLABLES = (
    ("na", "nei", (
        ("那天", "tian"), ("哪天", "tian"), ("那次", "ci"), ("哪次", "ci"),
        ("那会", "hui"), ("那会儿", "hui er"),
        ("那几个", "ji ge"), ("哪几个", "ji ge"),
        ("那几天", "ji tian"), ("哪几天", "ji tian"),
        ("那个人", "ge ren"), ("哪个人", "ge ren"),
        ("那个时候", "ge shi hou"), ("哪个时候", "ge shi hou"),
    )),
    ("zhe", "zhei", (
        ("这次", "ci"), ("这会", "hui"), ("这会儿", "hui er"),
        ("这几个", "ji ge"), ("这几天", "ji tian"),
        ("这个人", "ge ren"), ("这个时候", "ge shi hou"),
    )),
)

# Some corpus rows inherited the most common reading of an isolated character.
# Match complete phrases and their observed syllables. A character substitution
# would also change legitimate readings such as 还得, 重新, 行李 and 长安.
COMPOUND_READING_CORRECTIONS = (
    ("行家", "xing jia", "hang jia"),
    ("行情", "xing qing", "hang qing"),
    ("行长", "xing zhang", "hang zhang"),
    ("银行行长", "yin hang xing zhang", "yin hang hang zhang"),
    ("支行", "zhi xing", "zhi hang"),
    ("行距", "xing ju", "hang ju"),
    ("行间距", "xing jian ju", "hang jian ju"),
    ("换行符", "huan xing fu", "huan hang fu"),
    ("自动换行", "zi dong huan xing", "zi dong huan hang"),
    ("回车换行", "hui che huan xing", "hui che huan hang"),
    ("另起一行", "ling qi yi xing", "ling qi yi hang"),
    ("得到", "dei dao", "de dao"),
    ("乐坛", "le tan", "yue tan"),
    ("乐迷", "le mi", "yue mi"),
    ("乐感", "le gan", "yue gan"),
    ("乐手", "le shou", "yue shou"),
    ("乐理", "le li", "yue li"),
    ("乐谱", "le pu", "yue pu"),
    ("乐团", "le tuan", "yue tuan"),
    ("乐评", "le ping", "yue ping"),
    ("乐评人", "le ping ren", "yue ping ren"),
    ("重物", "chong wu", "zhong wu"),
    ("重罚", "chong fa", "zhong fa"),
    ("重创", "chong chuang", "zhong chuang"),
    ("重工业", "chong gong ye", "zhong gong ye"),
    ("重口味", "chong kou wei", "zhong kou wei"),
    ("重感冒", "chong gan mao", "zhong gan mao"),
    ("重灾区", "chong zai qu", "zhong zai qu"),
    ("长高", "chang gao", "zhang gao"),
    ("长痘", "chang dou", "zhang dou"),
    ("长肉", "chang rou", "zhang rou"),
    ("长这样", "chang zhe yang", "zhang zhe yang"),
    ("长啥样", "chang sha yang", "zhang sha yang"),
    ("长高了", "chang gao le", "zhang gao le"),
    ("长痘痘", "chang dou dou", "zhang dou dou"),
    ("市场行情", "shi chang xing qing", "shi chang hang qing"),
    ("价格行情", "jia ge xing qing", "jia ge hang qing"),
    ("抽调", "chou tiao", "chou diao"),
    ("调岗", "tiao gang", "diao gang"),
    ("藏区", "cang qu", "zang qu"),
    ("藏语", "cang yu", "zang yu"),
    ("奇数", "qi shu", "ji shu"),
    ("奇偶", "qi ou", "ji ou"),
    ("奇偶性", "qi ou xing", "ji ou xing"),
    ("屏息", "ping xi", "bing xi"),
    ("重音", "chong yin", "zhong yin"),
    ("重达", "chong da", "zhong da"),
    ("重则", "chong ze", "zhong ze"),
    ("重兵", "chong bing", "zhong bing"),
    ("重击", "chong ji", "zhong ji"),
    ("重炮手", "chong pao shou", "zhong pao shou"),
    ("野战重炮", "ye zhan chong pao", "ye zhan zhong pao"),
    ("重口", "chong kou", "zhong kou"),
)

# A surname can differ from the isolated character's most frequent reading.
# Keep familiar spellings available and only extend complete names in the source.
SURNAME_READINGS = (
    ("曾志伟", "ceng zhi wei", "zeng zhi wei"),
    ("曾宝仪", "ceng bao yi", "zeng bao yi"),
    ("曾之乔", "ceng zhi qiao", "zeng zhi qiao"),
    ("曾少宗", "ceng shao zong", "zeng shao zong"),
    ("曾荫权", "ceng yin quan", "zeng yin quan"),
    ("曾纪泽", "ceng ji ze", "zeng ji ze"),
    ("曾昭抡", "ceng zhao lun", "zeng zhao lun"),
    ("曾建徽", "ceng jian hui", "zeng jian hui"),
    ("曾士峨", "ceng shi e", "zeng shi e"),
    ("曾泽生", "ceng ze sheng", "zeng ze sheng"),
    ("曾衍东", "ceng yan dong", "zeng yan dong"),
    ("单田芳", "dan tian fang", "shan tian fang"),
    ("单雄信", "dan xiong xin", "shan xiong xin"),
    ("单之蔷", "dan zhi qiang", "shan zhi qiang"),
    ("仇兆鳌", "chou zhao ao", "qiu zhao ao"),
)

# A lone specialist label can hide the common sense. 重炮 means heavy
# artillery (zhong) or a pair of stacked cannons in Chinese chess (chong).
SPECIALIST_READINGS = (
    ("重炮", "zhong pao", "chong pao"),
)

# The corpus also stores longer phrases as independent entries. Only propagate
# readings with enough context to survive those boundaries. In particular,
# 行情, 抽调 and 藏区 can straddle words in 执行情况, 生抽调味 and 冷藏区.
PHRASE_READING_CUES = {
    ("差异", "ci yi"): "cha yi",
    ("偏差", "pian chai"): "pian cha",
    ("顺差", "shun chai"): "shun cha",
    ("逆差", "ni chai"): "ni cha",
    ("时差", "shi chai"): "shi cha",
    ("差额", "chai e"): "cha e",
    ("差错", "chai cuo"): "cha cuo",
    ("参差", "can ci"): "cen ci",
    ("参差", "shen ci"): "cen ci",
    ("参差", "can cha"): "cen ci",
    ("参差", "cen cha"): "cen ci",
    ("咋办", "ze ban"): "za ban",
    ("咋样", "ze yang"): "za yang",
    ("俩人", "liang ren"): "lia ren",
    ("俩字", "liang zi"): "lia zi",
    ("俩月", "liang yue"): "lia yue",
    ("俩小时", "liang xiao shi"): "lia xiao shi",
    ("涂抹", "tu ma"): "tu mo",
    ("伺机", "ci ji"): "si ji",
    ("弄堂", "nong tang"): "long tang",
    ("藏獒", "cang ao"): "zang ao",
    ("藏红花", "cang hong hua"): "zang hong hua",
    ("藏传佛教", "cang chuan fo jiao"): "zang chuan fo jiao",
    ("东躲西藏", "dong duo xi zang"): "dong duo xi cang",
    ("重头戏", "chong tou xi"): "zhong tou xi",
    ("重男轻女", "chong nan qing nv"): "zhong nan qing nv",
    ("重拳", "chong quan"): "zhong quan",
    ("重武器", "chong wu qi"): "zhong wu qi",
    ("曾祖", "ceng zu"): "zeng zu",
    ("曾孙", "ceng sun"): "zeng sun",
    ("阿谀", "a yu"): "e yu",
    ("获得", "huo dei"): "huo de",
    ("得不到", "dei bu dao"): "de bu dao",
    ("得到了", "dei dao le"): "de dao le",
    ("得到的", "dei dao de"): "de dao de",
    ("能得到", "neng dei dao"): "neng de dao",
    ("可以得到", "ke yi dei dao"): "ke yi de dao",
    ("没有得到", "mei you dei dao"): "mei you de dao",
    ("不得不", "bu dei bu"): "bu de bu",
    ("不得已", "bu dei yi"): "bu de yi",
    ("不得而知", "bu dei er zhi"): "bu de er zhi",
    ("不得其解", "bu dei qi jie"): "bu de qi jie",
    ("得益于", "dei yi yu"): "de yi yu",
}


def _phrase_reading_corrections(best: dict[tuple[str, str], int]) -> list[tuple[str, str, str]]:
    cues = re.compile("|".join(dict.fromkeys(word for word, _ in PHRASE_READING_CUES)))
    updates = []
    for word, reading in best:
        if not cues.search(word):
            continue
        syllables = reading.split(" ")
        if len(syllables) != len(word):
            continue
        for match in cues.finditer(word):
            start, end = match.span()
            key = (match.group(), " ".join(syllables[start:end]))
            corrected = PHRASE_READING_CUES.get(key)
            if corrected:
                syllables[start:end] = corrected.split()
        result = " ".join(syllables)
        if result != reading:
            updates.append((word, reading, result))
    return updates


# Keep ambiguous bare keys behind common collisions (就见, 急停, 大地).
# Longer entries give the decoder enough context to select a different reading.
EVERYDAY_MOBILE_PHRASES = [
    ("九键", "jiu jian", 100),
    ("九键拼音", "jiu jian pin yin", 40),
    ("拼音九键", "pin yin jiu jian", 20),
    ("九键键盘", "jiu jian jian pan", 20),
    ("九键输入", "jiu jian shu ru", 30),
    ("九键输入法", "jiu jian shu ru fa", 20),
    ("错键", "cuo jian", 40),
    ("候选字", "hou xuan zi", 40),
    ("中英混输", "zhong ying hun shu", 30),
    ("拼写纠错", "pin xie jiu cuo", 20),
    ("输入方案", "shu ru fang an", 20),
    ("取件码", "qu jian ma", 20),
    ("取餐码", "qu can ma", 20),
    ("取餐号", "qu can hao", 20),
    ("取货码", "qu huo ma", 20),
    ("取票码", "qu piao ma", 16),
    ("取件号", "qu jian hao", 20),
    ("取件地址", "qu jian di zhi", 16),
    ("取件点", "qu jian dian", 16),
    ("取件柜", "qu jian gui", 16),
    ("取件口", "qu jian kou", 16),
    ("取货点", "qu huo dian", 16),
    ("取货处", "qu huo chu", 16),
    ("自提点", "zi ti dian", 16),
    ("自提码", "zi ti ma", 20),
    ("提货码", "ti huo ma", 16),
    ("查询码", "cha xun ma", 16),
    ("核销码", "he xiao ma", 20),
    ("核验码", "he yan ma", 16),
    ("签到码", "qian dao ma", 16),
    ("动态码", "dong tai ma", 16),
    ("门禁码", "men jin ma", 16),
    ("扫一扫", "sao yi sao", 100),
    ("扫码登录", "sao ma deng lu", 16),
    ("扫码乘车", "sao ma cheng che", 16),
    ("扫码取件", "sao ma qu jian", 16),
    ("扫码开门", "sao ma kai men", 16),
    ("扫码收款", "sao ma shou kuan", 16),
    ("加微信", "jia wei xin", 40),
    ("重连", "chong lian", 40),
    ("重录", "chong lu", 20),
    ("重发", "chong fa", 20),
    ("重说", "chong shuo", 16),
    ("重输", "chong shu", 16),
    ("自动重连", "zi dong chong lian", 16),
    ("长按说话", "chang an shuo hua", 20),
    ("长按复制", "chang an fu zhi", 20),
    ("长按识别", "chang an shi bie", 20),
    ("长按删除", "chang an shan chu", 16),
    ("退格", "tui ge", 40),
    ("换行键", "huan hang jian", 40),
    ("自动换行", "zi dong huan hang", 20),
    ("回车换行", "hui che huan hang", 16),
    ("另起一行", "ling qi yi hang", 16),
    ("上一行", "shang yi hang", 16),
    ("下一行", "xia yi hang", 16),
    ("表情键", "biao qing jian", 16),
    ("候选项", "hou xuan xiang", 20),
    ("拼音栏", "pin yin lan", 20),
    ("智能纠错", "zhi neng jiu cuo", 20),
    ("二十六键", "er shi liu jian", 20),
    ("键盘设置", "jian pan she zhi", 16),
    ("九宫格键盘", "jiu gong ge jian pan", 16),
    ("全拼键盘", "quan pin jian pan", 16),
    ("双拼键盘", "shuang pin jian pan", 16),
    # General web counts leave these common keyboard terms below the spelling
    # index cutoff. Raise the phrase floor without widening every search beam.
    ("软键盘", "ruan jian pan", 16),
    ("切换键", "qie huan jian", 16),
    ("按键音", "an jian yin", 16),
    ("删除键", "shan chu jian", 16),
    ("候选框", "hou xuan kuang", 16),
    ("发送键", "fa song jian", 16),
    ("换行符", "huan hang fu", 16),
    ("语音键", "yu yin jian", 16),
    ("转文字", "zhuan wen zi", 16),
    ("输入方式", "shu ru fang shi", 16),
    ("拼写检查", "pin xie jian cha", 16),
    ("语音消息", "yu yin xiao xi", 16),
    ("离线语音", "li xian yu yin", 16),
    ("语音输入法", "yu yin shu ru fa", 16),
]

# Colloquial venue names are rare in the written corpus. Keep their weights
# close to attested places such as 桌游吧 and 茶座, below common homophones.
EVERYDAY_VENUES = (
    ("机厅", "ji ting", 20),
    ("街机厅", "jie ji ting", 20),
    ("去机厅", "qu ji ting", 24),
    ("游艺厅", "you yi ting", 20),
    ("电玩厅", "dian wan ting", 16),
    ("街机店", "jie ji dian", 16),
    ("电竞馆", "dian jing guan", 16),
    ("桌游馆", "zhuo you guan", 16),
    ("桌游店", "zhuo you dian", 16),
    ("麻将室", "ma jiang shi", 16),
    ("台球馆", "tai qiu guan", 16),
    ("滑冰场", "hua bing chang", 16),
    ("旱冰场", "han bing chang", 16),
)

# Modern UI, mobile, keyboard, and software-engineering multi-char terms that are
# severely under-sampled in general web corpora (causing `W=2..20` under alpha=1.35
# so single-char + 2-char paths like `那边距` could beat `内边距`).
ESSENTIAL_MODERN_UI_DEV_PHRASES: list[tuple[str, str, int]] = [
    ("内边距", "nei bian ju", 5000),
    ("外边距", "wai bian ju", 5000),
    ("边距", "bian ju", 2500),
    ("内外边距", "nei wai bian ju", 3000),
    ("字距", "zi ju", 1200),
    ("行距", "hang ju", 1500),
    ("行间距", "hang jian ju", 1500),
    ("字间距", "zi jian ju", 1500),
    ("圆角", "yuan jiao", 1500),
    ("毛玻璃", "mao bo li", 1200),
    ("抗锯齿", "kang ju chi", 1200),
    ("深色模式", "shen se mo shi", 2500),
    ("浅色模式", "qian se mo shi", 2000),
    ("暗黑模式", "an hei mo shi", 2000),
    ("护眼模式", "hu yan mo shi", 1500),
    ("候选栏", "hou xuan lan", 2500),
    ("候选词", "hou xuan ci", 2500),
    ("联想词", "lian xiang ci", 1800),
    ("预编辑", "yu bian ji", 1500),
    ("上屏", "shang ping", 2000),
    ("模糊音", "mo hu yin", 2000),
    ("词频", "ci pin", 1500),
    ("全拼", "quan pin", 2000),
    ("双拼", "shuang pin", 2500),
    ("边到边", "bian dao bian", 1200),
    ("剪贴板", "jian tie ban", 2500),
    ("剪切板", "jian qie ban", 1500),
    ("状态栏", "zhuang tai lan", 1800),
    ("导航栏", "dao hang lan", 1800),
    ("工具栏", "gong ju lan", 1500),
    ("侧边栏", "ce bian lan", 1800),
    ("标签栏", "biao qian lan", 1200),
    ("标题栏", "biao ti lan", 1200),
    ("搜索栏", "sou suo lan", 1200),
    ("地址栏", "di zhi lan", 1200),
    ("输入框", "shu ru kuang", 2000),
    ("弹出框", "tan chu kuang", 1500),
    ("提示框", "ti shi kuang", 1500),
    ("复选框", "fu xuan kuang", 1500),
    ("单选框", "dan xuan kuang", 1500),
    ("下拉框", "xia la kuang", 1500),
    ("下拉菜单", "xia la cai dan", 1500),
    ("滚动条", "gun dong tiao", 1500),
    ("占位符", "zhan wei fu", 1200),
    ("响应式", "xiang ying shi", 1200),
    ("回车键", "hui che jian", 2000),
    ("退格键", "tui ge jian", 1800),
    ("空格键", "kong ge jian", 2000),
    ("方向键", "fang xiang jian", 1500),
    ("组合键", "zu he jian", 1200),
    ("功能键", "gong neng jian", 1200),
    ("数字键", "shu zi jian", 1200),
    ("热更新", "re geng xin", 1800),
    ("冷启动", "leng qi dong", 1500),
    ("热启动", "re qi dong", 1200),
    ("灰度发布", "hui du fa bu", 1500),
    ("回归测试", "hui gui ce shi", 1500),
    ("单测", "dan ce", 1500),
    ("提交记录", "ti jiao ji lu", 1200),
    ("合并请求", "he bing qing qiu", 1500),
    ("向量库", "xiang liang ku", 1500),
    ("代码库", "dai ma ku", 1500),
    ("依赖项", "yi lai xiang", 1200),
    ("环境变量", "huan jing bian liang", 1500),
    ("开源协议", "kai yuan xie yi", 1500),
    ("离线版", "li xian ban", 1500),
    ("容器化", "rong qi hua", 1200),
    ("云同步", "yun tong bu", 1500),
    ("内存泄漏", "nei cun xie lou", 1500),
    ("死锁", "si suo", 1200),
    ("协程", "xie cheng", 1500),
    ("低延迟", "di yan chi", 1500),
    ("前后端", "qian hou duan", 1500),
    ("多端", "duo duan", 1200),
]

# Secondary single-character readings whose synthetic 1% smoothing floor (`~0.01 * primary_f`)
# or literary-only weight (`说/shui`) would otherwise inject huge spurious weights (`W=500..20000`)
# and hijack unrelated syllables or 3-char compounds (e.g. `那/nei` hijacking `内边距` -> `那边距`).
SECONDARY_HETERONYM_RATIO_THRESHOLD = 0.012
SECONDARY_HETERONYM_MAX_WEIGHT = 5
EXPLICIT_SECONDARY_HETERONYM_CAPS: frozenset[tuple[str, str]] = frozenset({
    ("那", "nei"), ("那", "ne"), ("那", "nai"),
    ("哪", "nei"), ("哪", "ne"), ("哪", "nai"),
    ("这", "zhei"),
    ("的", "di"),
    ("和", "hu"), ("和", "huo"),
    ("说", "yue"), ("说", "shui"),
    ("大", "dai"),
    ("会", "kuai"),
    ("将", "qiang"),
    ("哦", "e"),
    ("万", "mo"),
    ("数", "shuo"),
    ("阿", "e"),
    ("区", "ou"),
    ("呢", "ni"),
    ("度", "duo"),
    ("转", "zhuai"),
    ("呗", "bai"),
})

# Legitimate but EM-overinflated secondary single-character readings whose primary char
# frequency (`了/le`, `没/mei`, `都/dou`, `着/zhe`, `卡/ka`) leaks enough mass to hijack
# top-1 on bare syllables (`liao`, `mo`, `du`, `zhuo`, `qia`). Cap moderately so they stay
# reachable on page 1/2 while multi-char idioms/compounds (`了解`, `没收`, `都市`, `着装`,
# `关卡`) remain unaffected.
MODERATE_SECONDARY_HETERONYM_CAPS: dict[tuple[str, str], int] = {
    ("了", "liao"): 400,
    ("没", "mo"): 400,
    ("都", "du"): 400,
    ("着", "zhuo"): 300,
    ("卡", "qia"): 300,
}

# Low-frequency scraped sentence fragments and phonetic noise entries whose exact
# pinyin matches everyday English words (e.g. `个迷你` hijacking `Gemini`, `噶么`
# hijacking `game`, `用命令行` hijacking `yongmlx`). Component chars/words remain intact.
GIBBERISH_FRAGMENT_BLOCKLIST: frozenset[tuple[str, str]] = frozenset({
    ("个迷你", "ge mi ni"),
    ("噶么", "ga me"),
    ("啊屁", "a pi"),
    ("阿皮", "a pi"),
    ("阿屁", "a pi"),
    ("噗啊", "pu a"),
    ("谱啊", "pu a"),
    ("蒲啊", "pu a"),
    ("骂那个", "ma na ge"),
    ("篇哦", "pian o"),
    ("片噢", "pian o"),
    ("波呢", "bo ne"),
    ("博呢", "bo ne"),
    ("了呃", "le e"),
    ("涩啊", "se a"),
    ("安蹄", "an ti"),
    ("巴瑟", "ba se"),
    ("度哦", "du o"),
    ("堵哦", "du o"),
    ("瑟恩", "se en"),
    ("德莫", "de mo"),
    ("股股份", "gu gu fen"),
    ("用命令行", "yong ming ling hang"),
    ("用命令行", "yong ming ling xing"),
})


def _write_dict_table(path: Path, name: str, version: str, rows: list[tuple[tuple[str, str], int]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = [
        "# Rime dictionary",
        "# encoding: utf-8",
        "# Songyan Pinyin lexicon (GPL-3.0-only).",
        "---",
        f"name: {name}",
        f'version: "{version}"',
        "sort: by_weight",
        "use_preset_vocabulary: false",
        "...",
        "",
    ]
    body = [f"{w}\t{py}\t{W}" for (w, py), W in rows]
    path.write_text("\n".join(header + body) + "\n", encoding="utf-8")


def _copy_schema_tree(schema_dir: Path, out_dir: Path) -> None:
    if not schema_dir.is_dir():
        raise FileNotFoundError(f"Schema directory not found: {schema_dir}")
    for src in sorted(schema_dir.rglob("*")):
        if src.is_dir() or src.name.startswith("."):
            continue
        rel = src.relative_to(schema_dir)
        dst = out_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


def _patch_app_settings_penalties(
    settings_path: Path,
    edge_penalty: float,
    no_model_edge_penalty: float,
) -> None:
    text = settings_path.read_text(encoding="utf-8")
    text = re.sub(
        r"(?m)^(\s*edge_penalty:\s*)[-\d.]+",
        rf"\g<1>{edge_penalty}",
        text,
    )
    text = re.sub(
        r"(?m)^(\s*no_model_edge_penalty:\s*)[-\d.]+",
        rf"\g<1>{no_model_edge_penalty}",
        text,
    )
    settings_path.write_text(text, encoding="utf-8")


def apply_secondary_heteronym_demotion(
    best: dict[tuple[str, str], int],
    raw_freqs: dict[tuple[str, str], float],
) -> int:
    """Demote inflated secondary single-character heteronyms (synthetic ~1% smoothing
    floors and literary-only readings) to `SECONDARY_HETERONYM_MAX_WEIGHT` so they stay
    accessible without hijacking unrelated syllables or multi-char words."""
    primary_raw: dict[str, tuple[str, float]] = {}
    for (w, py), rf in raw_freqs.items():
        if len(w) != 1:
            continue
        prev = primary_raw.get(w)
        if prev is None or rf > prev[1]:
            primary_raw[w] = (py, rf)

    demoted = 0
    for (w, py), W in best.items():
        if len(w) != 1:
            continue
        prim = primary_raw.get(w)
        if prim is None or prim[0] == py:
            continue
        rf = raw_freqs.get((w, py), 0.0)
        ratio = (rf / prim[1]) if prim[1] > 0 else 0.0
        # The generic floor must not demote a previously capped reading again
        # when a release is rebuilt from its own calibrated tables.
        cap = MODERATE_SECONDARY_HETERONYM_CAPS.get((w, py))
        if cap is None and (
            ratio <= SECONDARY_HETERONYM_RATIO_THRESHOLD
            or (w, py) in EXPLICIT_SECONDARY_HETERONYM_CAPS
        ):
            cap = SECONDARY_HETERONYM_MAX_WEIGHT
        if cap is not None and W > cap:
            best[(w, py)] = cap
            demoted += 1
    return demoted


def write_rime_files(
    lex: dict,
    out_dir: Path,
    alpha: float = 1.35,
    w_max: float = 10_000_000.0,
    edge_penalty: float = -8.0,
    no_model_edge_penalty: float = -5.0,
    version: str = "2026-12-03",
    schema_dir: Path = DEFAULT_SCHEMA_DIR,
    base_lex: dict | None = None,
) -> dict[str, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    _copy_schema_tree(schema_dir, out_dir)
    _patch_app_settings_penalties(
        out_dir / "songyan_app_settings.yaml",
        edge_penalty=edge_penalty,
        no_model_edge_penalty=no_model_edge_penalty,
    )

    entries = lex["entries"]
    max_f = max(e[2] for e in entries)
    c_scale = w_max / (max_f ** alpha)

    # Deduplicate (word, py) keeping max calibrated integer weight and max raw freq
    best: dict[tuple[str, str], int] = {}
    raw_freqs: dict[tuple[str, str], float] = {}
    for w, py, raw_f, *_ in entries:
        W = max(1, min(int(round(w_max)), int(round(c_scale * (raw_f ** alpha)))))
        k = (w, py)
        if k not in best or W > best[k]:
            best[k] = W
        if len(w) == 1 and (k not in raw_freqs or raw_f > raw_freqs[k]):
            raw_freqs[k] = float(raw_f)

    base_keys: set[tuple[str, str]] | None = None
    if base_lex is not None:
        base_keys = {(row[0], row[1]) for row in base_lex["entries"]}
    return _write_tables(best, raw_freqs, base_keys, out_dir, version, alpha)


def write_prebuilt_tables(source: Path, out_dir: Path, version: str, alpha: float) -> dict[str, int]:
    """Refresh Songyan's pre-calibrated tables without applying the power law twice."""
    best: dict[tuple[str, str], int] = {}
    base_keys: set[tuple[str, str]] = set()
    for tier in ("base", "extend"):
        path = source / f"songyan_{tier}.dict.yaml"
        with path.open(encoding="utf-8") as table:
            for line in table:
                if line.strip() == "...":
                    break
            else:
                raise ValueError(f"Missing dictionary header terminator in {path}")
            for line in table:
                if not line.strip() or line.startswith("#"):
                    continue
                word, reading, value = line.rstrip("\n").split("\t")
                key = (word, reading)
                weight = int(value)
                if weight <= 0:
                    raise ValueError(f"Invalid weight for {word} in {path}")
                best[key] = max(best.get(key, 0), weight)
                if tier == "base":
                    base_keys.add(key)
    # Only relative frequencies within a single character are needed. The
    # common scale factor cancels when taking the ratio of two readings.
    raw_freqs = {k: weight ** (1 / alpha) for k, weight in best.items() if len(k[0]) == 1}
    return _write_tables(best, raw_freqs, base_keys, out_dir, version, alpha)


def _secondary_weight(weight: int, alpha: float) -> int:
    # A tenth of the attested frequency, capped at the spoken 那个 weight.
    return min(300, max(1, round(weight * 0.1 ** alpha)))


def _write_tables(
    best: dict[tuple[str, str], int],
    raw_freqs: dict[tuple[str, str], float],
    base_keys: set[tuple[str, str]] | None,
    out_dir: Path,
    version: str,
    alpha: float,
) -> dict[str, int]:
    apply_secondary_heteronym_demotion(best, raw_freqs)

    for word, mistaken, reading in (*COMPOUND_READING_CORRECTIONS, *_phrase_reading_corrections(best)):
        old, new = (word, mistaken), (word, reading)
        weight = best.pop(old, None)
        if weight is None:
            continue
        # Aliases come from the same corpus counts. Summing would inflate a
        # homophone and could change the first suggestion simply by repacking.
        best[new] = max(best.get(new, 0), weight)
        if base_keys is not None and old in base_keys:
            base_keys.remove(old)
            base_keys.add(new)

    for word, original, reading in SURNAME_READINGS:
        old, new = (word, original), (word, reading)
        if old in best and new not in best:
            best[new] = best[old]
            if base_keys is not None and old in base_keys:
                base_keys.add(new)

    for word, common, specialist in SPECIALIST_READINGS:
        primary, secondary = (word, common), (word, specialist)
        # Preserve both counts when the source already distinguishes the senses.
        if primary not in best and secondary in best:
            best[primary] = best.pop(secondary)
            if base_keys is not None and secondary in base_keys:
                base_keys.add(primary)
        if primary in best and secondary not in best:
            best[secondary] = _secondary_weight(best[primary], alpha)
            if base_keys is not None and primary in base_keys:
                base_keys.add(secondary)

    if len(best) > 10_000:
        for k in GIBBERISH_FRAGMENT_BLOCKLIST:
            best.pop(k, None)

        variants = []
        for primary, alternate, words in SPOKEN_FIRST_SYLLABLES:
            for word, suffix in words:
                weight = best.get((word, f"{primary} {suffix}"))
                if weight:
                    variant = _secondary_weight(weight, alpha)
                    variants.append((word, f"{alternate} {suffix}", variant))
        for phrase_group in (
            ESSENTIAL_FUNCTION_PHRASES,
            ESSENTIAL_SPOKEN_COMPOUNDS,
            ESSENTIAL_MODERN_UI_DEV_PHRASES,
            EVERYDAY_MOBILE_PHRASES,
            EVERYDAY_VENUES,
            variants,
        ):
            for w, py, wt in phrase_group:
                k = (w, py)
                if k not in best or wt > best[k]:
                    best[k] = wt
                if base_keys is not None:
                    base_keys.add(k)

    base_rows: list[tuple[tuple[str, str], int]] = []
    extend_rows: list[tuple[tuple[str, str], int]] = []

    for item in sorted(best.items(), key=lambda kv: (len(kv[0][0]), -kv[1], kv[0][0], kv[0][1])):
        if base_keys is None or item[0] in base_keys:
            base_rows.append(item)
        else:
            extend_rows.append(item)

    dicts_dir = out_dir / "dicts"
    _write_dict_table(dicts_dir / "songyan_base.dict.yaml", "dicts/songyan_base", version, base_rows)
    _write_dict_table(dicts_dir / "songyan_extend.dict.yaml", "dicts/songyan_extend", version, extend_rows)

    counts = {
        "base": len(base_rows),
        "extend": len(extend_rows),
        "total": len(best),
    }
    print(
        f"[compile_rime] Wrote {counts['total']:,} entries "
        f"(base={counts['base']:,}, extend={counts['extend']:,}) "
        f"+ input methods -> {out_dir}",
        flush=True,
    )
    return counts


def _load_lexicon(path: Path) -> dict:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--lexicon", type=Path, required=True, help="Full lexicon JSON (.json or .json.gz)")
    p.add_argument(
        "--base-lexicon",
        type=Path,
        default=None,
        help="Optional core/base lexicon subset JSON; entries in --lexicon minus --base-lexicon go into dicts/songyan_extend.dict.yaml",
    )
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--schema-dir", type=Path, default=DEFAULT_SCHEMA_DIR)
    p.add_argument("--alpha", type=float, default=1.35)
    p.add_argument("--w-max", type=float, default=10_000_000.0)
    p.add_argument("--edge-penalty", type=float, default=-8.0)
    p.add_argument("--no-model-edge-penalty", type=float, default=-5.0)
    p.add_argument("--version", type=str, default="2026-12-03")
    args = p.parse_args()

    lex = _load_lexicon(args.lexicon)
    base_lex = _load_lexicon(args.base_lexicon) if args.base_lexicon is not None else None
    write_rime_files(
        lex=lex,
        out_dir=args.out_dir,
        alpha=args.alpha,
        w_max=args.w_max,
        edge_penalty=args.edge_penalty,
        no_model_edge_penalty=args.no_model_edge_penalty,
        version=args.version,
        schema_dir=args.schema_dir,
        base_lex=base_lex,
    )


if __name__ == "__main__":
    main()
