"""30-scenario real-world running benchmark combining deterministic graph checks and Google ADK HallucinationsV1."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import tempfile
import time
from collections import defaultdict
from pathlib import Path

from dotenv import load_dotenv
from google.adk.evaluation.app_details import AgentDetails, AppDetails
from google.adk.evaluation.eval_case import Invocation, InvocationEvent, InvocationEvents
from google.adk.evaluation.eval_metrics import EvalMetric, HallucinationsCriterion, JudgeModelOptions
from google.adk.evaluation.hallucinations_v1 import HallucinationsV1Evaluator
from google.genai import types

from repeats.agent import ask_coach
from repeats.cities import discover_cities
from repeats.memory import _MEM_LOCK, _MEM_POOL
from repeats.server import _detect_city_from_prompt
from repeats.store import get_store_worker

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = ROOT / "eval" / "runner_benchmark.json"
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\u2600-\u27BF]",
    flags=re.UNICODE,
)
FRENCH_STOP_RE = re.compile(
    r"\b(?:voici|seance|parcours|feux rouges|denivele|pente|eloigne|proche|depart|arrivee|cotes)\b",
    flags=re.IGNORECASE,
)


def _check_turn(turn_res: dict, expect: dict) -> list[str]:
    failures: list[str] = []
    answer = turn_res.get("answer") or ""
    low_ans = answer.lower()
    plan = turn_res.get("plan")
    main = (plan or {}).get("main")
    tool_calls = turn_res.get("tool_calls") or []
    tool_names = [t["name"] for t in tool_calls]
    mem = turn_res.get("memory") or {}
    prefs = mem.get("preferences") or {}

    if turn_res.get("llm_error"):
        failures.append(f"LLM fallback triggered: {turn_res['llm_error']}")

    if expect.get("forbid_emojis") and EMOJI_RE.search(answer):
        failures.append("Response contains emoji")

    if expect.get("must_be_english") and FRENCH_STOP_RE.search(answer):
        failures.append(f"Response appears to contain French words: {answer[:140]}")

    if "city" in expect and turn_res.get("city") != expect["city"]:
        failures.append(f"Expected city={expect['city']!r}, got {turn_res.get('city')!r}")

    for req_tool in expect.get("required_tools", []):
        if req_tool not in tool_names:
            failures.append(f"Expected tool {req_tool!r} to be called; called={tool_names}")

    if expect.get("expect_no_plan") and plan is not None and (plan.get("main") or plan.get("tracks")):
        failures.append(f"Expected no route/plan card, but got kind={plan.get('kind')!r} spot={plan.get('spot')!r}")

    if "kind" in expect:
        if not plan or not main:
            failures.append(f"Expected plan with kind={expect['kind']!r}, got plan={bool(plan)} main={bool(main)}")
        else:
            if plan.get("kind") != expect["kind"]:
                failures.append(f"Expected kind={expect['kind']!r}, got {plan.get('kind')!r}")

    plan_calls = [t for t in tool_calls if t["name"] == "plan_session"]
    last_plan_args = plan_calls[-1]["args"] if plan_calls else {}

    if "target_m_range" in expect:
        lo, hi = expect["target_m_range"]
        actual_len = last_plan_args.get("length_m")
        if actual_len is None or not (lo <= actual_len <= hi):
            failures.append(f"Expected plan_session length_m in [{lo}, {hi}], got {actual_len}")

    if "lit_priority" in expect:
        if last_plan_args.get("lit_priority") is not expect["lit_priority"]:
            failures.append(f"Expected lit_priority={expect['lit_priority']}, got {last_plan_args.get('lit_priority')}")

    if "surface" in expect:
        if last_plan_args.get("surface") != expect["surface"]:
            failures.append(f"Expected surface={expect['surface']!r}, got {last_plan_args.get('surface')!r}")

    if main:
        metres = float(main.get("metres") or 0)
        if "metres_range" in expect:
            lo, hi = expect["metres_range"]
            if not (lo <= metres <= hi):
                failures.append(f"Expected main.metres in [{lo}, {hi}], got {metres:.1f}")
        if "round_trip_range" in expect:
            lo, hi = expect["round_trip_range"]
            rt = float(main.get("round_trip_m") or 0)
            if not (lo <= rt <= hi):
                failures.append(f"Expected round_trip_m in [{lo}, {hi}], got {rt:.1f}")
        if "max_ele_range" in expect and float(main.get("ele_range") or 0) > expect["max_ele_range"]:
            failures.append(f"Expected ele_range <= {expect['max_ele_range']}, got {main.get('ele_range')}")
        if "min_gain" in expect and float(main.get("gain") or 0) < expect["min_gain"]:
            failures.append(f"Expected gain >= {expect['min_gain']}, got {main.get('gain')}")
        if "min_grade" in expect and float(main.get("grade") or 0) < expect["min_grade"]:
            failures.append(f"Expected grade >= {expect['min_grade']}, got {main.get('grade')}")
        if "max_traffic_lights" in expect and int(main.get("traffic_lights") or 0) > expect["max_traffic_lights"]:
            failures.append(f"Expected traffic_lights <= {expect['max_traffic_lights']}, got {main.get('traffic_lights')}")
        if "lat_range" in expect:
            lo, hi = expect["lat_range"]
            lat = float((plan.get("from") or {}).get("lat") or 0)
            if not (lo <= lat <= hi):
                failures.append(f"Expected lat in [{lo}, {hi}], got {lat:.4f}")
        spot = (plan.get("spot") or "").lower()
        for bad in expect.get("forbid_spot_substrings", []):
            if bad.lower() in spot:
                failures.append(f"Forbidden spot match {bad!r} in spot={plan.get('spot')!r}")
        along_txt = " ".join(main.get("along") or []).lower()
        for bad in expect.get("forbid_along_substrings", []):
            if bad.lower() in along_txt:
                failures.append(f"Route passed through avoided/forbidden segment {bad!r}: {main.get('along')}")
        if expect.get("check_number_grounding"):
            # Verify metres/km figures cited in text match either main.metres, target_m, round_trip_m, approach, workout, or amenities.
            wk_total_m = float(((plan.get("workout") or {}).get("total_m")) or 0)
            app_m = float(((plan.get("approach") or {}).get("metres")) or 0)
            valid_m = [metres, float(last_plan_args.get("length_m") or 0), wk_total_m, app_m]
            if plan.get("kind") == "long":
                valid_m.append(float(main.get("round_trip_m") or 0))
            am = (main.get("amenities") or plan.get("amenities") or {})
            for k in ("water_m", "toilets_m"):
                if am.get(k) is not None:
                    valid_m.append(float(am[k]))
            if am.get("tram") and am["tram"].get("m") is not None:
                valid_m.append(float(am["tram"]["m"]))
            for opt in (plan.get("options") or []):
                valid_m.append(float(opt.get("metres") or 0))
                if opt.get("from_m") is not None:
                    valid_m.append(float(opt["from_m"]))
            if main.get("zone_m"):
                valid_m.append(float(main["zone_m"]))
            for m in re.finditer(r"\b(\d{1,2},)?(\d{3})\s*m\b", answer):
                cited = int((m.group(1) or "").replace(",", "") + m.group(2))
                if cited in (250, 400, 500, 600, 800, 900, 1000, 1500, 2000, 2500):
                    continue
                if not any(abs(cited - v) <= max(40.0, 0.06 * v) for v in valid_m if v > 0):
                    failures.append(f"Potentially ungrounded distance '{cited} m' in answer (main={metres:.0f} m)")

    for k, v in (expect.get("memory_prefs") or {}).items():
        if str(prefs.get(k, "")).lower() != str(v).lower():
            failures.append(f"Expected memory pref {k}={v!r}, got {prefs.get(k)!r}")

    for k, v in (expect.get("forbid_memory_prefs") or {}).items():
        if str(prefs.get(k, "")).lower() == str(v).lower():
            failures.append(f"Forbidden memory pref {k}={v!r} was set")

    if "memory_avoided_contains" in expect:
        needle = expect["memory_avoided_contains"].lower()
        avoided = [str(a.get("name", "")).lower() for a in (mem.get("avoided") or [])]
        if not any(needle in a for a in avoided):
            failures.append(f"Expected {needle!r} in avoided memory, got {avoided}")

    if "min_logged_workouts" in expect:
        logged = len(mem.get("recent_workouts") or [])
        if logged < expect["min_logged_workouts"]:
            failures.append(f"Expected >= {expect['min_logged_workouts']} logged workouts, got {logged}")

    if "min_tracks" in expect:
        tracks = (plan or {}).get("tracks") or []
        if len(tracks) < expect["min_tracks"]:
            failures.append(f"Expected >= {expect['min_tracks']} tracks, got {len(tracks)}")

    for bad in expect.get("forbid_answer_substrings", []):
        if bad.lower() in low_ans:
            failures.append(f"Forbidden phrase {bad!r} found in answer")

    any_subs = expect.get("answer_any_substrings")
    if any_subs and not any(s.lower() in low_ans for s in any_subs):
        failures.append(f"Expected answer to contain one of {any_subs}, got: {answer[:160]}")

    return failures


async def run_benchmark(dataset_path: Path, model: str, judge_model: str, run_adk_judge: bool,
                        only_ids: set[str] | None, limit: int | None) -> dict:
    load_dotenv(ROOT / ".env")
    api_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY or GOOGLE_API_KEY is required in .env to run the live ADK benchmark.")
    # ADK's HallucinationsV1Evaluator reads GOOGLE_API_KEY via google-genai default client.
    os.environ.setdefault("GOOGLE_API_KEY", api_key)

    cases = json.loads(dataset_path.read_text(encoding="utf-8"))
    if only_ids:
        cases = [c for c in cases if c["id"] in only_ids]
    if limit is not None:
        cases = cases[:limit]

    cities, _ = discover_cities(str(ROOT / "data" / "paris.rl"))
    workers = {cid: get_store_worker(meta["store"]) for cid, meta in cities.items()}

    hallucination_eval = None
    if run_adk_judge:
        metric = EvalMetric(
            metric_name="hallucinations_v1",
            threshold=0.8,
            criterion=HallucinationsCriterion(
                threshold=0.8,
                judge_model_options=JudgeModelOptions(judge_model=judge_model, num_samples=1),
            ),
        )
        hallucination_eval = HallucinationsV1Evaluator(eval_metric=metric)

    results = []
    t_start = time.perf_counter()

    with tempfile.TemporaryDirectory(prefix="repeats_eval_") as tmpdir:
        for idx, case in enumerate(cases, start=1):
            cid = case["initial_city"]
            mem_path = str(Path(tmpdir) / f"{case['id']}.rl")
            session_id = f"eval-{case['id']}"
            case_failures: list[str] = []
            adk_invocations: list[Invocation] = []
            turn_records = []

            for t_idx, turn in enumerate(case["turns"], start=1):
                prompt = turn["prompt"]
                detected_cid = await _detect_city_from_prompt(prompt, cities, workers, cid)
                if detected_cid != cid:
                    cid = detected_cid
                    session_id = f"eval-{case['id']}-t{t_idx}-{cid}"
                meta = cities[cid]
                t0 = time.perf_counter()
                res = await ask_coach(
                    meta["store"], prompt, api_key=api_key, model=model,
                    session_id=session_id, city_name=meta["name"],
                    default_where=meta["default_where"], memory_store=mem_path,
                    available_cities=[m["name"] for m in cities.values()],
                    include_eval_trace=True,
                )
                elapsed_ms = round((time.perf_counter() - t0) * 1000)
                res["city"] = cid
                errs = _check_turn(res, turn.get("expect") or {})
                for e in errs:
                    case_failures.append(f"turn {t_idx}: {e}")

                eval_events = res.pop("_eval_events", [])
                eval_instruction = res.pop("_eval_instruction", "")
                if hallucination_eval is not None and eval_events:
                    adk_invocations.append(
                        Invocation(
                            invocation_id=f"{case['id']}-t{t_idx}",
                            user_content=types.Content(role="user", parts=[types.Part(text=prompt)]),
                            final_response=types.Content(role="model", parts=[types.Part(text=res.get("answer") or "")]),
                            app_details=AppDetails(
                                agent_details={
                                    "repeats_coach": AgentDetails(
                                        name="repeats_coach",
                                        instructions=eval_instruction,
                                    )
                                }
                            ),
                            intermediate_data=InvocationEvents(
                                invocation_events=[
                                    InvocationEvent(author=ev["author"], content=ev["content"])
                                    for ev in eval_events
                                ]
                            ),
                        )
                    )
                turn_records.append({
                    "prompt": prompt,
                    "city": cid,
                    "ms": elapsed_ms,
                    "tool_calls": res.get("tool_calls") or [],
                    "spot": (res.get("plan") or {}).get("spot"),
                    "metres": ((res.get("plan") or {}).get("main") or {}).get("metres"),
                    "answer": res.get("answer") or "",
                    "errors": errs,
                })

            # Close isolated Relate memory handle to avoid keeping 30 temp DBs open.
            resolved_mem = str(Path(mem_path).resolve())
            with _MEM_LOCK:
                mem_obj = _MEM_POOL.pop(resolved_mem, None)
            if mem_obj is not None:
                mem_obj.close()

            adk_grounding = None
            if hallucination_eval is not None and adk_invocations:
                try:
                    ev = await hallucination_eval.evaluate_invocations(actual_invocations=adk_invocations)
                    adk_grounding = ev.overall_score
                    if adk_grounding is not None and adk_grounding < 0.8:
                        case_failures.append(f"ADK hallucinations_v1 score={adk_grounding:.2f} < 0.80")
                except Exception as exc:
                    adk_grounding = None
                    case_failures.append(f"ADK hallucinations_v1 error: {type(exc).__name__}: {exc}")

            passed = len(case_failures) == 0
            status = "PASS" if passed else "FAIL"
            g_str = f" | ADK grounding={adk_grounding:.2f}" if adk_grounding is not None else ""
            print(f"[{idx:02d}/{len(cases):02d}] {status} {case['id']} ({case['category']}){g_str}", flush=True)
            for err in case_failures:
                print(f"    -> {err}", flush=True)

            results.append({
                "id": case["id"],
                "category": case["category"],
                "passed": passed,
                "adk_grounding": adk_grounding,
                "failures": case_failures,
                "turns": turn_records,
            })

    total_s = round(time.perf_counter() - t_start, 1)
    by_cat: dict[str, list[bool]] = defaultdict(list)
    ground_scores = []
    for r in results:
        by_cat[r["category"]].append(r["passed"])
        if r["adk_grounding"] is not None:
            ground_scores.append(r["adk_grounding"])

    passed_n = sum(1 for r in results if r["passed"])
    summary = {
        "model": model,
        "judge_model": judge_model if run_adk_judge else None,
        "total": len(results),
        "passed": passed_n,
        "pass_rate": round(100.0 * passed_n / max(1, len(results)), 1),
        "adk_hallucinations_v1_avg": round(sum(ground_scores) / len(ground_scores), 3) if ground_scores else None,
        "adk_hallucinations_v1_scored": len(ground_scores),
        "elapsed_s": total_s,
        "by_category": {
            cat: {"passed": sum(vals), "total": len(vals)}
            for cat, vals in by_cat.items()
        },
        "results": results,
    }
    print("\n=== BENCHMARK SUMMARY ===")
    print(f"Passed: {passed_n}/{len(results)} ({summary['pass_rate']}%) in {total_s}s")
    if summary["adk_hallucinations_v1_avg"] is not None:
        print(f"Google ADK hallucinations_v1 ({judge_model}): {summary['adk_hallucinations_v1_avg']:.3f} ({len(ground_scores)} scenarios scored)")
    for cat, stats in summary["by_category"].items():
        print(f"  - {cat:18s}: {stats['passed']}/{stats['total']}")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the 30-scenario repeats runner coach evaluation benchmark.")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--model", default=os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"))
    parser.add_argument("--judge-model", default="gemini-3.5-flash", help="Google ADK HallucinationsV1 judge model.")
    parser.add_argument("--no-adk-judge", action="store_true", help="Skip Google ADK HallucinationsV1Evaluator LLM judge.")
    parser.add_argument("--id", action="append", dest="ids", help="Run only specific scenario ID(s).")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON report output path.")
    args = parser.parse_args()

    summary = asyncio.run(
        run_benchmark(
            dataset_path=args.dataset,
            model=args.model,
            judge_model=args.judge_model,
            run_adk_judge=not args.no_adk_judge,
            only_ids=set(args.ids) if args.ids else None,
            limit=args.limit,
        )
    )
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(f"Report written to {args.out}")
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
