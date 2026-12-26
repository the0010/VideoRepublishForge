"""Offline exact common-word checks. No UI, user state or writes."""
from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from core.terms.common_words_en import (
    COMMON_WORDS_EN,
    COMMON_WORDS_EN_CONTENT_SHA256,
    COMMON_WORDS_EN_VERSION,
)
from core.terms.matching import Rule, rule_key
from subforge_app.local_data_paths import BUILTIN_DICTIONARIES_DIR, DICTIONARIES_DIR


@dataclass(frozen=True)
class CommonWordLexicon:
    language: str
    version: str
    content_digest: str
    normalized_entries: frozenset[str]


@dataclass(frozen=True)
class CommonWordRisk:
    row_index: int
    source: str
    target: str
    enabled: bool
    matched_entry: str
    effect_kind: str


@dataclass(frozen=True)
class CommonWordRiskReport:
    status: str
    lexicon_version: str
    lexicon_digest: str
    rules_digest: str
    risks: tuple[CommonWordRisk, ...]
    diagnostic: str = ""


_BUILTIN_LEXICON = CommonWordLexicon(
    "en", f"内置词表 {COMMON_WORDS_EN_VERSION}",
    COMMON_WORDS_EN_CONTENT_SHA256, COMMON_WORDS_EN
)

_HUNSPELL_WORD_RE = re.compile(
    r"[^\W\d_]+(?:['’‘ʼ＇\-‐‑‒–—﹘﹣－][^\W\d_]+)*\Z", re.UNICODE
)


class _HunspellLoadError(RuntimeError):
    """A failed load is raised so ``lru_cache`` does not retain the failure."""


@lru_cache(maxsize=2)
def _cached_hunspell_backend(candidate, dic_digest: str, aff_digest: str):
    from core.subtitle_checks.dictionaries import load_hunspell

    backend, diagnostics = load_hunspell(candidate)
    if backend is None:
        message = diagnostics[0].message if diagnostics else "Hunspell 加载失败"
        raise _HunspellLoadError(message)
    if _digest_pair(candidate) != (dic_digest, aff_digest):
        raise _HunspellLoadError("Hunspell 文件在加载期间发生变化")
    return backend


def _digest_pair(candidate) -> tuple[str, str] | None:
    try:
        dic_digest = hashlib.sha256(candidate.dic_path.read_bytes()).hexdigest()
        aff_digest = hashlib.sha256(candidate.aff_path.read_bytes()).hexdigest()
    except OSError:
        return None
    return dic_digest, aff_digest


def _load_common_word_backend():
    """Load the first usable English Hunspell pair without bootstrapping files.

    The embedded project-curated lexicon is always active. Hunspell is an
    optional extension for individual English words and never replaces it.
    """
    from core.subtitle_checks.dictionaries import (
        HunspellCandidate,
        discover_english_hunspell,
    )

    candidates = []
    try:
        discovered, _diagnostics = discover_english_hunspell(directory=DICTIONARIES_DIR)
        candidates.extend(discovered)
    except Exception:
        # A broken local dictionary directory must not disable the embedded list.
        discovered = ()

    builtin_dic = BUILTIN_DICTIONARIES_DIR / "en_US.dic"
    builtin_aff = BUILTIN_DICTIONARIES_DIR / "en_US.aff"
    builtin_candidates = []
    if builtin_dic.is_file() and builtin_aff.is_file():
        builtin_candidates.append(HunspellCandidate("en_US", builtin_dic, builtin_aff))

    indexed = list(enumerate(candidates))

    def priority(item):
        index, candidate = item
        dictionary_id = candidate.dictionary_id
        folded = dictionary_id.casefold()
        rank = 0 if folded == "en_us" else 1 if folded == "en_gb" else 2
        return rank, folded, index

    ordered_candidates = [candidate for _index, candidate in sorted(indexed, key=priority)]
    ordered_candidates.extend(builtin_candidates)
    for candidate in ordered_candidates:
        revisions = _digest_pair(candidate)
        if revisions is None:
            continue
        dic_digest, aff_digest = revisions
        try:
            backend = _cached_hunspell_backend(candidate, dic_digest, aff_digest)
        except Exception:
            continue
        combined_payload = (
            f"{COMMON_WORDS_EN_VERSION}|{COMMON_WORDS_EN_CONTENT_SHA256}|"
            f"{candidate.dictionary_id}|"
            f"{dic_digest}|{aff_digest}"
        ).encode("utf-8")
        combined = hashlib.sha256(combined_payload).hexdigest()
        return backend, f"Hunspell {candidate.dictionary_id} + 内置词表", combined

    return (
        None,
        f"内置词表 {COMMON_WORDS_EN_VERSION}",
        COMMON_WORDS_EN_CONTENT_SHA256,
    )


def rules_digest(rules: Sequence[Rule]) -> str:
    # Raw strings, all rows, order and enable are part of the approval snapshot.
    payload = json.dumps([r.to_dict() for r in rules], ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def parse_lexicon(content: bytes) -> CommonWordLexicon:
    text = content.decode("utf-8")
    version = ""
    entries = set()
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("# version: "):
            version = line.removeprefix("# version: ").strip()
        if not line or line.startswith("#"):
            continue
        # The initial English resource permits words/phrases with ordinary
        # apostrophes and hyphens only. Never normalize user punctuation.
        key = rule_key(line)
        if not re.fullmatch(r"[^\W\d_]+(?:[ '-][^\W\d_]+)*", key):
            raise ValueError("常用词资源含非法条目")
        if key in entries:
            raise ValueError("常用词资源含重复条目")
        entries.add(key)
    if not version or not entries:
        raise ValueError("常用词资源缺少版本或有效条目")
    return CommonWordLexicon("en", version, hashlib.sha256(content).hexdigest(),
                             frozenset(entries))


def scan_rules(rules: Sequence[Rule], lexicon: CommonWordLexicon) -> CommonWordRiskReport:
    risks = []
    for index, rule in enumerate(rules):
        key = rule_key(rule.source)
        if key not in lexicon.normalized_entries:
            continue
        effect = ("identical" if rule.source == rule.target else
                  "case_only" if rule_key(rule.source) == rule_key(rule.target)
                  and rule.source.strip().casefold() == rule.target.strip().casefold()
                  else "different")
        risks.append(CommonWordRisk(index, rule.source, rule.target, rule.enable, key, effect))
    return CommonWordRiskReport("complete", lexicon.version, lexicon.content_digest,
                                rules_digest(rules), tuple(risks))


def check_rules(rules: Sequence[Rule], path: Path | None = None) -> CommonWordRiskReport:
    if path is not None:
        # Explicit paths remain available to callers that intentionally inject a
        # lexicon. A missing or malformed injected file is still unavailable.
        try:
            content = path.read_bytes()
        except OSError as exc:
            return CommonWordRiskReport("unavailable", "", "", rules_digest(rules), (),
                                        f"常用词资源无法读取：{type(exc).__name__}")
        try:
            return scan_rules(rules, parse_lexicon(content))
        except (UnicodeError, ValueError) as exc:
            return CommonWordRiskReport("unavailable", "", hashlib.sha256(content).hexdigest(),
                                        rules_digest(rules), (), str(exc))

    if not rules:
        return scan_rules((), _BUILTIN_LEXICON)

    try:
        backend, version, digest = _load_common_word_backend()
    except Exception:
        backend, version, digest = (
            None,
            f"内置词表 {COMMON_WORDS_EN_VERSION}",
            COMMON_WORDS_EN_CONTENT_SHA256,
        )

    base = scan_rules(rules, _BUILTIN_LEXICON)
    risks = list(base.risks)
    seen_rows = {risk.row_index for risk in risks}
    if backend is not None:
        for index, rule in enumerate(rules):
            if index in seen_rows:
                continue
            key = rule_key(rule.source)
            if not _HUNSPELL_WORD_RE.fullmatch(key):
                continue
            try:
                matched = bool(backend.check(key))
            except Exception:
                matched = False
            if not matched:
                continue
            effect = (
                "identical" if rule.source == rule.target else
                "case_only" if rule_key(rule.source) == rule_key(rule.target)
                and rule.source.strip().casefold() == rule.target.strip().casefold()
                else "different"
            )
            risks.append(CommonWordRisk(index, rule.source, rule.target, rule.enable, key, effect))
    risks.sort(key=lambda risk: risk.row_index)
    return CommonWordRiskReport(
        "complete", version, digest, rules_digest(rules), tuple(risks)
    )
