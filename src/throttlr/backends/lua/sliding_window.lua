-- Sliding window counter. Mirrors throttlr/algorithms/sliding_window.py line
-- by line; the parity tests check that both give identical decisions.
--
-- Hash fields: w = window index (floor(now / period)), c = cost used in that
-- window, p = cost used in the window before it.

-- Same tolerance as throttlr.algorithms.base.EPSILON.
local EPSILON = 1e-9

-- Return window, current, previous with the stored counters rolled forward.
local function roll(key, period, now)
  local window = math.floor(now / period)
  local current, previous = 0, 0
  local stored = redis.call('HMGET', key, 'w', 'c', 'p')
  if stored[1] then
    local stored_window = tonumber(stored[1])
    if stored_window == window then
      current, previous = tonumber(stored[2]), tonumber(stored[3])
    elseif stored_window == window - 1 then
      previous = tonumber(stored[2])
    end
  end
  return window, current, previous
end

local function estimate_of(current, previous, elapsed, period)
  local weight = 1 - elapsed / period
  return previous * weight + current
end

local function state_fields(window, current, previous)
  return {
    'w', string.format('%.17g', window),
    'c', string.format('%.17g', current),
    'p', string.format('%.17g', previous),
  }
end

local function evaluate(key, limit, period, cost, now)
  local window, current, previous = roll(key, period, now)
  local elapsed = math.min(period, math.max(0, now - window * period))
  local estimate = estimate_of(current, previous, elapsed, period)

  if estimate + cost <= limit + EPSILON then
    current = current + cost
    local reset_after = 2 * period - elapsed
    return {
      allowed = true,
      remaining = math.max(0, math.floor(limit - estimate - cost + EPSILON)),
      reset_after = reset_after,
      retry_after = 0,
      fields = state_fields(window, current, previous),
      ttl = reset_after,
    }
  end

  local retry_after
  if current + cost <= limit + EPSILON then
    local target = period * (1 - (limit - current - cost) / previous)
    retry_after = target - elapsed
  else
    local fraction = 1 - (limit - cost) / current
    retry_after = (period - elapsed) + fraction * period
  end

  local reset_after
  if current > 0 then
    reset_after = 2 * period - elapsed
  else
    reset_after = period - elapsed
  end
  return {
    allowed = false,
    remaining = math.max(0, math.floor(limit - estimate + EPSILON)),
    reset_after = reset_after,
    retry_after = math.max(0, retry_after),
    fields = {},
    ttl = 0,
  }
end

local function adjust(key, limit, period, delta, now, charged_at)
  local window, current, previous = roll(key, period, now)
  local charged_window = math.floor(charged_at / period)
  if delta >= 0 then
    current = current + delta
  elseif charged_window == window then
    current = math.max(0, current + delta)
  elseif charged_window == window - 1 then
    previous = math.max(0, previous + delta)
  end

  local elapsed = math.min(period, math.max(0, now - window * period))
  local estimate = estimate_of(current, previous, elapsed, period)
  local reset_after
  if current > 0 then
    reset_after = 2 * period - elapsed
  elseif previous > 0 then
    reset_after = period - elapsed
  else
    reset_after = 0
  end
  return {
    allowed = true,
    remaining = math.max(0, math.floor(limit - estimate + EPSILON)),
    reset_after = reset_after,
    retry_after = 0,
    fields = state_fields(window, current, previous),
    ttl = reset_after,
  }
end
