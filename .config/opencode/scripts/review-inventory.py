#!/usr/bin/env python3
"""Collect review leads, not findings. Run from the repository being reviewed."""

import argparse
import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath


def git(*args):
    return subprocess.check_output(["git", *args], stderr=subprocess.PIPE)


def paths(data):
    return [part.decode("utf-8", "surrogateescape") for part in data.split(b"\0") if part]


def item_id(prefix, *parts):
    digest = hashlib.sha256("\0".join(str(part) for part in parts).encode("utf-8", "surrogateescape")).hexdigest()
    return f"{prefix}-{digest[:12]}"


def tokens(path):
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", PurePosixPath(path).stem)
    stop = {"get", "set", "the", "and", "for", "from", "with", "index", "test", "tests", "unit", "service", "services"}
    return {word for word in re.findall(r"[a-z0-9]+", name.lower()) if len(word) >= 4 and word not in stop}


SOURCE_EXTENSIONS = {".ts", ".tsx", ".js", ".jsx", ".py", ".go", ".rs", ".java", ".kt"}


def is_test(path):
    p = PurePosixPath(path)
    return any(part in {"__tests__", "tests", "test", "fixtures", "__fixtures__"} for part in p.parts) or bool(
        re.search(r"(?:[._-](?:test|spec|fixture))\.[^.]+$", p.name, re.I))


def is_source(path):
    p = PurePosixPath(path)
    excluded = {"node_modules", "dist", "build", "generated", "snapshots", "__snapshots__", "assets", ".claude", ".opencode", ".github"}
    return p.suffix in SOURCE_EXTENSIONS and not any(part in excluded for part in p.parts)


def validate_coverage(inventory, assessment, review):
    """Validate accounting and declared dispositions, not the truth of assessments."""
    deviations = {item["id"] for item in inventory.get("convention_deviations", [])}
    expected = [item["id"] for category in ("new_modules", "operational_candidates", "convention_deviations")
                for item in inventory.get(category, [])]
    errors = []
    if len(expected) != len(set(expected)):
        errors.append("inventory contains duplicate IDs")
    items = assessment.get("assessments")
    if not isinstance(items, list):
        return ["assessments must be an array"]
    headings = set(re.findall(r"^#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$", review, re.MULTILINE))
    seen = set()
    classifications = {"consistent", "justified", "unexplained", "insufficient_evidence", "irrelevant", "false_positive"}
    dispositions = {"none", "question", "finding", "uncertainty"}
    for item in items:
        if not isinstance(item, dict):
            errors.append("assessment must be an object")
            continue
        identifier = item.get("id")
        if not isinstance(identifier, str) or identifier not in expected:
            errors.append(f"unknown assessment ID: {identifier!r}")
            continue
        if identifier in seen:
            errors.append(f"{identifier}: duplicate assessment")
        seen.add(identifier)
        classification = item.get("classification")
        disposition = item.get("disposition")
        if not isinstance(classification, str) or classification not in classifications:
            errors.append(f"{identifier}: invalid classification")
        if not isinstance(disposition, str) or disposition not in dispositions:
            errors.append(f"{identifier}: invalid disposition")
        if not isinstance(item.get("evidence"), str) or not item["evidence"].strip():
            errors.append(f"{identifier}: evidence or exclusion reason is required")
        if identifier in deviations and classification not in ("justified", "unexplained", "insufficient_evidence", "false_positive"):
            errors.append(f"{identifier}: observed deviations require justified, unexplained, insufficient_evidence, or false_positive")
        if identifier not in deviations and classification == "false_positive":
            errors.append(f"{identifier}: false_positive is reserved for observed deviations")
        if classification == "unexplained" and disposition not in ("question", "finding"):
            errors.append(f"{identifier}: unexplained decisions require a question or finding")
        if classification == "insufficient_evidence" and disposition not in ("question", "finding", "uncertainty"):
            errors.append(f"{identifier}: insufficient evidence requires an explicit uncertainty")
        if disposition in ("question", "finding", "uncertainty"):
            ref = item.get("output_ref")
            if not isinstance(ref, str) or not ref.strip() or ref not in headings:
                errors.append(f"{identifier}: output_ref must match a review heading")
    for identifier in expected:
        if identifier not in seen:
            errors.append(f"{identifier}: missing assessment")
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", nargs="?", help="explicit base commit or ref")
    parser.add_argument("--head", help="compare against this ref instead of the working tree")
    parser.add_argument("--check-coverage", nargs=3, metavar=("INVENTORY", "ASSESSMENT", "REVIEW"),
                        help="validate structured assessments and their review headings")
    args = parser.parse_args()
    if args.check_coverage:
        if args.base or args.head:
            parser.error("--check-coverage cannot be combined with a comparison")
        inventory = json.loads(Path(args.check_coverage[0]).read_text(encoding="utf-8"))
        assessment = json.loads(Path(args.check_coverage[1]).read_text(encoding="utf-8"))
        review = Path(args.check_coverage[2]).read_text(encoding="utf-8")
        if not isinstance(assessment, dict):
            raise ValueError("assessment must be an object")
        errors = validate_coverage(inventory, assessment, review)
        if errors:
            print(json.dumps({"valid": False, "errors": errors}, indent=2))
            sys.exit(1)
        print(json.dumps({"valid": True, "checked_ids": len(assessment["assessments"]),
                          "limitation": "Checks declarations and headings, not evidence accuracy or review quality."}, indent=2))
        return
    if not args.base:
        parser.error("base is required")
    base = git("rev-parse", "--verify", f"{args.base}^{{commit}}").decode().strip()
    head = git("rev-parse", "--verify", f"{args.head}^{{commit}}").decode().strip() if args.head else None
    root = Path(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n")))
    os.chdir(root)
    diff_args = [base, head] if head else [base]
    changed = paths(git("diff", "--name-only", "-z", *diff_args))
    added = set(paths(git("diff", "--name-only", "-z", "--diff-filter=A", *diff_args)))
    if head:
        all_files = paths(git("ls-tree", "-r", "--name-only", "-z", head))
    else:
        untracked = paths(git("ls-files", "--others", "--exclude-standard", "-z"))
        changed = sorted(set(changed + untracked))
        added.update(untracked)
        all_files = paths(git("ls-files", "--cached", "--others", "--exclude-standard", "-z"))
    all_files = sorted(set(all_files))

    base_files = paths(git("ls-tree", "-r", "--name-only", "-z", base))
    base_by_directory = {}
    for name in base_files:
        base_by_directory.setdefault(PurePosixPath(name).parent, []).append(name)

    # Filename and direct import hints are not a full language-aware dependency graph.
    source_files = [name for name in all_files if is_source(name)]
    file_tokens = {name: tokens(name) for name in source_files}
    by_token = {}
    for name, words in file_tokens.items():
        for word in words:
            by_token.setdefault(word, set()).add(name)
    modules = []
    deviations = []
    for path in sorted(added):
        p = PurePosixPath(path)
        if not is_source(path):
            continue
        siblings = [name for name in base_by_directory.get(p.parent, []) if is_source(name) and name != path]
        words = file_tokens.get(path, tokens(path))
        matches = set().union(*(by_token.get(word, set()) for word in words)) if words else set()
        imports = set()
        try:
            if head:
                data = git("show", f"{head}:{path}")
            else:
                source = root / path
                data = source.read_bytes() if not source.is_symlink() and source.is_file() and source.stat().st_size <= 1_000_000 else b""
            for specifier in re.findall(r"""(?:\bfrom\s*|\bimport\s*|\brequire\s*\(\s*)['"]([^'"]+)['"]""",
                                        data.decode("utf-8", "replace")):
                if specifier.startswith("."):
                    target = posixpath.normpath(posixpath.join(str(p.parent), specifier))
                    imports.update(name for name in source_files if name in {target + p.suffix, target + "/index" + p.suffix})
                elif specifier.startswith("@") and "/" in specifier:
                    suffix = specifier.split("/", 1)[1]
                    imports.update(name for name in source_files if name.endswith("/" + suffix + p.suffix))
        except (OSError, subprocess.CalledProcessError):
            pass
        matches.update(imports)
        related = [name for name in matches if name != path and PurePosixPath(name).parent != p.parent
                   and (is_test(path) or not is_test(name))]
        related.sort(key=lambda name: (
            -(name in imports),
            -(PurePosixPath(name).suffix == p.suffix),
            -(PurePosixPath(name).parts[:2] == p.parts[:2]),
            -len(words & file_tokens[name]), name))
        modules.append({"id": item_id("module", path), "path": path, "siblings_at_base": siblings,
                        "related_filename_candidates": related[:5], "direct_import_candidates": sorted(imports),
                        "related_candidates_truncated": len(related) > 5})

        # Infer only a unanimous, multi-file underscore suffix within the same extension.
        peers = [PurePosixPath(name).name for name in siblings
                 if PurePosixPath(name).suffix == p.suffix and not is_test(name)
                 and PurePosixPath(name).stem not in {"index", "__init__"}]
        if not is_test(path) and len(peers) >= 3:
            suffixes = [re.search(r"(_[a-zA-Z0-9]+)" + re.escape(p.suffix) + r"$", name) for name in peers]
            if all(suffixes) and len({match.group(1) for match in suffixes}) == 1:
                suffix = suffixes[0].group(1) + p.suffix
                if not p.name.endswith(suffix):
                    deviations.append({"id": item_id("convention", path, suffix), "kind": "directory_filename_deviation",
                                       "path": path, "expected_suffix": suffix, "observed": p.name,
                                       "support": {"matching": len(peers), "total": len(peers),
                                                   "base_files": [name for name in siblings if PurePosixPath(name).name in peers]}})

    # Only scan added diff lines: results are candidates, not proven overrides.
    pattern = re.compile(r"\b(concurrency|timeout|retries|retry|limit|batchSize|batch_size|maxAttempts|max_attempts)\b\s*[:=]\s*([^,\n}]+)", re.I)
    patch = git("diff", "--no-ext-diff", "--no-color", "--unified=0", *diff_args).decode("utf-8", "replace")
    candidates = []
    current = None
    line = 0
    for text in patch.splitlines():
        if text.startswith("+++ b/"):
            current = text[6:]
        elif text.startswith("@@"):
            match = re.search(r"\+(\d+)", text)
            if match:
                line = int(match.group(1))
        elif text.startswith("+") and not text.startswith("+++"):
            for match in pattern.finditer(text[1:]):
                candidates.append({"id": item_id("option", current, line, match.group(1), match.start()), "path": current, "line": line, "option": match.group(1),
                                   "value": match.group(2).strip(), "default": "not resolved"})
            line += 1
        elif text.startswith(" "):
            line += 1
    if not head:
        for path in sorted(untracked):
            try:
                source = root / path
                if source.is_symlink() or not source.is_file() or source.stat().st_size > 1_000_000:
                    continue
                data = source.read_bytes()
                if b"\0" in data:
                    continue
                for number, text in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
                    for match in pattern.finditer(text):
                        candidates.append({"id": item_id("option", path, number, match.group(1), match.start()), "path": path, "line": number, "option": match.group(1),
                                           "value": match.group(2).strip(), "default": "not resolved"})
            except (OSError, ValueError):
                continue
    print(json.dumps({
        "base": base, "head": head or "working tree (including untracked files)",
        "changed_files": changed, "new_modules": modules, "convention_deviations": deviations, "operational_candidates": candidates,
        "limitations": [
            "Related files and direct import candidates are heuristic leads, not a fully resolved dependency graph or proof of ownership.",
            "Filename deviations are inferred from at least three unanimous same-extension base files; they are not proven rules.",
            "Operational candidates are regex matches, not proven overrides; defaults and comparable usages must be investigated.",
            "Modified modules, multiline settings and non-matching option names require manual inspection.",
            "Untracked binary files, symlinks and files over 1 MB are not scanned for operational candidates.",
        ],
    }, indent=2, ensure_ascii=True))


if __name__ == "__main__":
    try:
        main()
    except (subprocess.CalledProcessError, OSError, ValueError, KeyError) as exc:
        print(f"review inventory failed: {exc}", file=sys.stderr)
        sys.exit(1)
