-- Sliding log. Mirrors throttlr/algorithms/sliding_log.py line by line; the
-- parity tests check that both give identical decisions.
--
-- State: { time, cost, time, cost, ... } of the logged requests still inside
-- the window, oldest first. A flat list rather than a sorted set keeps every
-- algorithm on the same driver, and the log never holds more than `limit`
-- entries anyway.

-- Same tolerance as throttlr.algorithms.base.EPSILON.
local EPSILON = 1e-9

-- Split the stored log into parallel arrays, dropping entries that have
-- left the window.
local function live_entries(state, period, now)
  local times, costs = {}, {}
  if state then
    for i = 1, #state, 2 do
      if now - state[i] + EPSILON < period then
        times[#times + 1] = state[i]
        costs[#costs + 1] = state[i + 1]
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

-- Flatten the parallel arrays back into a state. An empty log is stored as an
-- empty state: it must overwrite the old one.
local function log_state(times, costs)
  local state = {}
  for i = 1, #times do
    state[2 * i - 1] = times[i]
    state[2 * i] = costs[i]
  end
  return state
end

local function evaluate(state, limit, period, cost, now)
  local times, costs = live_entries(state, period, now)
  local used = sum(costs)

  if used + cost <= limit then
    log_now(times, costs, now, cost)
    return {
      allowed = true,
      remaining = limit - used - cost,
      reset_after = period,
      retry_after = 0,
      state = log_state(times, costs),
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
    state = nil,
    ttl = 0,
  }
end

local function adjust(state, limit, period, delta, now, charged_at)
  local times, costs = live_entries(state, period, now)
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
    state = log_state(times, costs),
    ttl = reset_after,
  }
end
