"""What `synth.block` is inside the Lua sandbox: the library text, and the contract it reads.

`surface_lua` loads the library into its sandbox and `block_lua` decides when scripts run. The names of
methods and events come from `blocks`, so the Lua text lists neither.
"""
from __future__ import annotations

from enum import StrEnum
from typing import Final

from .blocks import METHODS, BlockCode, EventName, MethodName

__all__ = ["BLOCK_LIBRARY", "ScriptCode", "block_contract"]


class ScriptCode(StrEnum):
    """Every reason a panel script can fail. `surface_lua` and the Lua library raise these same codes."""

    INTERPRETER_MISSING = "lua_interpreter_missing"
    HOST_UNTRUSTED = "lua_host_untrusted"
    SANDBOX_UNAVAILABLE = "lua_sandbox_unavailable"
    LAUNCH_FAILED = "lua_launch_failed"
    PROCESS_FAILED = "lua_process_failed"
    PROTOCOL = "lua_protocol_error"
    SANDBOX = "lua_sandbox_error"
    INPUT_INVALID = "lua_input_invalid"
    INPUT_LIMIT = "lua_input_limit_exceeded"
    OUTPUT_LIMIT = "lua_output_limit_exceeded"
    MEMORY = "lua_memory_exceeded"
    FUEL = "lua_fuel_exceeded"
    TIMEOUT = "lua_timeout"
    SYNTAX = "lua_syntax_error"
    RUNTIME = "lua_runtime_error"
    UNSAFE_PATH = "unsafe_script_path"
    TOO_LARGE = "script_too_large"
    BYTECODE = "bytecode_forbidden"
    UNREADABLE = "script_unreadable"
    DEPTH = "max_depth_exceeded"
    CALLS = "max_ops_exceeded"
    KEY_UNBOUND = "keybind_not_found"
    KEY_RESERVED = "lua_key_reserved"
    KEY_UNSUPPORTED = "lua_key_unsupported"
    EVENT_UNKNOWN = "lua_event_unknown"
    ARGUMENT = "lua_argument_invalid"
    OUTSIDE_HANDLER = "lua_outside_handler"
    INSIDE_HANDLER = "lua_inside_handler"
    SURFACE = "lua_surface_unsupported"
    REPORT_CORRUPT = "script_report_corrupt"


def block_contract() -> dict[str, object]:
    return {
        "methods": [method.to_json() for method in METHODS],
        "pill": MethodName.PILL.value,
        "events": [name.value for name in EventName],
        "codes": {
            "method_unknown": BlockCode.METHOD_UNKNOWN.value, "block_missing": BlockCode.BLOCK_MISSING.value,
            "event_unknown": ScriptCode.EVENT_UNKNOWN.value, "argument": ScriptCode.ARGUMENT.value,
            "outside_handler": ScriptCode.OUTSIDE_HANDLER.value, "inside_handler": ScriptCode.INSIDE_HANDLER.value,
            "calls": ScriptCode.CALLS.value, "surface": ScriptCode.SURFACE.value,
            "fuel_exceeded": ScriptCode.FUEL.value, "runtime": ScriptCode.RUNTIME.value,
        },
    }


BLOCK_LIBRARY: Final[str] = r"""
return function(host, contract)
  local codes = contract.codes
  local known_methods, known_events = {}, {}
  for _, method in host.ipairs(contract.methods) do known_methods[method.name] = true end
  for _, name in host.ipairs(contract.events) do known_events[name] = true end

  local handlers = {}
  local refused = {}
  local now = nil
  local calls_left = 0

  -- The text carries the script's line, as Lua's own errors do. `refused` remembers the code for that text.
  local function refuse(code, detail)
    local line = host.line()
    local text = host.source() .. ":" .. (line and (line .. ":") or "") .. " " .. detail
    refused[text] = code
    host.error(text, 0)
  end

  local function during_handler(what)
    if not now then refuse(codes.outside_handler, what .. " works inside a handler") end
  end

  -- The block as it was when the event fired, or nil and the reason it cannot be read.
  local function look(id)
    local found = now.world[id]
    if host.type(found) == "number" then return now.snapshots[found] end
    return nil, found or codes.block_missing
  end

  local function block(id)
    if host.type(id) ~= "string" or id == "" then refuse(codes.argument, "synth.block takes a block id") end
    local handle, public = {}, nil

    function handle.describe()
      during_handler("describe")
      local found, code = look(id)
      if not found then return nil, code end
      local copy = host.clone(found, {}, 0)
      copy.methods = host.clone(contract.methods, {}, 0)
      copy.events = host.clone(contract.events, {}, 0)
      return copy
    end

    function handle.rows()
      during_handler("rows")
      local found, code = look(id)
      if not found then return nil, code end
      return host.clone(found.rows, {}, 0)
    end

    function handle.selected()
      during_handler("selected")
      local found, code = look(id)
      if not found then return nil, code end
      for _, row in host.ipairs(found.rows) do
        if row.id == found.view.selected then return host.clone(row, {}, 0) end
      end
      return nil
    end

    -- What the script kept with this block, and the revision to give back when it writes again.
    function handle.memory()
      during_handler("memory")
      local found, code = look(id)
      if not found then return nil, code end
      local kept = found.view.memory
      if not kept then return {}, 0 end
      return host.clone(kept.values, {}, 0), kept.revision
    end

    function handle.call(self, method, args)
      if self ~= public then refuse(codes.argument, "write " .. id .. ":call(method, args)") end
      if not known_methods[method] then
        refuse(codes.method_unknown, id .. " has no method " .. host.tostring(method))
      end
      if args ~= nil and host.type(args) ~= "table" then
        refuse(codes.argument, id .. ":" .. method .. " takes a table of arguments")
      end
      during_handler(method)
      if #now.calls >= calls_left then refuse(codes.calls, "too many calls from one change") end
      local found = look(id)
      now.calls[#now.calls + 1] = {
        block = id, method = method, args = host.clone(args or {}, {}, 0), line = host.line(),
        data_revision = found and found.data_revision or "",
      }
    end

    function handle.on(self, event, fn)
      if self ~= public then refuse(codes.argument, "write " .. id .. ":on(event, fn)") end
      if now then refuse(codes.inside_handler, "on works while the script loads") end
      if not known_events[event] then
        refuse(codes.event_unknown, id .. " has no event " .. host.tostring(event))
      end
      if host.type(fn) ~= "function" then refuse(codes.argument, id .. ":on takes a function") end
      handlers[#handlers + 1] = { block = id, event = event, fn = fn }
    end

    public = host.lock(handle, "synth.block")
    return public
  end

  -- `return { pill = {...} }` says what the pill of the handler's own block shows. It is the call `pill`, checked like any other.
  local function show_pill(unit, pill)
    if not unit.event then refuse(codes.argument, "pill is returned from a block's event, not from a key") end
    block(unit.event.block):call(contract.pill, pill)
  end

  local function run_one(results, index, unit, snapshots, fn, argument)
    now = { world = unit.world, snapshots = snapshots, calls = {} }
    local failure = host.unit(function(given)
      local said = fn(given)
      if host.type(said) == "table" and said.pill ~= nil then show_pill(unit, said.pill) end
    end, argument)
    local result = { unit = index, calls = {} }
    if failure then
      -- A handler that stops with an error changes nothing.
      result.failure = {
        code = refused[failure.error] or codes[failure.kind], error = failure.error, line = failure.line,
      }
    else
      result.calls = now.calls
      calls_left = calls_left - #now.calls
    end
    now = nil
    results[#results + 1] = result
  end

  local function run(units, snapshots, max_calls)
    calls_left = max_calls
    local results, listens = {}, {}
    for index, unit in host.ipairs(units) do
      if unit.keys then
        local fn = host.key_callback(unit.keys)
        if fn then run_one(results, index, unit, snapshots, fn, nil) end
      else
        for _, handler in host.ipairs(handlers) do
          if handler.block == unit.event.block and handler.event == unit.event.event then
            run_one(results, index, unit, snapshots, handler.fn, host.clone(unit.event, {}, 0))
          end
        end
      end
    end
    for index, handler in host.ipairs(handlers) do
      listens[index] = { block = handler.block, event = handler.event }
    end
    return { results = results, listens = listens }
  end

  return {
    block = block, run = run, code = function(text) return refused[text] end,
    refuse_surface = function(name) refuse(codes.surface, name .. " has no effect in a panel script") end,
  }
end
"""
