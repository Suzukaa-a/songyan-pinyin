"""
Unit & real-librime tests for the Songyan Pinyin hotwords pipeline (GPL-3.0-only).

Covers:
  1. Entity normalization (season/bracket stripping, no Western-name '·' truncation, noise rejection).
  2. Master lexicon dedup, monophonic auto-pinyin (`ü -> v`), polyphonic Unihan constraints,
     invalid reading rejection, and Top-1 collision weight capping.
  3. Ed25519 keygen, manifest signing, verification, and tamper rejection.
  4. Real librime integration: 0-entry hotwords stub deploys cleanly; populated hotwords
     compose standalone, inside full sentences, and in Xiaohe Shuangpin without hijacking Top-1.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "builder"))
sys.path.insert(0, str(ROOT / "tests"))

import build_en_dict as bed  # noqa: E402
import build_hotwords as bh  # noqa: E402
import compile_rime_dict as compiler  # noqa: E402
import hotwords_llm as llm  # noqa: E402
import hotwords_pinyin as hp  # noqa: E402
import hotwords_sources as src  # noqa: E402
import test_schema_librime as rime_test  # noqa: E402
import verify_data_sources as vds  # noqa: E402


class HotwordsSourcesTests(unittest.TestCase):
    def test_clean_entity_term_normalizes_seasons_and_brackets(self) -> None:
        self.assertEqual(src.clean_entity_term("现在就出发 第二季"), "现在就出发")
        self.assertEqual(src.clean_entity_term("再见爱人 第四季"), "再见爱人")
        self.assertEqual(src.clean_entity_term("黑神话：悟空 (游戏)"), "黑神话悟空")
        self.assertEqual(src.clean_entity_term("不理想的妻子（原著小说）（全5册）"), "不理想的妻子")
        self.assertEqual(src.clean_entity_term("《两京十五日》"), "两京十五日")

    def test_clean_entity_term_rejects_truncation_and_noise(self) -> None:
        # Must NOT strip '·' into dotless Western transliterated full names
        self.assertIsNone(src.clean_entity_term("克里夫·布斯的惊险再冒险"))
        self.assertIsNone(src.clean_entity_term("人人都爱比尔·埃文斯"))
        self.assertIsNone(src.clean_entity_term("伊万·麦克格雷格"))
        self.assertIsNone(src.clean_entity_term("罗伯特·帕丁森"))
        # Must reject App/game edition suffixes and promo phrases
        self.assertTrue(src.is_deterministic_noise("东方财富领先版"))
        self.assertTrue(src.is_deterministic_noise("快手极速版"))
        self.assertTrue(src.is_deterministic_noise("限时秒杀"))
        # Must keep legitimate game names like 饥荒联机版
        self.assertFalse(src.is_deterministic_noise("饥荒联机版"))
        # Must reject comma-separated sentence-like web novel titles and date/list pages
        self.assertIsNone(src.clean_entity_term("封总，太太想跟你离婚很久了"))
        self.assertIsNone(src.clean_entity_term("2026年电影列表"))
        self.assertIsNone(src.clean_entity_term("单"))

    def test_fetch_zhwiki_top_and_monthly_offline_mocked(self) -> None:
        day_payloads = [
            {
                "items": [{
                    "articles": [
                        {"article": "Special:Search", "views": 99999},
                        {"article": "首页", "views": 88888},
                        {"article": "Help:目录", "views": 77777},
                        {"article": "黑神話：悟空", "views": 6000},
                        {"article": "哪吒之魔童闹海", "views": 9500},
                        {"article": "低流量词", "views": 1000},
                    ]
                }]
            },
            {
                "items": [{
                    "articles": [
                        {"article": "黑神话：悟空", "views": 5000},
                        {"article": "哪吒之魔童闹海", "views": 4000},
                        {"article": "子页/测试", "views": 50000},
                    ]
                }]
            },
            {
                "items": [{
                    "articles": [{"article": "不应抓取", "views": 99999}]
                }]
            },
        ]

        def fake_opencc(texts: list[str], prefer_tw2sp: bool = True) -> list[str]:
            self.assertTrue(prefer_tw2sp)
            return [t.replace("話", "话") for t in texts]

        with (
            mock.patch.object(src, "_http_get_json", side_effect=day_payloads) as m_get,
            mock.patch.object(src, "opencc_to_mainland_batch", side_effect=fake_opencc),
        ):
            entities, titles, reps = src.fetch_zhwiki_top(days=2, min_views=8000)
            self.assertEqual(m_get.call_count, 2)
            self.assertEqual(titles, [])
            self.assertEqual(reps, [src.SourceReport("zhwiki_top", True, 2)])
            self.assertEqual([(e.term, e.score, e.days_seen, e.source, e.mainland) for e in entities], [
                ("哪吒之魔童闹海", 13500.0, 2, "zhwiki_top", False),
                ("黑神话悟空", 11000.0, 1, "zhwiki_top", False),
            ])

        with mock.patch.object(src, "_http_get_json", side_effect=RuntimeError("wiki 503")):
            entities, titles, reps = src.fetch_zhwiki_top(days=2, min_views=8000)
            self.assertEqual(entities, [])
            self.assertEqual(titles, [])
            self.assertEqual(reps, [src.SourceReport("zhwiki_top", False, 0, "wiki 503")])

        entities, titles, reps = src.fetch_zhwiki_top(days=0, min_views=8000)
        self.assertEqual(reps, [src.SourceReport("zhwiki_top", False, 0, "no days fetched")])

        month_payloads = [
            {"items": [{"articles": [{"article": "深度求索", "views": 30000}, {"article": "低流量词", "views": 5000}]}]},
            {"items": [{"articles": [{"article": "深度求索", "views": 25000}]}]},
        ]
        with (
            mock.patch.object(src, "_http_get_json", side_effect=month_payloads) as m_get,
            mock.patch.object(src, "opencc_to_mainland_batch", side_effect=fake_opencc),
        ):
            entities, titles, reps = src.fetch_zhwiki_monthly(months=2, min_views=45000)
            self.assertEqual(m_get.call_count, 2)
            self.assertEqual(titles, [])
            self.assertEqual(reps, [src.SourceReport("zhwiki_monthly", True, 1)])
            self.assertEqual([(e.term, e.score, e.days_seen, e.source, e.mainland) for e in entities], [
                ("深度求索", 55000.0, 20, "zhwiki_monthly", False),
            ])

        entities, titles, reps = src.fetch_zhwiki_monthly(months=0, min_views=45000)
        self.assertEqual(reps, [src.SourceReport("zhwiki_monthly", False, 0, "no months fetched")])

    def test_fetch_hf_daily_papers_and_payload_validation_offline_mocked(self) -> None:
        long_title = "A" * 180
        with mock.patch.object(
            src,
            "_http_get_json",
            return_value=[
                {"paper": {"title": "  FlashAttention-3:\nFast   Kernel  "}},
                "not-a-dict",
                {"title": long_title},
            ],
        ):
            _, titles, reps = src.fetch_hf_daily_papers(limit=5)
            self.assertEqual(reps, [src.SourceReport("hf_daily_papers", True, 2)])
            self.assertEqual([(t.title, t.source, t.rank) for t in titles], [
                ("FlashAttention-3: Fast Kernel", "hf_daily_papers", 1),
                ("A" * 160, "hf_daily_papers", 3),
            ])

        # Empty list keeps ok=True for daily papers, but ok=False for trending models/spaces
        with mock.patch.object(src, "_http_get_json", return_value=[]):
            _, titles, reps = src.fetch_hf_daily_papers(limit=5)
            self.assertEqual(titles, [])
            self.assertEqual(reps, [src.SourceReport("hf_daily_papers", True, 0)])

            _, titles, reps = src.fetch_hf_trending_models(limit=5)
            self.assertEqual(reps, [src.SourceReport("hf_trending_models", False, 0)])

            _, titles, reps = src.fetch_hf_trending_spaces(limit=5)
            self.assertEqual(reps, [src.SourceReport("hf_trending_spaces", False, 0)])

        # Non-list payload reports exact "unexpected payload" error
        with mock.patch.object(src, "_http_get_json", return_value={"error": "rate limited"}):
            for fn, expected_src in (
                (src.fetch_hf_daily_papers, "hf_daily_papers"),
                (src.fetch_hf_trending_models, "hf_trending_models"),
                (src.fetch_hf_trending_spaces, "hf_trending_spaces"),
            ):
                _, titles, reps = fn(limit=5)
                self.assertEqual(titles, [])
                self.assertEqual(reps, [src.SourceReport(expected_src, False, 0, "unexpected payload")])

    def test_fetch_json_hot_lists_offline_mocked(self) -> None:
        # Weibo skips is_ad while preserving rank offset and falls back from word to note
        with mock.patch.object(
            src,
            "_http_get_json",
            return_value={
                "data": {
                    "realtime": [
                        {"word": "开源大模型"},
                        {"word": "推广广告", "is_ad": 1},
                        {"note": "具身智能"},
                    ]
                }
            },
        ):
            _, titles, reps = src.fetch_weibo_hot()
            self.assertEqual(reps, [src.SourceReport("weibo_hot", True, 2)])
            self.assertEqual([(t.title, t.source, t.rank) for t in titles], [
                ("开源大模型", "weibo_hot", 1),
                ("具身智能", "weibo_hot", 3),
            ])

        # QQ News skips articletype == "560" and non-dict entries while preserving rank offset
        with mock.patch.object(
            src,
            "_http_get_json",
            return_value={
                "idlist": [{
                    "newslist": [
                        {"title": "人形机器人发布", "articletype": "0"},
                        {"title": "广告位", "articletype": "560"},
                        "bad-entry",
                        {"title": "低空经济试点", "articletype": "1"},
                    ]
                }]
            },
        ):
            _, titles, reps = src.fetch_qq_news_hot()
            self.assertEqual(reps, [src.SourceReport("qq_news_hot", True, 2)])
            self.assertEqual([(t.title, t.source, t.rank) for t in titles], [
                ("人形机器人发布", "qq_news_hot", 1),
                ("低空经济试点", "qq_news_hot", 4),
            ])

        # Bilibili popular applies (page - 1) * 50 rank offset
        with mock.patch.object(
            src,
            "_http_get_json",
            return_value={"data": {"list": [{"title": "自研芯片评测"}, {"title": "开源输入法"}]}},
        ):
            _, titles, reps = src.fetch_bilibili_popular(page=2)
            self.assertEqual(reps, [src.SourceReport("bilibili_pop_p2", True, 2)])
            self.assertEqual([(t.title, t.source, t.rank) for t in titles], [
                ("自研芯片评测", "bilibili_pop_p2", 51),
                ("开源输入法", "bilibili_pop_p2", 52),
            ])

        # Remaining JSON hot-list fetchers
        cases = [
            (
                lambda: src.fetch_baidu_title_tab("realtime"),
                {"data": {"cards": [{"content": [{"content": [{"word": "热词一"}, {"query": "热词二"}]}]}]}},
                "baidu_realtime",
                [("热词一", 1), ("热词二", 2)],
            ),
            (
                lambda: src.fetch_bilibili_ranking("bilibili_rank_tech", 188),
                {"data": {"list": [{"title": "端侧模型"}, {"title": ""}]}},
                "bilibili_rank_tech",
                [("端侧模型", 1)],
            ),
            (
                lambda: src.fetch_bilibili_weekly_list(limit=2),
                {"data": {"list": [{"subject": "每周必看1"}, {"subject": "每周必看2"}, {"subject": "超出截断"}]}},
                "bilibili_weekly",
                [("每周必看1", 1), ("每周必看2", 2)],
            ),
            (
                src.fetch_zhihu_hot,
                {"data": [{"target": {"title": "知乎热榜一"}}, "skip", {"target": {"title": "知乎热榜二"}}]},
                "zhihu_hot",
                [("知乎热榜一", 1), ("知乎热榜二", 3)],
            ),
            (
                src.fetch_thepaper_hot,
                {"data": {"hotNews": [{"name": "澎湃头条"}]}},
                "thepaper_hot",
                [("澎湃头条", 1)],
            ),
            (
                src.fetch_bilibili_hot,
                {"list": [{"show_name": "B站热词"}, {"keyword": "备用词"}]},
                "bilibili_hot",
                [("B站热词", 1), ("备用词", 2)],
            ),
            (
                src.fetch_toutiao_hot,
                {"data": [{"Title": "头条焦点"}]},
                "toutiao_hot",
                [("头条焦点", 1)],
            ),
            (
                src.fetch_douyin_hot,
                {"word_list": [{"word": "抖音热搜"}]},
                "douyin_hot",
                [("抖音热搜", 1)],
            ),
            (
                src.fetch_tieba_hot,
                {"data": {"bang_topic": {"topic_list": [{"topic_name": "贴吧热议"}]}}},
                "tieba_hot",
                [("贴吧热议", 1)],
            ),
        ]
        for fn, payload, expected_src, expected_items in cases:
            with mock.patch.object(src, "_http_get_json", return_value=payload):
                _, titles, reps = fn()
                self.assertEqual(reps, [src.SourceReport(expected_src, True, len(expected_items))])
                self.assertEqual([(t.title, t.rank) for t in titles], expected_items)
                self.assertTrue(all(t.source == expected_src for t in titles))

        with mock.patch.object(src, "_http_get_json", side_effect=RuntimeError("timeout")):
            _, titles, reps = src.fetch_tieba_hot()
            self.assertEqual(titles, [])
            self.assertEqual(reps, [src.SourceReport("tieba_hot", False, 0, "timeout")])


class HotwordsPinyinTests(unittest.TestCase):
    def setUp(self) -> None:
        lines = [
            "---",
            "name: test",
            "...",
            "你\tni\t50000",
            "好\thao\t50000",
            "七\tqi\t30000",
            "日\tri\t30000",
            "世\tshi\t30000",
            "界\tjie\t30000",
            "旅\tlv\t20000",
            "团\ttuan\t20000",
            "重\tzhong\t25000",
            "重\tchong\t12000",
            "庆\tqing\t20000",
            "你好\tni hao\t100000",
        ]
        self.master = hp.MasterLexiconIndex.from_dict_lines(lines)

    def test_dedup_and_monophonic_auto_pinyin(self) -> None:
        self.assertTrue(self.master.has_word("你好"))
        self.assertFalse(self.master.has_word("七日世界"))

        plan = self.master.plan_pinyin("七日世界")
        self.assertIsNotNone(plan)
        assert plan is not None
        self.assertTrue(plan.is_monophonic)
        self.assertEqual(plan.auto_pinyin, "qi ri shi jie")

        plan_v = self.master.plan_pinyin("旅团")
        self.assertIsNotNone(plan_v)
        assert plan_v is not None
        self.assertEqual(plan_v.auto_pinyin, "lv tuan")

    def test_polyphonic_plan_and_strict_validation(self) -> None:
        plan = self.master.plan_pinyin("重庆")
        self.assertIsNotNone(plan)
        assert plan is not None
        self.assertFalse(plan.is_monophonic)
        self.assertIsNone(plan.auto_pinyin)
        self.assertEqual(dict(plan.char_options)["重"], ["zhong", "chong"])

        ok, _ = self.master.validate_pinyin("重庆", "chong qing")
        self.assertTrue(ok)
        ok_bad, _ = self.master.validate_pinyin("重庆", "fake qing")
        self.assertFalse(ok_bad)
        ok_len, _ = self.master.validate_pinyin("重庆", "chong")
        self.assertFalse(ok_len)

        # Invariant morpheme guard: 传奇 must NEVER be misread as zhuan qi, and 阿房 locks e pang
        m2 = hp.MasterLexiconIndex.from_dict_lines([
            "---", "name: t", "...",
            "传\tchuan\t20000", "传\tzhuan\t10000", "奇\tqi\t20000", "奇\tji\t5000",
            "阿\ta\t20000", "阿\te\t5000", "房\tfang\t20000", "宫\tgong\t20000",
        ])
        self.assertTrue(m2.validate_pinyin("传奇", "chuan qi")[0])
        self.assertFalse(m2.validate_pinyin("传奇", "zhuan qi")[0])
        plan_ep = m2.plan_pinyin("阿房宫")
        self.assertIsNotNone(plan_ep)
        assert plan_ep is not None
        self.assertEqual(plan_ep.auto_pinyin, "e pang gong")
        self.assertTrue(m2.validate_pinyin("阿房宫", "e pang gong")[0])
        self.assertFalse(m2.validate_pinyin("阿房宫", "e fang gong")[0])

    def test_safe_weight_never_hijacks_top1(self) -> None:
        # 'ni hao' already has master Top-1 weight 100000 -> cap strictly below it
        w = self.master.safe_weight("ni hao", base_weight=8000)
        self.assertLess(w, 100000)
        # Mid-frequency established everyday words (e.g. 乾坤=491, 通车=261) must NEVER be hijacked,
        # while rare extend-only entries (weight < 150) may still be outranked.
        m3 = hp.MasterLexiconIndex.from_dict_lines([
            "---", "name: t", "...",
            "乾坤\tqian kun\t491",
            "通车\ttong che\t261",
            "大腕级\tda wan ji\t1",
        ])
        self.assertLess(m3.safe_weight("qian kun", base_weight=3500), 491)
        self.assertLess(m3.safe_weight("tong che", base_weight=3500), 261)
        self.assertEqual(m3.safe_weight("da wan ji", base_weight=3900), 3900)
        # Unoccupied pinyin keeps calibrated weight
        w2 = self.master.safe_weight("qi ri shi jie", base_weight=2200)
        self.assertEqual(w2, 2200)


class HotwordsSigningTests(unittest.TestCase):
    def test_hybrid_mldsa65_and_ed25519_sign_verify_and_tamper_detection(self) -> None:
        pqc_seed, pqc_pub = bh._generate_mldsa65_keypair()
        ed_priv, ed_pub = bh._generate_ed25519_keypair()
        dict_text = bh._render_hotwords_dict([("七日世界", "qi ri shi jie", 2200)], "2026-12-08")
        dict_bytes = dict_text.encode("utf-8")
        gz_bytes = bh._deterministic_gzip(dict_bytes)
        manifest = {
            "schema_version": 1,
            "id": "songyan_hotwords",
            "file": "songyan_hotwords.dict.yaml.gz",
            "updated_at": "2026-12-08T00:00:00Z",
            "entry_count": 1,
            "dict_sha256": bh._sha256_bytes(dict_bytes),
            "gz_sha256": bh._sha256_bytes(gz_bytes),
            "gz_size_bytes": len(gz_bytes),
            "min_scheme_version": "1.0.0",
            "sig_algs": ["ML-DSA-65", "Ed25519"],
        }
        canonical = bh._canonical_manifest_payload(manifest)
        manifest["mldsa65_sig"] = bh._sign_mldsa65(canonical, pqc_seed)
        manifest["ed25519_sig"] = bh._sign_ed25519(canonical, ed_priv)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "songyan_hotwords.dict.yaml.gz").write_bytes(gz_bytes)
            (d / "hotwords-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            # Verify both together, PQC-only, and Ed25519-only
            verified = bh.verify_signed_release(
                d, mldsa65_public_key_b64=pqc_pub, ed25519_public_key_b64=ed_pub
            )
            self.assertEqual(verified["entry_count"], 1)
            self.assertEqual(verified["sig_algs"], ["ML-DSA-65", "Ed25519"])
            bh.verify_signed_release(d, mldsa65_public_key_b64=pqc_pub)
            bh.verify_signed_release(d, ed25519_public_key_b64=ed_pub)

            # Tampering manifest entry_count must fail BOTH PQC and Ed25519
            tampered = dict(manifest)
            tampered["entry_count"] = 2
            (d / "hotwords-manifest.json").write_text(json.dumps(tampered), encoding="utf-8")
            with self.assertRaises(Exception):
                bh.verify_signed_release(d, mldsa65_public_key_b64=pqc_pub)
            with self.assertRaises(Exception):
                bh.verify_signed_release(d, ed25519_public_key_b64=ed_pub)


class HotwordsLLMPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        lines = [
            "---",
            "name: test",
            "...",
            "七\tqi\t30000",
            "日\tri\t30000",
            "世\tshi\t30000",
            "界\tjie\t30000",
            "敏\tmin\t10000",
            "感\tgan\t10000",
            "重\tzhong\t25000",
            "重\tchong\t12000",
            "庆\tqing\t20000",
            "老\tlao\t20000",
            "播\tbo\t20000",
            "客\tke\t20000",
            "经\tjing\t20000",
            "典\tdian\t20000",
        ]
        self.master = hp.MasterLexiconIndex.from_dict_lines(lines)

    def _cand(self, word: str) -> llm.CandidateMeta:
        plan = self.master.plan_pinyin(word)
        assert plan is not None
        return llm.CandidateMeta(word=word, sources=["test"], mainland=True, category="test", plan=plan)

    def test_binary_split_quarantine_isolates_refused_word_and_skips_empty_reviewer(self) -> None:
        class FakeClient:
            cfg = llm.LLMConfig(name="fake", base_url="https://example.invalid", api_key="x", model="m", reasoning_effort="none")

            def chat_json(self, _prompt: str, payload: dict) -> dict:
                cands = payload["candidates"]
                if any(c["word"] == "敏感" for c in cands):
                    raise llm.ContentRefusalError("blocked")
                return {
                    "results": [
                        {
                            "word": c["word"],
                            "p_useful": 0.85,
                            "p_valid": 0.95,
                            "p_ad": 0.02,
                            "p_risk": 0.01,
                            "pinyin": c.get("auto_pinyin", "chong qing"),
                            "tag": "game",
                        }
                        for c in cands
                    ]
                }

        cands = [self._cand("七日世界"), self._cand("敏感"), self._cand("重庆")]
        # reviewer=None must skip Round 2 cleanly
        decisions = {d.word: d for d in llm.audit_candidates_multi_round(cands, self.master, FakeClient(), reviewer=None)}
        self.assertTrue(decisions["七日世界"].keep)
        self.assertFalse(decisions["敏感"].keep)
        self.assertIn("provider_safety_refusal", decisions["敏感"].reason)
        self.assertTrue(decisions["重庆"].keep)
        self.assertEqual(decisions["重庆"].pinyin, "chong qing")

    def test_three_zone_probability_triage_and_arbiter_pinyin_consensus(self) -> None:
        class PrimaryClient:
            cfg = llm.LLMConfig(name="p", base_url="https://example.invalid", api_key="x", model="m1", reasoning_effort="none")

            def chat_json(self, _prompt: str, payload: dict) -> dict:
                out = []
                for c in payload["candidates"]:
                    w = c["word"]
                    if w == "七日世界":
                        out.append({"word": w, "p_useful": 0.86, "p_valid": 0.95, "p_ad": 0.01, "p_risk": 0.00, "pinyin": "qi ri shi jie", "tag": "game"})
                    elif w == "敏感":
                        out.append({"word": w, "p_useful": 0.70, "p_valid": 0.90, "p_ad": 0.00, "p_risk": 0.05, "pinyin": "min gan", "tag": "slang"})
                    else:  # 重庆: wrong pinyin in round1 -> gray zone
                        out.append({"word": w, "p_useful": 0.80, "p_valid": 0.92, "p_ad": 0.01, "p_risk": 0.00, "pinyin": "zhong qing", "tag": "ip"})
                return {"results": out}

        class ReviewerClient:
            cfg = llm.LLMConfig(name="r", base_url="https://example.invalid", api_key="x", model="m2", reasoning_effort="none")

            def chat_json(self, _prompt: str, payload: dict) -> dict:
                out = []
                for c in payload["candidates"]:
                    w = c["word"]
                    if w == "七日世界":
                        out.append({"word": w, "p_useful": 0.82, "p_valid": 0.92, "p_ad": 0.02, "p_risk": 0.00, "pinyin": "qi ri shi jie", "tag": "game"})
                    elif w == "敏感":  # Safety hard veto in Round 2 (never sent to arbiter!)
                        out.append({"word": w, "p_useful": 0.70, "p_valid": 0.90, "p_ad": 0.00, "p_risk": 0.65, "pinyin": "min gan", "tag": "safety_pol"})
                    else:  # 重庆: correct pinyin in round2 -> pinyin conflict -> gray zone
                        out.append({"word": w, "p_useful": 0.82, "p_valid": 0.92, "p_ad": 0.01, "p_risk": 0.00, "pinyin": "chong qing", "tag": "ip"})
                return {"results": out}

        class ArbiterClient:
            cfg = llm.LLMConfig(name="a", base_url="https://example.invalid", api_key="x", model="m3", reasoning_effort="none")
            seen_words: list[str] = []

            def chat_json(self, _prompt: str, payload: dict) -> dict:
                self.seen_words = [c["word"] for c in payload["candidates"]]
                return {"results": [{"word": "重庆", "p_useful": 0.85, "p_valid": 0.95, "p_ad": 0.00, "p_risk": 0.00, "pinyin": "chong qing", "tag": "ip"}]}

        arb = ArbiterClient()
        cands = [self._cand("七日世界"), self._cand("敏感"), self._cand("重庆")]
        decisions = {d.word: d for d in llm.audit_candidates_multi_round(cands, self.master, PrimaryClient(), reviewer=ReviewerClient(), arbiter=arb)}
        # Green zone approved directly without touching arbiter
        self.assertTrue(decisions["七日世界"].keep)
        self.assertEqual(decisions["七日世界"].zone, "green")
        # Round 2 safety veto rejected permanently without touching arbiter
        self.assertFalse(decisions["敏感"].keep)
        self.assertEqual(decisions["敏感"].zone, "veto")
        self.assertTrue(decisions["敏感"].safety_flag)
        # Gray-zone polyphonic conflict rescued by 2-of-3 arbiter consensus
        self.assertEqual(arb.seen_words, ["重庆"])
        self.assertTrue(decisions["重庆"].keep)
        self.assertEqual(decisions["重庆"].pinyin, "chong qing")
        self.assertEqual(decisions["重庆"].zone, "gray_approved")

    def test_reject_tag_blocks_green_auto_approve(self) -> None:
        class PrimaryClient:
            cfg = llm.LLMConfig(name="p", base_url="https://example.invalid", api_key="x", model="m1", reasoning_effort="none")

            def chat_json(self, _prompt: str, payload: dict) -> dict:
                out = []
                for c in payload["candidates"]:
                    w = c["word"]
                    if w == "老播客":
                        out.append({"word": w, "p_useful": 0.85, "p_valid": 0.90, "p_ad": 0.01, "p_risk": 0.00, "pinyin": "lao bo ke", "tag": "podcast"})
                    else:
                        out.append({"word": w, "p_useful": 0.85, "p_valid": 0.90, "p_ad": 0.01, "p_risk": 0.00, "pinyin": "jing dian", "tag": "old_classic"})
                return {"results": out}

        class ReviewerClient:
            cfg = llm.LLMConfig(name="r", base_url="https://example.invalid", api_key="x", model="m2", reasoning_effort="none")

            def chat_json(self, _prompt: str, payload: dict) -> dict:
                out = []
                for c in payload["candidates"]:
                    w = c["word"]
                    if w == "老播客":
                        out.append({"word": w, "p_useful": 0.82, "p_valid": 0.90, "p_ad": 0.01, "p_risk": 0.00, "pinyin": "lao bo ke", "tag": "podcast"})
                    else:
                        out.append({"word": w, "p_useful": 0.82, "p_valid": 0.90, "p_ad": 0.01, "p_risk": 0.00, "pinyin": "jing dian", "tag": "old_classic"})
                return {"results": out}

        class ArbiterClient:
            cfg = llm.LLMConfig(name="a", base_url="https://example.invalid", api_key="x", model="m3", reasoning_effort="none")
            seen_words: list[str] = []

            def chat_json(self, _prompt: str, payload: dict) -> dict:
                self.seen_words = [c["word"] for c in payload["candidates"]]
                return {
                    "results": [
                        {"word": "老播客", "p_useful": 0.70, "p_valid": 0.90, "p_ad": 0.01, "p_risk": 0.00, "pinyin": "lao bo ke", "tag": "podcast"},
                        {"word": "经典", "p_useful": 0.70, "p_valid": 0.90, "p_ad": 0.01, "p_risk": 0.00, "pinyin": "jing dian", "tag": "old_classic"},
                    ]
                }

        arb = ArbiterClient()
        cands = [self._cand("老播客"), self._cand("经典")]
        decisions = {d.word: d for d in llm.audit_candidates_multi_round(cands, self.master, PrimaryClient(), reviewer=ReviewerClient(), arbiter=arb)}
        # Reject tags must NEVER auto-approve into GREEN zone and must be rejected in Round 3.
        self.assertCountEqual(arb.seen_words, ["老播客", "经典"])
        self.assertFalse(decisions["老播客"].keep)
        self.assertFalse(decisions["经典"].keep)
        self.assertNotEqual(decisions["老播客"].zone, "green")
        self.assertNotEqual(decisions["经典"].zone, "green")

    def test_truncated_response_splits_batch_and_raw_decode_handles_trailing_data(self) -> None:
        parsed = llm._parse_json_object('{"results": []}\n{"extra": 1}')
        self.assertEqual(parsed, {"results": []})

        class TruncatingClient:
            cfg = llm.LLMConfig(name="t", base_url="https://example.invalid", api_key="x", model="m", reasoning_effort="low")
            batch_sizes: list[int] = []

            def chat_json(self, _prompt: str, payload: dict) -> dict:
                cands = payload["candidates"]
                self.batch_sizes.append(len(cands))
                if len(cands) > 1:
                    raise llm.TruncatedResponseError("finish_reason=length")
                w = cands[0]["word"]
                return {"results": [{"word": w, "p_useful": 0.85, "p_valid": 0.95, "p_ad": 0.0, "p_risk": 0.0, "pinyin": "qi ri shi jie", "tag": "game"}]}

        cli = TruncatingClient()
        cands = [self._cand("七日世界"), self._cand("经典")]
        decs = llm.audit_candidates_multi_round(cands, self.master, cli, reviewer=None, arbiter=None)
        self.assertEqual(len(decs), 2)
        self.assertIn(2, cli.batch_sizes)
        self.assertEqual(cli.batch_sizes.count(1), 2)


class HotwordsRealLibrimeTests(unittest.TestCase):
    def test_hotwords_compose_in_full_pinyin_sentence_and_flypy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pkg = Path(td) / "pkg"
            lex = {
                "entries": [
                    ["我", "wo", 50000],
                    ["想", "xiang", 40000],
                    ["玩", "wan", 30000],
                    ["你", "ni", 50000],
                    ["好", "hao", 50000],
                    ["你好", "ni hao", 100000],
                    ["七", "qi", 10000],
                    ["日", "ri", 10000],
                    ["世", "shi", 10000],
                    ["界", "jie", 10000],
                    ["灵", "ling", 10000],
                    ["感", "gan", 10000],
                    ["菇", "gu", 10000],
                ]
            }
            compiler.write_rime_files(lex, pkg, version="2026-12-08", base_lex=lex)
            # Populate hotwords tables (simulating synced zh + en hotwords files)
            hw_text = bh._render_hotwords_dict(
                [("七日世界", "qi ri shi jie", 4000), ("灵感菇", "ling gan gu", 4000)],
                "2026-12-08",
            )
            (pkg / "dicts" / "songyan_hotwords.dict.yaml").write_text(hw_text, encoding="utf-8")
            en_hw_text = bh._render_en_hotwords_dict(
                [("ComfyUI", "comfyui", 3500)],
                "2026-12-08",
            )
            (pkg / "dicts" / "songyan_en_hotwords.dict.yaml").write_text(en_hw_text, encoding="utf-8")

            ws = Path(td) / "ws"
            all_custom = (
                "patch:\n"
                "  schema_list:\n"
                "    - schema: songyan_pinyin\n"
                "    - schema: songyan_flypy\n"
            )
            shared, user, log = rime_test._prep_dirs(
                ws, pkg, "hotwords", custom_files={"default.custom.yaml": all_custom}
            )
            r = rime_test.RealRime(shared, user, log)
            try:
                r.deploy()

                # Standalone hotword
                sid = r.create_session("songyan_pinyin")
                cands, _, _ = r.candidates_for_keys(sid, "qirishijie")
                r.destroy_session(sid)
                self.assertIn("七日世界", cands)
                self.assertEqual(cands[0], "七日世界")

                # Full sentence containing the hotword (Plan A benefit!)
                sid = r.create_session("songyan_pinyin")
                sent_cands, _, _ = r.candidates_for_keys(sid, "woxiangwanqirishijie")
                r.destroy_session(sid)
                self.assertTrue(
                    any("七日世界" in c for c in sent_cands[:3]),
                    f"Expected sentence with 七日世界 in top-3, got {sent_cands[:5]}",
                )

                # Core everyday word is untouched
                sid = r.create_session("songyan_pinyin")
                hi_cands, _, _ = r.candidates_for_keys(sid, "nihao")
                r.destroy_session(sid)
                self.assertEqual(hi_cands[0], "你好")

                # Xiaohe Shuangpin works automatically via songyan_algebra:
                # qi -> qi, ri -> ri, shi -> ui (sh=u, i=i), jie -> jp (ie=p)
                sid = r.create_session("songyan_flypy")
                flypy_cands, _, _ = r.candidates_for_keys(sid, "qiriuijp")
                r.destroy_session(sid)
                self.assertIn("七日世界", flypy_cands[:3])

                # English mixed-input hotword surfaces through songyan_en -> dicts/songyan_en_hotwords
                sid = r.create_session("songyan_pinyin")
                en_cands, _, _ = r.candidates_for_keys(sid, "comfyui")
                r.destroy_session(sid)
                self.assertIn("ComfyUI", en_cands[:3])
            finally:
                if hasattr(r, "finalize"):
                    r.finalize()


class HotwordsLifecycleAndAgingTests(unittest.TestCase):
    def test_soaking_pool_eviction_tiered_aging_and_cache_pruning(self) -> None:
        import datetime as dt

        with tempfile.TemporaryDirectory() as td:
            cache = llm.JudgmentCache(Path(td) / "cache.json", reject_ttl_days=90)
            today = dt.date(2026, 12, 8)
            iso = lambda days_ago: (today - dt.timedelta(days=days_ago)).isoformat()

            # Approved words across all 3 tiers + one rejected + one dormant old approved
            for w, tier, decided_ago in [
                ("核心长青", "core", 10),
                ("核心过期", "core", 280),
                ("趋势活跃", "trend", 20),
                ("趋势过期", "trend", 130),
                ("垂类活跃", "niche", 10),
                ("垂类过期", "niche", 70),
                ("休眠老词", "trend", 400),
            ]:
                cache.approved[w] = {"pinyin": "a b c d", "tier": tier, "decided_at": iso(decided_ago), "p_useful": 0.80}
            cache.rejected["刚拒词"] = {"reason": "podcast", "decided_at": iso(5)}
            cache.rejected["过期拒词"] = {"reason": "niche", "decided_at": iso(95)}

            pool = {
                "一日游标题": {"last_seen": iso(15), "days_seen": 1, "sources": ["weibo"]},  # >14d soak -> evict
                "正在浸泡": {"last_seen": iso(7), "days_seen": 1, "sources": ["weibo"]},  # <=14d soak -> keep
                "核心长青": {"last_seen": iso(200), "days_seen": 5, "sources": ["a"]},  # core <=270d -> keep
                "核心过期": {"last_seen": iso(275), "days_seen": 5, "sources": ["a"]},  # core >270d -> evict
                "趋势活跃": {"last_seen": iso(90), "days_seen": 3, "sources": ["a"]},  # trend <=120d -> keep
                "趋势过期": {"last_seen": iso(125), "days_seen": 3, "sources": ["a"]},  # trend >120d -> evict
                "垂类活跃": {"last_seen": iso(50), "days_seen": 2, "sources": ["a"]},  # niche <=60d -> keep
                "垂类过期": {"last_seen": iso(65), "days_seen": 2, "sources": ["a"]},  # niche >60d -> evict
                "刚拒词": {"last_seen": iso(1), "days_seen": 1, "sources": ["a"]},  # rejected -> evict from pool
                "入主词库": {"last_seen": iso(0), "days_seen": 2, "sources": ["a"]},  # merged into master -> evict
            }

            stats = bh.prune_pool(pool, cache, lambda w: w == "入主词库", today)
            self.assertEqual(stats, {"master_merged": 1, "rejected_evicted": 1, "soak_expired": 1, "aged_out": 3})
            self.assertEqual(set(pool.keys()), {"正在浸泡", "核心长青", "趋势活跃", "垂类活跃"})

            pruned_app, pruned_rej = cache.prune(today, set(pool.keys()), lambda w: w == "入主词库")
            self.assertEqual(pruned_app, 1)  # 休眠老词 (>365d & not in pool) pruned
            self.assertEqual(pruned_rej, 1)  # 过期拒词 (>90d) pruned
            self.assertIn("刚拒词", cache.rejected)
            self.assertNotIn("过期拒词", cache.rejected)
            self.assertNotIn("休眠老词", cache.approved)

    def test_smooth_recency_decay_lets_fresh_hotword_outrank_stale_hotword(self) -> None:
        # Fresh trend word (age=0d, p_useful=0.78) vs stale high-score trend word (age=90d, p_useful=0.84)
        fresh_w = bh.calibrate_hotword_weight(p_useful=0.78, tier="trend", days_seen=2, source_count=2, age_days=0)
        stale_w = bh.calibrate_hotword_weight(p_useful=0.84, tier="trend", days_seen=10, source_count=4, age_days=90)
        self.assertGreater(fresh_w, stale_w)
        # Grace period preserves full weight; decay stays monotonically non-increasing down to DECAY_FLOOR
        self.assertEqual(bh.recency_decay(0, "trend"), 1.0)
        self.assertEqual(bh.recency_decay(14, "trend"), 1.0)
        self.assertLess(bh.recency_decay(59, "trend"), 0.55)
        self.assertGreaterEqual(bh.recency_decay(500, "niche"), bh.DECAY_FLOOR)
        # Consumer app tag is dampened relative to tech/cultural hotwords at identical scores
        tech_w = bh.calibrate_hotword_weight(0.85, "core", 2, 2, 0, tag="tech")
        app_w = bh.calibrate_hotword_weight(0.85, "core", 2, 2, 0, tag="app")
        self.assertLess(app_w, int(tech_w * 0.80))

    def test_bootstrap_admitted_entries_survive_normal_run_and_aged_out_entries_still_soak(self) -> None:
        import datetime as dt

        today = dt.date(2026, 12, 9)
        master = hp.MasterLexiconIndex.from_dict_lines([
            "---", "name: test", "...",
            "一\tyi\t50000",
            "加\tjia\t50000",
            "旧\tjiu\t20000",
            "词\tci\t20000",
            "新\txin\t20000",
            "梗\tgeng\t20000",
            "溢\tyi\t20000",
            "出\tchu\t20000",
        ])

        with tempfile.TemporaryDirectory() as td:
            zh_cache = llm.JudgmentCache(Path(td) / "zh_cache.json")
            for w, py, p_u in [
                ("一加", "yi jia", 0.90),
                ("旧词", "jiu ci", 0.85),
                ("新梗", "xin geng", 0.80),
                ("溢出", "yi chu", 0.60),
            ]:
                zh_cache.approved[w] = {
                    "pinyin": py,
                    "tier": "trend",
                    "decided_at": "2026-12-08",
                    "p_useful": p_u,
                }

            # "一加": bootstrap-admitted on day 1 (single source, unstructured, no admitted flag yet,
            #        already live in existing dict).
            # "新梗": previously marked admitted=True (single source, unstructured).
            # "旧词": previously aged out (not in existing dict), re-seen once today (admitted=False).
            # "溢出": active low-weight entry that should be cut off when max_entries=2.
            zh_pool = {
                "一加": {"first_seen": "2026-12-08", "last_seen": "2026-12-08", "days_seen": 1, "sources": ["bilibili_rank_tech"], "mainland": True, "structured": False},
                "新梗": {"first_seen": "2026-12-08", "last_seen": "2026-12-08", "days_seen": 1, "sources": ["weibo"], "mainland": True, "structured": False, "admitted": True},
                "旧词": {"first_seen": "2026-12-09", "last_seen": "2026-12-09", "days_seen": 1, "sources": ["weibo"], "mainland": True, "structured": False, "admitted": False},
                "溢出": {"first_seen": "2026-12-08", "last_seen": "2026-12-08", "days_seen": 1, "sources": ["weibo"], "mainland": True, "structured": False, "admitted": True},
            }

            zh_rows = bh.assemble_active_zh_rows(
                pool=zh_pool,
                cache=zh_cache,
                master=master,
                today=today,
                existing_words={"一加", "新梗", "溢出"},
                allow_bootstrap=False,
                max_entries=2,
            )
            self.assertEqual([r[0] for r in zh_rows], ["一加", "新梗"])
            # Bootstrap entry is promoted to persistent admitted=True
            self.assertTrue(zh_pool["一加"]["admitted"])
            # Overflow active entry is evicted from pool, while re-soaking entry stays in pool
            self.assertNotIn("溢出", zh_pool)
            self.assertIn("旧词", zh_pool)
            self.assertFalse(zh_pool["旧词"]["admitted"])

            # Re-soaking entry expires on SOAK_TTL_DAYS (14d), NOT ACTIVE_TTL_DAYS (120d)
            zh_pool["旧词"]["last_seen"] = "2026-11-20"
            prune_stats = bh.prune_pool(zh_pool, zh_cache, master.has_word, today)
            self.assertEqual(prune_stats["soak_expired"], 1)
            self.assertNotIn("旧词", zh_pool)

            # Same guarantee for English mixed-input hotwords (the exact CI circuit-breaker scenario)
            en_cache = llm.JudgmentCache(Path(td) / "en_cache.json")
            for code, disp, p_u in [
                ("carplay", "CarPlay", 0.90),
                ("ayaneo", "AYANEO", 0.85),
                ("resoak", "Resoak", 0.80),
                ("overflow", "Overflow", 0.60),
            ]:
                en_cache.approved[code] = {
                    "pinyin": disp,
                    "tier": "trend",
                    "decided_at": "2026-12-08",
                    "p_useful": p_u,
                }
            en_pool = {
                "carplay": {"display": "CarPlay", "first_seen": "2026-12-08", "last_seen": "2026-12-08", "days_seen": 1, "sources": ["rss_cnbeta"]},
                "ayaneo": {"display": "AYANEO", "first_seen": "2026-12-08", "last_seen": "2026-12-08", "days_seen": 1, "sources": ["rss_ithome"], "admitted": True},
                "resoak": {"display": "Resoak", "first_seen": "2026-12-09", "last_seen": "2026-12-09", "days_seen": 1, "sources": ["rss_hn"], "admitted": False},
                "overflow": {"display": "Overflow", "first_seen": "2026-12-08", "last_seen": "2026-12-08", "days_seen": 1, "sources": ["rss_hn"], "admitted": True},
            }
            en_rows = bh.assemble_active_en_rows(
                en_pool=en_pool,
                en_cache=en_cache,
                en_in_master=lambda _c: False,
                today=today,
                existing_codes={"carplay", "ayaneo", "overflow"},
                allow_bootstrap=False,
                max_entries=2,
            )
            self.assertEqual([r[1] for r in en_rows], ["carplay", "ayaneo"])
            self.assertTrue(en_pool["carplay"]["admitted"])
            self.assertNotIn("overflow", en_pool)
            self.assertIn("resoak", en_pool)
            # Once "resoak" reaches 2 sightings, it resurrects cleanly
            en_pool["resoak"]["days_seen"] = 2
            en_rows2 = bh.assemble_active_en_rows(
                en_pool=en_pool,
                en_cache=en_cache,
                en_in_master=lambda _c: False,
                today=today,
                existing_codes={"carplay", "ayaneo"},
                allow_bootstrap=False,
                max_entries=5,
            )
            self.assertEqual({r[1] for r in en_rows2}, {"carplay", "ayaneo", "resoak"})
            self.assertTrue(en_pool["resoak"]["admitted"])


class HotwordsEnglishAndDualManifestTests(unittest.TestCase):
    def test_en_master_dedup_and_idempotent_dict_version(self) -> None:
        codes = bh.load_en_master_codes()
        self.assertGreater(len(codes), 50000)
        self.assertIn("claude", codes)
        self.assertIn("deepseek", codes)
        self.assertIn("openai", codes)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "songyan_en_hotwords.dict.yaml"
            rows = [("ComfyUI", "comfyui", 3500)]
            p.write_text(bh._render_en_hotwords_dict(rows, "2026-12-08"), encoding="utf-8")
            # Identical body preserves previous version for CI idempotency
            self.assertEqual(
                bh._existing_dict_version_if_body_same(p, ["ComfyUI\tcomfyui\t3500"]),
                "2026-12-08",
            )
            # Changed body invalidates cached version so date updates
            self.assertIsNone(
                bh._existing_dict_version_if_body_same(p, ["ComfyUI\tcomfyui\t3400"])
            )

    def test_en_three_round_audit_green_red_gray_and_casing(self) -> None:
        class FakeEnClient:
            def __init__(self, responses: dict[str, dict]) -> None:
                self.cfg = llm.LLMConfig(name="fake", base_url="https://example.invalid", api_key="k", model="m")
                self.responses = responses

            def chat_json(self, _prompt: str, payload: dict) -> dict:
                out = []
                for c in payload["candidates"]:
                    code = c["code"]
                    if code in self.responses:
                        out.append({"code": code, **self.responses[code]})
                return {"results": out}

        cands = [
            llm.EnCandidateMeta(code="comfyui", display="ComfyUI", sources=["github_trending", "hn_top"], category="realtime_en"),
            llm.EnCandidateMeta(code="foobar", display="foobar", sources=["hn_top"], category="realtime_en"),
            llm.EnCandidateMeta(code="vllm", display="vLLM", sources=["github_trending"], category="realtime_en"),
            llm.EnCandidateMeta(code="badcase", display="badcase", sources=["github_trending"], category="realtime_en"),
        ]
        primary = FakeEnClient({
            "comfyui": {"p_useful": 0.90, "p_valid": 0.96, "p_ad": 0.02, "p_risk": 0.0, "canonical": "ComfyUI", "tag": "tech"},
            "foobar": {"p_useful": 0.15, "p_valid": 0.30, "p_ad": 0.05, "p_risk": 0.0, "canonical": "foobar", "tag": "fragment"},
            "vllm": {"p_useful": 0.85, "p_valid": 0.92, "p_ad": 0.02, "p_risk": 0.0, "canonical": "vLLM", "tag": "tech"},
            "badcase": {"p_useful": 0.85, "p_valid": 0.95, "p_ad": 0.02, "p_risk": 0.0, "canonical": "Mismatch", "tag": "tech"},
        })
        reviewer = FakeEnClient({
            "comfyui": {"p_useful": 0.88, "p_valid": 0.95, "p_ad": 0.02, "p_risk": 0.0, "canonical": "ComfyUI", "tag": "tech"},
            "vllm": {"p_useful": 0.55, "p_valid": 0.88, "p_ad": 0.02, "p_risk": 0.0, "canonical": "vLLM", "tag": "tech"},
            "badcase": {"p_useful": 0.85, "p_valid": 0.95, "p_ad": 0.02, "p_risk": 0.0, "canonical": "Mismatch", "tag": "tech"},
        })
        arbiter = FakeEnClient({
            "vllm": {"p_useful": 0.80, "p_valid": 0.94, "p_ad": 0.01, "p_risk": 0.0, "canonical": "vLLM", "tag": "tech"},
            "badcase": {"p_useful": 0.85, "p_valid": 0.95, "p_ad": 0.02, "p_risk": 0.0, "canonical": "Mismatch", "tag": "tech"},
        })

        decisions = {d.word: d for d in llm.audit_en_candidates_multi_round(cands, primary, reviewer, arbiter)}
        self.assertTrue(decisions["comfyui"].keep)
        self.assertEqual(decisions["comfyui"].pinyin, "ComfyUI")
        self.assertEqual(decisions["comfyui"].zone, "green")
        self.assertFalse(decisions["foobar"].keep)
        self.assertEqual(decisions["foobar"].zone, "red")
        self.assertTrue(decisions["vllm"].keep)
        self.assertEqual(decisions["vllm"].pinyin, "vLLM")
        self.assertEqual(decisions["vllm"].zone, "gray_approved")
        # Canonical mismatch (Mismatch != badcase) must fail closed
        self.assertFalse(decisions["badcase"].keep)

    def test_en_single_model_fallback_preserves_zone_tier_and_reason(self) -> None:
        class FakeEnClient:
            cfg = llm.LLMConfig(name="fake_en", base_url="https://example.invalid", api_key="k", model="m", reasoning_effort="none")

            def chat_json(self, _prompt: str, payload: dict) -> dict:
                responses = {
                    "comfyui": {"p_useful": 0.90, "p_valid": 0.96, "p_ad": 0.02, "p_risk": 0.00, "canonical": "ComfyUI", "tag": "tech"},
                    "risky": {"p_useful": 0.85, "p_valid": 0.90, "p_ad": 0.01, "p_risk": 0.60, "canonical": "Risky", "tag": "safety_pol"},
                    "badcase": {"p_useful": 0.88, "p_valid": 0.95, "p_ad": 0.01, "p_risk": 0.00, "canonical": "WrongWord", "tag": "tech"},
                    # "omitted" intentionally absent to verify shared _fill_omitted_scores fail-closed behavior
                }
                return {
                    "results": [
                        {"code": c["code"], **responses[c["code"]]}
                        for c in payload["candidates"]
                        if c["code"] in responses
                    ]
                }

        self.assertEqual(llm.audit_en_candidates_multi_round([], FakeEnClient(), reviewer=None), [])

        cands = [
            llm.EnCandidateMeta(code="comfyui", display="ComfyUI", sources=["github_trending"], category="realtime_en"),
            llm.EnCandidateMeta(code="risky", display="Risky", sources=["hn_top"], category="realtime_en"),
            llm.EnCandidateMeta(code="badcase", display="badcase", sources=["hn_top"], category="realtime_en"),
            llm.EnCandidateMeta(code="omitted", display="Omitted", sources=["hn_top"], category="realtime_en"),
        ]
        decisions = {d.word: d for d in llm.audit_en_candidates_multi_round(cands, FakeEnClient(), reviewer=None)}

        self.assertTrue(decisions["comfyui"].keep)
        self.assertEqual(decisions["comfyui"].pinyin, "ComfyUI")
        self.assertEqual(decisions["comfyui"].tier, "core")
        self.assertEqual(decisions["comfyui"].zone, "single")
        self.assertEqual(decisions["comfyui"].reason, "tech")
        self.assertFalse(decisions["comfyui"].safety_flag)

        # English single-model fallback preserves zone="single", tier="niche" on reject, raw s1.note as reason
        self.assertFalse(decisions["risky"].keep)
        self.assertEqual(decisions["risky"].zone, "single")
        self.assertEqual(decisions["risky"].tier, "niche")
        self.assertEqual(decisions["risky"].reason, "safety_pol")
        self.assertTrue(decisions["risky"].safety_flag)

        self.assertFalse(decisions["badcase"].keep)
        self.assertEqual(decisions["badcase"].zone, "single")
        self.assertEqual(decisions["badcase"].tier, "niche")
        self.assertEqual(decisions["badcase"].reason, "tech")

        self.assertFalse(decisions["omitted"].keep)
        self.assertEqual(decisions["omitted"].zone, "single")
        self.assertEqual(decisions["omitted"].reason, "omitted_by_model")

    def test_en_truncated_response_splits_batch(self) -> None:
        class TruncatingEnClient:
            cfg = llm.LLMConfig(name="t_en", base_url="https://example.invalid", api_key="k", model="m", reasoning_effort="low")
            batch_sizes: list[int] = []

            def chat_json(self, _prompt: str, payload: dict) -> dict:
                cands = payload["candidates"]
                self.batch_sizes.append(len(cands))
                if len(cands) > 1:
                    raise llm.TruncatedResponseError("finish_reason=length")
                c = cands[0]
                return {
                    "results": [
                        {
                            "code": c["code"],
                            "canonical": c["display"],
                            "p_useful": 0.88,
                            "p_valid": 0.95,
                            "p_ad": 0.01,
                            "p_risk": 0.00,
                            "tag": "tech",
                        }
                    ]
                }

        cli = TruncatingEnClient()
        cands = [
            llm.EnCandidateMeta(code="comfyui", display="ComfyUI", sources=["github_trending"], category="realtime_en"),
            llm.EnCandidateMeta(code="ghostty", display="Ghostty", sources=["hn_top"], category="realtime_en"),
        ]
        decs = {d.word: d for d in llm.audit_en_candidates_multi_round(cands, cli, reviewer=None, arbiter=None)}
        self.assertEqual(len(decs), 2)
        self.assertTrue(decs["comfyui"].keep)
        self.assertTrue(decs["ghostty"].keep)
        self.assertIn(2, cli.batch_sizes)
        self.assertEqual(cli.batch_sizes.count(1), 2)

    def test_en_content_refusal_quarantines_single_word(self) -> None:
        class RefusingEnClient:
            cfg = llm.LLMConfig(name="ref_en", base_url="https://example.invalid", api_key="k", model="m", reasoning_effort="none")

            def chat_json(self, _prompt: str, payload: dict) -> dict:
                cands = payload["candidates"]
                if any(c["code"] == "blockedword" for c in cands):
                    raise llm.ContentRefusalError("content_filter")
                return {
                    "results": [
                        {
                            "code": c["code"],
                            "canonical": c["display"],
                            "p_useful": 0.88,
                            "p_valid": 0.95,
                            "p_ad": 0.01,
                            "p_risk": 0.00,
                            "tag": "tech",
                        }
                        for c in cands
                    ]
                }

        cands = [
            llm.EnCandidateMeta(code="comfyui", display="ComfyUI", sources=["github_trending"], category="realtime_en"),
            llm.EnCandidateMeta(code="blockedword", display="BlockedWord", sources=["hn_top"], category="realtime_en"),
            llm.EnCandidateMeta(code="vllm", display="vLLM", sources=["github_trending"], category="realtime_en"),
        ]
        decisions = {d.word: d for d in llm.audit_en_candidates_multi_round(cands, RefusingEnClient(), reviewer=None)}
        self.assertTrue(decisions["comfyui"].keep)
        self.assertEqual(decisions["comfyui"].pinyin, "ComfyUI")
        self.assertFalse(decisions["blockedword"].keep)
        self.assertEqual(decisions["blockedword"].p_risk, 1.0)
        self.assertTrue(decisions["blockedword"].safety_flag)
        self.assertEqual(decisions["blockedword"].reason, "provider_safety_refusal")
        self.assertEqual(decisions["blockedword"].zone, "single")
        self.assertTrue(decisions["vllm"].keep)
        self.assertEqual(decisions["vllm"].pinyin, "vLLM")

    def test_dual_payload_hybrid_manifest_sign_verify_and_en_tamper(self) -> None:
        pqc_seed, pqc_pub = bh._generate_mldsa65_keypair()
        ed_priv, ed_pub = bh._generate_ed25519_keypair()
        zh_bytes = bh._render_hotwords_dict([("七日世界", "qi ri shi jie", 4000)], "2026-12-08").encode("utf-8")
        en_bytes = bh._render_en_hotwords_dict([("ComfyUI", "comfyui", 3500)], "2026-12-08").encode("utf-8")
        zh_gz = bh._deterministic_gzip(zh_bytes)
        en_gz = bh._deterministic_gzip(en_bytes)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "songyan_hotwords.dict.yaml.gz").write_bytes(zh_gz)
            (d / "songyan_en_hotwords.dict.yaml.gz").write_bytes(en_gz)
            manifest = {
                "schema_version": 1,
                "id": "songyan_hotwords",
                "file": "songyan_hotwords.dict.yaml.gz",
                "updated_at": "2026-12-08T12:00:00Z",
                "entry_count": 1,
                "dict_sha256": bh._sha256_bytes(zh_bytes),
                "gz_sha256": bh._sha256_bytes(zh_gz),
                "gz_size_bytes": len(zh_gz),
                "en_file": "songyan_en_hotwords.dict.yaml.gz",
                "en_entry_count": 1,
                "en_dict_sha256": bh._sha256_bytes(en_bytes),
                "en_gz_sha256": bh._sha256_bytes(en_gz),
                "en_gz_size_bytes": len(en_gz),
                "min_scheme_version": "1.0.0",
                "sig_algs": ["ML-DSA-65", "Ed25519"],
            }
            canonical = bh._canonical_manifest_payload(manifest)
            manifest["mldsa65_sig"] = bh._sign_mldsa65(canonical, pqc_seed)
            manifest["ed25519_sig"] = bh._sign_ed25519(canonical, ed_priv)
            (d / "hotwords-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            verified = bh.verify_signed_release(d, mldsa65_public_key_b64=pqc_pub, ed25519_public_key_b64=ed_pub)
            self.assertEqual(verified["en_entry_count"], 1)

            # Tampering en_gz must fail verification
            tampered_en = bytearray(en_gz)
            tampered_en[-1] ^= 0xFF
            (d / "songyan_en_hotwords.dict.yaml.gz").write_bytes(bytes(tampered_en))
            with self.assertRaises(ValueError):
                bh.verify_signed_release(d, mldsa65_public_key_b64=pqc_pub, ed25519_public_key_b64=ed_pub)


class ComplianceAndEnHotwordsFormatTests(unittest.TestCase):
    def test_zero_nc_compliance_and_nc_rejection(self) -> None:
        res = vds.verify_lock(strict_permissive=True, check_local_files=vds.SOURCES_DIR.is_dir())
        self.assertEqual(res["nc_audit"], "clean")
        self.assertEqual(res["flagged_needs_review"], [])

        # Confirm _check_zero_nc rejects NC licenses and known upstream-NC repos
        with self.assertRaises(ValueError):
            vds._check_zero_nc({
                "corpora": [{"id": "bad_nc", "repo": "org/ds", "license": "CC-BY-NC-4.0", "license_status": "verified_permissive"}]
            })
        with self.assertRaises(ValueError):
            vds._check_zero_nc({
                "corpora": [{"id": "bad_legco", "repo": "JackyHoCL/legco-yue-asr-transcript", "license": "Apache-2.0", "license_status": "verified_permissive"}]
            })
        with self.assertRaises(ValueError):
            vds._check_zero_nc({
                "corpora": [{"id": "bad_wenet", "repo": "TaurenMountain/WenetSpeech-Formal", "license": "CC-BY-4.0", "license_status": "verified_permissive"}]
            })

    def test_en_master_dict_and_corpus_freq_hook(self) -> None:
        p = ROOT / "schema" / "dicts" / "songyan_en.dict.yaml"
        words: set[str] = set()
        in_body = False
        for line in p.read_text(encoding="utf-8").splitlines():
            if not in_body:
                if line.strip() == "...":
                    in_body = True
                continue
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split("\t")
            self.assertEqual(len(parts), 3, f"Expected 3 tab-separated columns: {line!r}")
            disp, code, wt_s = parts
            self.assertTrue(all(ch.isalpha() and ch.islower() or ch == "'" for ch in code), f"Invalid code: {code!r}")
            self.assertGreater(int(wt_s), 0)
            words.add(disp)

        for must_have in (
            "WebRTC", "FastAPI", "Colab", "mmap", "k8s", "OAuth2", "HuggingFace",
            "LangChain", "DuckDB", "GGUF", "GRPO", "vLLM", "FlashAttention", "DeepSeek", "Qwen",
        ):
            self.assertIn(must_have, words)

        # Verify optional --corpus-freq hook boosts existing AOSP word weights cleanly
        import gzip as _gzip

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            mini_aosp = d / "aosp.combined.gz"
            mini_aosp.write_bytes(
                _gzip.compress(b"dictionary=main:en,version=54\nword=latency,f=80\nword=hello,f=160\n")
            )
            freq_tsv = d / "freq.tsv"
            freq_tsv.write_text("latency\t50000\n# comment\n123bad\t99999\n", encoding="utf-8")

            base_rows = dict(((w, c), wt) for w, c, wt in bed.build_entries(mini_aosp))
            boosted_rows = dict(((w, c), wt) for w, c, wt in bed.build_entries(mini_aosp, corpus_freq_path=freq_tsv))
            self.assertGreater(boosted_rows[("latency", "latency")], base_rows[("latency", "latency")])
            self.assertIn(("k8s", "kube"), boosted_rows)
            self.assertIn(("OAuth2", "oauth"), boosted_rows)

    def test_new_tech_ai_hotwords_sources_offline_mocked(self) -> None:
        # 1. HuggingFace Trending Models
        with mock.patch.object(
            src,
            "_http_get_json",
            return_value=[
                {"id": "Qwen/Qwen3-30B-A3B", "pipeline_tag": "text-generation"},
                {"id": "deepseek-ai/DeepSeek-R1", "pipeline_tag": ""},
            ],
        ):
            _, titles, reps = src.fetch_hf_trending_models(limit=10)
            self.assertTrue(reps[0].ok)
            self.assertEqual([t.title for t in titles], [
                "Qwen/Qwen3-30B-A3B [text-generation]",
                "deepseek-ai/DeepSeek-R1",
            ])

        # 2. HuggingFace Trending Spaces
        with mock.patch.object(
            src,
            "_http_get_json",
            return_value=[
                {"id": "black-forest-labs/FLUX.1-dev", "cardData": {"title": "Flux Playground"}},
                {"id": "org/Demo", "cardData": {"title": "Demo"}},
            ],
        ):
            _, titles, reps = src.fetch_hf_trending_spaces(limit=10)
            self.assertTrue(reps[0].ok)
            self.assertEqual([t.title for t in titles], [
                "black-forest-labs/FLUX.1-dev: Flux Playground",
                "org/Demo",
            ])

        # 3. Show HN (strips "Show HN:" prefix)
        with mock.patch.object(
            src,
            "_http_get_json",
            return_value={"hits": [{"title": "Show HN: Ghostty GPU terminal"}, {"title": "Show HN: DuckDB WASM"}]},
        ):
            _, titles, reps = src.fetch_hackernews_show(limit=10)
            self.assertTrue(reps[0].ok)
            self.assertEqual([t.title for t in titles], ["Ghostty GPU terminal", "DuckDB WASM"])

        # 4. Hacker News Top fallback to Firebase when Algolia raises
        def fake_hn_get(url: str, **_kwargs):
            if "algolia.com" in url:
                raise RuntimeError("algolia timeout")
            if url.endswith("topstories.json"):
                return [101, 102]
            if url.endswith("101.json"):
                return {"title": "FastAPI 1.0 Released"}
            if url.endswith("102.json"):
                return {"title": "WebRTC over QUIC"}
            raise AssertionError(f"unexpected url: {url}")

        with mock.patch.object(src, "_http_get_json", side_effect=fake_hn_get):
            _, titles, reps = src.fetch_hackernews_top(limit=5)
            self.assertTrue(reps[0].ok)
            self.assertEqual([t.title for t in titles], ["FastAPI 1.0 Released", "WebRTC over QUIC"])

        # 5. crates.io recent popular + graceful error isolation
        with mock.patch.object(
            src,
            "_http_get_json",
            return_value={"crates": [{"name": "tokio", "description": "Async runtime for Rust"}]},
        ):
            _, titles, reps = src.fetch_crates_recent_popular(limit=5)
            self.assertTrue(reps[0].ok)
            self.assertEqual([t.title for t in titles], ["tokio: Async runtime for Rust"])

        with mock.patch.object(src, "_http_get_json", side_effect=RuntimeError("network down")):
            _, titles, reps = src.fetch_hf_trending_models(limit=5)
            self.assertFalse(reps[0].ok)
            self.assertEqual(titles, [])


if __name__ == "__main__":
    unittest.main()
