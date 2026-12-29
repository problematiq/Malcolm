#!/usr/bin/env lua
--
-- test_cont3xt_parliament_rbac.lua -- regression tests for the /cont3xt and
-- /parliament entries in path_role_envs
--
-- With role-based access control, Cont3xt and Parliament each need their own
-- role (ROLE_CONT3XT_ACCESS/ADMIN, ROLE_PARLIAMENT_ACCESS/ADMIN) or an
-- administrator role (ROLE_ADMIN, ROLE_ARKIME_ADMIN). Being allowed into Arkime
-- (ROLE_READ_ACCESS, ROLE_ARKIME_READ_ACCESS, ...) must not grant them, and the
-- new roles must not open Arkime itself.
--
-- Usage (from nginx/lua/):
--   lua test_cont3xt_parliament_rbac.lua
--
-- Requires lua 5.1+ or luajit and the lrexlib PCRE binding (rex_pcre2 or
-- rex_pcre). Does not require nginx or OpenResty. On Debian or Ubuntu:
--   apt-get install lua5.4 lua-rex-pcre2

local rex
for _, name in ipairs({ "rex_pcre2", "rex_pcre" }) do
    local ok, mod = pcall(require, name)
    if ok then rex = mod break end
end
if not rex then
    io.stderr:write("ERROR: need lrexlib PCRE (rex_pcre2 or rex_pcre).\n")
    os.exit(1)
end

-- ---------------------------------------------------------------------------
-- Stubs: minimum ngx surface needed to load nginx_auth_helpers.lua without
-- nginx/OpenResty present. ngx.re.find is backed by PCRE so the patterns in
-- path_role_envs behave as they do in OpenResty.
-- ---------------------------------------------------------------------------
ngx = {
    unescape_uri = function(s)
        return (s:gsub("%%(%x%x)", function(h)
            return string.char(tonumber(h, 16))
        end))
    end,
    re   = {
        match = function() return nil end,
        find  = function(subject, pattern) return rex.find(subject, pattern) end,
    },
    log  = function() end,
    req  = { set_header = function() end, clear_header = function() end },
    var  = {},
    header = {},
    status = 200,
    INFO  = 6,
    DEBUG = 8,
    WARN  = 4,
    ERR   = 3,
    HTTP_OK                    = 200,
    HTTP_UNAUTHORIZED          = 401,
    HTTP_FORBIDDEN             = 403,
    HTTP_INTERNAL_SERVER_ERROR = 500,
}

package.loaded["cjson.safe"] = {
    encode = function(v) return tostring(v) end,
    decode = function(s) return nil, "stub" end,
}

local script_dir = (debug.getinfo(1, "S").source:match("@?(.*/)" ) or "./")
package.path = script_dir .. "?.lua;" .. package.path

local ok, helpers = pcall(require, "nginx_auth_helpers")
if not ok then
    io.stderr:write("ERROR: could not load nginx_auth_helpers.lua\n")
    io.stderr:write("  " .. tostring(helpers) .. "\n")
    io.stderr:write("Run this script from the nginx/lua/ directory.\n")
    os.exit(1)
end

local normalize = helpers._normalize_uri_for_rbac
local path_role_envs = helpers._path_role_envs
if not normalize or not path_role_envs then
    io.stderr:write("ERROR: _normalize_uri_for_rbac and _path_role_envs must be exported.\n")
    os.exit(1)
end

-- ---------------------------------------------------------------------------
-- Lookup: the same first-match rule check_rbac() uses, returning the set of
-- role environment variable names allowed for a request URI, or nil when no
-- rule matches (default allow).
-- ---------------------------------------------------------------------------
local function allowed_role_vars(raw_uri)
    local uri = normalize(raw_uri)
    for _, entry in ipairs(path_role_envs) do
        if ngx.re.find(uri, entry.pattern, "jo") then
            local set = {}
            for _, var_name in ipairs(entry.roles) do
                set[var_name] = true
            end
            return set
        end
    end
    return nil
end


-- ---------------------------------------------------------------------------
-- ---------------------------------------------------------------------------
-- Test runner
-- ---------------------------------------------------------------------------
local pass, fail = 0, 0

local function record(ok, label, input, detail)
    if ok then
        io.write(string.format("[PASS] %-46s  %s\n", label, input))
        pass = pass + 1
    else
        io.write(string.format("[FAIL] %-46s  %s\n         %s\n", label, input, detail))
        fail = fail + 1
    end
end

local function set_to_string(set)
    if not set then return "nil (default allow)" end
    local keys = {}
    for k, _ in pairs(set) do keys[#keys + 1] = k end
    table.sort(keys)
    return "{" .. table.concat(keys, ", ") .. "}"
end

local function same_set(a, b)
    if not a or not b then return false end
    for k, _ in pairs(a) do if not b[k] then return false end end
    for k, _ in pairs(b) do if not a[k] then return false end end
    return true
end

-- The passthrough URI must resolve to exactly the role set of the reference URI.
local function same_roles_as(label, uri, reference_uri)
    local got = allowed_role_vars(uri)
    local want = allowed_role_vars(reference_uri)
    record(same_set(got, want), label, uri,
        "got " .. set_to_string(got) .. ", want " .. set_to_string(want))
end

-- The URI must match a rule, and none of the listed roles may be in it.
local function denies(label, uri, roles)
    local set = allowed_role_vars(uri)
    if not set then
        return record(false, label, uri, "no rule matched (default allow)")
    end
    local leaked = {}
    for _, r in ipairs(roles) do
        if set[r] then leaked[#leaked + 1] = r end
    end
    record(#leaked == 0, label, uri, "unexpectedly allowed: " .. table.concat(leaked, ", "))
end

-- ---------------------------------------------------------------------------
-- Test cases
-- ---------------------------------------------------------------------------

-- The URI must match a rule allowing exactly these roles.
local function allows_exactly(label, uri, roles)
    local got = allowed_role_vars(uri)
    local want = {}
    for _, r in ipairs(roles) do want[r] = true end
    record(same_set(got, want), label, uri,
        "got " .. set_to_string(got) .. ", want " .. set_to_string(want))
end

local CONT3XT_ROLES = { "ROLE_ADMIN", "ROLE_ARKIME_ADMIN", "ROLE_CONT3XT_ADMIN", "ROLE_CONT3XT_ACCESS" }
local PARLIAMENT_ROLES = { "ROLE_ADMIN", "ROLE_ARKIME_ADMIN", "ROLE_PARLIAMENT_ADMIN", "ROLE_PARLIAMENT_ACCESS" }
local ARKIME_ONLY_ROLES = {
    "ROLE_READ_ACCESS",
    "ROLE_READ_WRITE_ACCESS",
    "ROLE_ARKIME_READ_ACCESS",
    "ROLE_ARKIME_READ_WRITE_ACCESS",
    "ROLE_ARKIME_PCAP_ACCESS",
    "ROLE_ARKIME_HUNT_ACCESS",
    "ROLE_ARKIME_WISE_READ_ACCESS",
    "ROLE_ARKIME_WISE_READ_WRITE_ACCESS",
}

print("=== /cont3xt needs a Cont3xt or administrator role ===")
allows_exactly("root",                      "/cont3xt",                       CONT3XT_ROLES)
allows_exactly("ui",                        "/cont3xt/",                      CONT3XT_ROLES)
allows_exactly("api",                       "/cont3xt/api/linkGroup",         CONT3XT_ROLES)
allows_exactly("settings",                  "/cont3xt/settings?x=1",          CONT3XT_ROLES)
allows_exactly("uppercase",                 "/CONT3XT/api/integration",       CONT3XT_ROLES)
allows_exactly("percent-encoded",           "/%63ont3xt/api/linkGroup",       CONT3XT_ROLES)
allows_exactly("doubled slashes",           "//cont3xt//api/",                CONT3XT_ROLES)
denies("arkime roles don't open it",        "/cont3xt/api/linkGroup",         ARKIME_ONLY_ROLES)
denies("parliament roles don't open it",    "/cont3xt/",                      { "ROLE_PARLIAMENT_ACCESS", "ROLE_PARLIAMENT_ADMIN" })

print()
print("=== /parliament needs a Parliament or administrator role ===")
allows_exactly("root",                      "/parliament",                    PARLIAMENT_ROLES)
allows_exactly("ui",                        "/parliament/",                   PARLIAMENT_ROLES)
allows_exactly("api",                       "/parliament/api/parliament",     PARLIAMENT_ROLES)
allows_exactly("uppercase",                 "/Parliament/api/issues",         PARLIAMENT_ROLES)
allows_exactly("dot segment",               "/./parliament/api/issues",       PARLIAMENT_ROLES)
denies("arkime roles don't open it",        "/parliament/api/parliament",     ARKIME_ONLY_ROLES)
denies("cont3xt roles don't open it",       "/parliament/",                   { "ROLE_CONT3XT_ACCESS", "ROLE_CONT3XT_ADMIN" })

print()
print("=== traversal can't reach one app through the other ===")
allows_exactly("cont3xt to parliament",     "/cont3xt/../parliament/api/parliament", PARLIAMENT_ROLES)
allows_exactly("parliament to cont3xt",     "/parliament/%2e%2e/cont3xt/api/", CONT3XT_ROLES)
allows_exactly("arkime to cont3xt",         "/arkime/../cont3xt/",            CONT3XT_ROLES)

print()
print("=== Arkime is unaffected, and the new roles don't open it ===")
local APP_ROLES = { "ROLE_CONT3XT_ACCESS", "ROLE_CONT3XT_ADMIN", "ROLE_PARLIAMENT_ACCESS", "ROLE_PARLIAMENT_ADMIN" }
allows_exactly("arkime viewer",             "/arkime/sessions",               {
    "ROLE_ADMIN", "ROLE_ARKIME_ADMIN", "ROLE_ARKIME_HUNT_ACCESS", "ROLE_ARKIME_PCAP_ACCESS",
    "ROLE_ARKIME_READ_ACCESS", "ROLE_ARKIME_READ_WRITE_ACCESS", "ROLE_ARKIME_WISE_READ_ACCESS",
    "ROLE_ARKIME_WISE_READ_WRITE_ACCESS", "ROLE_READ_ACCESS", "ROLE_READ_WRITE_ACCESS" })
denies("arkime viewer",                     "/arkime/sessions",               APP_ROLES)
denies("iddash2ark",                        "/iddash2ark/foo",                APP_ROLES)
denies("arkime pcap",                       "/arkime/api/session/abc/packets", APP_ROLES)
denies("wise",                              "/wise/",                         APP_ROLES)
denies("dashboards",                        "/dashboards/app/home",           APP_ROLES)

print()
print(string.format("%d passed, %d failed", pass, fail))
os.exit(fail == 0 and 0 or 1)
