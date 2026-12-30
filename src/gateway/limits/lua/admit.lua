-- Check every limit, then reserve from all of them. Nothing is taken unless all pass.
--
-- KEYS  1 request bucket   2 token bucket   3 budget   4 reservations   5.. cooldowns
-- ARGV  1 requests/min     2 tokens/min     3 tokens wanted
--       4 budget           5 worst-case cost   6 reservation ID   7 lease in ms
--
-- Returns {verdict, retry after ms, requests left, tokens left, leases expired, cooling...}

local time = redis.call('TIME')  -- one clock for all replicas
local now = time[1] * 1000 + math.floor(time[2] / 1000)

local function level(key, capacity)
  local bucket = redis.call('HMGET', key, 'level', 'at')
  if not bucket[1] then return capacity end
  local elapsed = math.max(0, now - tonumber(bucket[2]))
  return math.min(capacity, tonumber(bucket[1]) + elapsed * capacity / 60000)
end

local function save(key, value)
  redis.call('HSET', key, 'level', string.format('%.3f', value), 'at', string.format('%.0f', now))
  redis.call('EXPIRE', key, 3600)
end

-- Redis rejects '-0', which free models would otherwise produce.
local function negative(amount)
  return amount == '0' and '0' or '-' .. amount
end

local requests_cap, tokens_cap, wanted = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
local budget, cost = tonumber(ARGV[4]), tonumber(ARGV[5])
local requests, tokens = level(KEYS[1], requests_cap), level(KEYS[2], tokens_cap)

local function reply(verdict, wait, expired)
  local result = {verdict, math.ceil(wait), math.floor(requests), math.floor(tokens), expired}
  for i = 5, #KEYS do result[#result + 1] = redis.call('EXISTS', KEYS[i]) end
  return result
end

local spent = redis.call('HGET', KEYS[3], 'spent')
if not spent then return reply('cold', 0, 0) end  -- the caller must load it from the ledger

-- Give back what crashed replicas were holding.
local expired = redis.call('ZRANGEBYSCORE', KEYS[4], '-inf', now)
for _, member in ipairs(expired) do
  redis.call('HINCRBY', KEYS[3], 'reserved', negative(string.match(member, ':(%d+)$')))
  redis.call('ZREM', KEYS[4], member)
end

-- A repeat, because the first reply was lost. Everything is already reserved.
if redis.call('ZSCORE', KEYS[4], ARGV[6] .. ':' .. ARGV[5]) then return reply('ok', 0, #expired) end

if requests < 1 then
  return reply('requests', (1 - requests) * 60000 / requests_cap, #expired)
end
if tokens < wanted then
  return reply('tokens', (wanted - tokens) * 60000 / tokens_cap, #expired)
end
local reserved = tonumber(redis.call('HGET', KEYS[3], 'reserved') or '0')
if tonumber(spent) + cost > budget then return reply('budget', 0, #expired) end
-- Enough money, but requests in progress hold it. Most will give some back.
if tonumber(spent) + reserved + cost > budget then return reply('reserved', 1000, #expired) end

requests, tokens = requests - 1, tokens - wanted
save(KEYS[1], requests)
save(KEYS[2], tokens)
redis.call('HINCRBY', KEYS[3], 'reserved', ARGV[5])
redis.call('ZADD', KEYS[4], string.format('%.0f', now + tonumber(ARGV[7])), ARGV[6] .. ':' .. ARGV[5])
return reply('ok', 0, #expired)
