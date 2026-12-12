-- Token bucket. Mirrors throttlr/algorithms/token_bucket.py line by line;
-- the parity tests check that both give identical decisions.
--
-- Hash fields: t = tokens after the last committed request, ts = its time.

-- Same tolerance as throttlr.algorithms.base.EPSILON.
local EPSILON = 1e-9

-- Tokens in the bucket at `now`: the stored count plus the lazy refill.
local function refilled(key, capacity, interval, now)
  local stored = redis.call('HMGET', key, 't', 'ts')
  if not stored[1] then
    return capacity
  end
  -- A clock that went backwards must not drain the bucket.
  local elapsed = math.max(0, now - tonumber(stored[2]))
  return math.min(capacity, tonumber(stored[1]) + elapsed / interval)
end

local function evaluate(key, limit, period, cost, now)
  local capacity = limit
  local interval = period / limit -- seconds needed to refill one token
  local tokens = refilled(key, capacity, interval, now)

  if tokens + EPSILON >= cost then
    local left = math.max(0, tokens - cost)
    local reset_after = (capacity - left) * interval
    return {
      allowed = true,
      remaining = math.floor(left + EPSILON),
      reset_after = reset_after,
      retry_after = 0,
      -- %.17g: Lua's default number-to-string keeps only 14 digits.
      fields = { 't', string.format('%.17g', left), 'ts', string.format('%.17g', now) },
      ttl = reset_after,
    }
  end

  return {
    allowed = false,
    -- A reservation that charged extra can leave the bucket in debt.
    remaining = math.max(0, math.floor(tokens + EPSILON)),
    reset_after = (capacity - tokens) * interval,
    retry_after = (cost - tokens) * interval,
    fields = {},
    ttl = 0,
  }
end

local function adjust(key, limit, period, delta, now, charged_at)
  local capacity = limit
  local interval = period / limit
  local tokens = refilled(key, capacity, interval, now)
  tokens = math.min(capacity, tokens - delta)
  local reset_after = (capacity - tokens) * interval
  return {
    allowed = true,
    remaining = math.max(0, math.floor(tokens + EPSILON)),
    reset_after = reset_after,
    retry_after = 0,
    fields = { 't', string.format('%.17g', tokens), 'ts', string.format('%.17g', now) },
    ttl = reset_after,
  }
end
