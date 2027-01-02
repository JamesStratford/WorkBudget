import Base
import ./core.bend as S

# Every sequence of four requests against a cap of 3, with the ledger it leaves, newest first.

def requests() -> List<&2, S.Request>:
  [S.Hold{1n}, S.Hold{2n}, S.Hold{4n}, S.Settle{0n, 0n}, S.Settle{0n, 1n}, S.Settle{0n, 9n}, S.Settle{1n, 1n}]

def request_text(r: S.Request) -> String:
  match r:
    case S.Hold{a}:
      "hold " ++ Nat.show(a)
    case S.Settle{p, u}:
      "settle " ++ Nat.show(p) ++ " " ++ Nat.show(u)

def entry_text(e: S.Entry) -> String:
  match e:
    case S.Held{a}:
      " held " ++ Nat.show(a)
    case S.Paid{a}:
      " paid " ++ Nat.show(a)

def ledger_text(rows: List<&2, S.Entry>) -> String:
  match rows:
    case []:
      "\n"
    case e <> rest:
      entry_text(e) ++ ledger_text(rest)

def branches(depth: Nat, +said: String, +rows: List<&2, S.Entry>, choices: List<&2, S.Request>) -> String:
  match depth:
    case 0n:
      said ++ "=>" ++ ledger_text(rows)
    case 1n++p:
      match choices:
        case []:
          ""
        case +r <> rest:
          branches(p, said ++ request_text(r) ++ ", ", S.step(3n, r, rows), requests()) ++ branches(1n+p, said, rows, rest)

def main() -> IO(Unit):
  do IO<Unit>:
    IO.print(branches(4n, "", [], requests()))
