-- A test or build summary in the block "failures": one row per test, its value is the number of failures.
local failures = synth.block("failures")

-- Keep only the tests that fail, worst first.
failures:on("data_changed", function()
  failures:call("filter", { min = 1 })
  failures:call("sort", { by = "value", descending = true })
end)

-- A click on a test asks about it. The message waits until you accept it.
failures:on("selected", function(event)
  failures:call("draft", { text = "Why does " .. event.row.label .. " fail? Show the first error." })
end)

synth.keybind("alt+a", function()
  failures:call("clear_filter")
end, { description = "All tests" })
