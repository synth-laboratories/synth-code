-- Load from init.lua with require("synth_code").
-- A scoped "synth-code rex listen" uses this same module as an event script.
local REMOTE_RECEIPT_SCHEMA = "synth-code.rex-remote-receipt.v1"

local remote_routing = {
  enabled = false,
  approved_servers = {},
  revoked_servers = {},
  disconnected_servers = {},
  receipts = {},
  receipt_seq = 0,
  max_receipts = 64,
}

local function copy_table(src)
  local out = {}
  for k, v in pairs(src) do
    out[k] = v
  end
  return out
end

local function is_callable(value)
  if type(value) == "function" then return true end
  local mt = getmetatable(value)
  return type(mt) == "table" and type(mt.__call) == "function"
end

local function validate_remote_server(server)
  if type(server) ~= "string" or #server == 0 or #server > 512 then
    return nil, "invalid_remote_server", "Remote Rex server identifier must be a non-empty string (<= 512 chars)"
  end
  if server:sub(1, 1) == "-" or server:find("[%c%s]") ~= nil then
    return nil, "invalid_remote_server", "Remote Rex server identifier must not start with '-' or contain whitespace/control chars"
  end
  return server, nil, nil
end

local function record_remote_receipt(entry)
  remote_routing.receipt_seq = remote_routing.receipt_seq + 1
  local receipt = {
    schema = REMOTE_RECEIPT_SCHEMA,
    sequence = remote_routing.receipt_seq,
    event = entry.event,
    transport = entry.transport or "rex.exec.session",
    server = entry.server,
    session_id = entry.session_id,
    block_id = entry.block_id,
    action = entry.action,
    ok = entry.ok == true,
    code = entry.code,
    detail = entry.detail,
  }
  local list = remote_routing.receipts
  list[#list + 1] = receipt
  while #list > remote_routing.max_receipts do
    table.remove(list, 1)
  end
  return copy_table(receipt)
end

local function authorize_remote_server(server)
  local validated, err_code, err_detail = validate_remote_server(server)
  if not validated then
    error(err_code .. ": " .. err_detail, 0)
  end
  remote_routing.enabled = true
  remote_routing.approved_servers[validated] = true
  remote_routing.revoked_servers[validated] = nil
  remote_routing.disconnected_servers[validated] = nil
  return record_remote_receipt({
    event = "authorized",
    server = validated,
    ok = true,
  })
end

local function revoke_remote_server(server, reason)
  local validated, err_code, err_detail = validate_remote_server(server)
  if not validated then
    error(err_code .. ": " .. err_detail, 0)
  end
  local why = (type(reason) == "string" and #reason > 0) and reason or "revoked"
  remote_routing.approved_servers[validated] = nil
  remote_routing.revoked_servers[validated] = why
  return record_remote_receipt({
    event = "revoked",
    server = validated,
    ok = true,
    code = "remote_routing_revoked",
    detail = why,
  })
end

local function disconnect_remote_server(server, reason)
  local validated, err_code, err_detail = validate_remote_server(server)
  if not validated then
    error(err_code .. ": " .. err_detail, 0)
  end
  local why = (type(reason) == "string" and #reason > 0) and reason or "disconnected"
  remote_routing.disconnected_servers[validated] = why
  return record_remote_receipt({
    event = "disconnected",
    server = validated,
    ok = true,
    code = "remote_session_disconnected",
    detail = why,
  })
end

local function disable_remote_routing()
  remote_routing.enabled = false
  remote_routing.approved_servers = {}
  return record_remote_receipt({
    event = "disabled",
    ok = true,
  })
end

local function remote_receipts()
  local out = {}
  for i, item in ipairs(remote_routing.receipts) do
    out[i] = copy_table(item)
  end
  return out
end

local function sorted_keys(tbl)
  local out = {}
  for k, v in pairs(tbl) do
    if v then out[#out + 1] = k end
  end
  table.sort(out)
  return out
end

local function remote_status(server)
  if server ~= nil then
    local validated, err_code, err_detail = validate_remote_server(server)
    if not validated then
      error(err_code .. ": " .. err_detail, 0)
    end
    local revoked_reason = remote_routing.revoked_servers[validated]
    local disconnected_reason = remote_routing.disconnected_servers[validated]
    local approved = remote_routing.enabled and remote_routing.approved_servers[validated] == true
    return {
      schema = REMOTE_RECEIPT_SCHEMA,
      server = validated,
      enabled = remote_routing.enabled,
      approved = approved,
      revoked = revoked_reason ~= nil,
      revoked_reason = revoked_reason,
      disconnected = disconnected_reason ~= nil,
      disconnected_reason = disconnected_reason,
      routable = approved and revoked_reason == nil and disconnected_reason == nil,
      receipt_count = #remote_routing.receipts,
    }
  end
  return {
    schema = REMOTE_RECEIPT_SCHEMA,
    enabled = remote_routing.enabled,
    approved_servers = sorted_keys(remote_routing.approved_servers),
    revoked_servers = sorted_keys(remote_routing.revoked_servers),
    disconnected_servers = sorted_keys(remote_routing.disconnected_servers),
    receipt_count = #remote_routing.receipts,
  }
end

local function is_disconnect_error(err)
  if type(err) ~= "string" then return false end
  local lower = err:lower()
  return lower:find("disconnect", 1, true) ~= nil
      or lower:find("closed", 1, true) ~= nil
      or lower:find("eof", 1, true) ~= nil
      or lower:find("broken pipe", 1, true) ~= nil
      or lower:find("unreachable", 1, true) ~= nil
      or lower:find("connection reset", 1, true) ~= nil
      or lower:find("connection refused", 1, true) ~= nil
end

local function check_remote_authorization(ctx)
  local server, err_code, err_detail = validate_remote_server(ctx.server)
  if not server then
    return false, err_code, err_detail
  end
  local arg_revoked = type(rex.args) == "table"
      and type(rex.args.revoked_servers) == "table"
      and rex.args.revoked_servers[server]
  if remote_routing.revoked_servers[server] or arg_revoked then
    return false, "remote_routing_revoked",
        "remote_routing_revoked: Remote Rex session routing has been revoked for " .. server
  end
  if remote_routing.disconnected_servers[server] then
    return false, "remote_session_disconnected",
        "remote_session_disconnected: Remote Rex session is disconnected for " .. server
  end
  local module_approved = remote_routing.enabled == true and remote_routing.approved_servers[server] == true
  local args_approved = type(rex.args) == "table"
      and rex.args.allow_remote == true
      and (
        rex.args.remote_server == server
        or (type(rex.args.approved_servers) == "table" and rex.args.approved_servers[server] == true)
      )
  if not module_approved and not args_approved then
    return false, "remote_routing_denied",
        "Synth Code requires a local Rex session and block (remote routing disabled or server unapproved)"
  end
  return true, nil, nil
end

local function bridge(ctx, request, launcher)
  if not ctx.session_id or not ctx.block_id then
    error("Synth Code requires a local Rex session and block", 0)
  end
  local is_remote = ctx.server ~= nil and ctx.server ~= false and ctx.server ~= ""
  local action_name = type(request) == "table" and request.action or nil
  if is_remote then
    local allowed, err_code, err_detail = check_remote_authorization(ctx)
    if not allowed then
      record_remote_receipt({
        event = "refused",
        server = tostring(ctx.server),
        session_id = ctx.session_id,
        block_id = ctx.block_id,
        action = action_name,
        ok = false,
        code = err_code,
        detail = err_detail,
      })
      error(err_detail, 0)
    end
    if type(rex.exec) ~= "table" or not is_callable(rex.exec.session) then
      local detail = "remote_exec_unavailable: rex.exec.session is unavailable in this Rex runtime"
      record_remote_receipt({
        event = "refused",
        server = ctx.server,
        session_id = ctx.session_id,
        block_id = ctx.block_id,
        action = action_name,
        ok = false,
        code = "remote_exec_unavailable",
        detail = detail,
      })
      error(detail, 0)
    end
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
  local result, launch_error
  if is_remote then
    result, launch_error = rex.exec.session(argv, {
      stdin = input,
      timeout = 25,
      session_id = ctx.session_id,
      server = ctx.server,
    })
  else
    result, launch_error = rex.exec(argv, { stdin = input, timeout = 25 })
  end
  if not result then
    if is_remote then
      if is_disconnect_error(launch_error) then
        remote_routing.disconnected_servers[ctx.server] = tostring(launch_error)
        record_remote_receipt({
          event = "disconnected",
          server = ctx.server,
          session_id = ctx.session_id,
          block_id = ctx.block_id,
          action = action_name,
          ok = false,
          code = "remote_session_disconnected",
          detail = tostring(launch_error),
        })
        error("remote_session_disconnected: " .. tostring(launch_error), 0)
      end
      record_remote_receipt({
        event = "failed",
        server = ctx.server,
        session_id = ctx.session_id,
        block_id = ctx.block_id,
        action = action_name,
        ok = false,
        code = "remote_exec_failed",
        detail = tostring(launch_error),
      })
    end
    error(launch_error, 0)
  end
  if not result.ok then
    local refused = rex.json.decode(result.stderr)
    if type(refused) == "table" and type(refused.error) == "table" then
      local rcode = tostring(refused.error.code or "refused")
      local rdetail = refused.error.detail or "Rex request refused"
      if is_remote then
        if rcode == "remote_routing_revoked" or rcode == "revoked" then
          remote_routing.approved_servers[ctx.server] = nil
          remote_routing.revoked_servers[ctx.server] = rdetail
          record_remote_receipt({
            event = "revoked",
            server = ctx.server,
            session_id = ctx.session_id,
            block_id = ctx.block_id,
            action = action_name,
            ok = false,
            code = rcode,
            detail = rdetail,
          })
        elseif rcode == "remote_session_disconnected" or rcode == "disconnected" then
          remote_routing.disconnected_servers[ctx.server] = rdetail
          record_remote_receipt({
            event = "disconnected",
            server = ctx.server,
            session_id = ctx.session_id,
            block_id = ctx.block_id,
            action = action_name,
            ok = false,
            code = rcode,
            detail = rdetail,
          })
        else
          record_remote_receipt({
            event = "refused",
            server = ctx.server,
            session_id = ctx.session_id,
            block_id = ctx.block_id,
            action = action_name,
            ok = false,
            code = rcode,
            detail = rdetail,
          })
        end
      end
      error(rcode .. ": " .. rdetail, 0)
    end
    if is_remote then
      record_remote_receipt({
        event = "failed",
        server = ctx.server,
        session_id = ctx.session_id,
        block_id = ctx.block_id,
        action = action_name,
        ok = false,
        code = "remote_exit_" .. tostring(result.code),
        detail = "Synth Code Rex command failed (exit " .. tostring(result.code) .. ")",
      })
    end
    error("Synth Code Rex command failed (exit " .. tostring(result.code) .. ")", 0)
  end
  local body, decode_error = rex.json.decode(result.stdout)
  if not body then error(decode_error, 0) end
  if is_remote then
    local receipt = record_remote_receipt({
      event = "routed",
      server = ctx.server,
      session_id = ctx.session_id,
      block_id = ctx.block_id,
      action = action_name,
      ok = true,
    })
    if type(body) == "table" and body.remote_receipt == nil then
      body.remote_receipt = receipt
    end
  end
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
  local bound_server = (rex.args.allow_remote == true and type(rex.args.remote_server) == "string" and #rex.args.remote_server > 0)
      and rex.args.remote_server or nil
  if bound_server then
    local ok_auth, auth_err = pcall(authorize_remote_server, bound_server)
    if not ok_auth then
      rex.log("warn", auth_err)
      return
    end
  end
  local sequence = 0
  local function observe(event)
    sequence = sequence + 1
    event.sequence = sequence
    event.action = "interaction"
    event.token = rex.args.token
    local ok, result = pcall(bridge, {session_id=session, block_id=block, server=bound_server}, event, rex.args.launcher)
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
      local ok, err = pcall(bridge, {session_id=session, block_id=block, server=bound_server}, {
        schema = "synth-code.rex-lab-action.v1",
        action = "lab_pane_closed",
        token = rex.args.token,
        pane_id = event.block_id,
      }, rex.args.launcher)
      if not ok then rex.log("warn", err) end
    end
  end)

  if bound_server then
    local function handle_remote_disconnect(ctx, event)
      local srv = (type(event) == "table" and event.server) or ctx.server
      if srv == bound_server or (ctx.session_id == session and srv == nil) then
        local reason = (type(event) == "table" and event.reason) or "remote_session_disconnected"
        pcall(disconnect_remote_server, bound_server, reason)
        rex.log("warn", "remote_session_disconnected: " .. bound_server .. " (" .. tostring(reason) .. ")")
        rex.stop(0)
      end
    end
    rex.on("server_disconnected", handle_remote_disconnect)
    rex.on("session_disconnected", handle_remote_disconnect)
    rex.on("remote_revoked", function(ctx, event)
      local srv = (type(event) == "table" and event.server) or ctx.server
      if srv == bound_server or (ctx.session_id == session and srv == nil) then
        local reason = (type(event) == "table" and event.reason) or "remote_routing_revoked"
        pcall(revoke_remote_server, bound_server, reason)
        rex.log("warn", "remote_routing_revoked: " .. bound_server .. " (" .. tostring(reason) .. ")")
        rex.stop(0)
      end
    end)
  end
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

local mcp_events_schema = "synth-code.mcp-events-rex-action.v1"

rex.action{
  name = "synth_code_mcp_events_hooks",
  title = "Synth Code: Inspect MCP Event Hooks",
  category = "Synth Code",
  run = function(ctx)
    human_action(ctx)
    return bridge(ctx, { schema = mcp_events_schema, action = "mcp_events_hooks" })
  end,
}

rex.action{
  name = "synth_code_mcp_events_dispatch",
  title = "Synth Code: Dispatch MCP Events to Rex Hooks",
  category = "Synth Code",
  run = function(ctx)
    human_action(ctx)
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

rex.action{
  name = "synth_code_remote_status",
  title = "Synth Code: Remote Session Routing Status",
  category = "Synth Code",
  run = function(ctx)
    human_action(ctx)
    local summary = remote_status(ctx.server)
    summary.receipts = remote_receipts()
    return summary
  end,
}

rex.action{
  name = "synth_code_remote_authorize",
  title = "Synth Code: Authorize Remote Session Routing",
  category = "Synth Code",
  run = function(ctx)
    human_action(ctx)
    if not ctx.server or ctx.server == "" then
      error("Current Rex session is local; no remote server to authorize", 0)
    end
    local choice = rex.ui.pick{
      title = "Authorize Remote Session Routing (" .. tostring(ctx.server) .. ")",
      items = {
        {
          id = "cancel",
          title = "Keep Local-Only (Cancel)",
          subtitle = "Refuse remote rex.exec.session routing for this server",
        },
        {
          id = "authorize",
          title = "Authorize Remote Server",
          subtitle = "Allow rex.exec.session routing for " .. tostring(ctx.server),
        },
      },
    }
    if choice ~= "authorize" then
      return { authorized = false, server = ctx.server }
    end
    return authorize_remote_server(ctx.server)
  end,
}

rex.action{
  name = "synth_code_remote_disconnect",
  title = "Synth Code: Disconnect Remote Session Routing",
  category = "Synth Code",
  run = function(ctx)
    human_action(ctx)
    if not ctx.server or ctx.server == "" then
      error("Current Rex session is local; no remote server to disconnect", 0)
    end
    return disconnect_remote_server(ctx.server, "user_disconnected")
  end,
}

rex.action{
  name = "synth_code_remote_revoke",
  title = "Synth Code: Revoke Remote Session Routing",
  category = "Synth Code",
  run = function(ctx)
    human_action(ctx)
    if ctx.server and ctx.server ~= "" then
      return revoke_remote_server(ctx.server, "user_revoked")
    end
    local approved = sorted_keys(remote_routing.approved_servers)
    if #approved == 0 then
      return disable_remote_routing()
    end
    local items = {}
    for _, srv in ipairs(approved) do
      items[#items + 1] = { id = srv, title = srv, subtitle = "Revoke remote session routing" }
    end
    local target = rex.ui.pick{ title = "Revoke Remote Rex Server", items = items }
    if not target then return end
    return revoke_remote_server(target, "user_revoked")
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
return {
  authorize_remote_server = authorize_remote_server,
  revoke_remote_server = revoke_remote_server,
  disconnect_remote_server = disconnect_remote_server,
  disable_remote_routing = disable_remote_routing,
  remote_status = remote_status,
  remote_receipts = remote_receipts,
  bridge = bridge,
}
