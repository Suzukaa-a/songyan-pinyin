# 松烟拼音（songyan-pinyin）

[![License: GPL-3.0-only](https://img.shields.io/badge/License-GPL--3.0--only-blue.svg)](LICENSE)

[English](README.md)

面向[松烟输入法](https://github.com/Suzukaa-a/songyan-android)（[iOS](https://github.com/Suzukaa-a/songyan-ios)）和桌面端 Rime（`librime`）的现代简体中文拼音输入方案与净室词库。

- **语言与语法模型**：[github.com/Suzukaa-a/songyan-lm](https://github.com/Suzukaa-a/songyan-lm) · [huggingface.co/Suzukaa-a/songyan-lm](https://huggingface.co/Suzukaa-a/songyan-lm)
- **预构建方案包下载**：[GitHub Releases](https://github.com/Suzukaa-a/songyan-pinyin/releases/latest)

## 特性

- **内置 4 种输入方式**，共享同一套模块化词库与用户自学习词典（`user_dict: songyan_pinyin`）：
  - `songyan_pinyin` — 松烟拼音（全拼，默认启用，减少移动端首次编译耗时）
  - `songyan_flypy` — 松烟双拼·小鹤
  - `songyan_double_pinyin` — 松烟双拼·自然码
  - `songyan_mspy` — 松烟双拼·微软
- **净室合规词库**：仅基于 Unicode Unihan、清华大学开放中文词库（THUOCL）及已核验宽松许可语料统计构建（详见 [DATA_SOURCES.lock](DATA_SOURCES.lock) 与 [NOTICE](NOTICE)），不复制任何第三方 Rime 词表。
- **单一方案包 + 两层词库**（`songyan-pinyin.zip`，共约 229 万词条，压缩包约 24 MB），在 `songyan_pinyin.dict.yaml` 中默认全部启用：
  - `dicts/songyan_base.dict.yaml` — 基础词库（约 136 万高频核心词条）
  - `dicts/songyan_extend.dict.yaml` — 扩展词库（约 93 万扩展词条）；内存紧张的设备可在 `songyan_pinyin.dict.yaml` 中注释掉 `- dicts/songyan_extend` 并重新部署来降低内存占用
- **开箱即用**：
  - 11 组独立可开关模糊音（同时对全拼和双拼生效）
  - OpenCC 简繁转换（简体 / 繁體 / 臺灣 / 香港）
  - 净室中英混输词表（`songyan_en`）
  - 可开关 Emoji 候选（OpenCC）
  - 成对引号（`“”` / `「」`）与 10 组快捷符号（`/fh`、`/bd`、`/jt`、`/sx`、`/dw`、`/sz`、`/lm`、`/xl`、`/xing`、`/bq`）
  - 沙箱安全的 Lua 快捷触发（`rq`/`date`、`sj`/`time`、`xq`/`week`、`dt`、`ts`、`rmb<金额>`）
- **自定义配置互不覆盖**：应用界面设置仅写入 `songyan_app_settings.yaml`，不会修改你手写的 `<方案 ID>.custom.yaml`，且手写配置始终优先。

## 安装

### 松烟输入法（Android / iOS）

从 [GitHub Releases](https://github.com/Suzukaa-a/songyan-pinyin/releases/latest) 下载 `songyan-pinyin.zip`（或在松烟输入法的「输入方案」设置中直接获取），导入即可使用。

### 桌面端 Rime（鼠须管 / 小狼毫 / Fcitx5-Rime / IBus-Rime）

1. 从 [GitHub Releases](https://github.com/Suzukaa-a/songyan-pinyin/releases/latest) 下载 `songyan-pinyin.zip`。
2. 将压缩包内容解压到你的 Rime 用户数据目录。
3. 可选：如果设备内存紧张，可在 `songyan_pinyin.dict.yaml` 中注释掉 `- dicts/songyan_extend` 仅保留基础词库。
4. 如需启用双拼方案，可在 `default.custom.yaml` 中加入：
   ```yaml
   patch:
     schema_list:
       - schema: songyan_pinyin
       - schema: songyan_flypy
       - schema: songyan_double_pinyin
       - schema: songyan_mspy
   ```
5. 重新部署 Rime 即可使用。

## 目录结构

- `schema/` — Rime 方案配置、模糊音与双拼拼写运算、标点与符号、英文混输词表、Lua 快捷触发脚本及 OpenCC Emoji 映射
- `builder/` — 词库编译脚本（`compile_rime_dict.py`）、数据源校验脚本（`verify_data_sources.py`）与确定性 ZIP 打包脚本（`package_songyan_scheme.py`）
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

## 许可

本仓库采用 GNU General Public License v3.0 only（`GPL-3.0-only`）许可。详见 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。
