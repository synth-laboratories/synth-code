-- Synth Code's tables and charts as Rex blocks. Rex 1.1 loads this as a plugin; `synth_code.lua` declares it.
-- `synth-code rex block-host` decides what a block shows and what a key does. Nothing is decided here.
-- synth-code: contract begin
local contract = rex.json.decode([==[{"schema": "synth-code.rex-blocks.v1", "look_seconds": 2.0, "program_seconds": 31536000, "methods": {"filter": {"description": "Show matching rows", "args": {"type": "object", "additionalProperties": false, "properties": {"label": {"type": "string", "description": "Text in the label", "maxLength": 80}, "min": {"type": "number", "description": "Lowest value"}, "max": {"type": "number", "description": "Highest value"}, "column": {"type": "string", "description": "Column that min, max or text reads", "maxLength": 80}, "text": {"type": "string", "description": "Text in the column, or its state", "maxLength": 80}}}}, "sort": {"description": "Order rows", "args": {"type": "object", "additionalProperties": false, "properties": {"by": {"type": "string", "description": "Order by", "enum": ["given", "label", "value", "column"]}, "descending": {"type": "boolean", "description": "Largest first"}, "column": {"type": "string", "description": "Column to order by", "maxLength": 80}}, "required": ["by"]}}, "select": {"description": "Select a row", "args": {"type": "object", "additionalProperties": false, "properties": {"row": {"type": "string", "description": "Row id", "maxLength": 16}}, "required": ["row"]}}, "clear_filter": {"description": "Show every row", "args": {"type": "object", "additionalProperties": false, "properties": {}}}, "clear_selection": {"description": "Select nothing", "args": {"type": "object", "additionalProperties": false, "properties": {}}}, "reset_view": {"description": "Clear the filter, order and selection", "args": {"type": "object", "additionalProperties": false, "properties": {}}}, "draft": {"description": "Propose a message", "args": {"type": "object", "additionalProperties": false, "properties": {"text": {"type": "string", "description": "Message", "maxLength": 2000}}, "required": ["text"]}}, "drop_draft": {"description": "Remove the proposed message", "args": {"type": "object", "additionalProperties": false, "properties": {}}}, "remember": {"description": "Keep a script's values with the view", "args": {"type": "object", "additionalProperties": false, "properties": {"values": {"type": "object", "description": "Every value to keep"}, "revision": {"type": "integer", "description": "Revision the script read"}}, "required": ["values"]}}, "pill": {"description": "Say what the panel's pill shows", "args": {"type": "object", "additionalProperties": false, "properties": {"name": {"type": "string", "description": "Short name", "maxLength": 40}, "state": {"type": "string", "description": "State", "enum": ["running", "waiting", "needs_you", "done", "failed", "stale"]}, "value": {"type": "number", "description": "One number"}, "unit": {"type": "string", "description": "Unit of the number", "maxLength": 16}, "since": {"type": "string", "description": "UTC time, shown as how long ago, in place of the number", "maxLength": 40}}, "required": ["name", "state"]}}}, "events": ["selected", "selection_cleared", "view_changed", "data_changed", "draft_proposed"]}]==])
-- synth-code: contract end

local style = rex.tui.style
local accent = { light = "#006958", dark = "#72d4b7" }
local roles = {
  brand = style{ fg = accent, bold = true },
  detail = style{ fg = { light = "#192322", dark = "#e6eeec" } },
  muted = style{ fg = { light = "#546560", dark = "#9fb2ac" } },
  error = style{ fg = { light = "#ac392f", dark = "#ff958a" } },
  selection = style{ fg = accent, bg = { light = "#dcece6", dark = "#23352f" }, bold = true },
}

local blocks = {}   -- the open blocks, by id
local host          -- the running program, or nil
local serving = false
local stopping = false
local failures = 0
local asked = 0

-- Without a block the program has nothing to do. Closed input ends it.
local function stop()
  stopping = true
  host:close_stdin()
end

local function send(self, order)
  if not host then return false end
  order.schema, order.block = contract.schema, self.id
  return host:write(rex.json.encode(order) .. "\n") == true
end

local function open(self)
  self.cache.viewers = nil
  local at = self.options
  return send(self, { ["do"] = "open", name = at.name, state = at.state, workspace = at.workspace, run = at.run,
    width = self.cache.width or 80, height = self.cache.height or 24 })
end

-- Somebody may attach whose Rex cannot draw a block. The host is told who is there, and decides. A plugin that asks Rex
-- for this event gets none while its program runs, so the callback that holds the program looks.
local function look()
  local listed = rex.call("client.list", {})
  local clients = {}
  for at, client in ipairs(listed and listed.clients or {}) do
    clients[at] = { client_id = client.client_id, info = client.info, session_ids = client.session_ids }
  end
  local now = rex.json.encode(clients)
  if #clients == 0 then return end
  for _, self in pairs(blocks) do
    if self.cache.viewers ~= now and send(self, { ["do"] = "viewers", clients = clients }) then self.cache.viewers = now end
  end
end

local heard = {
  picture = function(self, said) self.cache.lines, self.cache.note = said.lines, nil end,
  title = function(self, said) self:set_title(said.text) end,
  event = function(self, said) self:emit(said.event.event, said.event) end,
  answer = function(self, said) self.cache.answers[said.id] = said end,
  gone = function(self, said)
    self.cache.gone = true
    self.cache.lines, self.cache.note = {}, said.text ~= "" and said.text or "Closed"
  end,
}

local function hear(line)
  local said = rex.json.decode(line)
  local self = type(said) == "table" and said.block and blocks[said.block]
  if self and heard[said.say] then
    heard[said.say](self, said)
    self:redraw()
  elseif type(said) ~= "table" or said.say == "refused" then
    rex.log("warn", "synth-code block-host: " .. line:sub(1, 200))
  end
end

-- One program serves every block. It lives as long as this callback, which waits for it to end.
local serve
function serve()
  -- The last block may have closed while this start was waiting for its turn.
  if next(blocks) == nil then serving = false return end
  stopping = false
  local rest, begun = "", rex.time.monotonic()
  local started, problem = rex.exec.start({ "synth-code", "rex", "block-host" }, {
    stdin = true,
    timeout = contract.program_seconds,  -- without one, Rex ends the program after 30 seconds
    stdout = function(piece)
      rest = rest .. piece
      while true do
        local stop = rest:find("\n", 1, true)
        if not stop then return end
        local line = rest:sub(1, stop - 1)
        rest = rest:sub(stop + 1)
        hear(line)
      end
    end,
    stderr = function(piece) rex.log("warn", "synth-code block-host: " .. piece:sub(1, 400)) end,
  })
  if started then
    host = started
    for _, self in pairs(blocks) do open(self) end
    if next(blocks) == nil then stop() end
    -- Rex gives one callback one second of its own work. A new callback goes on before that is used up.
    while started:running() and rex.time_left() > 0.2 do
      started:wait(contract.look_seconds)
      if not stopping and started:running() then look() end
    end
    host = nil
    if started:running() then
      started:kill()
      rex.after(0, serve)
      return
    end
  else
    rex.log("warn", "synth-code block-host: " .. tostring(problem))
  end
  if next(blocks) == nil then serving = false return end
  -- A block opened while the program was ending. That is no failure, so the next one starts at once.
  if stopping then return serve() end
  -- It ended while blocks were open. The last picture stays, and the next start waits longer each time.
  failures = rex.time.monotonic() - begun > 60 and 1 or failures + 1
  for _, self in pairs(blocks) do
    if not self.cache.gone then self.cache.note = "Reconnecting" self:redraw() end
  end
  rex.after(math.min(30, 2 ^ (failures - 1)), serve)
end

local function ask(self, method, args)
  asked = asked + 1
  local id, until_ = asked, rex.time.monotonic() + 8
  if self.cache.gone or not send(self, { ["do"] = "ask", id = id, method = method, args = args }) then
    error("session_unavailable: Synth Code does not answer", 0)
  end
  while not self.cache.answers[id] do
    if rex.time.monotonic() > until_ then error("session_timeout: Synth Code did not answer in time", 0) end
    rex.sleep(0.01)
  end
  local answer = self.cache.answers[id]
  self.cache.answers[id] = nil
  if answer.refused then error(answer.refused, 0) end
  return answer.document
end

local methods = {
  describe = {
    description = "Read the rows, the view and the methods",
    run = function(self) return ask(self, "describe", {}) end,
  },
}
for name, method in pairs(contract.methods) do
  methods[name] = {
    description = method.description, args = method.args,
    run = function(self, args) return ask(self, name, args or {}) end,
  }
end

local events = {}
for _, name in ipairs(contract.events) do
  events[name] = { type = "object", required = { "block", "event" },
    properties = { block = { type = "string" }, event = { type = "string" } } }
end

rex.block_type{
  name = "ai.usesynth.code.panel",
  title = "Synth Code panel",
  description = "Shows a table or a chart of an open Synth Code session.",
  options = { name = "string", state = "string", workspace = "string", run = "string" },
  methods = methods,
  events = events,
  create = function(self)
    self.cache.lines, self.cache.answers = {}, {}
    blocks[self.id] = self
    if host then
      open(self)
    elseif not serving then
      serving = true
      rex.after(0, serve)
    end
  end,
  draw = function(self, frame)
    local cache = self.cache
    if frame.width ~= cache.width or frame.height ~= cache.height then
      cache.width, cache.height = frame.width, frame.height
      send(self, { ["do"] = "size", width = frame.width, height = frame.height })
    end
    local room = frame.height - (cache.note and 1 or 0)
    for at, line in ipairs(cache.lines or {}) do
      if at > room then break end
      local role, row = roles[line[1]] or roles.detail, frame:row(at)
      if line[1] == "selection" then row:fill(role) end
      row:print(1, 1, role(line[2]))
    end
    if cache.note then
      frame:row(math.min(#(cache.lines or {}), room) + 1):print(1, 1, roles.muted(cache.note))
    end
  end,
  -- Pasted text comes as another event, so it never presses a key.
  key = function(self, key) send(self, { ["do"] = "key", key = key.key }) end,
  close = function(self)
    send(self, { ["do"] = "close" })
    blocks[self.id] = nil
    if next(blocks) == nil and host then stop() end
  end,
}
