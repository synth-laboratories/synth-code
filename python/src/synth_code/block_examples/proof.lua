-- A Lean session's theorems in the block "theorems": one row each, its value is "proved", "sorry" or "error".
local theorems = synth.block("theorems")

local function next_open()
  local first
  for _, row in ipairs(theorems:rows() or {}) do
    if row.value == "error" then return row end
    if row.value == "sorry" and not first then first = row end
  end
  return first
end

-- After each build, select the next theorem to work on: an error first, then a sorry.
theorems:on("data_changed", function()
  local row = next_open()
  if row then theorems:call("select", { row = row.id }) end
end)

synth.keybind("alt+p", function()
  local row = theorems:selected() or next_open()
  if not row then return end
  local ask = row.value == "error" and "Fix the build error in " or "Prove "
  theorems:call("draft", { text = ask .. row.label .. ". Check it with #print axioms." })
end, { description = "Prove selected" })

synth.keybind("alt+n", function()
  local row = next_open()
  if row then theorems:call("select", { row = row.id }) end
end, { description = "Next open" })
