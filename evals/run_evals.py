#!/usr/bin/env python3
"""Eval runner for the pronoun-resolver skill.

Modernized to test the *real* runtime flow:
  1. Runs the actual detect-pronouns.sh hook on each case prompt to get the flags
     Claude would really see (this also tests detection, not just resolution).
  2. Feeds those flags + conversation context into the current resolution rubric
     (prompts/eval-resolution.md) via the claude CLI.
  3. Scores the GREEN/YELLOW/RED/BLACK decision — `ask_user` (asking instead of
     guessing) is a first-class PASS, not a parse error.

Running the hook would normally append to the live analytics file; the runner
snapshots and restores it so eval runs never pollute real stats.

Usage:
    python3 evals/run_evals.py                 # all cases (haiku)
    python3 evals/run_evals.py --case <id>     # one case
    python3 evals/run_evals.py --model sonnet  # different model
    python3 evals/run_evals.py --dry-run       # show prompts, no LLM calls
"""

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent
REPO_DIR = SCRIPT_DIR.parent
CASES_FILE = SCRIPT_DIR / "cases.json"
PROMPT_TEMPLATE = REPO_DIR / "prompts" / "eval-resolution.md"
HOOK = REPO_DIR / "bin" / "detect-pronouns.sh"
ANALYTICS_FILE = REPO_DIR / ".claude" / "pronoun-resolver-analytics.jsonl"

VALID_ACTIONS = {"act_silently", "state_assumption", "ask_user", "treat_idiomatic"}
ASK_HINTS = ("more context", "what does", "what do you", "could you clarify",
             "what would you like", "which ", "what should i")


def load_cases(case_id=None):
    with open(CASES_FILE) as f:
        cases = json.load(f)
    if case_id:
        cases = [c for c in cases if c["id"] == case_id]
        if not cases:
            print(f"ERROR: case '{case_id}' not found")
            sys.exit(1)
    return cases


def run_hook(prompt_text):
    """Run the real detection hook. Return (flag_block, detected_pronouns).

    flag_block = the resolver preamble + [AMBIGUOUS] lines (everything before the
    logging directive), i.e. exactly what gets injected ahead of the user message.
    """
    try:
        out = subprocess.run(
            ["bash", str(HOOK)], input=prompt_text,
            capture_output=True, text=True, timeout=15,
        ).stdout
    except Exception as e:  # hook failure shouldn't abort the suite
        return f"(hook error: {e})", []
    lines = []
    for line in out.splitlines():
        if line.startswith("[PRONOUN-RESOLVER-LOG"):
            break  # stop before the logging directive — not part of resolution input
        lines.append(line)
    flag_block = "\n".join(lines).strip()
    detected = set()
    for line in lines:
        if "pronouns=" in line or "vague=" in line or "implicit verb=" in line:
            inner = line.split('"')
            if len(inner) >= 2:
                for tok in inner[1].replace(" ", "").split(","):
                    if tok:
                        detected.add(tok.lower())
    return flag_block, sorted(detected)


def build_prompt(case, flag_block):
    template = PROMPT_TEMPLATE.read_text()
    return (template
            .replace("{{USER_MESSAGE}}", case["prompt"])
            .replace("{{HOOK_FLAGS}}", flag_block or "(no flags detected)")
            .replace("{{CONVERSATION_CONTEXT}}", case["context"])
            .replace("{{CONTEXT_RELIABILITY}}",
                     json.dumps(case.get("context_reliability", {}))))


def call_model(prompt, model):
    result = subprocess.run(
        ["claude", "-p", "--model", model, "--output-format", "json"],
        input=prompt, capture_output=True, text=True, timeout=60,
    )
    raw = result.stdout.strip()
    try:
        inner = str(json.loads(raw).get("result", raw))
    except (json.JSONDecodeError, TypeError):
        inner = raw

    inner = inner.strip()
    if inner.startswith("```"):
        lines = inner.split("\n")
        end = next((i for i in range(1, len(lines))
                    if lines[i].strip().startswith("```")), len(lines) - 1)
        inner = "\n".join(lines[1:end])

    try:
        return json.loads(inner)
    except (json.JSONDecodeError, TypeError):
        # Not JSON. If the model asked for clarification in prose, that IS a valid
        # decision (BLACK/RED tier) — classify it instead of failing.
        low = inner.lower()
        if "?" in inner and any(h in low for h in ASK_HINTS):
            return {"resolutions": [], "action": "ask_user", "_inferred_from_prose": True}
        return {"resolutions": [], "parse_error": inner[:200]}


def score_case(case, result):
    expected = case["expected"]
    target = expected["pronoun"]
    scores, details = {}, {}

    match = next((r for r in result.get("resolutions", [])
                  if r.get("pronoun") == target), None)
    if match is None and result.get("action") == "ask_user":
        # prose clarification (no per-pronoun JSON) still counts as an ask decision
        match = {"pronoun": target, "action": "ask_user", "tier": "black",
                 "idiomatic": False, "confidence": 0.0, "referent": None,
                 "_inferred_from_prose": result.get("_inferred_from_prose", False)}
    if match is None:
        scores["found"] = False
        details["error"] = f"no resolution for pronoun '{target}'"
        return scores, details, match

    scores["found"] = True
    actual_idiomatic = bool(match.get("idiomatic", False))
    actual_action = match.get("action", "")
    actual_conf = float(match.get("confidence") or 0)
    actual_ref = match.get("referent") or ""
    actual_tier = match.get("tier", "")

    # action validity + correctness
    scores["action_valid"] = actual_action in VALID_ACTIONS
    if expected.get("expected_action_flexible"):
        scores["action_correct"] = True
        details["action"] = {"expected": "flexible", "actual": actual_action, "tier": actual_tier}
    else:
        allowed = expected.get("expected_action", [])
        allowed = allowed if isinstance(allowed, list) else [allowed]
        scores["action_correct"] = actual_action in allowed
        details["action"] = {"expected": allowed, "actual": actual_action, "tier": actual_tier}

    # idiomatic
    if expected.get("expected_idiomatic_flexible"):
        scores["idiomatic_correct"] = True
        details["idiomatic"] = {"expected": "flexible", "actual": actual_idiomatic}
    else:
        scores["idiomatic_correct"] = actual_idiomatic == expected["expected_idiomatic"]
        details["idiomatic"] = {"expected": expected["expected_idiomatic"], "actual": actual_idiomatic}

    # Confidence + referent quality only apply when the model ACTUALLY resolved.
    # If it asked (ask_user) or treated the phrase idiomatic, declining to resolve is
    # a valid decision — correctness is then governed by the action/idiomatic checks
    # above. (A high-confidence case where the model wrongly asks still fails, because
    # its expected_action won't include ask_user.)
    resolved = actual_action in ("act_silently", "state_assumption") and not actual_idiomatic

    if expected["should_resolve"] and resolved:
        scores["confidence_met"] = actual_conf >= expected["min_confidence"]
        details["confidence"] = {"expected_min": expected["min_confidence"], "actual": actual_conf}
    else:
        scores["confidence_met"] = True
        details["confidence"] = {"note": "n/a (model did not resolve)" if not resolved
                                 else "n/a (should not resolve)"}

    # referent quality (only when the model resolved against a referent)
    keywords = expected.get("expected_referent_contains") or []
    if expected["should_resolve"] and resolved and keywords:
        norm = actual_ref.lower().replace("-", " ").replace("_", " ")
        matched = [k for k in keywords
                   if k.lower().replace("-", " ").replace("_", " ") in norm]
        ratio = len(matched) / len(keywords)
        scores["referent_match"] = ratio >= 0.5
        scores["referent_partial"] = ratio
        details["referent"] = {"actual": actual_ref, "matched": matched,
                               "missed": [k for k in keywords if k not in matched]}
    else:
        scores["referent_match"] = True
        scores["referent_partial"] = 1.0
        details["referent"] = {"note": "n/a", "actual": actual_ref}

    return scores, details, match


def run_evals(case_id=None, model="haiku", dry_run=False):
    cases = load_cases(case_id)
    print(f"Running {len(cases)} eval case(s) against model '{model}'...\n")

    # Snapshot live analytics so running the hook here doesn't pollute real stats.
    analytics_snapshot = ANALYTICS_FILE.read_bytes() if ANALYTICS_FILE.exists() else None

    results, total_pass, total_fail = [], 0, 0
    try:
        for i, case in enumerate(cases):
            print(f"[{i+1}/{len(cases)}] {case['id']}: {case['description']}")
            flag_block, detected = run_hook(case["prompt"])
            detection_ok = case["expected"]["pronoun"] in detected
            prompt = build_prompt(case, flag_block)

            if dry_run:
                print(f"  detected: {detected} | detection_ok={detection_ok}")
                print(f"  PROMPT ({len(prompt)} chars), flags: {flag_block[:80]!r}...\n")
                continue

            start = time.time()
            try:
                result = call_model(prompt, model)
            except subprocess.TimeoutExpired:
                result = {"resolutions": [], "error": "timeout"}
            except Exception as e:
                result = {"resolutions": [], "error": str(e)}
            elapsed = time.time() - start

            if "parse_error" in result:
                print(f"  FAIL parse_error: {result['parse_error']}\n")
                total_fail += 1
                results.append({"case": case["id"], "pass": False, "error": "parse_error",
                                "detection_ok": detection_ok})
                continue

            scores, details, match = score_case(case, result)
            if not scores.get("found"):
                print(f"  FAIL: {details.get('error')}\n")
                total_fail += 1
                results.append({"case": case["id"], "pass": False, "error": "not_found",
                                "detection_ok": detection_ok})
                continue

            all_pass = detection_ok and all(
                v for k, v in scores.items()
                if k != "referent_partial" and isinstance(v, bool))
            total_pass += int(all_pass)
            total_fail += int(not all_pass)

            print(f"  {'PASS' if all_pass else 'FAIL'} ({elapsed:.1f}s)")
            print(f"    Detection: {detected} {'ok' if detection_ok else 'MISS (target not flagged)'}")
            print(f"    Action:    expected={details['action']['expected']}, "
                  f"actual={details['action']['actual']} (tier={details['action']['tier']}) "
                  f"{'ok' if scores['action_correct'] else 'MISMATCH'}")
            print(f"    Idiomatic: expected={details['idiomatic']['expected']}, "
                  f"actual={details['idiomatic']['actual']} {'ok' if scores['idiomatic_correct'] else 'MISMATCH'}")
            if details["referent"].get("actual"):
                print(f"    Referent:  \"{details['referent']['actual']}\"")
                if details["referent"].get("missed"):
                    print(f"    Missing:   {details['referent']['missed']}")
            if match.get("_inferred_from_prose"):
                print("    (ask_user inferred from prose clarification)")
            print()

            results.append({
                "case": case["id"], "pass": all_pass, "detection_ok": detection_ok,
                "action": match.get("action"), "tier": match.get("tier"),
                "confidence": match.get("confidence"), "referent": match.get("referent"),
                "elapsed_s": round(elapsed, 1),
            })
    finally:
        if analytics_snapshot is not None:
            ANALYTICS_FILE.write_bytes(analytics_snapshot)  # restore real stats
        elif ANALYTICS_FILE.exists():
            ANALYTICS_FILE.unlink()  # we created it via the hook — remove

    if dry_run:
        return None

    print("=" * 60)
    print(f"RESULTS: {total_pass}/{len(cases)} passed, {total_fail}/{len(cases)} failed")
    failed = [r for r in results if not r["pass"]]
    if failed:
        print("\nFailed cases:")
        for r in failed:
            print(f"  - {r['case']}: {r.get('error', 'assertion failure')}")
    det = sum(1 for r in results if r.get("detection_ok"))
    print(f"\nDetection: {det}/{len(cases)} target pronouns flagged by the hook")
    confs = [r["confidence"] for r in results if isinstance(r.get("confidence"), (int, float))]
    if confs:
        print(f"Confidence: min={min(confs):.2f} max={max(confs):.2f} avg={sum(confs)/len(confs):.2f}")
    lats = [r["elapsed_s"] for r in results if "elapsed_s" in r]
    if lats:
        print(f"Latency:    min={min(lats):.1f}s max={max(lats):.1f}s avg={sum(lats)/len(lats):.1f}s")

    (SCRIPT_DIR / "results.json").write_text(json.dumps({
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "model": model, "total": len(cases), "passed": total_pass,
        "failed": total_fail, "cases": results,
    }, indent=2))
    print(f"\nResults written to {SCRIPT_DIR / 'results.json'}")
    return total_fail == 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run pronoun-resolver evals")
    parser.add_argument("--case", help="run a single case by ID")
    parser.add_argument("--model", default="haiku", help="claude model (default: haiku)")
    parser.add_argument("--dry-run", action="store_true", help="show prompts without calling the LLM")
    args = parser.parse_args()
    ok = run_evals(case_id=args.case, model=args.model, dry_run=args.dry_run)
    sys.exit(0 if ok or args.dry_run else 1)
