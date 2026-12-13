-- GCRA. Mirrors throttlr/algorithms/gcra.py line by line; the parity tests
-- check that both give identical decisions.
--
-- State: { theoretical arrival time (TAT) after the last committed request }.

-- Same tolerance as throttlr.algorithms.base.EPSILON.
local EPSILON = 1e-9

local function evaluate(state, limit, period, cost, now)
  local interval = period / limit -- seconds of debt one unit of cost adds

  -- A TAT in the past is no debt at all.
  local tat = now
  if state then
    tat = math.max(state[1], now)
  end
  local debt = tat - now
  local tokens = limit - debt / interval

  if tokens + EPSILON >= cost then
    local new_tat = tat + cost * interval
    local left = math.max(0, tokens - cost)
    local reset_after = math.max(0, new_tat - now)
    return {
      allowed = true,
      remaining = math.floor(left + EPSILON),
      reset_after = reset_after,
      retry_after = 0,
      state = { new_tat },
      ttl = reset_after,
    }
  end

  return {
    allowed = false,
    -- An extra charge can push the TAT into debt.
    remaining = math.max(0, math.floor(tokens + EPSILON)),
    reset_after = debt,
    retry_after = (cost - tokens) * interval,
    state = nil,
    ttl = 0,
  }
end

local function adjust(state, limit, period, delta, now, charged_at)
  local interval = period / limit
  local tat = now
  if state then
    tat = math.max(state[1], now)
  end
  local new_tat = math.max(now, tat + delta * interval)
  local debt = new_tat - now
  local tokens = limit - debt / interval
  return {
    allowed = true,
    remaining = math.max(0, math.floor(tokens + EPSILON)),
    reset_after = debt,
    retry_after = 0,
    state = { new_tat },
    ttl = debt,
  }
end
