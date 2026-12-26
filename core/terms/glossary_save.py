"""Single-use, snapshot-bound decisions for glossary persistence."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Sequence

from core.terms.common_word_risk import (
    CommonWordRiskReport,
    check_rules,
    rules_digest,
)
from core.terms.matching import Rule

logger = logging.getLogger(__name__)


class RiskConfirmationRequired(ValueError):
    def __init__(self, report: CommonWordRiskReport):
        super().__init__("需要常用词风险确认" if report.status == "complete"
                         else "常用词检查未完成，需要本次明确决定")
        self.report = report


@dataclass
class SaveDecision:
    report: CommonWordRiskReport
    operation: str
    target: str
    consumed: bool = False
    original_rules_digest: str = ""
    disabled_rows: tuple[int, ...] = ()

    @property
    def input_rules_digest(self) -> str:
        return self.original_rules_digest or self.report.rules_digest


def prepare_rules(rules: Sequence[Rule], decision: SaveDecision | None) -> list[Rule]:
    """Clone candidates and apply only the warning dialog's selected row changes."""
    prepared = [Rule(rule.source, rule.target, rule.enable) for rule in rules]
    if decision is None:
        return prepared

    current_digest = rules_digest(rules)
    if decision.disabled_rows and current_digest == decision.input_rules_digest:
        risk_rows = {risk.row_index for risk in decision.report.risks}
        if any(type(index) is not int or index not in risk_rows for index in decision.disabled_rows):
            raise ValueError("常用词确认已失效，请重新检查并保存")
        if any(index < 0 or index >= len(prepared) for index in decision.disabled_rows):
            raise ValueError("常用词确认已失效，请重新检查并保存")
        for index in decision.disabled_rows:
            prepared[index].enable = False
        if rules_digest(prepared) != decision.report.rules_digest:
            raise ValueError("常用词确认已失效，请重新检查并保存")
        return prepared

    if current_digest == decision.report.rules_digest:
        return prepared
    raise ValueError("常用词确认已失效，请重新检查并保存")


def validate_save(rules: Sequence[Rule], operation: str, target: str,
                  decision: SaveDecision | None = None, *, consume: bool = True
                  ) -> CommonWordRiskReport:
    prepared = prepare_rules(rules, decision)
    report = check_rules(prepared)
    if decision is not None:
        if (decision.consumed or decision.operation != operation or decision.target != target
                or decision.report != report):
            raise ValueError("常用词确认已失效，请重新检查并保存")
        if consume:
            decision.consumed = True
    elif report.status != "complete" or report.risks:
        raise RiskConfirmationRequired(report)
    logger.info("常用词保存检查 | operation=%s status=%s rules=%s risks=%s version=%s",
                operation, report.status, len(prepared), len(report.risks), report.lexicon_version)
    return report


def commit_glossary(manager, rules: Sequence[Rule], decision: SaveDecision | None,
                    *, replace_failed: bool = False) -> None:
    """Check before exposing candidates; roll back memory on any write failure."""
    candidates = prepare_rules(rules, decision)
    validate_save(candidates, "save", manager.default_path, decision, consume=False)
    if manager.load_failed and not replace_failed:
        raise ValueError("词表加载失败，已进入只读模式")
    snapshot, failed = manager.items, manager.load_failed
    manager.set_items(candidates)
    manager._auto_load_failed = False
    manager._save_decision = decision
    try:
        manager.auto_save()
    except Exception:
        manager.set_items(snapshot)
        manager._auto_load_failed = failed
        raise
    finally:
        manager._save_decision = None


def finalize_save_decision(rules: Sequence[Rule], operation: str, target: str, *,
                           initial_report: CommonWordRiskReport, original_digest: str,
                           disabled_rows: Sequence[int] = ()) -> SaveDecision:
    """Build the single-use decision after the user has answered the risk question.

    Shared by the Qt warning dialog and the WinUI host: ``initial_report`` and
    ``original_digest`` describe the rules the user was shown, ``disabled_rows`` are the
    risky rows the user chose to switch off. Any change of the rules or of the common-word
    lexicon in between invalidates the answer.
    """
    disabled = tuple(sorted(disabled_rows))
    if rules_digest(rules) != original_digest:
        raise ValueError("规则草稿已变化，请重新检查并保存")
    candidates = [Rule(rule.source, rule.target, rule.enable) for rule in rules]
    for index in disabled:
        if index < 0 or index >= len(candidates):
            raise ValueError("常用词确认已失效，请重新检查并保存")
        candidates[index].enable = False
    final_report = check_rules(candidates)
    if (final_report.status != initial_report.status
            or final_report.lexicon_version != initial_report.lexicon_version
            or final_report.lexicon_digest != initial_report.lexicon_digest):
        raise ValueError("词表已变化，请重新检查并保存")
    decision = SaveDecision(final_report, operation, target,
                            original_rules_digest=original_digest, disabled_rows=disabled)
    validate_save(rules, operation, target, decision, consume=False)
    return decision
