import argparse
import json
import math
import os
from getpass import getpass
from pathlib import Path
from time import perf_counter, sleep
from uuid import UUID

import httpx

CASES = Path(__file__).with_name("questions.json")


def correct_source(case: dict, citation: dict) -> bool:
    return citation["filename"] == case["source"] and citation["page"] == case.get("page")


def assess(client: httpx.Client, path: str, cases: list[dict], mode: str, generate: bool) -> dict:
    durations = []
    missed = []
    hits = 0
    handoffs = 0
    cases = [case for case in cases if case["source"] is not None or generate]
    for case in cases:
        payload = {"question": case["question"], "mode": mode, "generate": generate, "limit": 5}
        for _ in range(3):
            start = perf_counter()
            response = client.post(path, json=payload)
            if response.status_code != 429:
                break
            if not (delay := response.headers.get("Retry-After", "")).isdigit():
                break
            sleep(min(int(delay), 60))
        response.raise_for_status()
        durations.append((perf_counter() - start) * 1000)
        result = response.json()
        if case["source"] is None:
            correct = bool(result["handoff"])
            handoffs += correct
        else:
            matches = [correct_source(case, citation) for citation in result["citations"]]
            correct = bool(matches) and (all(matches) if generate else any(matches))
            hits += correct
        if not correct:
            missed.append(case["question"])

    covered = sum(case["source"] is not None for case in cases)
    p95 = sorted(durations)[math.ceil(0.95 * len(durations)) - 1]
    return {
        "mode": mode,
        "cited_cases_correct" if generate else "retrieval_hits_at_5": f"{hits}/{covered}",
        "correct_handoffs": f"{handoffs}/{len(cases) - covered}" if generate else None,
        "p95_request_ms": round(p95),
        "misses": missed,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare vector and hybrid search against the sample corpus.")
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--workspace", type=UUID, help="Private workspace ID. Omit to use the public library.")
    parser.add_argument("--generate", action="store_true", help="Also measure generated citations and handoffs.")
    args = parser.parse_args()
    if args.generate and not args.workspace:
        parser.error("Generated answers require a signed-in workspace.")

    cases = json.loads(CASES.read_text(encoding="utf-8"))
    headers = {}
    path = "/demo/questions"
    if args.workspace:
        token = os.getenv("COPILOT_EVAL_TOKEN") or getpass("Supabase access token: ")
        headers["Authorization"] = f"Bearer {token}"
        path = f"/workspaces/{args.workspace}/questions"
    with httpx.Client(base_url=args.url, headers=headers, timeout=90) as client:
        modes = ("hybrid",) if args.generate else ("vector", "hybrid")
        try:
            for mode in modes:
                print(json.dumps(assess(client, path, cases, mode, args.generate), indent=2))
        except httpx.HTTPError as error:
            parser.exit(1, f"Evaluation stopped: {error}\n")


if __name__ == "__main__":
    main()
