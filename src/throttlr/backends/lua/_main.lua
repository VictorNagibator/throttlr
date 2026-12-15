-- Shared driver for every algorithm script.
--
-- RedisBackend builds the final script as <algorithm>.lua followed by this
-- file, so local functions `evaluate` and `adjust` are already defined when
-- this runs. Redis executes a script atomically: nothing else touches the
-- keys between the reads below and the writes, which is what makes compound
-- limits safe.
--
-- KEYS[i]       storage key of the i-th rate (all share one hash tag)
-- ARGV[1]       packed little-endian doubles, NaN meaning "absent":
--   [1]         cost of the request, or the signed correction in adjust mode
--   [2]         current time in seconds, or NaN to use the server clock
--   [3]         mode: 0 hit, 1 adjust, 2 peek
--   [4]         adjust mode: the time of the original charge; NaN otherwise
--   [2i+3]      limit of the i-th rate
--   [2i+4]      period of the i-th rate, in seconds
--
-- evaluate(state, limit, period, cost, now) and
-- adjust(state, limit, period, delta, now, charged_at) receive the stored
-- state (nil if there is none) and return a table:
--   allowed, remaining, reset_after, retry_after, state (to store if the
--   request is committed), ttl (seconds)
-- exactly like Algorithm.evaluate and Algorithm.adjust in Python.
--
-- Storage: each key is a plain string holding the algorithm state, a flat
-- list of numbers (the Python State tuple), as packed little-endian doubles.
-- Binary doubles are exact without any formatting, and decoding them is
-- several times faster than parsing text, which matters for the sliding log.
-- One GET reads a state, one SET ... PX writes it with its expiry.
--
-- Reply: packed little-endian doubles, 4 per key: allowed (0/1), remaining,
-- reset_after and retry_after, then the time the script evaluated at.
--
-- Why binary, both ways: Redis truncates Lua numbers to integers in replies,
-- so durations must travel as strings, and formatting a double with the 17
-- digits that make it exact (%.17g) costs about 2 us inside Redis, as much
-- as a whole GET. tonumber() on text arguments is not free either. Packed
-- doubles are exact and cost a fraction of that, here and on the client.

local ceil, max, min = math.ceil, math.max, math.min
local pack, unpack_values = struct.pack, struct.unpack

-- Server time is counted from 2025-01-01T00:00:00Z instead of the Unix epoch.
-- Times are doubles, and their precision shrinks as they grow: at ~1.7e9 s
-- (Unix time today) one ulp is ~2.4e-7 s, at ~6e7 s (this epoch, end of 2026)
-- it is ~7.5e-9 s. That matters for GCRA, whose state is an absolute time
-- that every request adds to. The epoch is a midnight, so windows of a
-- divisor of a day still start at midnight UTC.
local EPOCH = 1735689600

-- Values per struct.pack / struct.unpack call. Both pass values on the Lua
-- stack, which holds a few thousand at most: a long sliding log goes in chunks.
local CHUNK = 128
local formats = {}
local function format_of(n)
  local f = formats[n]
  if not f then
    f = '<' .. string.rep('d', n)
    formats[n] = f
  end
  return f
end

local function decode(raw)
  -- GET answers false for a missing key.
  if not raw then
    return nil
  end
  local n = #raw / 8
  if n <= CHUNK then
    local values = { unpack_values(format_of(n), raw) }
    values[n + 1] = nil -- unpack also returns the next read position
    return values
  end
  local values, done, pos = {}, 0, 1
  while done < n do
    local k = min(CHUNK, n - done)
    local chunk = { unpack_values(format_of(k), raw, pos) }
    pos = chunk[k + 1]
    for j = 1, k do
      values[done + j] = chunk[j]
    end
    done = done + k
  end
  return values
end

local function encode(values)
  local n = #values
  if n <= CHUNK then
    return pack(format_of(n), unpack(values))
  end
  local parts = {}
  for i = 1, n, CHUNK do
    local j = min(n, i + CHUNK - 1)
    parts[#parts + 1] = pack(format_of(j - i + 1), unpack(values, i, j))
  end
  return table.concat(parts)
end

local args = decode(ARGV[1])
local amount = args[1]
local now = args[2]
local mode = args[3]
local charged_at = args[4]
local MODE_ADJUST, MODE_PEEK = 1, 2

if now ~= now then -- NaN: no test clock
  -- Server time: every application host sees the same clock, so a host
  -- with a skewed clock cannot get a bigger quota.
  local t = redis.call('TIME')
  now = (tonumber(t[1]) - EPOCH) + tonumber(t[2]) / 1000000
end

local function store(key, d)
  -- PX needs a positive integer; round up so state never expires early.
  redis.call('SET', key, encode(d.state), 'PX', max(1, ceil(d.ttl * 1000)))
end

local decisions = {}
if mode == MODE_ADJUST then
  -- Adjust mode: corrections are unconditional, so every key is written.
  for i = 1, #KEYS do
    local d = adjust(decode(redis.call('GET', KEYS[i])), args[2 * i + 3], args[2 * i + 4],
      amount, now, charged_at)
    decisions[i] = d
    store(KEYS[i], d)
  end
elseif mode == MODE_PEEK then
  -- Peek mode: nothing is written. The verdict and retry_after are those of
  -- a request of this cost; remaining and reset_after describe the quota as
  -- it is, from a zero adjustment (see Backend.peek).
  for i = 1, #KEYS do
    local state = decode(redis.call('GET', KEYS[i]))
    local limit, period = args[2 * i + 3], args[2 * i + 4]
    local d = evaluate(state, limit, period, amount, now)
    local q = adjust(state, limit, period, 0, now, now)
    decisions[i] = {
      allowed = d.allowed,
      remaining = q.remaining,
      reset_after = q.reset_after,
      retry_after = d.retry_after,
    }
  end
else
  -- Phase 1: evaluate every rate, write nothing.
  local all_allowed = true
  for i = 1, #KEYS do
    local d = evaluate(decode(redis.call('GET', KEYS[i])), args[2 * i + 3], args[2 * i + 4],
      amount, now)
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
  local j = 4 * i - 4
  reply[j + 1] = d.allowed and 1 or 0
  reply[j + 2] = d.remaining
  reply[j + 3] = d.reset_after
  reply[j + 4] = d.retry_after
end
reply[4 * #KEYS + 1] = now
return encode(reply)
