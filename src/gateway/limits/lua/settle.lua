-- Replace a reservation with what really happened, and record it. Safe to repeat.
--
-- KEYS  1 settled marker   2 token bucket   3 budget   4 reservations   5 usage stream
-- ARGV  1 reservation ID   2 reserved cost  3 actual cost
--       4 tokens to return (negative to charge more)   5 tokens/min   6 usage event
--
-- Returns the total spent, or -1 if this request was already settled.

-- Redis rejects '-0', which free models would otherwise produce.
local function negative(amount)
  return amount == '0' and '0' or '-' .. amount
end

if not redis.call('SET', KEYS[1], '1', 'NX', 'EX', 86400) then return -1 end

local spent = 0
if redis.call('ZREM', KEYS[4], ARGV[1] .. ':' .. ARGV[2]) == 1 then
  redis.call('HINCRBY', KEYS[3], 'reserved', negative(ARGV[2]))
end
-- If the counter is gone, the ledger will supply it, this event included.
if redis.call('EXISTS', KEYS[3]) == 1 then
  spent = redis.call('HINCRBY', KEYS[3], 'spent', ARGV[3])
end

local level = redis.call('HGET', KEYS[2], 'level')
if level then
  local value = math.min(tonumber(ARGV[5]), tonumber(level) + tonumber(ARGV[4]))
  redis.call('HSET', KEYS[2], 'level', string.format('%.3f', value))
end

redis.call('XADD', KEYS[5], '*', 'event', ARGV[6])
return spent
