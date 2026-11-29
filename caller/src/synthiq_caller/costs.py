"""What the calls cost, summed only from the costs the calls' own traces state.

The amount of each call is on its run (``record.provider_meta``, ``traces/meta.py``).
Here they are added up, under these rules:

- Only known costs are summed. A call with no cost is counted as *not costed*, with its
  reason; it is never a 0, so a total never looks cheaper because a cost went missing.
- Units are never converted or mixed: USD, cents and credits are separate totals.
- Every total says "n of N costed" (N is the calls in the group).
- Nothing is called exact. A cost the provider marks as incomplete (``cost_final`` False)
  is counted as partial, and the total is then a lower bound. No provider documents when a
  cost becomes final, so ``cost_final`` is ``None`` almost everywhere, and that is shown as
  "finality not stated".
- A run stored before cost was read has no cost keys: it is not costed, with that reason.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

OLD_COST = "not recorded for this run (it was stored before cost was read from the trace)"
NO_REASON = "no reason recorded"
MAX_REASONS = 8
OTHER_REASONS = "other reasons (more than the label lists)"
UNIT_NAMES = {"usd": "USD", "cents": "cents", "credits": "credits"}


def _amount(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _show(unit: str, value: Decimal) -> str:
    # "USD 0.75", "70 cents": the unit is never dropped and never converted.
    return f"USD {_amount(value)}" if unit == "usd" else f"{_amount(value)} {unit}"


@dataclass
class UnitTotal:
    amount: Decimal = Decimal(0)
    costed: int = 0
    partial: int = 0
    final: int = 0
    not_stated: int = 0


@dataclass
class CostTally:
    calls: int = 0
    totals: dict[str, UnitTotal] = field(default_factory=dict)
    reasons: dict[str, int] = field(default_factory=dict)

    @property
    def costed(self) -> int:
        return sum(t.costed for t in self.totals.values())

    def add(self, meta: dict[str, Any]) -> None:
        self.calls += 1
        amount = meta.get("cost_amount")
        unit = meta.get("cost_unit")
        known = (
            "cost_amount" in meta
            and isinstance(amount, int | float)
            and not isinstance(amount, bool)
            and unit in UNIT_NAMES
        )
        if not known:
            reason = str(meta.get("cost_unknown_reason") or "") if "cost_amount" in meta else ""
            self.note_reason(reason or (NO_REASON if "cost_amount" in meta else OLD_COST), 1)
            return
        total = self.totals.setdefault(str(unit), UnitTotal())
        total.amount += Decimal(str(amount))
        total.costed += 1
        final = meta.get("cost_final")
        if final is False:
            total.partial += 1
        elif final is True:
            total.final += 1
        else:
            total.not_stated += 1

    def note_reason(self, reason: str, count: int) -> None:
        if reason not in self.reasons and len(self.reasons) >= MAX_REASONS:
            reason = OTHER_REASONS
        self.reasons[reason] = self.reasons.get(reason, 0) + count

    def merge(self, other: CostTally) -> None:
        self.calls += other.calls
        for unit, one in other.totals.items():
            mine = self.totals.setdefault(unit, UnitTotal())
            mine.amount += one.amount
            mine.costed += one.costed
            mine.partial += one.partial
            mine.final += one.final
            mine.not_stated += one.not_stated
        for reason, count in other.reasons.items():
            self.note_reason(reason, count)

    def text(self) -> str:
        """One line: each unit's total and how many calls it covers; what is not costed."""
        if not self.calls:
            return "no calls"
        missing = self.calls - self.costed
        reasons = "; ".join(f"{r} [{n}]" for r, n in self.reasons.items())
        if not self.totals:
            return f"no cost known for any of {self.calls} call(s) ({reasons})"
        parts = []
        for unit in sorted(self.totals):
            t = self.totals[unit]
            line = f"{_show(unit, t.amount)} from {t.costed} of {self.calls} costed"
            notes = []
            if t.partial:
                notes.append(f"{t.partial} partial (understated)")
            if t.not_stated:
                notes.append(f"finality not stated for {t.not_stated}")
            if t.final:
                notes.append(f"{t.final} stated final")
            if notes:
                line += " (" + ", ".join(notes) + ")"
            if t.partial:
                line += ", a lower bound, not exact"
            parts.append(line)
        text = "; ".join(parts)
        if missing > 0:
            text += f"; {missing} not costed ({reasons})" if reasons else f"; {missing} not costed"
        return text

    def to_json(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "costed": self.costed,
            "not_costed": self.calls - self.costed,
            "totals": [
                {
                    "unit": unit,
                    "amount": float(t.amount),
                    "costed": t.costed,
                    "partial": t.partial,
                    "final_stated": t.final,
                    "final_not_stated": t.not_stated,
                }
                for unit, t in sorted(self.totals.items())
            ],
            "unknown_reasons": [{"reason": r, "calls": n} for r, n in self.reasons.items()],
            "text": self.text(),
        }
