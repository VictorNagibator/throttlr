-- Sliding log. Mirrors throttlr/algorithms/sliding_log.py line by line; the
-- parity tests check that both give identical decisions.
--
-- Hash field: log = space-separated "time cost time cost ..." of the logged
-- requests still inside the window, oldest first. A string rather than a
-- sorted set keeps every algorithm on the same HSET-based driver, and the
-- log never holds more than `limit` entries anyway.

-- Same tolerance as throttlr.algorithms.base.EPSILON.
local EPSILON = 1e-9

-- Parse the stored log into parallel arrays, dropping entries that have
-- left the window.
local function live_entries(key, period, now)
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
  return times, costs
end

local function sum(costs)
  local total = 0
  for i = 1, #costs do
    total = total + costs[i]
  end
  return total
end

-- Append (now, cost), merging with a same-instant last entry.
local function log_now(times, costs, now, cost)
  local n = #times
  if n > 0 and times[n] == now then
    costs[n] = costs[n] + cost
  else
    times[n + 1] = now
    costs[n + 1] = cost
  end
end

local function log_fields(times, costs)
  local parts = {}
  for i = 1, #times do
    parts[#parts + 1] = string.format('%.17g', times[i])
    parts[#parts + 1] = string.format('%.17g', costs[i])
  end
  -- An empty log is stored as an empty string: it must overwrite the old one.
  return { 'log', table.concat(parts, ' ') }
end

local function evaluate(key, limit, period, cost, now)
  local times, costs = live_entries(key, period, now)
  local used = sum(costs)

  if used + cost <= limit then
    log_now(times, costs, now, cost)
    return {
      allowed = true,
      remaining = limit - used - cost,
      reset_after = period,
      retry_after = 0,
      fields = log_fields(times, costs),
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
    -- An extra charge can push `used` past the limit.
    remaining = math.max(0, limit - used),
    reset_after = math.max(0, times[#times] + period - now),
    retry_after = math.max(0, retry_after),
    fields = {},
    ttl = 0,
  }
end

local function adjust(key, limit, period, delta, now, charged_at)
  local times, costs = live_entries(key, period, now)
  if delta > 0 then
    log_now(times, costs, now, delta)
  elseif delta < 0 then
    for i = 1, #times do
      if times[i] == charged_at then
        local left = math.max(0, costs[i] + delta)
        if left > 0 then
          costs[i] = left
        else
          table.remove(times, i)
          table.remove(costs, i)
        end
        break
      end
    end
  end

  local used = sum(costs)
  local reset_after = 0
  if #times > 0 then
    reset_after = math.max(0, times[#times] + period - now)
  end
  return {
    allowed = true,
    remaining = math.max(0, limit - used),
    reset_after = reset_after,
    retry_after = 0,
    fields = log_fields(times, costs),
    ttl = reset_after,
  }
end
