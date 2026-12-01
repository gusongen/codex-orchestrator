"""Antigravity /run-workflow template for independent, read-only corpus research."""

import json
import shlex
from pathlib import Path


RESEARCH_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["analysis_ready", "needs_more_evidence", "blocked"]},
        "status": {"type": "string"},
        "summary": {"type": "string"},
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "statement": {"type": "string"},
                    "confidence": {"type": "string", "enum": ["verified", "inferred", "uncertain"]},
                    "source_ids": {"type": "array", "items": {"type": "string"}},
                    "quote_or_location": {"type": "string"},
                },
                "required": ["statement", "confidence", "source_ids", "quote_or_location"],
            },
        },
        "knowledge_gaps": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["verdict", "status", "summary", "claims", "knowledge_gaps"],
}

CRITIQUE_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["sound", "needs_revision", "flawed", "blocked"]},
        "status": {"type": "string"},
        "summary": {"type": "string"},
        "challenges": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "target_claim": {"type": "string"},
                    "counter_argument": {"type": "string"},
                    "evidence_or_location": {"type": "string"},
                },
                "required": ["target_claim", "counter_argument", "evidence_or_location"],
            },
        },
    },
    "required": ["verdict", "status", "summary", "challenges"],
}


def normalize_result(result, schema, *list_fields):
    if (isinstance(result, dict)
            and result.get("verdict") in schema["properties"]["verdict"]["enum"]
            and isinstance(result.get("status"), str) and isinstance(result.get("summary"), str)
            and all(isinstance(result.get(field), list) for field in list_fields)):
        return result
    return {
        "verdict": "blocked", "status": "error", "summary": "The agent returned malformed output.",
        **{field: [] for field in list_fields},
    }


async def main():
    timeout = args.get("timeout")
    timeout_args = ["--timeout", str(timeout)] if timeout is not None else []
    runner = (Path(globals()["__file__"]).resolve().parents[1] / "scripts" / "run_codex.sh"
              if "__file__" in globals() else None)
    if runner is None or not runner.is_file():
        runner = (Path.home() / ".gemini/config/plugins/codex-orchestrator"
                  / "skills/codex-orchestrator/scripts/run_codex.sh")
    corpus_dir = args["corpus_dir"]
    slices = args["slices"]
    out_dir = args["out_dir"].rstrip("/")

    def worker_prompt(mode, worker_dir, spec):
        spec_path = f"{worker_dir}/spec.md"
        command = shlex.join([
            str(runner), mode, "--structured", "--ephemeral", "--dir", corpus_dir,
            "--spec", spec_path, "--out-dir", worker_dir, *timeout_args,
        ])
        return (
            f"Create the artifact directory {worker_dir!r} and save this brief at {spec_path!r}:\n"
            f"{spec}\n\n"
            "## Output Clarity Contract\n"
            "Write complete, self-contained sentences with exact evidence anchors. Omit internal "
            "shorthand, step codes, and telegraphic fragments. Disclose gaps, skipped checks, "
            "unverified assumptions, and blockers.\n\n"
            "Use the installed codex-orchestrator scripts/run_codex.sh for this command:\n"
            f"{command}\n"
            "Keep the corpus read-only and write only to the assigned artifact directory. "
            "Return the wrapper status from summary.json and the requested evidence from its "
            "structured last message."
            " Normalize findings into complete sentences without carrying over Codex shorthand. "
            "Preserve exact anchors, include artifact pointers, and state gaps. "
            "Summarize diagnostics if the wrapper fails."
        )

    async def research_slice(item):
        idx, slice_spec = item
        name = slice_spec["name"]
        brief = (
            f"Research slice {name!r}\n"
            f"{slice_spec['question']}\n\n"
            "Ground conclusions in the corpus. Cite source IDs and precise locations, "
            "distinguish verified claims from inferences, and record evidence gaps."
        )
        result = await agent(
            prompt=worker_prompt("research", f"{out_dir}/slice-{idx:03d}", brief),
            schema=RESEARCH_SCHEMA,
            role=f"Research {name}",
            type_name="codex-worker",
        )

        return normalize_result(result, RESEARCH_SCHEMA, "claims", "knowledge_gaps")

    phase("Research corpus slices")
    results = await parallel(list(enumerate(slices, start=1)), research_slice)
    summary = {
        "slices": [{"name": item["name"], "result": result} for item, result in zip(slices, results)],
    }

    if args.get("run_critique", False):
        phase("Blind critique")
        questions = "\n".join(f"- {item['name']}: {item['question']}" for item in slices)
        brief = (
            "Independently critique the framing and evidence for these questions using only "
            "the source corpus and questions below. Identify unsupported assumptions, plausible "
            "counter-evidence, and precise source locations.\n\n"
            f"{questions}"
        )
        result = await agent(
            prompt=worker_prompt("critique", f"{out_dir}/blind-critique", brief),
            schema=CRITIQUE_SCHEMA,
            role="Blind corpus critic",
            type_name="codex-worker",
        )

        summary["critique"] = normalize_result(result, CRITIQUE_SCHEMA, "challenges")

    log(json.dumps(summary, ensure_ascii=False))


await main()
