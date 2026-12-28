-- Songyan Pinyin Quick Triggers Translator (GPL-3.0-only)
-- O(1) trigger-only Lua translator: zero work on regular typing, sandbox-safe on Android & iOS.
-- Controlled via `songyan_date/enabled` (boolean, default true) in schema / songyan_app_settings.yaml.

local WEEKDAYS_ZH = {
  [0] = "日",
  [1] = "一",
  [2] = "二",
  [3] = "三",
  [4] = "四",
  [5] = "五",
  [6] = "六",
}

local WEEKDAYS_EN = {
  [0] = "Sunday",
  [1] = "Monday",
  [2] = "Tuesday",
  [3] = "Wednesday",
  [4] = "Thursday",
  [5] = "Friday",
  [6] = "Saturday",
}

local CN_DIGITS = { [0] = "零", "壹", "贰", "叁", "肆", "伍", "陆", "柒", "捌", "玖" }
local CN_SMALL = { "", "拾", "佰", "仟" }
local CN_BIG = { "", "万", "亿", "兆" }

local function int_to_rmb_upper(int_str)
  -- Strip leading zeros
  int_str = int_str:gsub("^0+", "")
  if int_str == "" then
    return "零"
  end
  local n = #int_str
  if n > 16 then
    return nil
  end
  local groups = {}
  local pos = n
  while pos > 0 do
    local s = math.max(1, pos - 3)
    table.insert(groups, 1, int_str:sub(s, pos))
    pos = s - 1
  end

  local out = {}
  local need_zero = false
  local num_groups = #groups
  for gi, grp in ipairs(groups) do
    local big_idx = num_groups - gi + 1
    local glen = #grp
    local grp_has_nonzero = false
    local grp_out = {}
    for i = 1, glen do
      local d = tonumber(grp:sub(i, i))
      local unit_idx = glen - i + 1
      if d == 0 then
        -- A missing thousands digit also separates this group from an earlier one.
        if grp_has_nonzero or #out > 0 then
          need_zero = true
        end
      else
        if need_zero then
          table.insert(grp_out, CN_DIGITS[0])
          need_zero = false
        end
        table.insert(grp_out, CN_DIGITS[d] .. CN_SMALL[unit_idx])
        grp_has_nonzero = true
      end
    end
    if grp_has_nonzero then
      table.insert(out, table.concat(grp_out) .. CN_BIG[big_idx])
      need_zero = false
    else
      if #out > 0 then
        need_zero = true
      end
    end
  end
  return table.concat(out)
end

local function format_rmb(num_str)
  local int_part, dec_part = num_str:match("^(%d+)%.?(%d*)$")
  if not int_part or #dec_part > 2 then
    return nil
  end
  local int_zh = int_to_rmb_upper(int_part)
  if not int_zh then
    return nil
  end
  if dec_part == "" or dec_part == "0" or dec_part == "00" then
    return int_zh .. "元整"
  end
  local jiao = tonumber(dec_part:sub(1, 1)) or 0
  local fen = (#dec_part >= 2) and (tonumber(dec_part:sub(2, 2)) or 0) or 0
  local suffix = "元"
  if jiao > 0 then
    suffix = suffix .. CN_DIGITS[jiao] .. "角"
  elseif fen > 0 then
    suffix = suffix .. "零"
  end
  if fen > 0 then
    suffix = suffix .. CN_DIGITS[fen] .. "分"
  else
    suffix = suffix .. "整"
  end
  return int_zh .. suffix
end

local function emit(text, comment, seg, quality)
  local cand = Candidate("songyan_date", seg.start, seg._end, text, comment)
  cand.quality = quality or 0.1
  yield(cand)
end

local M = {}

function M.init(env)
  local cfg = env.engine and env.engine.schema and env.engine.schema.config
  env.enabled = true
  if cfg then
    local val = cfg:get_bool("songyan_date/enabled")
    if val ~= nil then
      env.enabled = val
    end
  end
  env.triggers = {
    rq = "date",
    date = "date",
    sj = "time",
    time = "time",
    xq = "week",
    week = "week",
    dt = "datetime",
    datetime = "datetime",
    ts = "timestamp",
    timestamp = "timestamp",
  }
end

function M.func(input, seg, env)
  if not env.enabled then
    return
  end

  local kind = env.triggers[input]
  if kind == "date" then
    local now = os.time()
    emit(os.date("%Y-%m-%d", now), "日期", seg, 0.2)
    emit(os.date("%Y年%m月%d日", now), "日期", seg, 0.15)
    emit(os.date("%Y/%m/%d", now), "日期", seg, 0.1)
    emit(os.date("%Y%m%d", now), "日期", seg, 0.05)
    return
  elseif kind == "time" then
    local now = os.time()
    emit(os.date("%H:%M", now), "时间", seg, 0.2)
    emit(os.date("%H:%M:%S", now), "时间", seg, 0.15)
    emit(os.date("%H时%M分%S秒", now), "时间", seg, 0.1)
    return
  elseif kind == "week" then
    local wday = tonumber(os.date("%w"))
    emit("星期" .. (WEEKDAYS_ZH[wday] or ""), "星期", seg, 0.2)
    emit("周" .. (WEEKDAYS_ZH[wday] or ""), "星期", seg, 0.15)
    emit(WEEKDAYS_EN[wday] or "", "星期", seg, 0.1)
    return
  elseif kind == "datetime" then
    local now = os.time()
    emit(os.date("%Y-%m-%d %H:%M:%S", now), "日期时间", seg, 0.2)
    emit(os.date("%Y-%m-%dT%H:%M:%S", now), "ISO", seg, 0.15)
    return
  elseif kind == "timestamp" then
    local now = os.time()
    emit(tostring(now), "时间戳", seg, 0.2)
    return
  end

  -- Fast prefix check for RMB uppercase amount: rmb1234.56
  if #input >= 4 and input:sub(1, 3) == "rmb" then
    local amount = input:sub(4)
    if amount:match("^%d+%.?%d*$") then
      local upper = format_rmb(amount)
      if upper then
        emit(upper, "大写金额", seg, 2.0)
      end
    end
  end
end

return M
