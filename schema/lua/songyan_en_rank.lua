-- Songyan English ABC-Mode Frequency Ranker (Apache-2.0 / GPL-3.0-only)
--
-- librime's TableTranslator yields prefix completions in prism BFS order
-- (shortest code first, then alphabetical), ignoring dictionary weights across
-- different lengths/codes. This filter is mounted ONLY on `songyan_en.schema.yaml`
-- (never on Chinese pinyin schemas) so standalone ABC English mode ranks prefix
-- completions by AOSP frequency weight while keeping exact matches first.

local MAX_SCAN = 120

local function func(input, env)
  local exact = {}
  local comp = {}
  local count = 0
  for cand in input:iter() do
    count = count + 1
    if count <= MAX_SCAN then
      if cand.type == "completion" then
        comp[#comp + 1] = cand
      else
        exact[#exact + 1] = cand
      end
    else
      break
    end
  end
  table.sort(exact, function(a, b) return a.quality > b.quality end)
  table.sort(comp, function(a, b) return a.quality > b.quality end)
  for _, c in ipairs(exact) do
    yield(c)
  end
  for _, c in ipairs(comp) do
    yield(c)
  end
end

return func
