-- GCRA. Mirrors throttlr/algorithms/gcra.py line by line; the parity tests
-- check that both give identical decisions.
--
-- Hash field: tat = theoretical arrival time after the last committed request.

-- Same tolerance as throttlr.algorithms.base.EPSILON.
local EPSILON = 1e-9

local function evaluate(key, limit, period, cost, now)
  local interval = period / limit -- seconds of debt one unit of cost adds

  -- A TAT in the past is no debt at all.
  local tat = now
  local stored = redis.call('HGET', key, 'tat')
  if stored then
    tat = math.max(tonumber(stored), now)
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
      fields = { 'tat', string.format('%.17g', new_tat) },
      ttl = reset_after,
    }
  end

  return {
    allowed = false,
    remaining = math.floor(tokens + EPSILON),
    reset_after = debt,
    retry_after = (cost - tokens) * interval,
    fields = {},
    ttl = 0,
  }
end
