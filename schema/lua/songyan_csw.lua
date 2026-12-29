-- Songyan One-Breath Code-Switching (CSW) Translator (GPL-3.0-only)
--
-- Enables continuous Chinese+English sentence composition (`woyonggithubkandocker` ->
-- `我用GitHub看Docker`, `zhegebugzenmexiu` -> `这个bug怎么修`, `hebeilatte` -> `喝杯latte`,
-- `yonggitpull` -> `用Git pull`, `wo'yong'github` -> `我用GitHub`,
-- `ngojunggithubtaidocker` -> `我用GitHub睇Docker`) without injecting English tokens
-- into `songyan_pinyin.table.bin` or `songyan_jyutping.table.bin`.
--
-- Keeping English CSW tokens out of `primary_table` guarantees 100% compatibility with
-- iOS/Android CompactSchemaAdapter (9/14/18-key folding budgets, canonical 9-key display,
-- and `keyboard_rewrite` lock_map generation) and avoids prism bloat or pure-Chinese
-- word hijacking across Full Pinyin, Flypy, Ziranma, MSPY, and Jyutping.

local PREFIX3, EXACT2
local M = {}

local MAX_CSW_CANDIDATES = 4
local ZH_SUBCHUNK_TOP_K = 4

-- Syntactic pre-English preferences for Mandarin Chinese chunks immediately preceding
-- an English token (e.g. `ba`+`PR` -> `把PR`, `woba`+`Java` -> `我把Java`, `liao`+`API` -> `聊API`).
-- Only reorders candidates already returned by `script_translator`; the original #1 stays in top-K
-- so SongyanLM can always pick the contextually best reading.
local PRE_EN_PREFERRED = {
  ba = "把",
  la = "拉",
  woba = "我把",
  liao = "聊",
  ti = "提",
  gai = "改",
}

-- Valid Mandarin pinyin initials for trailing incomplete syllable stability
-- (e.g. `woyonggithubk` while typing `woyonggithubkan`).
local PINYIN_INITIALS = {
  b = true, p = true, m = true, f = true, d = true, t = true, n = true, l = true,
  g = true, k = true, h = true, j = true, q = true, x = true, z = true, c = true,
  s = true, r = true, w = true, y = true,
}
local PINYIN_DIGRAPH_INITIALS = { zh = true, ch = true, sh = true }

local MAX_INPUT_LEN = 48
local MAX_SYL_LEN = 6

-- Reusable scratch table for DP syllable segmentation to avoid per-call allocations.
local _dp_ok = {}

local function clone_set(src)
  local dst = {}
  for k, v in pairs(src) do
    dst[k] = v
  end
  return dst
end

-- Inspect active `fuzz/...` rules from `speller/algebra` so CSW boundary DP honors all
-- 11 fuzzy pinyin presets identically to `script_translator`.
local function detect_fuzzy_flags(config)
  local flags = {}
  local any = false
  if not config then
    return flags, false
  end
  local ok, list = pcall(function() return config:get_list("speller/algebra") end)
  if not ok or not list then
    return flags, false
  end
  local sz = list.size or 0
  for i = 0, sz - 1 do
    local ok_v, val = pcall(function() return list:get_value_at(i) end)
    local rule = (ok_v and val) and val:get_string() or nil
    if rule and string.sub(rule, 1, 5) == "fuzz/" then
      if rule == "fuzz/^zh/z/" or rule == "fuzz/^z(?!h)/zh/" then
        flags.zh_z = true; any = true
      elseif rule == "fuzz/^ch/c/" or rule == "fuzz/^c(?!h)/ch/" then
        flags.ch_c = true; any = true
      elseif rule == "fuzz/^sh/s/" or rule == "fuzz/^s(?!h)/sh/" then
        flags.sh_s = true; any = true
      elseif rule == "fuzz/^n/l/" or rule == "fuzz/^l/n/" then
        flags.n_l = true; any = true
      elseif rule == "fuzz/^r/l/" or rule == "fuzz/^l/r/" then
        flags.r_l = true; any = true
      elseif rule == "fuzz/^f/h/" or rule == "fuzz/^h/f/" then
        flags.f_h = true; any = true
      elseif string.find(rule, "an$/$1ang/", 1, true) or string.find(rule, "ang$/$1an/", 1, true) then
        flags.an_ang = true; any = true
      elseif rule == "fuzz/en$/eng/" or rule == "fuzz/eng$/en/" then
        flags.en_eng = true; any = true
      elseif rule == "fuzz/in$/ing/" or rule == "fuzz/ing$/in/" then
        flags.in_ing = true; any = true
      elseif rule == "fuzz/ian$/iang/" or rule == "fuzz/iang$/ian/" then
        flags.ian_iang = true; any = true
      elseif rule == "fuzz/uan$/uang/" or rule == "fuzz/uang$/uan/" then
        flags.uan_uang = true; any = true
      end
    end
  end
  return flags, any
end

local function expand_fuzzy_mandarin(base_syls, flags)
  local syls = clone_set(base_syls)
  for _ = 1, 2 do
    local add = {}
    for s in pairs(syls) do
      local c1 = string.sub(s, 1, 1)
      local c2 = string.sub(s, 1, 2)
      if flags.zh_z then
        if c2 == "zh" then add["z" .. string.sub(s, 3)] = true
        elseif c1 == "z" then add["zh" .. string.sub(s, 2)] = true end
      end
      if flags.ch_c then
        if c2 == "ch" then add["c" .. string.sub(s, 3)] = true
        elseif c1 == "c" then add["ch" .. string.sub(s, 2)] = true end
      end
      if flags.sh_s then
        if c2 == "sh" then add["s" .. string.sub(s, 3)] = true
        elseif c1 == "s" then add["sh" .. string.sub(s, 2)] = true end
      end
      if flags.n_l then
        if c1 == "n" then add["l" .. string.sub(s, 2)] = true
        elseif c1 == "l" then add["n" .. string.sub(s, 2)] = true end
      end
      if flags.r_l then
        if c1 == "r" then add["l" .. string.sub(s, 2)] = true
        elseif c1 == "l" then add["r" .. string.sub(s, 2)] = true end
      end
      if flags.f_h then
        if c1 == "f" then add["h" .. string.sub(s, 2)] = true
        elseif c1 == "h" then add["f" .. string.sub(s, 2)] = true end
      end
      if flags.an_ang then
        local pre_an = string.match(s, "^(.*)an$")
        if pre_an and not string.match(pre_an, "[iu]$") then
          add[pre_an .. "ang"] = true
        end
        local pre_ang = string.match(s, "^(.*)ang$")
        if pre_ang and not string.match(pre_ang, "[iu]$") then
          add[pre_ang .. "an"] = true
        end
      end
      if flags.en_eng then
        local pre = string.match(s, "^(.*)en$")
        if pre then add[pre .. "eng"] = true end
        local pre2 = string.match(s, "^(.*)eng$")
        if pre2 then add[pre2 .. "en"] = true end
      end
      if flags.in_ing then
        local pre = string.match(s, "^(.*)in$")
        if pre then add[pre .. "ing"] = true end
        local pre2 = string.match(s, "^(.*)ing$")
        if pre2 then add[pre2 .. "in"] = true end
      end
      if flags.ian_iang then
        local pre = string.match(s, "^(.*)ian$")
        if pre then add[pre .. "iang"] = true end
        local pre2 = string.match(s, "^(.*)iang$")
        if pre2 then add[pre2 .. "ian"] = true end
      end
      if flags.uan_uang then
        local pre = string.match(s, "^(.*)uan$")
        if pre then add[pre .. "uang"] = true end
        local pre2 = string.match(s, "^(.*)uang$")
        if pre2 then add[pre2 .. "uan"] = true end
      end
    end
    for k in pairs(add) do
      if #k >= 1 and #k <= MAX_SYL_LEN then
        syls[k] = true
      end
    end
  end
  return syls
end

local function expand_fuzzy_dp(base_codes, schema_id, flags)
  local codes = clone_set(base_codes)
  local init_pairs = {}
  if flags.zh_z then init_pairs[#init_pairs + 1] = { "v", "z" } end
  if flags.ch_c then init_pairs[#init_pairs + 1] = { "i", "c" } end
  if flags.sh_s then init_pairs[#init_pairs + 1] = { "u", "s" } end
  if flags.n_l then init_pairs[#init_pairs + 1] = { "n", "l" } end
  if flags.r_l then init_pairs[#init_pairs + 1] = { "r", "l" } end
  if flags.f_h then init_pairs[#init_pairs + 1] = { "f", "h" } end

  local fin_pairs = {}
  if flags.an_ang then fin_pairs[#fin_pairs + 1] = { "j", "h" } end
  if flags.en_eng then fin_pairs[#fin_pairs + 1] = { "f", "g" } end
  if schema_id == "songyan_flypy" then
    if flags.in_ing then fin_pairs[#fin_pairs + 1] = { "b", "k" } end
    if flags.ian_iang then fin_pairs[#fin_pairs + 1] = { "m", "l" } end
    if flags.uan_uang then fin_pairs[#fin_pairs + 1] = { "r", "l" } end
  elseif schema_id == "songyan_double_pinyin" then
    if flags.in_ing then fin_pairs[#fin_pairs + 1] = { "n", "y" } end
    if flags.ian_iang then fin_pairs[#fin_pairs + 1] = { "m", "d" } end
    if flags.uan_uang then fin_pairs[#fin_pairs + 1] = { "r", "d" } end
  elseif schema_id == "songyan_mspy" then
    if flags.in_ing then fin_pairs[#fin_pairs + 1] = { "n", ";" } end
    if flags.ian_iang then fin_pairs[#fin_pairs + 1] = { "m", "d" } end
    if flags.uan_uang then fin_pairs[#fin_pairs + 1] = { "r", "d" } end
  end

  for _ = 1, 2 do
    local add = {}
    for code in pairs(codes) do
      local a = string.sub(code, 1, 1)
      local b = string.sub(code, 2, 2)
      for i = 1, #init_pairs do
        local p = init_pairs[i]
        if a == p[1] then add[p[2] .. b] = true
        elseif a == p[2] then add[p[1] .. b] = true end
      end
      for i = 1, #fin_pairs do
        local p = fin_pairs[i]
        if b == p[1] then add[a .. p[2]] = true
        elseif b == p[2] then add[a .. p[1]] = true end
      end
    end
    for k in pairs(add) do
      codes[k] = true
    end
  end
  return codes
end

-- Generated companions append their physical key groups to the source algebra.
-- Use that projection for both languages. Full-pinyin nine-key uses native CSW.
local function compact_layout(cfg, schema_id)
  local layout = string.match(schema_id, "^keyboard_%x+_(%d+)$")
  if layout ~= "14" and layout ~= "18" and layout ~= "9" then return nil end
  local source = cfg:get_string("keyboard_adapter/source_schema")
  if not (source == "songyan_flypy" or source == "songyan_mspy" or
          source == "songyan_double_pinyin" or (source == "songyan_pinyin" and layout ~= "9")) then
    return nil
  end
  if cfg:get_string("keyboard_adapter/adapter_schema") ~= schema_id or
     cfg:get_string("keyboard_rewrite/adapter_schema") ~= schema_id or
     cfg:get_string("keyboard_rewrite/source_schema") ~= source or
     cfg:get_string("translator/dictionary") ~= "songyan_pinyin" or
     cfg:get_string("songyan_en/prism") ~= schema_id .. "_songyan_en" then return nil end

  local rules = cfg:get_list("speller/algebra")
  local groups = layout == "14" and 12 or 8
  if not rules or rules.size < groups then return nil end
  local pattern = layout == "9" and "^derive/%[([a-z]+)%]/([2-9])/$" or "^derive/([a-z])/([a-z])/$"
  local fold, count = {}, 0
  for i = rules.size - groups, rules.size - 1 do
    local rule = rules:get_value_at(i)
    if not rule then return nil end
    local letters, key = string.match(rule:get_string(), pattern)
    if not letters then return nil end
    for ch in string.gmatch(letters, ".") do
      if fold[ch] then return nil end
      fold[ch], count = key, count + 1
    end
  end
  if layout == "9" and count ~= 26 then return nil end
  return { source = source, layout = layout, fold = fold }
end

local function fold_spelling(env, data)
  local compact = env.compact
  local syls, buckets = {}, {}
  for syll in pairs(env.syls) do
    syls[(string.gsub(syll, "[a-z]", compact.fold))] = true
  end
  env.syls = syls
  env.en_block_syls = syls
  for disp, wt in string.gmatch(data.compact_words, "([A-Za-z]+):(%d+)") do
    local mapped = string.gsub(string.lower(disp), "[a-z]", compact.fold)
    local key = string.sub(mapped, 1, 3)
    local line = mapped .. "\t" .. disp .. "\t" .. wt .. "\t1"
    local list = buckets[key]
    if list then
      list[#list + 1] = line
    else
      buckets[key] = { line }
    end
  end
  local index = {}
  for key, list in pairs(buckets) do
    index[key] = table.concat(list, "\n")
  end
  compact.index = index
end

-- A reading locked at the end has no trailing delimiter when typing resumes.
-- Keep each verified alias indivisible, and pass it unchanged to script_translator.
local function compact_input(env, input)
  local compact = env.compact
  local bad = compact.layout == "9" and "[^2-9;']" or "[^a-z;']"
  if not string.find(input, bad) then return input end
  if not string.find(input, "90%d%d%d") then return nil end
  if not compact.aliases then
    local map = env.engine.schema.config:get_map("keyboard_rewrite/lock_map")
    if not map then return nil end
    local aliases = {}
    for _, syll in ipairs(map:keys()) do
      local code = map:get_value(syll)
      if not code then return nil end
      aliases[code:get_string()] = true
    end
    compact.aliases = aliases
  end
  input = string.gsub(input, "90%d%d%d", "'%0'")
  input = string.gsub(input, "'+", "'")
  for chunk in string.gmatch(input, "[^']+") do
    if string.find(chunk, bad) and not compact.aliases[chunk] then return nil end
  end
  return input
end

-- The native decoder has its own index. Only load the Lua vocabulary when
-- a Rime translator actually receives an eligible spelling.
local function prepare_spelling(env)
  local data = require("songyan_csw_words")
  if not env.compact then PREFIX3 = data.get_prefix3() end
  if not EXACT2 then
    local parsed_exact2 = {}
    for p2, entry2 in pairs(data.exact2 or {}) do
      local disp2, wt2_s, prio2_s = string.match(entry2, "^([^\t\n]+)\t(%d+)\t([01])$")
      if disp2 then
        parsed_exact2[p2] = { disp2, tonumber(wt2_s), prio2_s == "1" }
      end
    end
    EXACT2 = parsed_exact2
  end
  local schema_id = env.source_schema
  local cfg = env.engine.schema.config
  local dp_base = ({
    songyan_flypy = data.flypy_codes,
    songyan_double_pinyin = data.zrm_codes,
    songyan_mspy = data.mspy_codes,
  })[schema_id]
  env.is_dp = (dp_base ~= nil)
  env.is_jp = (schema_id == "songyan_jyutping")

  if env.is_jp then
    env.syls = data.jyutping_syls
    env.en_block_syls = data.jyutping_syls
  elseif env.is_dp then
    local flags, has_fuzzy = detect_fuzzy_flags(cfg)
    env.syls = has_fuzzy and expand_fuzzy_dp(dp_base, schema_id, flags) or dp_base
    env.en_block_syls = data.mandarin_syls
  else
    local flags, has_fuzzy = detect_fuzzy_flags(cfg)
    env.syls = has_fuzzy and expand_fuzzy_mandarin(data.mandarin_syls, flags) or data.mandarin_syls
    env.en_block_syls = env.syls
  end
  if env.compact then fold_spelling(env, data) end
end

local function prepare_translators(env)
  env.script_tr = nil
  env.en_tr = nil
  if env.enabled and Component and Component.ScriptTranslator then
    local namespace = "translator"
    if env.compact then
      -- Only the primary translator should learn from a selection. Use a
      -- separate in-memory section with the same prism and no user database.
      namespace = "_songyan_csw_zh"
      local cfg = env.engine.schema.config
      local source, copy = cfg:get_map("translator"), ConfigMap()
      for _, key in ipairs(source:keys()) do copy:set(key, source:get(key)) end
      cfg:set_map(namespace, copy)
      cfg:set_bool(namespace .. "/enable_user_dict", false)
    end
    local ok, tr = pcall(Component.ScriptTranslator, env.engine, namespace, "script_translator")
    if ok and tr then
      env.script_tr = tr
    else
      env.enabled = false
    end
  else
    env.enabled = false
  end
  if env.enabled and Component and Component.TableTranslator then
    local ok_en, en_tr = pcall(Component.TableTranslator, env.engine, "songyan_en", "table_translator")
    if ok_en and en_tr then
      env.en_tr = en_tr
    end
  end
end

function M.init(env)
  local schema_id = env.engine.schema.schema_id or ""
  local cfg = env.engine.schema.config
  local tag = cfg:get_string("songyan_en/tag")
  env.enabled = tag == nil or tag == "" or tag == "abc"
  env.source_schema = schema_id
  env.is_mspy = schema_id == "songyan_mspy"
  env.compact_pending = string.sub(schema_id, 1, 9) == "keyboard_"
  env.min_keys = env.compact_pending and 6 or 4
  env.syls = nil
  if env.enabled and not env.compact_pending then prepare_translators(env) end
end

function M.fini(env)
  if env.script_tr then
    pcall(function() env.script_tr:disconnect() end)
    env.script_tr = nil
  end
  if env.en_tr then
    pcall(function() env.en_tr:disconnect() end)
    env.en_tr = nil
  end
end

-- Fast O(len) syllable segmentation check for one apostrophe-free chunk input[a..b].
local function can_seg_chunk(input, a, b, is_dp, syls, allow_trailing_init)
  if a > b then
    return true
  end
  local len = b - a + 1
  if len == 5 and syls.aliases and syls.aliases[string.sub(input, a, b)] then
    return true
  end
  if is_dp then
    if (len % 2) ~= 0 then
      return false
    end
    for i = a, b, 2 do
      if not syls[string.sub(input, i, i + 1)] then
        return false
      end
    end
    return true
  end
  _dp_ok[0] = true
  for i = 1, len do
    local hit = false
    local max_k = i < MAX_SYL_LEN and i or MAX_SYL_LEN
    for k = 1, max_k do
      if _dp_ok[i - k] then
        if syls[string.sub(input, a + i - k, a + i - 1)] then
          hit = true
          break
        end
      end
    end
    _dp_ok[i] = hit
  end
  if _dp_ok[len] then
    return true
  end
  if allow_trailing_init then
    if len >= 1 and _dp_ok[len - 1] and PINYIN_INITIALS[string.sub(input, b, b)] then
      return true
    end
    if len >= 2 and _dp_ok[len - 2] and PINYIN_DIGRAPH_INITIALS[string.sub(input, b - 1, b)] then
      return true
    end
  end
  return false
end

-- Memoized segmentation check for input[a..b], treating `'` as an explicit syllable boundary.
local function can_seg(input, a, b, is_dp, syls, has_apos, cache, allow_trailing_init)
  if a > b then
    return true
  end
  local key = (allow_trailing_init and 4096 or 0) + a * 64 + b
  local cached = cache[key]
  if cached ~= nil then
    return cached
  end
  local res
  if not has_apos then
    res = can_seg_chunk(input, a, b, is_dp, syls, allow_trailing_init)
  else
    res = true
    local cur = a
    while cur <= b do
      local ap = string.find(input, "'", cur, true)
      if not ap or ap > b then
        if not can_seg_chunk(input, cur, b, is_dp, syls, allow_trailing_init) then
          res = false
        end
        break
      else
        if ap > cur then
          if not can_seg_chunk(input, cur, ap - 1, is_dp, syls, false) then
            res = false
            break
          end
        end
        cur = ap + 1
      end
    end
  end
  cache[key] = res
  return res
end

local function trim_apos(s)
  return string.match(s, "^'*(.-)'*$") or ""
end

-- Translate one Chinese sub-span using the schema's own script_translator, returning
-- up to `max_k` distinct full-span `{ text, pre }` candidates so CSW emits top-K
-- same-span alternatives for both user selection and SongyanLM reranking.
local function translate_zh_top_k(tr, sub, max_k, preferred_text, compact)
  local cleaned = trim_apos(sub)
  local len = #cleaned
  if len == 0 then
    return { { "", "" } }
  end
  local seg = Segment(0, len)
  seg.tags = Set({ "abc" })
  local trans = tr:query(cleaned, seg)
  if not trans then
    return nil
  end
  local out = {}
  local seen = {}
  local scan_limit = preferred_text and 8 or max_k
  local pref_idx = nil
  local full_seen = 0
  for cand in trans:iter() do
    if cand._end ~= len then
      break
    end
    local txt = cand.text
    if txt and #txt > 0 and not seen[txt] then
      seen[txt] = true
      full_seen = full_seen + 1
      local pre = cand.preedit
      if compact then
        local phrase = cand:get_genuine():to_phrase()
        if not phrase then return nil end
        local readings = tr.dict:decode(phrase.code)
        if #readings == 0 then return nil end
        pre = table.concat(readings, " ")
      elseif not pre or #pre == 0 then
        pre = cleaned
      end
      if #out < max_k then
        out[#out + 1] = { txt, pre }
        if preferred_text and txt == preferred_text then
          pref_idx = #out
        end
      elseif preferred_text and not pref_idx and txt == preferred_text then
        -- Preferred syntactic reading appeared in ranks (max_k+1..scan_limit):
        -- insert at #1 while keeping the original #1..#(max_k-1) intact.
        table.insert(out, 1, { txt, pre })
        out[max_k + 1] = nil
        pref_idx = 1
      end
      if full_seen >= scan_limit or (#out >= max_k and (not preferred_text or pref_idx)) then
        break
      end
    end
  end
  if #out == 0 then
    return nil
  end
  if pref_idx and pref_idx > 1 then
    local item = table.remove(out, pref_idx)
    table.insert(out, 1, item)
  end
  return out
end

-- Return true if `songyan_en` has an exact (non-completion) match for the entire input.
-- Prevents slicing a standalone English word into `pinyin_prefix + en_suffix` (e.g. `refactor` -> `re+factor`).
local function has_exact_en(en_tr, input)
  if not en_tr then
    return false
  end
  local len = #input
  local seg = Segment(0, len)
  seg.tags = Set({ "abc" })
  local trans = en_tr:query(input, seg)
  if not trans then
    return false
  end
  for cand in trans:iter() do
    if cand._end == len and cand.type ~= "completion" then
      return true
    end
    break
  end
  return false
end

-- Lazily parse a newline-delimited prefix bucket into a flat strided array
-- `{ code, disp, wt, is_prio, wlen, ... }` on first lookup and cache it in place.
-- Using a flat array preserves duplicate folded codes in `compact.index` and avoids
-- per-word inner Lua tables.
local function get_parsed_bucket(buckets, p3)
  local bucket = buckets[p3]
  if not bucket or type(bucket) ~= "string" then
    return bucket
  end
  local parsed = {}
  local idx = 0
  for code, disp, wt_s, prio_s in string.gmatch(bucket, "([a-z2-9]+)\t([^\t\n]+)\t(%d+)\t([01])") do
    parsed[idx + 1] = code
    parsed[idx + 2] = disp
    parsed[idx + 3] = tonumber(wt_s)
    parsed[idx + 4] = (prio_s == "1")
    parsed[idx + 5] = #code
    idx = idx + 5
  end
  buckets[p3] = parsed
  return parsed
end

-- Find the highest-scoring non-overlapping English CSW span sequence such that every
-- Chinese gap (prefix, between spans, suffix) is a valid syllable sequence and at least
-- one Chinese character is present. Computes exact and trailing-initial fallback
-- partitions in a single scan of prefix buckets and `EXACT2`.
local function find_best_partition(input, alpha_len, has_apos, is_dp, is_jp, syls, en_block_syls, cache, compact)
  local n = #input
  local pure_zh_exact = can_seg(input, 1, n, is_dp, syls, has_apos, cache, false)
  local can_fallback_trailing = (not compact) and (not is_dp) and (not is_jp)
  local pure_zh_trailing = can_fallback_trailing and can_seg(input, 1, n, false, syls, has_apos, cache, true)
  local need_separate_trail_dp = can_fallback_trailing and (not pure_zh_exact) and pure_zh_trailing

  local buckets = compact and compact.index or PREFIX3
  local spans = {}
  local sc = 0
  for i = 1, n - 2 do
    local p3 = string.sub(input, i, i + 2)
    local bucket = get_parsed_bucket(buckets, p3)
    if bucket then
      for idx = 1, #bucket, 5 do
        local code = bucket[idx]
        local wlen = bucket[idx + 4]
        local j = i + wlen - 1
        if j <= n and string.sub(input, i, j) == code then
          -- Exact full-string English word (ignoring outer apostrophes) belongs to `songyan_en`.
          if wlen == alpha_len then
            return nil, pure_zh_exact
          end
          if not en_block_syls[code] then
            local is_prio = bucket[idx + 3]
            if (not pure_zh_exact) or is_prio then
              sc = sc + 1
              spans[sc] = { i, j, bucket[idx + 1], bucket[idx + 2], is_prio, wlen }
            end
          end
        end
      end
    end
  end
  -- Collision-audited 2-letter tech acronyms (UI/PR/UX/QA/OS/OK/...) are only active
  -- outside Double Pinyin and strictly when the input cannot be segmented as pure Chinese
  -- (including trailing incomplete pinyin initials, preventing mid-typing flashes).
  if (not compact) and (not is_dp) and (not pure_zh_exact) and (not pure_zh_trailing) then
    for i = 1, n - 1 do
      local p2 = string.sub(input, i, i + 1)
      local entry2 = EXACT2[p2]
      if entry2 and (not en_block_syls[p2]) and 2 < alpha_len then
        sc = sc + 1
        spans[sc] = { i, i + 1, entry2[1], entry2[2], entry2[3], 2 }
      end
    end
  end
  if sc == 0 then
    return nil, pure_zh_exact
  end

  if sc > 1 then
    table.sort(spans, function(a, b)
      if a[2] ~= b[2] then return a[2] < b[2] end
      return a[1] < b[1]
    end)
  end

  local best_score = {}
  local best_prev = {}
  local best_en_chars = {}
  local best_first_s = {}

  local best_final_k = nil
  local best_final_score = -1e9

  local best_trail_k = nil
  local best_trail_score = -1e9
  local trail_score, trail_prev, trail_en_chars, trail_first_s
  if need_separate_trail_dp then
    trail_score = {}
    trail_prev = {}
    trail_en_chars = {}
    trail_first_s = {}
  end

  for k = 1, sc do
    local sk = spans[k]
    local s, e, wt, is_prio, wlen = sk[1], sk[2], sk[4], sk[5], sk[6]
    local gain = wlen * wlen * 20 + wt + (is_prio and 80 or 0) - 60

    local sc_k = nil
    local prev_k = 0
    local en_k = wlen
    local first_s = s

    if can_seg(input, 1, s - 1, is_dp, syls, has_apos, cache, false) then
      sc_k = gain
    end

    for p = 1, k - 1 do
      if best_score[p] ~= nil and spans[p][2] < s then
        if can_seg(input, spans[p][2] + 1, s - 1, is_dp, syls, has_apos, cache, false) then
          local cand_sc = best_score[p] + gain
          if sc_k == nil or cand_sc > sc_k then
            sc_k = cand_sc
            prev_k = p
            en_k = best_en_chars[p] + wlen
            first_s = best_first_s[p]
          end
        end
      end
    end

    if sc_k ~= nil then
      best_score[k] = sc_k
      best_prev[k] = prev_k
      best_en_chars[k] = en_k
      best_first_s[k] = first_s
      if en_k < alpha_len then
        if can_seg(input, e + 1, n, is_dp, syls, has_apos, cache, false) then
          if sc_k > best_final_score then
            best_final_score = sc_k
            best_final_k = k
          end
        elseif can_fallback_trailing and (not need_separate_trail_dp) and (not best_final_k) and first_s > 1 then
          -- For trailing incomplete initial fallback, require a Chinese prefix (`first_s > 1`)
          -- so standalone English prefixes (`gith`, `dock`) stay with `songyan_en` completions.
          if can_seg(input, e + 1, n, false, syls, has_apos, cache, true) then
            if sc_k > best_trail_score then
              best_trail_score = sc_k
              best_trail_k = k
            end
          end
        end
      end
    end

    -- When `pure_zh_exact` is false and `pure_zh_trailing` is true, only `is_prio` spans
    -- may participate in the trailing-initial fallback partition.
    if need_separate_trail_dp and is_prio and (not best_final_k) then
      local t_sc_k = nil
      local t_prev_k = 0
      local t_en_k = wlen
      local t_first_s = s

      if can_seg(input, 1, s - 1, false, syls, has_apos, cache, false) then
        t_sc_k = gain
      end

      for p = 1, k - 1 do
        if trail_score[p] ~= nil and spans[p][2] < s then
          if can_seg(input, spans[p][2] + 1, s - 1, false, syls, has_apos, cache, false) then
            local cand_sc = trail_score[p] + gain
            if t_sc_k == nil or cand_sc > t_sc_k then
              t_sc_k = cand_sc
              t_prev_k = p
              t_en_k = trail_en_chars[p] + wlen
              t_first_s = trail_first_s[p]
            end
          end
        end
      end

      if t_sc_k ~= nil then
        trail_score[k] = t_sc_k
        trail_prev[k] = t_prev_k
        trail_en_chars[k] = t_en_k
        trail_first_s[k] = t_first_s
        if t_en_k < alpha_len and can_seg(input, e + 1, n, false, syls, has_apos, cache, t_first_s > 1) then
          if t_sc_k > best_trail_score then
            best_trail_score = t_sc_k
            best_trail_k = k
          end
        end
      end
    end
  end

  local win_k = best_final_k
  local win_prev = best_prev
  local win_pure_zh = pure_zh_exact
  if not win_k then
    if not best_trail_k then
      return nil, pure_zh_exact
    end
    win_k = best_trail_k
    win_prev = need_separate_trail_dp and trail_prev or best_prev
    win_pure_zh = pure_zh_trailing
  end

  local rev = {}
  local cur = win_k
  while cur and cur > 0 do
    rev[#rev + 1] = spans[cur]
    cur = win_prev[cur]
  end
  local out = {}
  for idx = #rev, 1, -1 do
    out[#out + 1] = rev[idx]
  end
  return out, win_pure_zh
end

local function matches_zh_word(script_tr, input)
  local len = #input
  local seg = Segment(0, len)
  seg.tags = Set({ "abc" })
  local tr = script_tr:query(input, seg)
  if not tr then return false end
  for cand in tr:iter() do
    return cand._end == len and cand.type ~= "sentence"
  end
  return false
end

function M.func(input, seg, env)
  if not env.enabled or not seg:has_tag("abc") then
    return
  end
  local n = #input
  if n < env.min_keys or n > MAX_INPUT_LEN then
    return
  end
  if env.compact_pending then
    -- Filters are initialized after translators. Only clients that preserve Chinese
    -- typo repairs alongside a mixed candidate set this per-schema property.
    env.compact_pending = false
    if env.engine.context:get_property("_songyan_compact_csw") == "1" then
      env.compact = compact_layout(env.engine.schema.config, env.source_schema)
    end
    if not env.compact then
      env.enabled = false
      return
    end
    env.source_schema = env.compact.source
    prepare_translators(env)
    if not env.enabled then return end
  end
  if env.compact then
    input = compact_input(env, input)
    if not input or #input > MAX_INPUT_LEN then return end
    n = #input
  elseif env.is_mspy then
    if string.find(input, "[^a-z;']") then
      return
    end
  else
    if string.find(input, "[^a-z']") then
      return
    end
  end

  local has_apos = (string.find(input, "'", 1, true) ~= nil)
  local alpha_len = n
  if has_apos then
    local _, apos_cnt = string.gsub(input, "'", "")
    alpha_len = n - apos_cnt
    if alpha_len < 4 then
      return
    end
  end

  if not env.syls then
    prepare_spelling(env)
  end
  if env.compact then env.syls.aliases = env.compact.aliases end
  local cache = {}
  local spans, pure_zh = find_best_partition(
    input, alpha_len, has_apos, env.is_dp, env.is_jp, env.syls, env.en_block_syls, cache, env.compact
  )
  if not spans then
    return
  end
  if env.compact then
    -- A whole Chinese word or a learned phrase wins over an accidental
    -- English substring, even if its key sequence happens to spell a brand.
    if pure_zh and matches_zh_word(env.script_tr, input) then return end
  end
  if has_exact_en(env.en_tr, input) then
    return
  end

  local max_cands = pure_zh and 2 or MAX_CSW_CANDIDATES
  local zh_k = pure_zh and 2 or ZH_SUBCHUNK_TOP_K

  -- Build token slots: each slot is either fixed (`{ is_zh = false, text = ..., pre = ... }`)
  -- or a Chinese sub-chunk with up to `zh_k` ranked alternatives (`choices = { {text, pre}, ... }`).
  local slots = {}
  local zh_slot_indices = {}
  local pos = 1
  local prev_was_en = false

  for k = 1, #spans do
    local m = spans[k]
    local s, e, display = m[1], m[2], m[3]
    if s > pos then
      local zh_sub = trim_apos(string.sub(input, pos, s - 1))
      if #zh_sub > 0 then
        local pref = (not env.is_jp) and (not env.is_dp) and (not env.compact) and PRE_EN_PREFERRED[zh_sub] or nil
        local choices = translate_zh_top_k(env.script_tr, zh_sub, zh_k, pref, env.compact)
        if not choices then
          return
        end
        slots[#slots + 1] = { is_zh = true, choices = choices }
        zh_slot_indices[#zh_slot_indices + 1] = #slots
        prev_was_en = false
      elseif prev_was_en then
        slots[#slots + 1] = { is_zh = false, text = " ", pre = nil }
      end
    elseif prev_was_en then
      -- Separate adjacent English words cleanly (e.g. `yonggitpull` -> `用Git pull`).
      slots[#slots + 1] = { is_zh = false, text = " ", pre = nil }
    end
    slots[#slots + 1] = { is_zh = false, text = display, pre = env.compact and string.lower(display) or string.sub(input, s, e) }
    pos = e + 1
    prev_was_en = true
  end

  if pos <= n then
    local zh_sub = trim_apos(string.sub(input, pos, n))
    if #zh_sub > 0 then
      local choices = translate_zh_top_k(env.script_tr, zh_sub, zh_k, nil, env.compact)
      if not choices then
        return
      end
      slots[#slots + 1] = { is_zh = true, choices = choices }
      zh_slot_indices[#zh_slot_indices + 1] = #slots
    end
  end

  -- A short folded English word beside a single syllable can be a typo.
  -- Leave room for a Chinese phrase instead of filling the row with homophones.
  if env.compact and #spans == 1 and spans[1][6] < 6 and #zh_slot_indices == 1 then
    local reading = slots[zh_slot_indices[1]].choices[1][2]
    if not string.find(reading, " ", 1, true) then max_cands = 2 end
  end

  -- On non-pure-Chinese inputs (`woyonggithub`, `yongmlx`, `yigebug`), rank above
  -- accidental abbreviated Chinese phrases (`1.2 + (n-1)/n <= 2.14`) and broken sentences
  -- (`0.0`) while staying strictly below exact full-syllable Chinese phrases (`2.2`).
  -- On pure-Chinese syllable sequences (`pure_zh`), keep 1.35 so real Chinese phrases win.
  local base_q = pure_zh and 1.35 or 2.15
  -- Short folded words often coincide with a pair of Chinese syllables.
  if env.compact and pure_zh and spans[1][6] < 6 then base_q = 0.3 end
  local emitted = 0
  local emitted_texts = {}

  local function emit_combo(override_slot, override_rank)
    local text_parts = {}
    local pre_parts = {}
    for idx = 1, #slots do
      local sl = slots[idx]
      if sl.is_zh then
        local r = (idx == override_slot) and override_rank or 1
        local ch = sl.choices[r] or sl.choices[1]
        text_parts[#text_parts + 1] = ch[1]
        pre_parts[#pre_parts + 1] = ch[2]
      else
        text_parts[#text_parts + 1] = sl.text
        if sl.pre then
          pre_parts[#pre_parts + 1] = sl.pre
        end
      end
    end
    local full_text = table.concat(text_parts)
    if emitted_texts[full_text] then
      return
    end
    emitted_texts[full_text] = true
    local cand = Candidate("songyan_csw", seg.start, seg._end, full_text, "")
    cand.preedit = table.concat(pre_parts, " ")
    cand.quality = base_q - 0.001 * emitted
    emitted = emitted + 1
    yield(cand)
  end

  emit_combo(nil, nil)

  if max_cands > 1 then
    -- Emit single-chunk rank-2..zh_k alternatives in breadth-first rank order so every
    -- ambiguous Chinese sub-chunk surfaces into the same-span pool for LM reranking.
    for alt_rank = 2, zh_k do
      for ci = 1, #zh_slot_indices do
        if emitted >= max_cands then
          return
        end
        local slot_idx = zh_slot_indices[ci]
        if #slots[slot_idx].choices >= alt_rank then
          emit_combo(slot_idx, alt_rank)
        end
      end
    end
  end
end

return M
