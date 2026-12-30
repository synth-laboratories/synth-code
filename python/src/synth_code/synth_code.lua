-- Load from init.lua with require("synth_code").
-- A scoped "synth-code rex listen" uses this same module as an event script.
local function copy_table(src)
  local out = {}
  for k, v in pairs(src) do
    out[k] = v
  end
  return out
end

local function bridge(ctx, request, launcher)
  -- A session on another computer has its own Synth Code. Nothing here acts for it.
  if ctx.server ~= nil and ctx.server ~= false and ctx.server ~= "" then
    error("remote_rex_unavailable: Synth Code actions run in Rex sessions on this computer", 0)
  end
  if not ctx.session_id or not ctx.block_id then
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
      error(tostring(refused.error.code or "refused") .. ": " .. (refused.error.detail or "Rex request refused"), 0)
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

-- Each action's work. `rex_actions.py` holds the names, titles and arguments.
local handlers = {}

handlers.synth_code_float_job = function(ctx)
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
end

if selection_enabled then
  rex.action{
    name = "synth_code_pin_selection",
    title = "Synth Code: Save selection to memory",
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

handlers.synth_code_jump_approval = function(ctx)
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
end

handlers.synth_code_return_focus = function(ctx)
  local result, err = rex.call("focus_history.reverse", { session_id = ctx.session_id })
  if err then error(err, 0) end
  return result
end

local mcp_events_schema = "synth-code.mcp-events-rex-action.v1"

handlers.synth_code_mcp_events_hooks = function(ctx)
  return bridge(ctx, { schema = mcp_events_schema, action = "mcp_events_hooks" })
end

handlers.synth_code_mcp_events_dispatch = function(ctx)
  local mode = rex.ui.pick{
    title = "MCP Events Dispatch Mode",
    items = {
      {
        id = "dry_run",
        title = "Dry-Run Preview",
        subtitle = "Preview matched hooks and floating panel updates without mutations",
      },
      {
        id = "live",
        title = "Dispatch Once",
        subtitle = "Run one bounded MCP events pass into local Rex hooks",
      },
    },
  }
  if not mode then return end
  return bridge(ctx, {
    schema = mcp_events_schema,
    action = "mcp_events_dispatch",
    dry_run = (mode == "dry_run"),
  })
end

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

handlers.synth_code_lab_open = function(ctx)
  return apply_lab_panes(ctx, bridge(ctx, { schema = lab_schema, action = "lab_open" }))
end

handlers.synth_code_lab_follow = function(ctx)
  return bridge(ctx, { schema = lab_schema, action = "lab_follow", enabled = "toggle" })
end

handlers.synth_code_lab_compare = function(ctx)
  return apply_lab_panes(ctx, bridge(ctx, { schema = lab_schema, action = "lab_compare" }))
end

handlers.synth_code_lab_pin = function(ctx)
  return bridge(ctx, { schema = lab_schema, action = "lab_pin", mode = "toggle" })
end

handlers.synth_code_lab_attention = function(ctx)
  local receipt = bridge(ctx, { schema = lab_schema, action = "lab_attention" })
  if type(receipt) == "table" and type(receipt.pane) == "table" and type(receipt.pane.block_id) == "string" then
    local focused, err = rex.session.focus_block{ block_id = receipt.pane.block_id }
    if not focused then error(err, 0) end
  end
  return receipt
end

-- A person's own actions and keys are data beside this file. Nothing in them is evaluated.
local own
local own_keys = { bound = {}, kept_existing = {}, replaced = {} }

handlers.synth_code_keys = function()
  local reply = { mode = own and own.mode or "none" }
  for list, rows in pairs(own_keys) do reply[list] = #rows > 0 and rows or nil end
  return reply
end

-- catalogue:begin (rendered from rex_actions.py)
local catalogue = {
  {name = "synth_code_float_job", title = "Synth Code: Open job in its own pane", description = "Opens a running job in its own pane", category = "Synth Code", person = true},
  {name = "synth_code_jump_approval", title = "Synth Code: Go to what needs you", description = "Focuses the session that waits for an approval", category = "Synth Code", person = true},
  {name = "synth_code_return_focus", title = "Synth Code: Back to the previous pane", description = "Moves focus to the pane before this one", category = "Synth Code", person = true},
  {name = "synth_code_mcp_events_hooks", title = "Synth Code: List event hooks", description = "Lists the hooks that follow MCP events", category = "Synth Code", person = true},
  {name = "synth_code_mcp_events_dispatch", title = "Synth Code: Run hooks for this session", description = "Runs one pass of MCP events", category = "Synth Code", person = true},
  {name = "synth_code_lab_open", title = "Synth Code: Open run layout", description = "Opens panes for the active run", category = "Synth Code Lab", person = true},
  {name = "synth_code_lab_follow", title = "Synth Code: Follow active trial", description = "Follows or stops following the active trial", category = "Synth Code Lab", person = true},
  {name = "synth_code_lab_compare", title = "Synth Code: Compare with pinned", description = "Opens the active trial beside the pinned one", category = "Synth Code Lab", person = true},
  {name = "synth_code_lab_pin", title = "Synth Code: Pin active trial", description = "Pins or releases the active trial", category = "Synth Code Lab", person = true},
  {name = "synth_code_lab_attention", title = "Synth Code: Go to waiting pane", description = "Focuses the pane that waits for a person", category = "Synth Code Lab", person = true},
  {name = "synth_code_keys", title = "Synth Code: List your keys", description = "Lists the keys from the action file and the ones Rex already used", category = "Synth Code", person = false},
  {name = "synth_code_project_action", title = "Synth Code: Run project action", description = "Runs an approved action of this project", category = "Synth Code", person = false, args = {type = "object", properties = {name = {type = "string", description = "Action", maxLength = 256}}}},
  {name = "synth_code_panel_open", title = "Synth Code: Open panel", description = "Opens a comparison or a question beside this session", category = "Synth Code", person = false, args = {type = "object", properties = {panel = {type = "string", description = "Panel", enum = {"comparison", "question"}}, name = {type = "string", description = "Name", maxLength = 256}, place = {type = "string", description = "Place", enum = {"float", "right", "left", "above", "below"}}, question = {type = "string", description = "Question", maxLength = 256}}, required = {"panel"}}},
  {name = "synth_code_result_open", title = "Synth Code: Open search result", description = "Opens the selected Local Index result beside this session", category = "Synth Code", person = false, args = {type = "object", properties = {place = {type = "string", description = "Place", enum = {"float", "right", "left", "above", "below"}}}}},
  {name = "synth_code_block_open", title = "Synth Code: Open script panel", description = "Opens a table or chart that your panel script drives, beside this session", category = "Synth Code", person = false, args = {type = "object", properties = {block = {type = "string", description = "Table or chart", maxLength = 256}, place = {type = "string", description = "Place", enum = {"float", "right", "left", "above", "below"}}}}},
  {name = "synth_code_panel_list", title = "Synth Code: List panels", description = "Lists the panels of this session and their state", category = "Synth Code", person = false},
  {name = "synth_code_panel_minimize", title = "Synth Code: Minimize panel", description = "Hides a floating panel; its program keeps running", category = "Synth Code", person = false, args = {type = "object", properties = {name = {type = "string", description = "Panel", maxLength = 256}}}},
  {name = "synth_code_panel_restore", title = "Synth Code: Restore panel", description = "Shows a minimized panel again", category = "Synth Code", person = false, args = {type = "object", properties = {name = {type = "string", description = "Panel", maxLength = 256}}}},
  {name = "synth_code_panel_resize", title = "Synth Code: Resize panel", description = "Moves and sizes a floating panel", category = "Synth Code", person = false, args = {type = "object", properties = {name = {type = "string", description = "Panel", maxLength = 256}, x = {type = "number", description = "Left", minimum = 0, maximum = 1}, y = {type = "number", description = "Top", minimum = 0, maximum = 1}, width = {type = "number", description = "Width", minimum = 0, maximum = 1}, height = {type = "number", description = "Height", minimum = 0, maximum = 1}}, required = {"x", "y", "width", "height"}}},
  {name = "synth_code_panel_order", title = "Synth Code: Move panel to front or back", description = "Moves a floating panel to the front or the back", category = "Synth Code", person = false, args = {type = "object", properties = {name = {type = "string", description = "Panel", maxLength = 256}, to = {type = "string", description = "Position", enum = {"front", "back"}}}, required = {"to"}}},
  {name = "synth_code_panel_detach", title = "Synth Code: Detach panel", description = "Takes a panel out of its window; its program keeps running", category = "Synth Code", person = false, args = {type = "object", properties = {name = {type = "string", description = "Panel", maxLength = 256}}}},
  {name = "synth_code_panel_attach", title = "Synth Code: Attach panel", description = "Puts a panel back in the window, in a floating layer or beside this session", category = "Synth Code", person = false, args = {type = "object", properties = {name = {type = "string", description = "Panel", maxLength = 256}, place = {type = "string", description = "Place", enum = {"float", "right", "left", "above", "below"}}}}},
  {name = "synth_code_panel_pin", title = "Synth Code: Pin panel", description = "Keeps a panel on its evidence, or lets it follow again", category = "Synth Code", person = false, args = {type = "object", properties = {name = {type = "string", description = "Panel", maxLength = 256}, pinned = {type = "boolean", description = "Pinned"}}}},
  {name = "synth_code_panel_close", title = "Synth Code: Close panel", description = "Closes a panel; Reopen panel undoes it for a short time", category = "Synth Code", person = true, args = {type = "object", properties = {name = {type = "string", description = "Panel", maxLength = 256}}}},
  {name = "synth_code_panel_reopen", title = "Synth Code: Reopen panel", description = "Undoes this person's last close in Rex", category = "Synth Code", person = true},
  {name = "synth_code_notebook_capture", title = "Synth Code: Capture in notebook", description = "Adds a note to today's page of this folder's notebook", category = "Synth Code", person = true, args = {type = "object", properties = {text = {type = "string", description = "Note", maxLength = 4000}}}},
  {name = "synth_code_notebook_search", title = "Synth Code: Search notebook", description = "Finds a note of this folder's notebook and opens it in the app", category = "Synth Code", person = true, args = {type = "object", properties = {query = {type = "string", description = "Search", maxLength = 256}, target = {type = "string", description = "Note", maxLength = 256}}}},
  {name = "synth_code_notebook_open", title = "Synth Code: Open notebook page", description = "Opens a page of this folder's notebook in the app", category = "Synth Code", person = true, args = {type = "object", properties = {target = {type = "string", description = "Page", maxLength = 256}}}},
  {name = "synth_code_layout_list", title = "Synth Code: List layouts", description = "Lists the saved layouts and the one applied here", category = "Synth Code", person = false},
  {name = "synth_code_layout_save", title = "Synth Code: Save layout", description = "Saves where the panels of this session are now, their pins and their evidence", category = "Synth Code", person = false, args = {type = "object", properties = {name = {type = "string", description = "Name", maxLength = 256}, replace = {type = "boolean", description = "Replace"}}, required = {"name"}}},
  {name = "synth_code_layout_preview", title = "Synth Code: Preview layout", description = "Shows what a layout would open and move", category = "Synth Code", person = false, args = {type = "object", properties = {name = {type = "string", description = "Layout", maxLength = 256}}}},
  {name = "synth_code_layout_apply", title = "Synth Code: Apply layout", description = "Moves the open panels into a layout and opens the missing ones", category = "Synth Code", person = false, args = {type = "object", properties = {name = {type = "string", description = "Layout", maxLength = 256}}}},
  {name = "synth_code_layout_restore", title = "Synth Code: Restore arrangement", description = "Puts the panels back where they were before the layout", category = "Synth Code", person = false},
  {name = "synth_code_layout_disable", title = "Synth Code: Disable layout", description = "Turns a layout off, and restores the arrangement if it is applied", category = "Synth Code", person = false, args = {type = "object", properties = {name = {type = "string", description = "Layout", maxLength = 256}}}},
  {name = "synth_code_layout_enable", title = "Synth Code: Enable layout", description = "Turns a layout on again", category = "Synth Code", person = false, args = {type = "object", properties = {name = {type = "string", description = "Layout", maxLength = 256}}}},
  {name = "synth_code_layout_delete", title = "Synth Code: Delete layout", description = "Deletes a layout, and restores the arrangement if it is applied", category = "Synth Code", person = false, args = {type = "object", properties = {name = {type = "string", description = "Layout", maxLength = 256}}}},
}
-- catalogue:end

local request_schema = "synth-code.rex-action-request.v1"
local own_schema = "synth-code.rex-own-actions.v1"

local function primary_endpoint(ctx)
  if ctx.server then return nil end
  local status, err = rex.call("server.status", {})
  if not status then error(err, 0) end
  for _, listener in ipairs(status.listeners or {}) do
    if listener.primary then return listener.endpoint end
  end
  error("server_endpoint_absent: Rex does not name its own address", 0)
end

local function is_person(ctx)
  return ctx.origin == "palette" or ctx.origin == "key"
end

-- One request. A missing argument with several choices comes back as a list to pick from.
local function ask(ctx, verb, name, args)
  local given = copy_table(args or {})
  local server = primary_endpoint(ctx)
  while true do
    local reply = bridge(ctx, {
      schema = request_schema, action = verb, name = name, server = server,
      person = is_person(ctx), args = next(given) and given or nil,
    })
    if not reply.choice then return reply, given end
    if not is_person(ctx) then error("choice_required: " .. reply.choice.title, 0) end
    local items = reply.choice.items
    local picked
    if #items == 0 then
      picked = rex.ui.input{ title = reply.choice.title }
    else
      picked = rex.ui.pick{ title = reply.choice.title, items = items }
    end
    if not picked or picked == "" then return nil end
    given[reply.choice.param] = picked
  end
end

-- Synth Code hands back the calls that must come from this person's own client, such as undo.
local function run_here(ctx, name, args)
  local reply = ask(ctx, "run", name, args)
  local call = reply and reply.result and reply.result.call
  if not call then return reply end
  local result, err = rex.call(call.method, call.args)
  if err then error(err, 0) end
  return result
end

local function run_steps(ctx, name, args)
  local plan = ask(ctx, "plan", name, args)
  if not plan then return end
  for index, step in ipairs(plan.steps) do
    if #step.missing > 0 then
      error("rex_method_missing: step " .. index .. " needs " .. table.concat(step.missing, ", "), 0)
    end
  end
  for index, step in ipairs(plan.steps) do
    if step.gesture == "person" then human_action(ctx) end
    local work = step.runs == "rex_lua" and handlers[step.action] or run_here
    local ok, err
    if work == run_here then
      ok, err = pcall(run_here, ctx, step.action, step.args)
    else
      ok, err = pcall(work, ctx, step.args)
    end
    if not ok then
      error("step " .. index .. " of " .. #plan.steps .. " (" .. step.action .. "): " .. tostring(err), 0)
    end
  end
  return { action = plan.action, steps = #plan.steps, complete = true }
end

handlers.synth_code_project_action = function(ctx, args)
  return run_steps(ctx, "synth_code_project_action", args)
end

local function register(entry, work)
  rex.action{
    name = entry.name, title = entry.title, description = entry.description,
    category = entry.category, args = entry.args,
    run = function(ctx, args)
      if entry.person then human_action(ctx) end
      return work(ctx, args)
    end,
  }
end

for _, entry in ipairs(catalogue) do
  local name = entry.name
  register(entry, handlers[name] or function(ctx, args) return run_here(ctx, name, args) end)
end


local function read_own()
  local folder = debug.getinfo(1, "S").source:match("^@?(.*)/[^/]*$")
  local file = folder and io.open(folder .. "/synth_code_actions.json", "r")
  if not file then return nil end
  local text = file:read("*a")
  file:close()
  local own = rex.json.decode(text)
  if type(own) ~= "table" or own.schema ~= own_schema then
    rex.log("warn", "synth_code_actions.json was written by another version")
    return nil
  end
  return own
end

-- Rex compares keys itself, so another spelling of the same key is still the same key.
local function used_by(key)
  local mode, plain = key:match("^([^/]+)/(.+)$")
  for _, row in ipairs(rex.bindings{ key = plain or key, mode = mode }) do
    if row.mode == mode then return row.action or "a function" end
  end
end

local function bind_own(keys)
  for _, key in ipairs(keys) do
    local existing = used_by(key.key)
    local list = own_keys.bound
    if existing and existing ~= key.action then
      list = key.replace and own_keys.replaced or own_keys.kept_existing
    end
    if list ~= own_keys.kept_existing then rex.bind(key.key, key.action, key.args) end
    list[#list + 1] = { key = key.key, action = key.action, used_by = existing }
  end
end

own = read_own()
if own and own.mode ~= "safe" then
  for _, entry in ipairs(own.actions or {}) do
    local name = entry.name
    register(entry, function(ctx, args) return run_steps(ctx, name, args) end)
  end
  if own.keys and #own.keys > 0 then bind_own(own.keys) end
end

-- Rex 1.1 draws tables and charts as blocks of their own. An older Rex runs them in a terminal pane.
local here = debug.getinfo(1, "S").source:match("^@?(.*)/[^/]*$")
local plugin = here and type(rex.plugin) == "table" and io.open(here .. "/synth_code_blocks.lua", "r")
if plugin then
  plugin:close()
  rex.plugin{ name = "ai.usesynth.code", module = "synth_code_blocks" }
end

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
return { bridge = bridge }
