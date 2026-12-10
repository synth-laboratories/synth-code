-- Load from init.lua with require("synth_code").
-- A scoped "synth-code rex listen" uses this same module as an event script.
local function bridge(ctx, request, launcher)
  if not ctx.session_id or not ctx.block_id or ctx.server then
    error("Synth Code requires a local Rex session and block", 0)
  end
  local argv = {}
  for _, word in ipairs(launcher or { "synth-code" }) do
    argv[#argv + 1] = word
  end
  for _, word in ipairs({ "rex", "bridge", "--session", ctx.session_id, "--block", ctx.block_id }) do
    argv[#argv + 1] = word
  end
  local input, encode_error = rex.json.encode(request)
  if not input then error(encode_error, 0) end
  local result, launch_error = rex.exec(argv, { stdin = input, timeout = 25 })
  if not result then error(launch_error, 0) end
  if not result.ok then
    local refused = rex.json.decode(result.stderr)
    if type(refused) == "table" and type(refused.error) == "table" then
      error(refused.error.code .. ": " .. (refused.error.detail or "Rex request refused"), 0)
    end
    error("Synth Code Rex command failed (exit " .. tostring(result.code) .. ")", 0)
  end
  local body, decode_error = rex.json.decode(result.stdout)
  if not body then error(decode_error, 0) end
  return body
end

local selection_enabled = false
local selection_limit = 64 * 1024

local function terminal(ctx, method, args)
  return rex.call("com.superlogical.terminal." .. method, {
    session_id = ctx.session_id, block_id = ctx.block_id, args = args or {},
  })
end

local function read_blob(ctx, id, prefix)
  local pieces, offset = {prefix}, #prefix
  while offset <= selection_limit do
    local reply, err = terminal(ctx, "blob_read", {id = id, offset = offset, max_bytes = 48 * 1024})
    if not reply then error(err, 0) end
    if reply.total > selection_limit or offset + #reply.data > selection_limit then
      error("Rex selection exceeds 64 KiB", 0)
    end
    pieces[#pieces + 1] = reply.data
    if reply.eof then return table.concat(pieces) end
    if #reply.data == 0 then error("Rex selection blob made no progress", 0) end
    offset = offset + #reply.data
  end
  error("Rex selection exceeds 64 KiB", 0)
end

if rex.args then
  if not rex.args.listen or not rex.session_id or not rex.block_id then
    return
  end

  local session = rex.session_id
  local block = rex.block_id
  local sequence = 0
  local function observe(event)
    sequence = sequence + 1
    event.sequence = sequence
    event.action = "interaction"
    event.token = rex.args.token
    local ok, result = pcall(bridge, {session_id=session, block_id=block}, event, rex.args.launcher)
    if not ok then rex.log("warn", result) end
  end

  rex.on("active_window_changed", function(ctx, event)
    if ctx.session_id == session and event.window_id then
      observe({event="active_window_changed", window=event.window_id})
    end
  end)
  rex.on("terminal.url_clicked", function(ctx, event)
    if ctx.session_id ~= session or ctx.block_id ~= block
        or type(event.url) ~= "string" or #event.url > 512 then
      return
    end
    if event.url:sub(1, 13) == "synth://tool/" then
      local ok, result = pcall(bridge, ctx, {
        action = "select_tool", token = rex.args.token, url = event.url,
      }, rex.args.launcher)
      if not ok then rex.log("warn", result) end
      return
    end
    if event.url:sub(1, 14) ~= "synth://trial/" then return end
    observe({event="terminal.url_clicked", url=event.url})
    local ok, result = pcall(bridge, ctx, {
      action = "open_trial", token = rex.args.token, url = event.url,
    }, rex.args.launcher)
    if not ok then
      rex.log("warn", result)
    elseif result.evidence and result.evidence.error then
      rex.log("warn", result.evidence.error.detail)
    end
  end)

  if rex.args.selection_capture then
    rex.on("terminal.selection_copied", function(ctx, event)
      if ctx.session_id ~= session or ctx.block_id ~= block then return end
      local ok, err = pcall(function()
        if type(event.bytes) == "number" and event.bytes > selection_limit then
          error("Rex selection exceeds 64 KiB", 0)
        end
        local text = event.text
        if type(text) ~= "string" and type(event.id) == "number" and event.id > 0 then
          text = read_blob(ctx, event.id, "")
        end
        if type(text) ~= "string" or #text > selection_limit then
          error("Invalid Rex selection", 0)
        end
        local process = terminal(ctx, "process") or {}
        local foreground = process.foreground or {}
        local directory = terminal(ctx, "pwd") or {}
        bridge(ctx, {
          action = "stage_selection", token = rex.args.token,
          text = text, pwd = directory.pwd or foreground.cwd, foreground = foreground.name,
        }, rex.args.launcher)
      end)
      if not ok then rex.log("warn", err) end
    end)
  end

  rex.on("block_closed", function(ctx, event)
    if ctx.session_id == session and event.block_id == block then
      observe({event="block_closed"})
      rex.stop(0)
    elseif ctx.session_id == session and event.block_id and rex.args.track_lab_panes then
      local ok, err = pcall(bridge, {session_id=session, block_id=block}, {
        schema = "synth-code.rex-lab-action.v1",
        action = "lab_pane_closed",
        token = rex.args.token,
        pane_id = event.block_id,
      }, rex.args.launcher)
      if not ok then rex.log("warn", err) end
    end
  end)
  return
end

local function human_action(ctx)
  if ctx.origin ~= "palette" and ctx.origin ~= "key" then
    error("Run this action from the Rex command palette or its key binding", 0)
  end
end

rex.action{
  name = "synth_code_float_job",
  title = "Synth Code: Inspect / Float Job",
  category = "Synth Code",
  run = function(ctx)
    human_action(ctx)
    local jobs = bridge(ctx, { action = "jobs" }).jobs
    local items = {}
    for _, job in ipairs(jobs or {}) do
      items[#items + 1] = { id = job.operation, title = job.operation, subtitle = job.state }
    end
    if #items == 0 then error("No active Synth Code jobs in this session", 0) end
    local operation = rex.ui.pick{ title = "Inspect Synth Code Job", items = items }
    if operation then
      return bridge(ctx, { action = "float_job", operation = operation })
    end
  end,
}

if selection_enabled then
  rex.action{
    name = "synth_code_pin_selection",
    title = "Synth Code: Pin Selection to Research Memory",
    category = "Synth Code",
    run = function(ctx)
      human_action(ctx)
      local selection = bridge(ctx, {action = "get_selection"})
      local category = rex.ui.pick{
        title = "Research Memory Category",
        items = {
          {id = "finding", title = "Finding"},
          {id = "hypothesis", title = "Hypothesis"},
          {id = "preference", title = "Preference"},
          {id = "bug", title = "Bug"},
        },
      }
      if not category then return end
      local note = rex.ui.input{title = "Research Memory Note"}
      if not note then return end
      local snapshot = rex.ui.pick{
        title = "Capture Scope",
        items = {
          {id = "selection", title = "Selection"},
          {id = "scrollback", title = "Selection and HTML Scrollback"},
        },
      }
      if not snapshot then return end
      local html
      if snapshot == "scrollback" then
        local formatted, err = terminal(ctx, "format", {format = "html", max_bytes = 48 * 1024})
        if not formatted then error(err, 0) end
        html = formatted.id and read_blob(ctx, formatted.id, formatted.content) or formatted.content
      end
      return bridge(ctx, {
        action = "record_selection", selection_id = selection.selection_id,
        category = category, note = note, html = html,
      })
    end,
  }
end

rex.action{
  name = "synth_code_jump_approval",
  title = "Synth Code: Jump to Blocked Approval",
  category = "Synth Code",
  run = function(ctx)
    human_action(ctx)
    for _, block in ipairs(bridge(ctx, { action = "blocked_blocks" }).blocks or {}) do
      local response = rex.call("com.superlogical.terminal.program_status", {
        session_id = ctx.session_id, block_id = block, args = {},
      })
      for _, status in ipairs(response and response.records or {}) do
        if status.effective_app == "synth-code" and status.state == "blocked" and status.kind == "permission" then
          local result, err = rex.session.focus_block{ block_id = block }
          if err then error(err, 0) end
          if ctx.client_id and block ~= ctx.block_id then
            local inspected = rex.call("client.inspect", {client_id = ctx.client_id})
            local info = inspected and inspected.client and inspected.client.info
            if info and info.kind == "app" then
              rex.client.queue("client.mode.enter", {name = "synth_code_approval", once = true})
            end
          end
          return result
        end
      end
    end
    error("No Synth Code block is waiting for approval in this session", 0)
  end,
}

rex.action{
  name = "synth_code_return_focus",
  title = "Synth Code: Return to Previous Pane",
  category = "Synth Code",
  run = function(ctx)
    human_action(ctx)
    local result, err = rex.call("focus_history.reverse", { session_id = ctx.session_id })
    if err then error(err, 0) end
    return result
  end,
}

local lab_schema = "synth-code.rex-lab-action.v1"

local split_axes = {
  right = { "horizontal", "after" },
  left = { "horizontal", "before" },
  below = { "vertical", "after" },
  above = { "vertical", "before" },
}

local function apply_lab_panes(ctx, receipt)
  if type(receipt) ~= "table" or type(receipt.layout_commands) ~= "table" then
    return receipt
  end
  local anchor = ctx.block_id
  for _, spec in ipairs(receipt.layout_commands) do
    local mapped = split_axes[spec.direction]
    if not mapped then error("invalid_split_direction: " .. tostring(spec.direction), 0) end
    local created, err = rex.session.new_split{
      anchor_id = anchor,
      direction = mapped[1],
      side = mapped[2],
      focus = false,
      layout = { block = {
        flavor = "com.superlogical.terminal.shell",
        label = spec.label,
        options = { shell = "none", command = spec.command },
      } },
    }
    if not created then error(err, 0) end
    if created.block_ids and created.block_ids[1] then
      anchor = created.block_ids[1]
    end
  end
  return receipt
end

rex.action{
  name = "synth_code_lab_open",
  title = "Synth Code: Open Run Layout",
  category = "Synth Code Lab",
  run = function(ctx)
    human_action(ctx)
    return apply_lab_panes(ctx, bridge(ctx, { schema = lab_schema, action = "lab_open" }))
  end,
}

rex.action{
  name = "synth_code_lab_follow",
  title = "Synth Code: Follow Active Cursor",
  category = "Synth Code Lab",
  run = function(ctx)
    human_action(ctx)
    return bridge(ctx, { schema = lab_schema, action = "lab_follow", enabled = "toggle" })
  end,
}

rex.action{
  name = "synth_code_lab_compare",
  title = "Synth Code: Compare Active vs Pin",
  category = "Synth Code Lab",
  run = function(ctx)
    human_action(ctx)
    return apply_lab_panes(ctx, bridge(ctx, { schema = lab_schema, action = "lab_compare" }))
  end,
}

rex.action{
  name = "synth_code_lab_pin",
  title = "Synth Code: Pin Active View",
  category = "Synth Code Lab",
  run = function(ctx)
    human_action(ctx)
    return bridge(ctx, { schema = lab_schema, action = "lab_pin", mode = "toggle" })
  end,
}

rex.action{
  name = "synth_code_lab_attention",
  title = "Synth Code: Jump to Waiting Pane",
  category = "Synth Code Lab",
  run = function(ctx)
    human_action(ctx)
    local receipt = bridge(ctx, { schema = lab_schema, action = "lab_attention" })
    if type(receipt) == "table" and type(receipt.pane) == "table" and type(receipt.pane.block_id) == "string" then
      local focused, err = rex.session.focus_block{ block_id = receipt.pane.block_id }
      if not focused then error(err, 0) end
    end
    return receipt
  end,
}

rex.bind("synth_code_approval/escape", "synth_code_return_focus")

local state_root = os.getenv("XDG_STATE_HOME")
if not state_root or state_root == "" then state_root = "~/.local/state" end
local state_path = rex.match.under(state_root .. "/synth-code")
rex.set("resume.trust.synth-code", {
  command = { "synth-code", "--state", state_path, "--run", rex.match.id, "attach" },
})
rex.set("resume.trust.synth-code-uuid", {
  command = { "synth-code", "--state", state_path, "--run", rex.match.uuid, "attach" },
})
rex.set("resume.trust.synth-code-encoded-run", {
  command = { "synth-code", "--state", state_path, "--rex-run-hex", rex.match.id, rex.match.id, "attach" },
})
return true
