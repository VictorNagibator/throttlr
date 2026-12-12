-- Fixed window counter. Mirrors throttlr/algorithms/fixed_window.py line by
-- line; the parity tests check that both give identical decisions.
--
-- Hash fields: w = window index (floor(now / period)), u = cost used in it.

local function evaluate(key, limit, period, cost, now)
  local window = math.floor(now / period)
  local stored = redis.call('HMGET', key, 'w', 'u')

  -- State from an earlier window is stale: the counter starts from zero.
  local used = 0
  if stored[1] and tonumber(stored[1]) == window then
    used = tonumber(stored[2])
  end

  local reset_after = math.max(0, (window + 1) * period - now)

  if used + cost <= limit then
    used = used + cost
    return {
      allowed = true,
      remaining = limit - used,
      reset_after = reset_after,
      retry_after = 0,
      fields = { 'w', string.format('%.17g', window), 'u', string.format('%.17g', used) },
      ttl = reset_after,
    }
  end

  return {
    allowed = false,
    -- An extra charge can push `used` past the limit.
    remaining = math.max(0, limit - used),
    reset_after = reset_after,
    retry_after = reset_after,
    fields = {},
    ttl = reset_after,
  }
end

local function adjust(key, limit, period, delta, now, charged_at)
  local window = math.floor(now / period)
  local stored = redis.call('HMGET', key, 'w', 'u')
  local used = 0
  if stored[1] and tonumber(stored[1]) == window then
    used = tonumber(stored[2])
  end
  if delta >= 0 then
    used = used + delta
  elseif math.floor(charged_at / period) == window then
    used = math.max(0, used + delta)
  end
  -- Otherwise: a refund for a window that is over. Nothing to give back.

  local reset_after = math.max(0, (window + 1) * period - now)
  return {
    allowed = true,
    remaining = math.max(0, limit - used),
    reset_after = reset_after,
    retry_after = 0,
    fields = { 'w', string.format('%.17g', window), 'u', string.format('%.17g', used) },
    ttl = reset_after,
  }
end
