-- Shared driver for every algorithm script.
--
-- RedisBackend builds the final script as <algorithm>.lua followed by this
-- file, so a local function `evaluate` is already defined when this runs.
-- Redis executes a script atomically: nothing else touches the keys between
-- the reads below and the writes, which is what makes compound limits safe.
--
-- KEYS[i]       storage key of the i-th rate (all share one hash tag)
-- ARGV[1]       cost of the request
-- ARGV[2]       current time in seconds, or "" to use the server clock
-- ARGV[2i+1]    limit of the i-th rate
-- ARGV[2i+2]    period of the i-th rate, in seconds
--
-- evaluate(key, limit, period, cost, now) must return a table:
--   allowed, remaining, reset_after, retry_after, fields (flat list of hash
--   field/value pairs to store on commit), ttl (seconds)
--
-- Reply: 4 values per key: allowed (0/1), remaining (int), reset_after and
-- retry_after, then the time the script evaluated at. Durations and time are
-- strings: Redis truncates Lua numbers to integers in replies, and sub-second
-- precision matters here.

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

local cost = tonumber(ARGV[1])
local decisions = {}
local all_allowed = true

-- Phase 1: evaluate every rate, write nothing.
for i = 1, #KEYS do
  local d = evaluate(KEYS[i], tonumber(ARGV[2 * i + 1]), tonumber(ARGV[2 * i + 2]), cost, now)
  decisions[i] = d
  if not d.allowed then
    all_allowed = false
  end
end

-- Phase 2: commit all or nothing.
if all_allowed then
  for i = 1, #KEYS do
    local d = decisions[i]
    redis.call('HSET', KEYS[i], unpack(d.fields))
    -- PEXPIRE needs a positive integer; round up so state never expires early.
    redis.call('PEXPIRE', KEYS[i], math.max(1, math.ceil(d.ttl * 1000)))
  end
end

local reply = {}
for i = 1, #KEYS do
  local d = decisions[i]
  reply[#reply + 1] = d.allowed and 1 or 0
  reply[#reply + 1] = d.remaining
  reply[#reply + 1] = string.format('%.17g', d.reset_after)
  reply[#reply + 1] = string.format('%.17g', d.retry_after)
end
reply[#reply + 1] = string.format('%.17g', now)
return reply
