"""Put rubric judge results into the cached Braintrust rows, where build_data.py reads them.

WHY THIS EXISTS

build_data.py attaches a rubric score to an answer by looking for a span named after the
rubric, of type "score", carrying the SAME root_span_id as that answer's `qa` root. The
original scores arrived that way because braintrust_judge_scorers.py is pushed into
Braintrust and attached by a trace-scoped automation rule, so Braintrust wrote the score
spans into the existing trace.

judge_cost_effective.py runs locally and opens its own `judge_eval` root span. That is a
separate trace, so build_data.py cannot see it no matter how the portal is rebuilt. This
script bridges the two: it reads the judge's results file and writes equivalent score
spans into scripts/.cache/global_logs.json, keyed to the right qa root.

It also rescues scores that exist ONLY in already-built answer files. Braintrust logs
expire after ~14 days, so for older batches the cache is the only surviving record - and
build_data.py deletes public/data/answers/ before rebuilding. Scores that were grafted
into those files by hand are destroyed by the next rebuild. Folding them into the cache
as score spans makes them survive rebuilds like any other span.

    python scripts/ingest_rubric_scores.py --dry-run
    python scripts/ingest_rubric_scores.py
    python scripts/build_data.py --cached

Nothing is overwritten in place: the cache is backed up first, and a span that is already
present (same root, same rubric, same created) is not added twice, so re-running is safe.

TURN NUMBER REMAPPING

The judge numbers turns in the conversation IT was shown: prior turns 1..H, then the
question, then the answer. The portal numbers a longer timeline: 1 is the system prompt,
then the H history messages, the question, each tool call, the draft, the faithfulness
check, any revision, and the delivered answer. Citing the judge's numbers unremapped would
highlight the wrong turn in the UI. The mapping is exact at both ends:

    judge turn t <= H    ->  portal turn t + 1      (same history message)
    judge turn H + 1     ->  portal question turn
    judge turn H + 2     ->  portal final turn      (the answer)

If the judge's H does not match the portal's history length for that answer, the two are
not describing the same conversation, so the flagged turns are dropped for that answer
rather than pointed somewhere misleading.
"""
import argparse
import json
import os
import re
import sys
import uuid
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CACHE = os.path.join(HERE, ".cache", "global_logs.json")
ANSWERS_DIR = os.path.join(ROOT, "public", "data", "answers")

sys.path.insert(0, HERE)
import build_data  # noqa: E402  (needs HERE on the path first)

JUDGE_SLUG_TO_RUBRIC = {
    "clear-reasoning": "Clear reasoning process",
    "grounded-user-data": "Grounded in user data",
    "grounded-research": "Grounded in real research",
    "missing-info": "Asks for missing information when needed",
    "intent-need": "Identify and reconcile user intent/need",
}
RUBRIC_BY_KEY = {r["key"]: r for r in build_data.RUBRICS}


def load_cache():
    with open(CACHE, encoding="utf-8") as f:
        return json.load(f)


def qa_roots(rows):
    return [r for r in rows
            if build_data.name(r) == "qa" and r["span_id"] == r["root_span_id"]]


def existing_score_keys(rows):
    """(root_span_id, rubric name, created) already present, so a re-run adds nothing."""
    keys = set()
    for r in rows:
        if build_data.stype(r) == "score" and build_data.name(r) in build_data.RUBRIC_BY_NAME:
            keys.add((r["root_span_id"], build_data.name(r), r.get("created")))
    return keys


def make_span(root, rubric_name, created, score, metadata):
    """A score span shaped the way build_data.build_answer reads one."""
    return {
        "id": f"local-{uuid.uuid4().hex}",
        "span_id": uuid.uuid4().hex,
        "root_span_id": root["root_span_id"],
        "span_parents": [root["root_span_id"]],
        "created": created,
        "project_id": root.get("project_id"),
        "span_attributes": {"name": rubric_name, "type": "score"},
        "output": {"score": score, "metadata": metadata},
    }


def pick_sample(result):
    """The sample whose level best represents the ensemble, for its written rationale.

    The reported score is the mean over k draws, which usually falls between levels and
    has no rationale of its own. Showing the modal draw's reasoning is honest about what
    the ensemble mostly concluded; the spread is reported alongside so a split vote is
    visible rather than hidden behind the average.
    """
    samples = [s for s in result.get("samples") or [] if isinstance(s, dict) and "level" in s]
    if not samples:
        return {}
    mode = result.get("level_mode")
    for s in samples:
        if s.get("level") == mode:
            return s
    return samples[0]


def turn_mapper(judge_prior_turns, detail):
    """Build judge-turn -> portal-turn, or None if the two disagree about the conversation."""
    history_len = len(detail.get("history") or [])
    if history_len != judge_prior_turns:
        return None, "history length differs (portal %d vs judge %d)" % (history_len, judge_prior_turns)
    timeline = detail.get("timeline") or []
    question_turn = next((t["turn"] for t in timeline if t["kind"] == "question"), None)
    final_turn = next((t["turn"] for t in reversed(timeline) if t["kind"] == "final"), None)
    if question_turn is None or final_turn is None:
        return None, "portal timeline has no question/final turn"

    def mapper(t):
        if 1 <= t <= judge_prior_turns:
            return t + 1
        if t == judge_prior_turns + 1:
            return question_turn
        if t == judge_prior_turns + 2:
            return final_turn
        return None

    return mapper, None


def remap_turns(flagged, mapper):
    """Judge turn numbers -> portal timeline turn numbers. See the module docstring."""
    out = [mapper(t) for t in flagged or [] if isinstance(t, int)]
    return sorted({t for t in out if t is not None})


# "turn 27", "turns 27 and 29", "turns 12, 14 and 16", "turns 27-29".
_TURN_PHRASE = re.compile(r"\bturns?\b\s*(\d+(?:\s*(?:,|and|&|-|–|to)\s*\d+)*)", re.I)
_NUMBER = re.compile(r"\d+")


def remap_rationale(text, mapper):
    """Rewrite turn numbers inside the judge's prose to the portal's numbering.

    The judge writes "turn 27" meaning the 27th turn of the conversation IT was shown.
    The highlighted turns are remapped, so leaving the prose alone would have the
    sentence and the highlight point at two different turns. Only numbers that follow
    the word "turn"/"turns" are touched, and a number the mapper cannot place is left
    exactly as written rather than guessed at.
    """
    if not text:
        return text, 0

    changed = [0]

    def fix_phrase(m):
        def fix_number(nm):
            mapped = mapper(int(nm.group(0)))
            if mapped is None:
                return nm.group(0)
            changed[0] += 1
            return str(mapped)
        return m.group(0)[: m.start(1) - m.start(0)] + _NUMBER.sub(fix_number, m.group(1))

    return _TURN_PHRASE.sub(fix_phrase, text), changed[0]


def spans_from_judge_run(path, rows, dry_run):
    """Score spans for one judge_cost_effective.py results file."""
    with open(path, encoding="utf-8") as f:
        run = json.load(f)
    cfg = run.get("config") or {}
    judge_model, k = cfg.get("model"), cfg.get("k")

    traces = defaultdict(list)
    for e in rows:
        traces[e["root_span_id"]].append(e)

    by_key = {}
    for root in qa_roots(rows):
        meta = root.get("metadata") or {}
        inp = root.get("input") or {}
        by_key[(meta.get("config_version"), inp.get("profile"), inp.get("question"))] = root

    new_spans, stats, unmatched, dropped_turns = [], Counter(), [], []
    for pair in run.get("pairs", []):
        key = (pair.get("batch") or cfg.get("batch"), pair["profile"], pair["question"])
        root = by_key.get(key)
        if root is None:
            unmatched.append(f"{pair['profile']} | {pair['question'][:60]}")
            continue
        detail, _summary = build_data.build_answer(root, traces[root["root_span_id"]], {})
        judge_prior = pair.get("prior_turns")
        if judge_prior is None:
            judge_prior = max((pair.get("turns") or 2) - 2, 0)

        for slug, result in (pair.get("scores") or {}).items():
            rubric_name = JUDGE_SLUG_TO_RUBRIC.get(slug)
            if not rubric_name:
                stats["unknown judge slug"] += 1
                continue
            sample = pick_sample(result)
            level = result.get("level_mode") or sample.get("level")
            score = result.get("score")
            if score is None or level is None:
                stats["no score (judge errored)"] += 1
                continue
            mapper, why = turn_mapper(judge_prior, detail)
            if mapper is None:
                flagged, rationale = [], sample.get("rationale") or ""
                if sample.get("flagged_turns"):
                    dropped_turns.append(f"{detail['id']} {slug}: {why}")
            else:
                flagged = remap_turns(sample.get("flagged_turns"), mapper)
                rationale, n_rewritten = remap_rationale(sample.get("rationale") or "", mapper)
                stats["turn refs rewritten in rationale"] += n_rewritten

            spread = result.get("level_spread")
            # The judge is named in the rationale itself, not only in metadata, because
            # this batch was scored by a different instrument than the earlier one and
            # the portal shows both in the same columns.
            provenance = (f"[{judge_model}, ensemble of k={k}: reported score is the mean "
                          f"of {result.get('n_scored', k)} draws; levels drawn "
                          f"{spread}, sd {result.get('score_std')}]")
            metadata = {
                "level": level,
                "rationale": f"{provenance}\n\n{rationale}".strip(),
                "flagged_turns": flagged,
                "judge_model": judge_model,
                "judge_k": k,
                "judge_script": "judge_cost_effective.py",
                "ensemble_score_mean": score,
                "ensemble_level_spread": spread,
                "ensemble_score_std": result.get("score_std"),
                "parse_failures": result.get("parse_failures"),
                "criterion_category": result.get("criterion_category"),
            }
            for dk in build_data.DETAIL_KEYS:
                if sample.get(dk):
                    metadata[dk] = sample[dk]
            if result.get("judge_search_queries"):
                metadata["judge_search_queries"] = result["judge_search_queries"]
            if result.get("judge_tool_calls"):
                metadata["judge_tool_calls"] = result["judge_tool_calls"]

            created = cfg.get("started") or root["created"]
            new_spans.append(make_span(root, rubric_name, created, score, metadata))
            stats["score spans"] += 1

    return new_spans, stats, unmatched, dropped_turns


def spans_from_built_answers(rows, batches):
    """Rescue rubric runs that survive only inside already-built answer files."""
    if not os.path.isdir(ANSWERS_DIR):
        return [], Counter()
    by_root = {r["root_span_id"]: r for r in qa_roots(rows)}
    new_spans, stats = [], Counter()
    for fn in sorted(os.listdir(ANSWERS_DIR)):
        if not fn.endswith(".json"):
            continue
        with open(os.path.join(ANSWERS_DIR, fn), encoding="utf-8") as f:
            detail = json.load(f)
        if batches and detail.get("batch") not in batches:
            continue
        root = by_root.get(detail.get("braintrust_root_span_id"))
        if root is None:
            stats["answer file with no cached root"] += 1
            continue
        for key, runs in (detail.get("rubrics") or {}).items():
            rubric = RUBRIC_BY_KEY.get(key)
            if not rubric:
                continue
            for run in runs:
                if run.get("ok"):
                    md = {"level": run.get("level"), "rationale": run.get("rationale") or "",
                          "flagged_turns": run.get("flagged_turns") or []}
                    md.update(run.get("details") or {})
                    # A built run keeps only the computed boolean, not the
                    # judge_tool_calls / tool_span_fetch_failed it was derived from.
                    # Set the flag build_data reads so it recomputes the same value
                    # instead of silently downgrading a failed-tools run to clean.
                    if run.get("judge_tools_failed"):
                        md["tool_span_fetch_failed"] = True
                    span = make_span(root, rubric["name"], run["created"], run.get("score"), md)
                    stats["rescued ok runs"] += 1
                else:
                    # build_data reads a failure from output.metadata.error, and
                    # classify_error() re-derives the same label from it.
                    span = make_span(root, rubric["name"], run["created"], None,
                                     {"error": run.get("error") or "Unknown error",
                                      "raw": run.get("raw") or ""})
                    stats["rescued failed runs"] += 1
                new_spans.append(span)
    return new_spans, stats


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--judge-results", action="append", default=[],
                    help="judge_cost_effective.py results file (repeatable)")
    ap.add_argument("--rescue-batch", action="append", default=[],
                    help="batch whose already-built rubric runs should be folded into the cache")
    ap.add_argument("--dry-run", action="store_true", help="report, write nothing")
    args = ap.parse_args()

    rows = load_cache()
    print(f"cache: {len(rows):,} rows, {len(qa_roots(rows))} qa roots")
    already = existing_score_keys(rows)
    if already:
        print(f"  {len(already)} rubric score span(s) already in the cache")

    added = []
    for path in args.judge_results:
        spans, stats, unmatched, dropped = spans_from_judge_run(path, rows, args.dry_run)
        print(f"\n{os.path.basename(path)}: {dict(stats)}")
        if unmatched:
            print(f"  !! {len(unmatched)} pair(s) matched no cached answer:")
            for u in unmatched[:10]:
                print(f"       {u}")
        if dropped:
            print(f"  !! flagged turns dropped for {len(dropped)} judge run(s):")
            for d in dropped[:10]:
                print(f"       {d}")
        added += spans

    if args.rescue_batch:
        spans, stats = spans_from_built_answers(rows, set(args.rescue_batch))
        print(f"\nrescued from built answer files: {dict(stats)}")
        added += spans

    fresh = [s for s in added
             if (s["root_span_id"], build_data.name(s), s["created"]) not in already]
    print(f"\n{len(added)} span(s) built, {len(added) - len(fresh)} already present, "
          f"{len(fresh)} to add")
    per_batch = Counter()
    roots = {r["root_span_id"]: r for r in qa_roots(rows)}
    for s in fresh:
        per_batch[(roots[s["root_span_id"]].get("metadata") or {}).get("config_version")] += 1
    for b, n in sorted(per_batch.items()):
        print(f"   {b}: {n} span(s)")

    if args.dry_run:
        print("\nDry run - cache not modified.")
        return
    if not fresh:
        print("\nNothing to add.")
        return

    backup = CACHE + ".pre-ingest"
    if not os.path.exists(backup):
        with open(backup, "w", encoding="utf-8") as f:
            json.dump(rows, f)
        print(f"\nbacked up cache -> {backup}")
    with open(CACHE, "w", encoding="utf-8") as f:
        json.dump(rows + fresh, f)
    print(f"wrote {len(rows) + len(fresh):,} rows to {CACHE}")
    print("next: python scripts/build_data.py --cached")


if __name__ == "__main__":
    main()
