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

local DATA = require("songyan_csw_words")
local PREFIX3 = DATA.prefix3
local MANDARIN_SYLS = DATA.mandarin_syls
local JYUTPING_SYLS = DATA.jyutping_syls
local FLYPY_CODES = DATA.flypy_codes
local ZRM_CODES = DATA.zrm_codes
local MSPY_CODES = DATA.mspy_codes

local M = {}

local DP_CODE_TABLES = {
  songyan_flypy = FLYPY_CODES,
  songyan_double_pinyin = ZRM_CODES,
  songyan_mspy = MSPY_CODES,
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

function M.init(env)
  local schema_id = env.engine.schema.schema_id or ""
  local cfg = env.engine.schema.config
  local tag = cfg:get_string("songyan_en/tag")
  local en_enabled = (tag == nil or tag == "" or tag == "abc")
  -- Disable on generated compact (9/14/18-key) companions whose input is folded digits/groups.
  local is_compact = (string.sub(schema_id, 1, 9) == "keyboard_")
  env.enabled = en_enabled and (not is_compact)
  local dp_base = DP_CODE_TABLES[schema_id]
  env.is_dp = (dp_base ~= nil)
  env.is_mspy = (schema_id == "songyan_mspy")
  env.is_jp = (schema_id == "songyan_jyutping")

  if env.is_jp then
    env.syls = JYUTPING_SYLS
    env.en_block_syls = JYUTPING_SYLS
  elseif env.is_dp then
    local flags, has_fuzzy = detect_fuzzy_flags(cfg)
    env.syls = has_fuzzy and expand_fuzzy_dp(dp_base, schema_id, flags) or dp_base
    env.en_block_syls = MANDARIN_SYLS
  else
    local flags, has_fuzzy = detect_fuzzy_flags(cfg)
    env.syls = has_fuzzy and expand_fuzzy_mandarin(MANDARIN_SYLS, flags) or MANDARIN_SYLS
    env.en_block_syls = env.syls
  end

  env.script_tr = nil
  env.en_tr = nil
  if env.enabled and Component and Component.ScriptTranslator then
    local ok, tr = pcall(Component.ScriptTranslator, env.engine, "translator", "script_translator")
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

-- Translate one Chinese sub-span using the schema's own script_translator.
local function translate_zh(tr, sub)
  local cleaned = trim_apos(sub)
  local len = #cleaned
  if len == 0 then
    return "", ""
  end
  local seg = Segment(0, len)
  seg.tags = Set({ "abc" })
  local trans = tr:query(cleaned, seg)
  if not trans then
    return nil
  end
  for cand in trans:iter() do
    if cand._end == len and cand.text and #cand.text > 0 then
      local pre = cand.preedit
      if not pre or #pre == 0 then
        pre = cleaned
      end
      return cand.text, pre
    end
    break
  end
  return nil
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

-- Find the highest-scoring non-overlapping English CSW span sequence such that every
-- Chinese gap (prefix, between spans, suffix) is a valid syllable sequence and at least
-- one Chinese character is present.
local function find_best_partition(input, alpha_len, has_apos, is_dp, syls, en_block_syls, cache, allow_trailing)
  local n = #input
  local pure_zh = can_seg(input, 1, n, is_dp, syls, has_apos, cache, allow_trailing)

  local spans = {}
  local sc = 0
  for i = 1, n - 2 do
    local p3 = string.sub(input, i, i + 2)
    local bucket = PREFIX3[p3]
    if bucket then
      for code, disp, wt_s, prio_s in string.gmatch(bucket, "([a-z]+)\t([^\t\n]+)\t(%d+)\t([01])") do
        local wlen = #code
        local j = i + wlen - 1
        if j <= n and string.sub(input, i, j) == code then
          -- Exact full-string English word (ignoring outer apostrophes) belongs to `songyan_en`.
          if wlen == alpha_len then
            return nil, pure_zh
          end
          if not en_block_syls[code] then
            local is_prio = (prio_s == "1")
            if (not pure_zh) or is_prio then
              sc = sc + 1
              spans[sc] = { i, j, disp, tonumber(wt_s), is_prio, wlen }
            end
          end
        end
      end
    end
  end
  if sc == 0 then
    return nil, pure_zh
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
      -- For trailing incomplete initial fallback, require a Chinese prefix (`first_s > 1`)
      -- so standalone English prefixes (`gith`, `dock`) stay with `songyan_en` completions.
      local allow_tail = allow_trailing and (first_s > 1)
      if en_k < alpha_len and can_seg(input, e + 1, n, is_dp, syls, has_apos, cache, allow_tail) then
        if sc_k > best_final_score then
          best_final_score = sc_k
          best_final_k = k
        end
      end
    end
  end

  if not best_final_k then
    return nil, pure_zh
  end

  local rev = {}
  local cur = best_final_k
  while cur and cur > 0 do
    rev[#rev + 1] = spans[cur]
    cur = best_prev[cur]
  end
  local out = {}
  for idx = #rev, 1, -1 do
    out[#out + 1] = rev[idx]
  end
  return out, pure_zh
end

function M.func(input, seg, env)
  if not env.enabled or not seg:has_tag("abc") then
    return
  end
  local n = #input
  if n < 4 or n > MAX_INPUT_LEN then
    return
  end
  if env.is_mspy then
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

  local cache = {}
  local spans, pure_zh = find_best_partition(
    input, alpha_len, has_apos, env.is_dp, env.syls, env.en_block_syls, cache, false
  )
  if (not spans) and (not env.is_dp) and (not env.is_jp) then
    spans, pure_zh = find_best_partition(
      input, alpha_len, has_apos, false, env.syls, env.en_block_syls, cache, true
    )
  end
  if not spans then
    return
  end
  if has_exact_en(env.en_tr, input) then
    return
  end

  local text_parts = {}
  local pre_parts = {}
  local pos = 1
  local prev_was_en = false

  for k = 1, #spans do
    local m = spans[k]
    local s, e, display = m[1], m[2], m[3]
    if s > pos then
      local zh_sub = trim_apos(string.sub(input, pos, s - 1))
      if #zh_sub > 0 then
        local zh_text, zh_pre = translate_zh(env.script_tr, zh_sub)
        if not zh_text then
          return
        end
        text_parts[#text_parts + 1] = zh_text
        pre_parts[#pre_parts + 1] = zh_pre
        prev_was_en = false
      elseif prev_was_en then
        text_parts[#text_parts + 1] = " "
      end
    elseif prev_was_en then
      -- Separate adjacent English words cleanly (e.g. `yonggitpull` -> `用Git pull`).
      text_parts[#text_parts + 1] = " "
    end
    text_parts[#text_parts + 1] = display
    pre_parts[#pre_parts + 1] = string.sub(input, s, e)
    pos = e + 1
    prev_was_en = true
  end

  if pos <= n then
    local zh_sub = trim_apos(string.sub(input, pos, n))
    if #zh_sub > 0 then
      local zh_text, zh_pre = translate_zh(env.script_tr, zh_sub)
      if not zh_text then
        return
      end
      text_parts[#text_parts + 1] = zh_text
      pre_parts[#pre_parts + 1] = zh_pre
    end
  end

  local full_text = table.concat(text_parts)
  local full_preedit = table.concat(pre_parts, " ")
  local cand = Candidate("songyan_csw", seg.start, seg._end, full_text, "")
  cand.preedit = full_preedit
  -- On non-pure-Chinese inputs (`woyonggithub`, `yongmlx`, `yigebug`), rank above
  -- accidental abbreviated Chinese phrases (`1.2 + (n-1)/n <= 2.14`) and broken sentences
  -- (`0.0`) while staying strictly below exact full-syllable Chinese phrases (`2.2`).
  -- On pure-Chinese syllable sequences (`pure_zh`), keep 1.35 so real Chinese phrases win.
  cand.quality = pure_zh and 1.35 or 2.15
  yield(cand)
end

return M
