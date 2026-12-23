-- An experiment's results in the block "runs": one row per run, its value is the metric.
local runs = synth.block("runs")

local function best()
  local top
  for _, row in ipairs(runs:rows() or {}) do
    if type(row.value) == "number" and (not top or row.value > top.value) then top = row end
  end
  return top
end

-- New results: best run first, and the best run selected.
runs:on("data_changed", function()
  runs:call("sort", { by = "value", descending = true })
  local top = best()
  if top then runs:call("select", { row = top.id }) end
end)

synth.keybind("alt+h", function()
  runs:call("filter", { label = "held out" })
end, { description = "Held-out runs" })

synth.keybind("alt+a", function()
  runs:call("clear_filter")
end, { description = "All runs" })

synth.keybind("alt+c", function()
  local top, chosen = best(), runs:selected()
  if top and chosen and chosen.id ~= top.id then
    runs:call("draft", { text = "Compare " .. chosen.label .. " with " .. top.label .. ". Which config change matters?" })
  end
end, { description = "Compare with best" })
