import Base

# One line of the ledger: the most a job may cost, or what it did cost.
type Entry is Data:
  Held{amount: Nat}
  Paid{amount: Nat}

# Hold asks to send a job. Settle closes the entry at a place, newest first, and
# says how much of its hold the job left unused.
type Request is Data:
  Hold{amount: Nat}
  Settle{place: Nat, unused: Nat}

def fits(a: Nat, b: Nat) -> Bool:
  match a:
    case 0n:
      True{}
    case 1n++p:
      match b:
        case 0n:
          False{}
        case 1n++q:
          fits(p, q)

def cost(e: Entry) -> Nat:
  match e:
    case Held{a}:
      a
    case Paid{a}:
      a

def total(rows: List<&2, Entry>) -> Nat:
  match rows:
    case []:
      0n
    case e <> rest:
      Nat.add(cost(e), total(rest))

def admit(ok: Bool, amount: Nat, rows: List<&2, Entry>) -> List<&2, Entry>:
  match ok:
    case True{}:
      Held{amount} <> rows
    case False{}:
      rows

def hold(cap: Nat, +amount: Nat, +rows: List<&2, Entry>) -> List<&2, Entry>:
  admit(fits(Nat.add(amount, total(rows)), cap), amount, rows)

def close(e: Entry, unused: Nat) -> Entry:
  match e:
    case Held{a}:
      Paid{Nat.sub(a, unused)}
    case Paid{a}:
      Paid{a}

def settle(place: Nat, unused: Nat, rows: List<&2, Entry>) -> List<&2, Entry>:
  match place:
    case 0n:
      match rows:
        case []:
          []
        case e <> rest:
          close(e, unused) <> rest
    case 1n++p:
      match rows:
        case []:
          []
        case e <> rest:
          e <> settle(p, unused, rest)

def step(cap: Nat, request: Request, rows: List<&2, Entry>) -> List<&2, Entry>:
  match request:
    case Hold{amount}:
      hold(cap, amount, rows)
    case Settle{place, unused}:
      settle(place, unused, rows)

def run(+cap: Nat, requests: List<&2, Request>, rows: List<&2, Entry>) -> List<&2, Entry>:
  match requests:
    case []:
      rows
    case request <> rest:
      run(cap, rest, step(cap, request, rows))
