-- Shared driver for every algorithm script.
--
-- RedisBackend builds the final script as <algorithm>.lua followed by this
-- file, so local functions `evaluate` and `adjust` are already defined when
-- this runs. Redis executes a script atomically: nothing else touches the
-- keys between the reads below and the writes, which is what makes compound
-- limits safe.
--
-- KEYS[i]       storage key of the i-th rate (all share one hash tag)
-- ARGV[1]       cost of the request, or the signed correction in adjust mode
-- ARGV[2]       current time in seconds, or "" to use the server clock
-- ARGV[3]       "" for a hit; otherwise adjust mode, and this is the time of
--               the original charge
-- ARGV[2i+2]    limit of the i-th rate
-- ARGV[2i+3]    period of the i-th rate, in seconds
--
-- evaluate(key, limit, period, cost, now) and
-- adjust(key, limit, period, delta, now, charged_at) return a table:
--   allowed, remaining, reset_after, retry_after, fields (flat list of hash
--   field/value pairs to store), ttl (seconds)
--
-- Reply: one space-separated string with 4 values per key: allowed (0/1),
-- remaining (int), reset_after and retry_after, then the time the script
-- evaluated at. Numbers travel as text because Redis truncates Lua numbers to
-- integers in replies, and sub-second precision matters here. One string
-- rather than an array: one format call per key here, one element to parse
-- on the client.

-- Server time is counted from 2025-01-01T00:00:00Z instead of the Unix epoch.
-- Times are doubles, and their precision shrinks as they grow: at ~1.7e9 s
-- (Unix time today) one ulp is ~2.4e-7 s, at ~6e7 s (this epoch, end of 2026)
-- it is ~7.5e-9 s. That matters for GCRA, whose state is an absolute time
-- that every request adds to. The epoch is a midnight, so windows of a
-- divisor of a day still start at midnight UTC.
local EPOCH = 1735689600

local now
if ARGV[2] == '' then
  -- Server time: every application host sees the same clock, so a host
  -- with a skewed clock cannot get a bigger quota.
  local t = redis.call('TIME')
  now = (tonumber(t[1]) - EPOCH) + tonumber(t[2]) / 1000000
else
  now = tonumber(ARGV[2])
end

local amount = tonumber(ARGV[1])
local charged_at = tonumber(ARGV[3]) -- nil for a hit

local function store(key, d)
  redis.call('HSET', key, unpack(d.fields))
  -- PEXPIRE needs a positive integer; round up so state never expires early.
  redis.call('PEXPIRE', key, math.max(1, math.ceil(d.ttl * 1000)))
end

local decisions = {}
if charged_at then
  -- Adjust mode: corrections are unconditional, so every key is written.
  for i = 1, #KEYS do
    local d = adjust(KEYS[i], tonumber(ARGV[2 * i + 2]), tonumber(ARGV[2 * i + 3]),
      amount, now, charged_at)
    decisions[i] = d
    store(KEYS[i], d)
  end
else
  -- Phase 1: evaluate every rate, write nothing.
  local all_allowed = true
  for i = 1, #KEYS do
    local d = evaluate(KEYS[i], tonumber(ARGV[2 * i + 2]), tonumber(ARGV[2 * i + 3]), amount, now)
    decisions[i] = d
    if not d.allowed then
      all_allowed = false
    end
  end

  -- Phase 2: commit all or nothing.
  if all_allowed then
    for i = 1, #KEYS do
      store(KEYS[i], decisions[i])
    end
  end
end

local reply = {}
for i = 1, #KEYS do
  local d = decisions[i]
  reply[i] = string.format('%d %d %.17g %.17g ', d.allowed and 1 or 0, d.remaining,
    d.reset_after, d.retry_after)
end
reply[#KEYS + 1] = string.format('%.17g', now)
return table.concat(reply)
