<div align="center">

# 松烟拼音（songyan-pinyin）

**支持全拼、双拼和粤拼的 RIME 输入方案，内置词库和社区热词。**

[![CI](https://github.com/Suzukaa-a/songyan-pinyin/actions/workflows/ci.yml/badge.svg)](https://github.com/Suzukaa-a/songyan-pinyin/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Suzukaa-a/songyan-pinyin)](https://github.com/Suzukaa-a/songyan-pinyin/releases/latest)
[![License](https://img.shields.io/badge/license-GPL--3.0-blue)](LICENSE)

[English](README.md) · 简体中文

<br>

<img src=".github/screenshots/demo.png" width="820" alt="松烟拼音实测演示 — 热词长句、冷门术语与生僻字整句重排">

</div>

面向 [松烟 Android 版](https://github.com/Suzukaa-a/songyan-android)、[松烟 iOS 版](https://github.com/Suzukaa-a/songyan-ios) 以及桌面端 RIME（`librime`）。

- **预构建方案包下载：** [GitHub Releases](https://github.com/Suzukaa-a/songyan-pinyin/releases/latest)
- **语言与语法模型：** [github.com/Suzukaa-a/songyan-lm](https://github.com/Suzukaa-a/songyan-lm) · [huggingface.co/Suzukaa-a/songyan-lm](https://huggingface.co/Suzukaa-a/songyan-lm)

## 特性

- **内置 5 种输入方式**。全拼和三种双拼共享词库和学习记录，粤拼单独保存。
  - `songyan_pinyin` — 松烟拼音（全拼）
  - `songyan_flypy` — 松烟双拼·小鹤
  - `songyan_double_pinyin` — 松烟双拼·自然码
  - `songyan_mspy` — 松烟双拼·微软
  - `songyan_jyutping` — 松烟粤拼，输入 `jamcaa` 可以打出「飲茶」，无需输入声调数字。
- **开源两层词库**（`songyan-pinyin.zip`，共约 229 万词条，压缩包约 24 MB），基于 Unicode Unihan、THUOCL 及公开语料构建（详见 [DATA_SOURCES.lock](DATA_SOURCES.lock) 与 [NOTICE](NOTICE)）：
  - `dicts/songyan_base.dict.yaml` — 基础词库（约 136 万高频核心词条）
  - `dicts/songyan_extend.dict.yaml` — 扩展词库（约 93 万扩展词条）；内存紧张的设备可在 `songyan_pinyin.dict.yaml` 中注释掉 `- dicts/songyan_extend` 并重新部署以降低内存占用
- **可选粤语词库（`dicts/songyan_yue.dict.yaml`）：** 通过 `songyan_pinyin_yue.dict.yaml` 按需开启（关闭时零内存与编译开销），用全拼或双拼即可输入常见粤语字词。
- **自动更新社区热词库（`dicts/songyan_hotwords.dict.yaml`）：** 定期同步中英文热词，内置观察池衰减与广告过滤，并采用 ML-DSA-65 + Ed25519 混合签名发布。
- **开箱即用：**
  - 基于 Google AOSP（Apache-2.0）词表的中英混输词表（`songyan_en`）
  - OpenCC 简繁转换（简体 / 繁體 / 臺灣 / 香港）
  - 可开关 Emoji 与颜文字候选（OpenCC）
  - `songyan_algebra.yaml` 内置 11 组独立可开关模糊音预设
  - 标点预设（`“”` / `「」` / 候选选择）与 10 组快捷符号（`/fh`、`/bd`、`/jt`、`/sx`、`/dw`、`/sz`、`/lm`、`/xl`、`/xing`、`/bq`）
  - 沙箱安全的 Lua 快捷触发（`rq`/`date`、`sj`/`time`、`xq`/`week`、`dt`、`ts`、`rmb<金额>`）
- **自定义配置互不覆盖：** 应用设置仅写入 `songyan_app_settings.yaml`，不会修改你手写的 `<方案 ID>.custom.yaml`，且手写配置始终优先。

## 安装

### 松烟输入法（Android / iOS）

- **iOS：** 安装包已内置松烟拼音，首次打开自动准备。
- **Android：** 在初次引导或「设置 → 输入方案」中一键安装，有新版本时首页会提示一键更新；也可从 [GitHub Releases](https://github.com/Suzukaa-a/songyan-pinyin/releases/latest) 手动下载 `songyan-pinyin.zip` 导入。

### 桌面端 RIME（鼠须管 / 小狼毫 / Fcitx5-Rime / IBus-Rime）

1. 从 [GitHub Releases](https://github.com/Suzukaa-a/songyan-pinyin/releases/latest) 下载 `songyan-pinyin.zip`。
2. 将压缩包内容解压到你的 RIME 用户数据目录。
3. 可选：如果设备内存紧张，可在 `songyan_pinyin.dict.yaml` 中注释掉 `- dicts/songyan_extend` 仅保留基础词库。
4. 如果你在 `default.custom.yaml` 里自定义了输入方式列表，保留正在用的输入方式，按需加入下面的条目。
   ```yaml
   patch:
     schema_list:
       - schema: songyan_pinyin
       - schema: songyan_flypy
       - schema: songyan_double_pinyin
       - schema: songyan_mspy
       - schema: songyan_jyutping
   ```
5. 重新部署 RIME 即可使用。

## 目录结构

- `schema/` — RIME 方案配置、拼写运算与模糊音预设、标点符号、粤语与英文混输词表、Lua 快捷触发脚本及 OpenCC Emoji 映射
- `builder/` — 词库编译器（`compile_rime_dict.py`）、英文与粤语词库构建器（`build_en_dict.py`、`build_yue_dict.py`）、社区热词库管线（`build_hotwords.py`、`hotwords_*.py`、`mldsa65.py`）、数据源校验（`verify_data_sources.py`）与确定性 ZIP 打包脚本（`package_songyan_scheme.py`）
- `tests/` — 基于真实 `librime` 的全功能测试套件（`test_schema_librime.py`）
- `DATA_SOURCES.lock` 与 `NOTICE` — 数据来源锁定清单与第三方声明

## 测试与打包

运行真实 `librime` 测试套件（需本机安装 `librime`、`librime-lua` 与 OpenCC 数据）：

```bash
python3 tests/test_schema_librime.py --fast
```

从词库 JSON（支持 `.json` 或 `.json.gz`）生成确定性的发布 ZIP：

```bash
python3 builder/package_songyan_scheme.py \
  --lexicon path/to/v4_lexicon_standard.json.gz \
  --base-lexicon path/to/v4_lexicon_lite.json.gz \
  --version 1.0.0 \
  --out-dir dist
```

## 松烟生态

| 仓库 | 说明 |
| --- | --- |
| **songyan-pinyin**（本仓库） | 松烟拼音与双拼 RIME 输入方案、词库、粤语词表与热词库 |
| [songyan-android](https://github.com/Suzukaa-a/songyan-android) | 松烟输入法 Android 版 |
| [songyan-ios](https://github.com/Suzukaa-a/songyan-ios) | 松烟输入法 iPhone / iPad 版 |
| [songyan-lm](https://github.com/Suzukaa-a/songyan-lm) | 打字、语法和语音识别模型，端侧推理引擎与 `librime` 插件 |
| [songyan-asr](https://github.com/Suzukaa-a/songyan-asr) | 松烟键盘的离线语音润色、标点和数字格式处理 |
| [songyan-themes](https://github.com/Suzukaa-a/songyan-themes) | 网页外观编辑器（[在线打开](https://suzukaa-a.github.io/songyan-themes/)），Android 与 iOS 通用 |

## 许可

Copyright © 2026 Suzukaa-a。[GPL-3.0-only](LICENSE)。第三方数据声明见 [NOTICE](NOTICE)。
