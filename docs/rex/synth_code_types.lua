---@meta synth_code
-- Written by scripts/render_rex_catalogue.py.

---@alias synth_code.Action
---| "synth_code_float_job" # Opens a running job in its own pane
---| "synth_code_jump_approval" # Focuses the session that waits for an approval
---| "synth_code_return_focus" # Moves focus to the pane before this one
---| "synth_code_mcp_events_hooks" # Lists the hooks that follow MCP events
---| "synth_code_mcp_events_dispatch" # Runs one pass of MCP events
---| "synth_code_lab_open" # Opens panes for the active run
---| "synth_code_lab_follow" # Follows or stops following the active trial
---| "synth_code_lab_compare" # Opens the active trial beside the pinned one
---| "synth_code_lab_pin" # Pins or releases the active trial
---| "synth_code_lab_attention" # Focuses the pane that waits for a person
---| "synth_code_keys" # Lists the keys from the action file and the ones Rex already used
---| "synth_code_project_action" # Runs an approved action of this project
---| "synth_code_panel_open" # Opens a comparison or a question beside this session
---| "synth_code_result_open" # Opens the selected Local Index result beside this session
---| "synth_code_block_open" # Opens a table or chart that your panel script drives, beside this session
---| "synth_code_panel_list" # Lists the panels of this session and their state
---| "synth_code_panel_minimize" # Hides a floating panel; its program keeps running
---| "synth_code_panel_restore" # Shows a minimized panel again
---| "synth_code_panel_resize" # Moves and sizes a floating panel
---| "synth_code_panel_order" # Moves a floating panel to the front or the back
---| "synth_code_panel_detach" # Takes a panel out of its window; its program keeps running
---| "synth_code_panel_attach" # Puts a panel back in the window, in a floating layer or beside this session
---| "synth_code_panel_pin" # Keeps a panel on its evidence, or lets it follow again
---| "synth_code_panel_close" # Closes a panel; Reopen panel undoes it for a short time
---| "synth_code_panel_reopen" # Undoes this person's last close in Rex
---| "synth_code_notebook_capture" # Adds a note to today's page of this folder's notebook
---| "synth_code_notebook_search" # Finds a note of this folder's notebook and opens it in the app
---| "synth_code_notebook_open" # Opens a page of this folder's notebook in the app
---| "synth_code_layout_list" # Lists the saved layouts and the one applied here
---| "synth_code_layout_save" # Saves where the panels of this session are now, their pins and their evidence
---| "synth_code_layout_preview" # Shows what a layout would open and move
---| "synth_code_layout_apply" # Moves the open panels into a layout and opens the missing ones
---| "synth_code_layout_restore" # Puts the panels back where they were before the layout
---| "synth_code_layout_disable" # Turns a layout off, and restores the arrangement if it is applied
---| "synth_code_layout_enable" # Turns a layout on again
---| "synth_code_layout_delete" # Deletes a layout, and restores the arrangement if it is applied

---@class synth_code.Args
---@field block? string
---@field height? number
---@field name? string
---@field panel? "comparison"|"question"
---@field pinned? boolean
---@field place? "float"|"right"|"left"|"above"|"below"
---@field query? string
---@field question? string
---@field replace? boolean
---@field target? string
---@field text? string
---@field to? "front"|"back"
---@field width? number
---@field x? number
---@field y? number

---@class synth_code.Pill # Say what the panel's pill shows
---@field name string # Short name
---@field state "running"|"waiting"|"needs_you"|"done"|"failed"|"stale" # State
---@field value? number # One number
---@field unit? string # Unit of the number
---@field since? string # UTC time, shown as how long ago, in place of the number

---@class synth_code.Returned # What a panel script's event handler may return
---@field pill synth_code.Pill

---@class synth_code.Binding
---@field action synth_code.Action|string
---@field args? synth_code.Args

---@class synth_code
local synth_code = {}

return synth_code
