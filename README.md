# Pump.fun 6h Paper Trading — Deep-Dip Reversion

![make.fun](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5.svg)
![rank](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/androyesfernandez/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/rank.svg)
![reward](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/androyesfernandez/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/reward.svg)

Competition: https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5

A deterministic paper-trading bot for pump.fun bonding curves. It tracks
each mint's peak price and real reserve, a 300-slot trough/checkpoint
window, 600-slot buy/sell flow, and creator sells. It buys deep dips
(57%+ off peak for the primary 0.30 SOL tier, with smaller tier2 and
filler tiers for shallower dips and round-trip pacing) only after a
bounce off the trough with supportive buy flow, on first crossing of
the signal. Exits are asymmetric: take-profit at 1.60x, stop at 0.95x,
a trailing stop after +7%, a 700-slot max hold, and an immediate exit
if the creator sells. A circuit breaker halves stakes after a 0.45 SOL
equity drawdown.
