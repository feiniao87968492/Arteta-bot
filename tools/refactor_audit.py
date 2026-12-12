import argparse
import ast
import hashlib
import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BASELINE = "f6da0d7"
EXTENSIONS = {".py", ".ts", ".tsx", ".js", ".jsx", ".html", ".css", ".sh"}
RUNTIME_TOOLS = {"tools/groksearch_http_bridge.py", "tools/x_fetch_bridge.py", "tools/bridge_env.py"}


def git(*arguments):
    return subprocess.check_output(["git"] + list(arguments), cwd=str(ROOT))


def production_file(name):
    path = Path(name)
    return (
        path.suffix in EXTENSIONS
        and not path.name.startswith("test_")
        and (
            name == "bot.py"
            or name in RUNTIME_TOOLS
            or path.parts[0] in {"plugins", "dashboard", "templates", "deploy"}
        )
        and not any(part in {"dist", "node_modules", "__pycache__"} for part in path.parts)
    )


def production_sources(revision=None):
    if revision:
        names = git("ls-tree", "-r", "--name-only", revision).decode("utf-8").splitlines()
    else:
        names = git("ls-files", "--cached", "--others", "--exclude-standard").decode("utf-8").splitlines()
    result = {}
    for name in sorted(set(names)):
        if not production_file(name):
            continue
        if revision:
            result[name] = git("show", "{0}:{1}".format(revision, name))
        elif (ROOT / name).is_file():
            result[name] = (ROOT / name).read_bytes()
    return result


def measure_sources(sources, cloc):
    with tempfile.TemporaryDirectory(prefix="arteta-cloc-") as directory:
        root = Path(directory)
        for name, content in sources.items():
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        result = subprocess.check_output(
            [str(cloc), "--json", "--by-file", "--skip-uniqueness", "--quiet", str(root)],
            env=dict(os.environ, LC_ALL="C", LC_CTYPE="C"),
        )
        raw = json.loads(result.decode("utf-8"))
        files = {
            str(Path(name).relative_to(root)).replace("\\", "/"): detail
            for name, detail in raw.items() if name not in {"header", "SUM"}
        }
        return {"totals": raw["SUM"], "files": files}


def duplicate_candidates(sources):
    groups = defaultdict(list)
    for name, content in sources.items():
        if not name.endswith(".py"):
            continue
        tree = ast.parse(content.decode("utf-8-sig"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and len(node.body) >= 3:
                fingerprint = hashlib.sha256(ast.dump(node).encode("utf-8")).hexdigest()
                groups[fingerprint].append({"file": name, "line": node.lineno, "function": node.name})
    return [items for items in groups.values() if len(items) > 1]


def invariant_candidates(sources):
    signals = {
        "group_scope": ("group_id",),
        "permission": ("check_permission", "is_admin", "confirm_write", "admin_action"),
        "budget": ("max_rounds", "max_tool_calls", "max_chars", "MAX_DOC_LENGTH"),
        "state_lifetime": ("ttl_turns", "remaining_turns", "expires_at", "consume_action"),
        "untrusted_input": ("_safe_url", "json.loads", "parse_and_validate_arguments"),
    }
    candidates = []
    for name, content in sources.items():
        if not name.endswith(".py"):
            continue
        text = content.decode("utf-8-sig")
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function_source = ast.get_source_segment(text, node) or ""
                categories = [
                    category for category, markers in signals.items()
                    if any(marker in function_source for marker in markers)
                ]
                if categories:
                    candidates.append({
                        "file": name, "line": node.lineno, "function": node.name,
                        "signals": categories, "status": "candidate_not_a_proof",
                    })
    return candidates


def history():
    records = []
    for line in git("log", "--all", "--format=%H%x09%s", "--grep=^fix", "--regexp-ignore-case").decode("utf-8").splitlines():
        commit, subject = line.split("\t", 1)
        files = git("diff-tree", "--no-commit-id", "--name-only", "-r", commit).decode("utf-8").splitlines()
        records.append({"commit": commit, "subject": subject, "files": files})
    return records


def load_knowledge(source):
    namespace = {"__file__": str(ROOT / "plugins" / "arteta_knowledge.py"), "__name__": "knowledge_benchmark"}
    exec(compile(source, namespace["__file__"], "exec"), namespace)
    return namespace


def percentile(values, fraction):
    return sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)]


def timings(function, query, repeats, iterations, cold=False):
    samples = []
    for _ in range(repeats):
        if cold:
            function["clear_cache"]()
        started = time.perf_counter()
        for _ in range(iterations):
            function["query_knowledge"](query)
        samples.append((time.perf_counter() - started) / iterations)
    median = statistics.median(samples)
    return {"p50_seconds": median, "p95_seconds": percentile(samples, .95), "queries_per_second": 1 / median}


def benchmark(revision, repeats=30):
    before = load_knowledge(git("show", revision + ":plugins/arteta_knowledge.py").decode("utf-8"))
    after = load_knowledge((ROOT / "plugins" / "arteta_knowledge.py").read_text(encoding="utf-8"))
    queries = ["信任", "阿森纳", "灯泡", "训练", "definitely-no-match-839217"]
    results = []
    for query in queries:
        expected = before["query_knowledge"](query)
        actual = after["query_knowledge"](query)
        if expected != actual:
            raise AssertionError("Knowledge output changed for {0}".format(query))
        for scenario, cold, iterations in (("warm_repeated_query", False, 100), ("cold_load_and_query", True, 1)):
            baseline = timings(before, query, repeats, iterations, cold)
            current = timings(after, query, repeats, iterations, cold)
            results.append({
                "query": query, "scenario": scenario, "baseline": baseline, "current": current,
                "speedup_p50": baseline["p50_seconds"] / current["p50_seconds"],
                "p95_ratio": current["p95_seconds"] / baseline["p95_seconds"],
                "output_identical": True,
            })
    corpus = [
        (str(path.relative_to(ROOT)), hashlib.sha256(path.read_bytes()).hexdigest())
        for path in sorted((ROOT / "knowledge_base").rglob("*.md"))
    ]
    return {
        "repeats": repeats, "results": results, "corpus": corpus,
        "scope": "local knowledge lookup only; no model/search/render/QQ end-to-end measurement",
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", default=BASELINE)
    parser.add_argument("--cloc", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts" / "refactor" / "audit.json")
    args = parser.parse_args()
    version = subprocess.check_output(
        [str(args.cloc.resolve()), "--version"], env=dict(os.environ, LC_ALL="C", LC_CTYPE="C"),
    ).decode("utf-8").strip()
    if version != "2.06":
        parser.error("Use cloc 2.06 for a consistent baseline")
    baseline = production_sources(args.baseline)
    current = production_sources()
    before = measure_sources(baseline, args.cloc.resolve())
    after = measure_sources(current, args.cloc.resolve())
    saved = before["totals"]["code"] - after["totals"]["code"]
    report = {
        "baseline": args.baseline, "current_head": git("rev-parse", "HEAD").decode("ascii").strip(),
        "working_tree_included": True, "cloc_version": version, "python": sys.version,
        "current_source_sha256": {
            name: hashlib.sha256(content).hexdigest() for name, content in current.items()
        },
        "baseline_source_sha256": {
            name: hashlib.sha256(content).hexdigest() for name, content in baseline.items()
        },
        "source_policy": {
            "roots": ["plugins", "dashboard", "templates", "deploy"],
            "runtime_tools": sorted(RUNTIME_TOOLS), "entrypoint": "bot.py",
            "extensions": sorted(EXTENSIONS), "exclude": ["tests", "docs", "build artifacts", "development-only tools"],
        },
        "baseline_sources": before, "current_sources": after,
        "code_lines_removed": saved, "reduction_fraction": saved / before["totals"]["code"],
        "half_code_target_met": saved >= before["totals"]["code"] * .5,
        "duplicate_candidates": duplicate_candidates(current),
        "invariant_candidates": invariant_candidates(current),
        "fix_commits": history(), "knowledge_benchmark": benchmark(args.baseline),
        "end_to_end_100x_claim": False,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "report": str(args.output), "baseline_code_lines": before["totals"]["code"],
        "current_code_lines": after["totals"]["code"], "reduction_fraction": report["reduction_fraction"],
        "fix_commits": len(report["fix_commits"]),
        "invariant_candidates": len(report["invariant_candidates"]),
        "warm_speedups": [
            round(item["speedup_p50"], 2) for item in report["knowledge_benchmark"]["results"]
            if item["scenario"] == "warm_repeated_query"
        ],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
