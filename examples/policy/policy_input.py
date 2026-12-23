#!/usr/bin/env python3
"""Turn a `verifyctl run --json` or `verifyctl decide` document into the input of a policy tool.

    verifyctl run --tier lite --base REF --json > result.json; code=$?
    policy_input.py --exit-code "$code" [--expect-digest sha256:...] [--head SHA] < result.json

Prints one JSON object. `verdict` is "pass" only for exit code 0 with `result` "pass" (a `run`
document) or `verified` true (a `decide` document), of a schema_version this script knows, a
clean tree (`dirty` and `changed_during_run` false), coverage `all`, and, for a run, a commit and
a run id; also, when asked, the expected declaration digest and the head. Everything else is
"not_pass", with the first reason in `why_not`. This is a reference mapping, not a gate: it checks
what the document says, and a document is only as good as its source. See docs/policy-feed.md.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

KNOWN_SCHEMA_VERSION = 1
DIGEST_WHY = "declaration digest is not the expected one"


def policy_input(
    doc: Any, exit_code: int, expect_digest: str | None = None, head: str | None = None
) -> dict[str, Any]:
    out: dict[str, Any] = {"verdict": "not_pass", "why_not": None}
    if not isinstance(doc, dict):
        out["why_not"] = "no document"
        return out
    version = doc.get("schema_version")
    if type(version) is not int or version != KNOWN_SCHEMA_VERSION:  # not true, not 1.0
        out["why_not"] = "unknown schema_version"
        return out
    if "error" in doc:  # an error envelope, not a result
        error = doc["error"] if isinstance(doc["error"], dict) else {}
        out["why_not"] = f"error {error.get('code')}"
        return out

    is_decision = "decision" in doc
    digest = doc.get("declaration_digest") if is_decision else _get(doc, "declaration", "digest")
    base = doc.get("base")
    out |= {
        "head_sha": doc.get("commit"),
        "receipt_id": doc.get("run_id"),
        "result": doc.get("result"),
        "reason": doc.get("reason"),
        "tier": doc.get("tier"),
        "declaration_digest": digest,
        "coverage": doc.get("coverage") if is_decision else _get(doc, "scope", "coverage"),
        "dirty": doc.get("dirty"),
        "changed_during_run": doc.get("changed_during_run"),
        "base_sha": base.get("commit") if isinstance(base, dict) else base,
        "labels": doc.get("labels", {}),  # untrusted text
    }
    if is_decision:
        out |= {k: doc.get(k) for k in ("decision", "code", "attempt", "cap", "exhausted")}
    else:
        out |= {
            "changed_files": doc.get("changed_files"),
            "changed_files_truncated": doc.get("changed_files_truncated"),
        }

    if head is not None:
        out["matches_head"] = doc.get("commit") == head
    passed = doc.get("verified") is True if is_decision else doc.get("result") == "pass"
    checks = [
        (exit_code != 0, f"exit code {exit_code}"),
        (not passed, "not a pass"),
        (doc.get("dirty") is not False, "the tree was dirty (or unknown)"),
        (doc.get("changed_during_run") is not False, "the tree changed during the run"),
        (out["coverage"] != "all", "coverage is not all"),
        (not is_decision and not _text(doc.get("commit")), "no commit"),
        (not is_decision and not _text(doc.get("run_id")), "no run id"),
        (expect_digest is not None and digest != expect_digest, DIGEST_WHY),
        (head is not None and out["matches_head"] is not True, "not the commit asked for"),
    ]
    out["why_not"] = next((why for failed, why in checks if failed), None)
    if out["why_not"] is None:
        out["verdict"] = "pass"
    return out


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _get(doc: dict[str, Any], key: str, inner: str) -> Any:
    value = doc.get(key)
    return value.get(inner) if isinstance(value, dict) else None


def main(argv: list[str], stdin: Any) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exit-code", type=int, required=True, help="exit code of verifyctl")
    parser.add_argument("--expect-digest", default=None)
    parser.add_argument("--head", default=None, help="the commit the policy is about")
    args = parser.parse_args(argv)
    try:
        doc = json.loads(stdin.read())
    except ValueError:
        doc = None
    print(json.dumps(policy_input(doc, args.exit_code, args.expect_digest, args.head)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], sys.stdin))
