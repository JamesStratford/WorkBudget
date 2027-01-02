import Base
import ./core.bend as S
import ./LAWS.bend as Laws

# Facts about amounts. Each puts the simpler side first, so a rewrite simplifies the goal.

def fits_itself(x: Nat) -> {True{} == S.fits(x, x) : Bool}:
  match x:
    case 0n:
      {==}
    case 1n++p:
      fits_itself(p)

def fits_with_spare(x: Nat, spare: Nat) -> {True{} == S.fits(x, Nat.add(x, spare)) : Bool}:
  match x:
    case 0n:
      {==}
    case 1n++p:
      fits_with_spare(p, spare)

def add_one_more(x: Nat, y: Nat) -> {1n+Nat.add(x, y) == Nat.add(x, 1n+y) : Nat}:
  match x:
    case 0n:
      {==}
    case 1n++p:
      %add_one_more(p, y) : {2n+Nat.add(p, y) == 1n+_ : Nat}
      {==}

def add_regroups(x: Nat, y: Nat, z: Nat) -> {Nat.add(x, Nat.add(y, z)) == Nat.add(Nat.add(x, y), z) : Nat}:
  match x:
    case 0n:
      {==}
    case 1n++p:
      %add_regroups(p, y, z) : {1n+Nat.add(p, Nat.add(y, z)) == 1n+_ : Nat}
      {==}

def add_swaps(x: Nat, +y: Nat, +z: Nat) -> {Nat.add(y, Nat.add(x, z)) == Nat.add(x, Nat.add(y, z)) : Nat}:
  match x:
    case 0n:
      {==}
    case 1n++p:
      %add_one_more(y, Nat.add(p, z)) : {_ == 1n+Nat.add(p, Nat.add(y, z)) : Nat}
      %add_swaps(p, y, z) : {1n+Nat.add(y, Nat.add(p, z)) == 1n+_ : Nat}
      {==}

def sub_undoes_add(x: Nat, y: Nat) -> {y == Nat.sub(Nat.add(x, y), x) : Nat}:
  match x:
    case 0n:
      match y:
        case 0n:
          {==}
        case 1n++q:
          {==}
    case 1n++p:
      sub_undoes_add(p, y)

def over_by_some(x: Nat, +over: Nat) -> {False{} == S.fits(1n+Nat.add(over, x), x) : Bool}:
  match x:
    case 0n:
      {==}
    case 1n++p:
      %add_one_more(over, p) : {False{} == S.fits(_, p) : Bool}
      over_by_some(p, over)

def over_from_cap(x: Nat, over: Nat) -> {False{} == S.fits(1n+Nat.add(x, over), x) : Bool}:
  match x:
    case 0n:
      {==}
    case 1n++p:
      over_from_cap(p, over)

def pick(b: Bool, x: Bool) -> Bool:
  match b:
    case True{}:
      True{}
    case False{}:
      x

def impossible(+x: Bool, h: {True{} == False{} : Bool}) -> {True{} == x : Bool}:
  Equal.cong(Bool, Bool, b => pick(b, x), True{}, False{}, h)

def fits_through(x: Nat, y: Nat, z: Nat, h: {True{} == S.fits(x, y) : Bool}, k: {True{} == S.fits(y, z) : Bool}) -> {True{} == S.fits(x, z) : Bool}:
  match x:
    case 0n:
      {==}
    case 1n++p:
      match y:
        case 0n:
          impossible(S.fits(1n+p, z), h)
        case 1n++q:
          match z:
            case 0n:
              k
            case 1n++r:
              fits_through(p, q, r, h, k)

def fits_one_more(x: Nat) -> {True{} == S.fits(x, 1n+x) : Bool}:
  match x:
    case 0n:
      {==}
    case 1n++p:
      fits_one_more(p)

def add_keeps_order(c: Nat, x: Nat, y: Nat, h: {True{} == S.fits(x, y) : Bool}) -> {True{} == S.fits(Nat.add(c, x), Nat.add(c, y)) : Bool}:
  match c:
    case 0n:
      h
    case 1n++p:
      add_keeps_order(p, x, y, h)

def paying_less(a: Nat, unused: Nat, +rest: Nat) -> {True{} == S.fits(Nat.add(Nat.sub(a, unused), rest), Nat.add(a, rest)) : Bool}:
  match a:
    case 0n:
      fits_itself(rest)
    case 1n++p:
      match unused:
        case 0n:
          fits_itself(Nat.add(p, rest))
        case 1n++q:
          fits_through(Nat.add(Nat.sub(p, q), rest), Nat.add(p, rest), 1n+Nat.add(p, rest), paying_less(p, q, rest), fits_one_more(Nat.add(p, rest)))

# Each request keeps the total within the cap.

def closing_never_adds(e: S.Entry, unused: Nat, +rest: Nat) -> {True{} == S.fits(Nat.add(S.cost(S.close(e, unused)), rest), Nat.add(S.cost(e), rest)) : Bool}:
  match e:
    case S.Held{a}:
      paying_less(a, unused, rest)
    case S.Paid{a}:
      fits_itself(Nat.add(a, rest))

def settling_never_adds(place: Nat, +unused: Nat, rows: List<&2, S.Entry>) -> {True{} == S.fits(S.total(S.settle(place, unused, rows)), S.total(rows)) : Bool}:
  match place:
    case 0n:
      match rows:
        case []:
          {==}
        case e <> rest:
          closing_never_adds(e, unused, S.total(rest))
    case 1n++p:
      match rows:
        case []:
          {==}
        case e <> +rest:
          add_keeps_order(S.cost(e), S.total(S.settle(p, unused, rest)), S.total(rest), settling_never_adds(p, unused, rest))

def admitting_keeps(ok: Bool, cap: Nat, amount: Nat, rows: List<&2, S.Entry>, h: {True{} == S.fits(S.total(rows), cap) : Bool}, seen: {ok == S.fits(Nat.add(amount, S.total(rows)), cap) : Bool}) -> {True{} == S.fits(S.total(S.admit(ok, amount, rows)), cap) : Bool}:
  match ok:
    case True{}:
      seen
    case False{}:
      h

def step_keeps(+cap: Nat, request: S.Request, +rows: List<&2, S.Entry>, h: {True{} == S.fits(S.total(rows), cap) : Bool}) -> {True{} == S.fits(S.total(S.step(cap, request, rows)), cap) : Bool}:
  match request:
    case S.Hold{+amount}:
      admitting_keeps(S.fits(Nat.add(amount, S.total(rows)), cap), cap, amount, rows, h, {==})
    case S.Settle{+place, +unused}:
      fits_through(S.total(S.settle(place, unused, rows)), S.total(rows), cap, settling_never_adds(place, unused, rows), h)

def run_keeps(+cap: Nat, requests: List<&2, S.Request>, +rows: List<&2, S.Entry>, h: {True{} == S.fits(S.total(rows), cap) : Bool}) -> {True{} == S.fits(S.total(S.run(cap, requests, rows)), cap) : Bool}:
  match requests:
    case []:
      h
    case +request <> rest:
      run_keeps(cap, rest, S.step(cap, request, rows), step_keeps(cap, request, rows, h))

# The laws.

def Laws.cap_holds(cap, requests):
  Equal.sym(Bool, True{}, S.fits(S.total(S.run(cap, requests, [])), cap), run_keeps(cap, requests, [], {==}))

def Laws.fitting_job_is_granted(spare, amount, rows):
  %fits_with_spare(Nat.add(amount, S.total(rows)), spare) : {S.admit(_, amount, rows) == S.Held{amount} <> rows : List<&2, S.Entry>}
  {==}

def Laws.oversized_job_changes_nothing(over, spare, rows):
  %add_regroups(over, spare, S.total(rows)) : {S.admit(S.fits(1n+_, Nat.add(spare, S.total(rows))), 1n+Nat.add(over, spare), rows) == rows : List<&2, S.Entry>}
  %over_by_some(Nat.add(spare, S.total(rows)), over) : {S.admit(_, 1n+Nat.add(over, spare), rows) == rows : List<&2, S.Entry>}
  {==}

def Laws.reached_cap_refuses_every_job(cap, over, amount, rows):
  %add_regroups(cap, over, S.total(rows)) : {S.admit(S.fits(1n+Nat.add(amount, _), cap), 1n+amount, S.Paid{Nat.add(cap, over)} <> rows) == S.Paid{Nat.add(cap, over)} <> rows : List<&2, S.Entry>}
  %add_swaps(amount, cap, Nat.add(over, S.total(rows))) : {S.admit(S.fits(1n+_, cap), 1n+amount, S.Paid{Nat.add(cap, over)} <> rows) == S.Paid{Nat.add(cap, over)} <> rows : List<&2, S.Entry>}
  %over_from_cap(cap, Nat.add(amount, Nat.add(over, S.total(rows)))) : {S.admit(_, 1n+amount, S.Paid{Nat.add(cap, over)} <> rows) == S.Paid{Nat.add(cap, over)} <> rows : List<&2, S.Entry>}
  {==}

def Laws.settling_returns_the_unused(used, unused, rows):
  %sub_undoes_add(unused, used) : {S.Paid{_} <> rows == S.Paid{used} <> rows : List<&2, S.Entry>}
  {==}

def Laws.paid_once(unused, amount, rows):
  {==}

def Laws.settling_leaves_newer_jobs_alone(place, unused, newer, rows):
  {==}
