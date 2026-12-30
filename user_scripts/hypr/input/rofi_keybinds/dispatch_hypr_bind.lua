#!/usr/bin/env luajit
-- ==============================================================================
-- Hyprland 0.56+ Keybinding Dispatch Helper
-- Resolves keybinding descriptions from Hyprland Lua configs to exact actions
-- ==============================================================================

local target_desc = arg[1] or ""
local fallback_dsp = arg[2] or ""
local fallback_arg = arg[3] or ""

local function exec_status_ok(res)
    return res == 0 or res == true
end

local function shell_quote(s)
    return "'" .. tostring(s):gsub("'", "'\\''") .. "'"
end

local function run_exec_cmd(cmd)
    if type(cmd) ~= "string" or cmd:match("^%s*$") then
        return false
    end
    local wrapped = "(\n:\n" .. cmd .. "\n) </dev/null >/dev/null 2>&1 &"
    return exec_status_ok(os.execute(wrapped))
end

local function run_hyprctl(...)
    local argc = select("#", ...)
    local parts = { "hyprctl" }
    for i = 1, argc do
        local v = select(i, ...)
        if v ~= nil then
            parts[#parts + 1] = shell_quote(tostring(v))
        end
    end
    local cmd = "out=$(" .. table.concat(parts, " ") .. " 2>&1); rc=$?; " ..
                "if [ \"$rc\" -ne 0 ]; then " ..
                "if [ -n \"$out\" ]; then printf '%s\\n' \"$out\" >&2; fi; exit \"$rc\"; " ..
                "fi; " ..
                "case \"$out\" in error:*|\"Invalid dispatcher\"*|\"unknown request\"*) " ..
                "printf '%s\\n' \"$out\" >&2; exit 1 ;; esac"
    return exec_status_ok(os.execute(cmd))
end

-- Fast path: direct exec or exec_cmd with non-empty command
if (fallback_dsp == "exec" or fallback_dsp == "exec_cmd") and fallback_arg ~= "" then
    os.exit(run_exec_cmd(fallback_arg) and 0 or 1)
end

-- Globals expected by Hyprland Lua keybind configs
HOME = os.getenv("HOME") or ("/home/" .. (os.getenv("USER") or ""))
dusky_scripts = HOME .. "/user_scripts/"

local xdg_config_home = os.getenv("XDG_CONFIG_HOME")
local config_home
if xdg_config_home and xdg_config_home:sub(1, 1) == "/" then
    config_home = xdg_config_home:gsub("/+$", "")
    if config_home == "" then
        config_home = "/"
    end
else
    config_home = HOME .. "/.config"
end

local hypr_dir = config_home .. "/hypr"
package.path = hypr_dir .. "/?.lua;" ..
               hypr_dir .. "/?/init.lua;" ..
               hypr_dir .. "/source/?.lua;" ..
               hypr_dir .. "/edit_here/source/?.lua;" ..
               package.path

local LUA_KEYWORDS = {
    ["and"] = true, ["break"] = true, ["do"] = true, ["else"] = true,
    ["elseif"] = true, ["end"] = true, ["false"] = true, ["for"] = true,
    ["function"] = true, ["goto"] = true, ["if"] = true, ["in"] = true,
    ["local"] = true, ["nil"] = true, ["not"] = true, ["or"] = true,
    ["repeat"] = true, ["return"] = true, ["then"] = true, ["true"] = true,
    ["until"] = true, ["while"] = true,
}

local function is_lua_ident(s)
    return type(s) == "string"
        and s:match("^[A-Za-z_][A-Za-z0-9_]*$") ~= nil
        and not LUA_KEYWORDS[s]
end

local function quote_lua_string(s)
    local escaped = s:gsub('[\\"%z\001-\031\127]', function(c)
        if c == "\\" then
            return "\\\\"
        elseif c == '"' then
            return '\\"'
        elseif c == "\n" then
            return "\\n"
        elseif c == "\r" then
            return "\\r"
        elseif c == "\t" then
            return "\\t"
        else
            return string.format("\\%03d", string.byte(c))
        end
    end)
    return '"' .. escaped .. '"'
end

local function serialize_lua(val, seen)
    local t = type(val)
    if t == "string" then
        return quote_lua_string(val)
    elseif t == "number" then
        if val ~= val then
            return "(0/0)"
        elseif val == math.huge then
            return "(1/0)"
        elseif val == -math.huge then
            return "(-1/0)"
        end
        return tostring(val)
    elseif t == "boolean" then
        return val and "true" or "false"
    elseif t == "nil" then
        return "nil"
    elseif t == "table" then
        seen = seen or {}
        if seen[val] then
            return "{}"
        end
        seen[val] = true

        local parts = {}
        local n = #val
        local array_keys = {}
        for i = 1, n do
            array_keys[i] = true
            parts[#parts + 1] = serialize_lua(val[i], seen)
        end

        local map_keys = {}
        for k in pairs(val) do
            if not array_keys[k] then
                map_keys[#map_keys + 1] = k
            end
        end
        table.sort(map_keys, function(a, b)
            local ta, tb = type(a), type(b)
            if ta ~= tb then
                return ta < tb
            end
            if ta == "string" or ta == "number" then
                return a < b
            end
            return tostring(a) < tostring(b)
        end)

        for _, k in ipairs(map_keys) do
            local v = serialize_lua(val[k], seen)
            if is_lua_ident(k) then
                parts[#parts + 1] = k .. " = " .. v
            else
                parts[#parts + 1] = "[" .. serialize_lua(k, seen) .. "] = " .. v
            end
        end

        seen[val] = nil
        return "{ " .. table.concat(parts, ", ") .. " }"
    end
    return "nil"
end

local function run_dsp(dsp)
    if type(dsp) ~= "table" or dsp._type ~= "dsp" then
        return false
    end
    if dsp.path == "hl.dsp.exec_cmd" then
        local cmd = dsp.args[1]
        if cmd == nil then
            return false
        end
        return run_exec_cmd(tostring(cmd))
    end

    local arg_strs = {}
    local n = dsp.args.n or #dsp.args
    for i = 1, n do
        arg_strs[i] = serialize_lua(dsp.args[i])
    end
    local lua_call = dsp.path .. "(" .. table.concat(arg_strs, ", ") .. ")"
    return run_hyprctl("dispatch", lua_call)
end

local MOD_ALIASES = {
    super = "super", win = "super", logo = "super", mod4 = "super",
    ctrl = "ctrl", control = "ctrl",
    alt = "alt", mod1 = "alt",
    shift = "shift",
}

local function normalize_key(key)
    if type(key) ~= "string" then
        return nil
    end
    local parts = {}
    for part in key:gmatch("[^+]+") do
        local trimmed = part:match("^%s*(.-)%s*$"):lower()
        if trimmed ~= "" then
            parts[#parts + 1] = trimmed
        end
    end
    if #parts == 0 then
        return nil
    end
    local keysym = table.remove(parts)
    for i = 1, #parts do
        parts[i] = MOD_ALIASES[parts[i]] or parts[i]
    end
    table.sort(parts)
    parts[#parts + 1] = keysym
    return table.concat(parts, "+")
end

local bind_entries = {}
local current_submap = ""
local dispatching = false
local dispatch_ok = true

local noop_proxy = {}
setmetatable(noop_proxy, {
    __index = function()
        return noop_proxy
    end,
    __call = function()
        return noop_proxy
    end,
})

local function make_dsp_proxy(path)
    return setmetatable({}, {
        __index = function(_, k)
            return make_dsp_proxy(path .. "." .. tostring(k))
        end,
        __call = function(_, ...)
            return { _type = "dsp", path = path, args = { n = select("#", ...), ... } }
        end,
    })
end

hl = {}
hl.dsp = setmetatable({}, {
    __index = function(_, k)
        return make_dsp_proxy("hl.dsp." .. tostring(k))
    end,
})

function hl.bind(key, dsp, opts)
    local entry = nil
    if type(opts) == "table" and type(opts.description) == "string" and opts.description ~= "" then
        entry = {
            key = normalize_key(key),
            submap = current_submap,
            desc = opts.description,
            action = dsp,
            active = true,
        }
        bind_entries[#bind_entries + 1] = entry
    end
    local function remove()
        if entry then
            entry.active = false
        end
    end
    return { unbind = remove, remove = remove }
end

function hl.unbind(key, opts)
    local norm = normalize_key(key)
    if not norm then
        return
    end
    local submap = (type(opts) == "table" and type(opts.submap) == "string")
        and opts.submap or current_submap
    for i = 1, #bind_entries do
        local e = bind_entries[i]
        if e.active and e.key == norm and e.submap == submap then
            e.active = false
        end
    end
end

function hl.define_submap(name, fn)
    if type(fn) ~= "function" then
        return
    end
    local prev = current_submap
    current_submap = type(name) == "string" and name or ""
    local ok, err = pcall(fn)
    current_submap = prev
    if not ok then
        io.stderr:write("dispatch_hypr_bind: error in submap '" .. tostring(name) .. "': " .. tostring(err) .. "\n")
    end
end

function hl.get_active_window()
    return nil
end

function hl.dispatch(dsp)
    if not dispatching then
        return
    end
    if not run_dsp(dsp) then
        dispatch_ok = false
    end
end

function hl.exec_cmd(cmd)
    if not dispatching then
        return
    end
    if not run_exec_cmd(tostring(cmd or "")) then
        dispatch_ok = false
    end
end

function hl.config(tbl)
    if not dispatching or type(tbl) ~= "table" then
        return
    end
    if not run_hyprctl("eval", "hl.config(" .. serialize_lua(tbl) .. ")") then
        dispatch_ok = false
    end
end

function hl.get_config(key)
    if not dispatching or type(key) ~= "string" or key == "" then
        return 1.0
    end
    local opt = key:gsub("%.", ":")
    local p = io.popen("hyprctl -j getoption " .. shell_quote(opt) .. " 2>/dev/null", "r")
    if not p then
        return 1.0
    end
    local out = p:read("*a") or ""
    p:close()

    local f = out:match('"float"%s*:%s*([%-0-9%.eE]+)')
    if f then
        local num = tonumber(f)
        if num then
            return num
        end
    end
    local iv = out:match('"int"%s*:%s*([%-0-9]+)')
    if iv then
        local num = tonumber(iv)
        if num then
            return num
        end
    end
    local sv = out:match('"str"%s*:%s*"([^"]*)"')
    if sv and sv ~= "" then
        return sv
    end
    return 1.0
end

hl.notification = {
    create = function(opts)
        if not dispatching or type(opts) ~= "table" then
            return
        end
        run_hyprctl("eval", "hl.notification.create(" .. serialize_lua(opts) .. ")")
    end,
}

function hl.timer(fn, opts)
    if not dispatching or type(fn) ~= "function" then
        return
    end
    local ms = 0
    if type(opts) == "table" and type(opts.timeout) == "number"
        and opts.timeout == opts.timeout and opts.timeout > 0 then
        ms = opts.timeout
        if ms > 10000 then
            ms = 10000
        end
    end
    if ms > 0 then
        os.execute(string.format("sleep %.3f", ms / 1000.0))
    end
    local ok, err = pcall(fn)
    if not ok then
        io.stderr:write("dispatch_hypr_bind: timer callback failed: " .. tostring(err) .. "\n")
        dispatch_ok = false
    end
end

setmetatable(hl, {
    __index = function()
        return noop_proxy
    end,
})

local function load_module(mod, optional)
    local ok, err = pcall(require, mod)
    if ok then
        return true
    end
    local msg = tostring(err)
    local missing_prefix = "module '" .. mod .. "' not found:"
    if optional and msg:sub(1, #missing_prefix) == missing_prefix then
        return false
    end
    io.stderr:write("dispatch_hypr_bind: failed to load '" .. mod .. "': " .. msg .. "\n")
    return false
end

-- Load Hyprland configuration files
load_module("edit_here.source.default_apps", true)
load_module("source.keybinds", false)
load_module("edit_here.source.keybinds", true)

-- Resolve latest active binding matching target_desc
local action = nil
if target_desc ~= "" then
    for i = #bind_entries, 1, -1 do
        local e = bind_entries[i]
        if e.active and e.desc == target_desc then
            action = e.action
            break
        end
    end
end

if type(action) == "table" and action._type == "dsp" then
    os.exit(run_dsp(action) and 0 or 1)
elseif type(action) == "function" then
    dispatching = true
    dispatch_ok = true
    local ok, err = pcall(action)
    dispatching = false
    if not ok then
        io.stderr:write("dispatch_hypr_bind: error running '" .. target_desc .. "': " .. tostring(err) .. "\n")
        os.exit(1)
    end
    os.exit(dispatch_ok and 0 or 1)
end

-- Fallback for native Hyprland dispatchers only (never pass opaque HL.Dispatcher refs)
if fallback_dsp == "" or fallback_dsp == "__lua" or fallback_dsp:match("^HL%.Dispatcher%(") then
    io.stderr:write(string.format(
        "dispatch_hypr_bind: cannot resolve Lua keybinding '%s' (dispatcher: %s)\n",
        target_desc,
        fallback_dsp ~= "" and fallback_dsp or "<none>"
    ))
    os.exit(1)
end

if fallback_arg ~= "" then
    os.exit(run_hyprctl("dispatch", fallback_dsp, fallback_arg) and 0 or 1)
else
    os.exit(run_hyprctl("dispatch", fallback_dsp) and 0 or 1)
end
