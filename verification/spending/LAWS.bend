import Base
import ./core.bend as S

# Guarantees: however many jobs are sent and settled, in any order, what is spent plus what
#   may still be spent stays within the cap.
# Why it matters: twenty agents sending at once must not turn a $5 month into a $50 one.
law cap_holds:
  for +cap: Nat
  for requests: List<&2, S.Request>
  {S.fits(S.total(S.run(cap, requests, [])), cap) == True{} : Bool}

# Guarantees: a job whose worst case fits in what is left is always granted.
# Why it matters: a ledger that refuses everything would keep the cap and be useless.
law fitting_job_is_granted:
  for spare: Nat
  for +amount: Nat
  for +rows: List<&2, S.Entry>
  {S.hold(Nat.add(Nat.add(amount, S.total(rows)), spare), amount, rows) == S.Held{amount} <> rows : List<&2, S.Entry>}

# Guarantees: a job that asks for more than what is left, by however little, changes nothing.
# Why it matters: a refused job must not use up budget, nor slip through by one cent.
law oversized_job_changes_nothing:
  for +over: Nat
  for +spare: Nat
  for +rows: List<&2, S.Entry>
  {S.hold(Nat.add(spare, S.total(rows)), Nat.add(1n, Nat.add(over, spare)), rows) == rows : List<&2, S.Entry>}

# Guarantees: once spending seen elsewhere has reached the cap, no further job is granted.
# Why it matters: jobs started by hand on the website use the same account.
law reached_cap_refuses_every_job:
  for +cap: Nat
  for +over: Nat
  for +amount: Nat
  for +rows: List<&2, S.Entry>
  {S.hold(cap, Nat.add(1n, amount), S.Paid{Nat.add(cap, over)} <> rows) == S.Paid{Nat.add(cap, over)} <> rows : List<&2, S.Entry>}

# Guarantees: closing a job charges its hold less what it left unused.
# Why it matters: a job held at $0.37 that stops after a minute gives the rest back.
law settling_returns_the_unused:
  for +used: Nat
  for +unused: Nat
  for +rows: List<&2, S.Entry>
  {S.settle(0n, unused, S.Held{Nat.add(unused, used)} <> rows) == S.Paid{used} <> rows : List<&2, S.Entry>}

# Guarantees: a job that is already paid cannot be settled again for less.
# Why it matters: two agents that both notice a finished job must not refund it twice.
law paid_once:
  for unused: Nat
  for amount: Nat
  for rows: List<&2, S.Entry>
  {S.settle(0n, unused, S.Paid{amount} <> rows) == S.Paid{amount} <> rows : List<&2, S.Entry>}

# Guarantees: settling an older job leaves every newer one as it was.
# Why it matters: one agent's finished job must not release another's running one.
law settling_leaves_newer_jobs_alone:
  for place: Nat
  for unused: Nat
  for newer: S.Entry
  for rows: List<&2, S.Entry>
  {S.settle(1n+place, unused, newer <> rows) == newer <> S.settle(place, unused, rows) : List<&2, S.Entry>}
