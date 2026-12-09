"""Measure how accurate the text-to-SQL pipeline is.

Clear questions (expected_sql filled in):
  run the expected SQL, ask Gemini for SQL, run it, compare the ROWS (not the SQL text).
    strict  : rows must match exactly
    relaxed : like strict, but extra columns are allowed (SELECT * instead of SELECT NAME)

Ambiguous questions (expected_sql empty, e.g. "Who is the best student?"):
  the right behaviour is to ASK a clarifying question instead of guessing.
    baseline mode never asks, so it always "guesses".
    clarify mode may ask. We also count OVER_ASKED: asking about a question that was clear.

API errors (429 rate limit etc.) are NOT counted as wrong answers; they are reported separately.

Usage:
  python seed_eval_db.py                          # once, creates eval.db
  python evaluate.py                              # baseline, with one retry
  python evaluate.py --no-retry                   # baseline without retry
  python evaluate.py --mode clarify               # with the clarification engine
  python evaluate.py --delay 10                   # slower, if you see 429s
"""
import argparse
import csv
import itertools
import re
import time
from collections import defaultdict

import core


def _key(row):
    return [str(x) for x in row]


def normalize(df, ordered):
    """Turn a result into something comparable: rounded floats, optional order-insensitivity."""
    rows = [tuple(round(v, 4) if isinstance(v, float) else v for v in r) for r in df.itertuples(index=False)]
    return rows if ordered else sorted(rows, key=_key)


def matches_with_extra_columns(got, expected, ordered):
    """True if some choice of columns from `got` reproduces `expected` exactly."""
    if not expected or not got or len(got) != len(expected):
        return False
    n_exp, n_got = len(expected[0]), len(got[0])
    if n_got <= n_exp:
        return False
    for cols in itertools.permutations(range(n_got), n_exp):
        projected = [tuple(r[c] for c in cols) for r in got]
        if not ordered:
            projected = sorted(projected, key=_key)
        if projected == expected:
            return True
    return False


def run_read_only(sql):
    plan = core.check_sql(sql)
    if plan["kind"] != "read":
        raise ValueError("expected a read-only SELECT but got a write query")
    return core.run_select(plan["statements"][0])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="eval.db")
    parser.add_argument("--questions", default="test_questions.csv")
    parser.add_argument("--mode", choices=["baseline", "clarify"], default="baseline")
    parser.add_argument("--no-retry", action="store_true")
    parser.add_argument("--delay", type=float, default=6.0, help="seconds between questions (avoids 429)")
    args = parser.parse_args()

    api_key = core.get_api_key()
    if not api_key:
        raise SystemExit("GEMINI_API_KEY not found. Add it to your .env file.")
    core.DB_PATH = args.db  # evaluate on eval.db, never on your real database
    retries = 0 if args.no_retry else 1

    def generate(question):
        if args.mode == "clarify":
            return core.generate_or_clarify(question, api_key, retries=retries)
        return {"action": "sql", "sql": core.generate_sql(question, api_key, retries=retries)}

    with open(args.questions, newline="", encoding="utf-8") as f:
        questions = list(csv.DictReader(f))

    results = []
    stats = defaultdict(lambda: {"n": 0, "strict": 0, "relaxed": 0})
    over_asked = skipped = amb_total = amb_asked = 0

    for q in questions:
        sql_expected = q["expected_sql"].strip()
        is_ambiguous = not sql_expected
        row = {"id": q["id"], "difficulty": q["difficulty"], "question": q["question"],
               "expected_sql": sql_expected, "generated_sql": "", "status": "", "error": ""}

        ordered, expected = False, None
        if not is_ambiguous:
            ordered = "order by" in sql_expected.lower()
            try:
                expected = normalize(core.run_select(sql_expected), ordered)
            except Exception as e:
                row.update(status="BAD_TEST", error=str(e)[:200])
                print(f"[{q['id']:>2}] BAD_TEST (expected_sql fails, fix the CSV): {e}")
                results.append(row)
                skipped += 1
                continue

        try:
            resp = generate(q["question"])
        except Exception as e:  # Gemini/API problem: NOT counted as a wrong answer
            row.update(status="API_ERROR", error=str(e)[:200])
            print(f"[{q['id']:>2}] API_ERROR (not scored): {q['question']}\n       {str(e)[:120]}")
            results.append(row)
            skipped += 1
            time.sleep(args.delay)
            continue

        asked = resp["action"] == "clarify"
        row["generated_sql"] = ("CLARIFY: " + resp["message"]) if asked else resp["sql"]

        if is_ambiguous:
            amb_total += 1
            amb_asked += asked
            row["status"] = "ASKED" if asked else "GUESSED"
            print(f"[{q['id']:>2}] {row['status']:7} (ambiguous) {q['question']}")
            print("       ->", re.sub(r"\s+", " ", row["generated_sql"])[:150])
        elif asked:
            row["status"] = "OVER_ASKED"
            over_asked += 1
            stats[q["difficulty"]]["n"] += 1
            print(f"[{q['id']:>2}] OVER_ASKED ({q['difficulty']}) {q['question']}")
            print("       ->", row["generated_sql"][:150])
        else:
            status = "FAIL"
            try:
                got = normalize(run_read_only(resp["sql"]), ordered)
                if got == expected:
                    status = "PASS"
                elif matches_with_extra_columns(got, expected, ordered):
                    status = "PASS_EXTRA_COLUMNS"
                else:
                    row["error"] = "wrong result"
            except Exception as e:
                row["error"] = str(e)[:200]
            row["status"] = status
            st = stats[q["difficulty"]]
            st["n"] += 1
            st["strict"] += status == "PASS"
            st["relaxed"] += status in ("PASS", "PASS_EXTRA_COLUMNS")
            print(f"[{q['id']:>2}] {status}  ({q['difficulty']}) {q['question']}")
            if status in ("FAIL", "PASS_EXTRA_COLUMNS"):
                print("       generated:", re.sub(r"\s+", " ", resp["sql"])[:150], "|", row["error"])
        results.append(row)
        time.sleep(args.delay)

    n = sum(v["n"] for v in stats.values())
    strict = sum(v["strict"] for v in stats.values())
    relaxed = sum(v["relaxed"] for v in stats.values())
    print(f"\n===== RESULTS: mode={args.mode}", "(no retry) =====" if args.no_retry else "(with 1 retry) =====")
    print("Clear questions:")
    for level in ("easy", "medium", "hard"):
        if level in stats:
            v = stats[level]
            print(f"  {level:7}: strict {v['strict']}/{v['n']} = {100 * v['strict'] / v['n']:.0f}%"
                  f"   relaxed {v['relaxed']}/{v['n']} = {100 * v['relaxed'] / v['n']:.0f}%")
    if n:
        print(f"  OVERALL: strict {strict}/{n} = {100 * strict / n:.0f}%   relaxed {relaxed}/{n} = {100 * relaxed / n:.0f}%")
        print(f"  Over-asked (asked about a clear question): {over_asked}/{n}")
    if amb_total:
        print(f"Ambiguous questions: asked {amb_asked}/{amb_total} = {100 * amb_asked / amb_total:.0f}%  "
              f"(guessed {amb_total - amb_asked})")
    if skipped:
        print(f"\nWARNING: {skipped} question(s) were NOT scored (API_ERROR / BAD_TEST). "
              "The numbers above are incomplete: wait a minute and run again (or use --delay 10).")

    out = f"results_{args.mode}{'_no_retry' if args.no_retry else ''}.csv"
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(results[0].keys()))
        w.writeheader()
        w.writerows(results)
    print(f"Saved per-question results to {out}")


if __name__ == "__main__":
    main()