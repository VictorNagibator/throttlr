-- Sliding log. Mirrors throttlr/algorithms/sliding_log.py line by line; the
-- parity tests check that both give identical decisions.
--
-- Hash field: log = space-separated "time cost time cost ..." of the logged
-- requests still inside the window, oldest first. A string rather than a
-- sorted set keeps every algorithm on the same HSET-based driver, and the
-- log never holds more than `limit` entries anyway.

-- Same tolerance as throttlr.algorithms.base.EPSILON.
local EPSILON = 1e-9

local function evaluate(key, limit, period, cost, now)
  -- Parse, dropping entries that have left the window.
  local times, costs = {}, {}
  local stored = redis.call('HGET', key, 'log')
  if stored then
    local values = {}
    for value in string.gmatch(stored, '%S+') do
      values[#values + 1] = tonumber(value)
    end
    for i = 1, #values, 2 do
      if now - values[i] + EPSILON < period then
        times[#times + 1] = values[i]
        costs[#costs + 1] = values[i + 1]
      end
    end
  end

  local used = 0
  for i = 1, #costs do
    used = used + costs[i]
  end

  if used + cost <= limit then
    local n = #times
    if n > 0 and times[n] == now then
      costs[n] = costs[n] + cost -- merge a same-instant burst
    else
      times[n + 1] = now
      costs[n + 1] = cost
    end
    local parts = {}
    for i = 1, #times do
      parts[#parts + 1] = string.format('%.17g', times[i])
      parts[#parts + 1] = string.format('%.17g', costs[i])
    end
    return {
      allowed = true,
      remaining = limit - used - cost,
      reset_after = period,
      retry_after = 0,
      fields = { 'log', table.concat(parts, ' ') },
      ttl = period,
    }
  end

  -- Free the oldest entries until the request fits.
  local freed, index = used, 0
  while freed + cost > limit do
    index = index + 1
    freed = freed - costs[index]
  end
  local retry_after = times[index] + period - now

  return {
    allowed = false,
    remaining = limit - used,
    reset_after = math.max(0, times[#times] + period - now),
    retry_after = math.max(0, retry_after),
    fields = {},
    ttl = 0,
  }
end
