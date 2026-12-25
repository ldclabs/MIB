#!/usr/bin/env python3
"""Verify English <-> Chinese documentation mirror parity and sync hashes.

Every canonical English document under ``docs/`` (excluding point-in-time
``docs/reviews/`` reports) plus ``README.md`` must have a matching Chinese
mirror (``docs/cn/...`` or ``README_cn.md``) starting with:

    <!-- mib-doc-sync: source=<canonical-en-path> sha256=<64-hex> -->

Run ``python tools/check-doc-sync.py`` in CI to catch missing mirrors or
out-of-date translations when canonical English docs change.
Run ``python tools/check-doc-sync.py --stamp`` after updating Chinese mirrors
to refresh their sync headers.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SYNC_RE = re.compile(r"^<!--\s*mib-doc-sync:\s*source=(\S+)\s+sha256=([0-9a-f]{64})\s*-->$")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def canonical_pairs(root: Path = ROOT) -> list[tuple[Path, Path]]:
    pairs: list[tuple[Path, Path]] = [(root / "README.md", root / "README_cn.md")]
    docs_root = root / "docs"
    for en_path in sorted(docs_root.rglob("*.md")):
        rel = en_path.relative_to(docs_root)
        if rel.parts[0] in {"cn", "reviews"}:
            continue
        cn_path = docs_root / "cn" / rel
        pairs.append((en_path, cn_path))
    return pairs


def stamp_headers(root: Path = ROOT) -> int:
    stamped = 0
    for en_path, cn_path in canonical_pairs(root):
        if not cn_path.exists():
            print(f"MISSING MIRROR: {cn_path.relative_to(root)} (for {en_path.relative_to(root)})", file=sys.stderr)
            return 2
        rel_en = en_path.relative_to(root).as_posix()
        digest = sha256_file(en_path)
        header = f"<!-- mib-doc-sync: source={rel_en} sha256={digest} -->"
        text = cn_path.read_text(encoding="utf-8")
        lines = text.splitlines()
        if lines and SYNC_RE.match(lines[0].strip()):
            lines[0] = header
            updated = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
        else:
            updated = header + "\n" + text
        if updated != text:
            cn_path.write_text(updated, encoding="utf-8")
            stamped += 1
    print(f"Stamped {stamped} Chinese mirror header(s).")
    return 0


def _live_versions(root: Path) -> tuple[str, str]:
    init_text = (root / "src" / "mib_runner" / "__init__.py").read_text(encoding="utf-8")
    ver_m = re.search(r'^__version__\s*=\s*"([^"]+)"', init_text, re.MULTILINE)
    rev_m = re.search(r'^MEASUREMENT_REVISION\s*=\s*"([^"]+)"', init_text, re.MULTILINE)
    if not ver_m or not rev_m:
        raise RuntimeError("cannot parse __version__ / MEASUREMENT_REVISION from src/mib_runner/__init__.py")
    return ver_m.group(1), rev_m.group(1)


def check_sync(root: Path = ROOT) -> list[str]:
    errors: list[str] = []
    impl_ver, meas_rev = _live_versions(root)
    for rel_doc in ("README.md", "README_cn.md", "docs/MIB-Specification.md", "docs/cn/MIB-Specification.md"):
        doc_path = root / rel_doc
        if doc_path.exists():
            txt = doc_path.read_text(encoding="utf-8")
            if impl_ver not in txt:
                errors.append(f"{rel_doc}: does not mention current implementation version {impl_ver}")
            if meas_rev not in txt:
                errors.append(f"{rel_doc}: does not mention current measurement revision {meas_rev}")
    for en_path, cn_path in canonical_pairs(root):
        rel_en = en_path.relative_to(root).as_posix()
        rel_cn = cn_path.relative_to(root).as_posix()
        if not cn_path.exists():
            errors.append(f"missing Chinese mirror: {rel_cn} (for {rel_en})")
            continue
        first_line = (cn_path.read_text(encoding="utf-8").splitlines() or [""])[0].strip()
        m = SYNC_RE.match(first_line)
        if not m:
            errors.append(f"{rel_cn}: missing '<!-- mib-doc-sync: source={rel_en} sha256=... -->' header")
            continue
        declared_src, declared_hash = m.group(1), m.group(2)
        actual_hash = sha256_file(en_path)
        if declared_src != rel_en:
            errors.append(f"{rel_cn}: sync header source {declared_src!r} != {rel_en!r}")
        if declared_hash != actual_hash:
            errors.append(
                f"{rel_cn}: out of sync with {rel_en} (header={declared_hash[:12]} actual={actual_hash[:12]})"
            )
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check EN/CN MIB documentation sync.")
    parser.add_argument("--stamp", action="store_true", help="Write/update mib-doc-sync headers on all mirrors")
    args = parser.parse_args(argv)
    if args.stamp:
        return stamp_headers(ROOT)
    errors = check_sync(ROOT)
    if errors:
        for err in errors:
            print(f"DOC SYNC ERROR: {err}", file=sys.stderr)
        return 1
    print(f"OK: {len(canonical_pairs(ROOT))} EN/CN documentation pairs verified in sync.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
