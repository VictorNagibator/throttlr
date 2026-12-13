-- Token bucket. Mirrors throttlr/algorithms/token_bucket.py line by line;
-- the parity tests check that both give identical decisions.
--
-- State: { tokens after the last committed request, its time }.

-- Same tolerance as throttlr.algorithms.base.EPSILON.
local EPSILON = 1e-9

-- Tokens in the bucket at `now`: the stored count plus the lazy refill.
local function refilled(state, capacity, interval, now)
  if not state then
    return capacity
  end
  -- A clock that went backwards must not drain the bucket.
  local elapsed = math.max(0, now - state[2])
  return math.min(capacity, state[1] + elapsed / interval)
end

local function evaluate(state, limit, period, cost, now)
  local capacity = limit
  local interval = period / limit -- seconds needed to refill one token
  local tokens = refilled(state, capacity, interval, now)

  if tokens + EPSILON >= cost then
    local left = math.max(0, tokens - cost)
    local reset_after = (capacity - left) * interval
    return {
      allowed = true,
      remaining = math.floor(left + EPSILON),
      reset_after = reset_after,
      retry_after = 0,
      state = { left, now },
      ttl = reset_after,
    }
  end

  return {
    allowed = false,
    -- A reservation that charged extra can leave the bucket in debt.
    remaining = math.max(0, math.floor(tokens + EPSILON)),
    reset_after = (capacity - tokens) * interval,
    retry_after = (cost - tokens) * interval,
    state = nil,
    ttl = 0,
  }
end

local function adjust(state, limit, period, delta, now, charged_at)
  local capacity = limit
  local interval = period / limit
  local tokens = refilled(state, capacity, interval, now)
  tokens = math.min(capacity, tokens - delta)
  local reset_after = (capacity - tokens) * interval
  return {
    allowed = true,
    remaining = math.max(0, math.floor(tokens + EPSILON)),
    reset_after = reset_after,
    retry_after = 0,
    state = { tokens, now },
    ttl = reset_after,
  }
end
