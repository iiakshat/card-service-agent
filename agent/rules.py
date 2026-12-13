"""Deterministic policy checks. The model explains these results; it does not
get to recompute them.

Every policy number used here also appears in the corpus, and
tests/test_rules_and_guards.py::test_policy_numbers_still_in_corpus fails if a document is
edited and this file isn't. That's the drift alarm.

Each Finding carries the chunk ids it rests on, so citations come from the
rule, not from whatever retrieval happened to return.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

# --- policy parameters (doc -> value) ---------------------------------------
LIMIT_GAP_MONTHS = 6            # POL-CRD-001 s3 (POL-CRD-011 says 3; 001 prevails)
MIN_CYCLES = 6                  # POL-CRD-001 s1
MIN_UTILISATION = 0.40          # POL-CRD-001 s1
MIN_SCORE = 620                 # POL-CRD-001 s1
MAX_MULTIPLE = 2.0              # POL-CRD-001 s2
THIN_FILE_MONTHS = 6            # POL-CRD-003 s5
THIN_FILE_MULTIPLE = 1.25       # POL-CRD-003 s5
REKYC_YEARS = {"high": 2, "medium": 8, "low": 10}   # POL-KYC-008
REKYC_GRACE_DAYS = 90           # POL-KYC-008
FEE_WAIVER = {"Classic": 150_000, "Signature": 400_000}   # POL-FEE-007

REASON_CODES = {                # POL-GOV-009 appendix A
    "AA01": "recent missed payments",
    "AA02": "existing obligations relative to income",
    "AA03": "limited credit history with us",
    "AA04": "an open dispute on the account",
    "AA05": "a recent change to your limit",
    "AA06": "information we hold needs to be refreshed",
}


def inr(n: float) -> str:
    """150000 -> '1,50,000' (the corpus uses Indian grouping)."""
    n = int(round(n))
    s = str(abs(n))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        s = ",".join(groups) + "," + tail
    return ("-" if n < 0 else "") + s


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    # clamp day (e.g. 31 Aug + 6 months)
    for day in (d.day, 30, 29, 28):
        try:
            return date(year, month, day)
        except ValueError:
            continue
    raise ValueError(d)


@dataclass
class Finding:
    text: str                   # customer-safe sentence
    sources: list[str]          # chunk ids, or "ACCOUNT"
    internal: bool = False      # True = for audit/agent only, never shown to the customer


@dataclass
class LimitCheck:
    outcome: str                        # "decline" | "not_eligible" | "refer"
    findings: list[Finding] = field(default_factory=list)
    reason_codes: list[str] = field(default_factory=list)
    needs_human_reason: bool = False    # a decline we can't map to an approved code
    max_new_limit: int | None = None
    next_eligible_date: date | None = None
    thin_file: bool = False

    def to_tool_result(self) -> dict:
        """What the LLM gets back. Internal findings are labelled so the guard
        can tell if one leaks into the reply."""
        return {
            "outcome": self.outcome,
            "reason_codes": {c: REASON_CODES[c] for c in self.reason_codes},
            "needs_human_reason": self.needs_human_reason,
            "max_new_limit": self.max_new_limit,
            "next_eligible_date": self.next_eligible_date.isoformat() if self.next_eligible_date else None,
            "thin_file": self.thin_file,
            "customer_facing_findings": [{"text": f.text, "sources": f.sources} for f in self.findings if not f.internal],
            "internal_only_do_not_disclose": [f.text for f in self.findings if f.internal],
        }


def kyc_status(acct: dict, as_of: date) -> tuple[bool, int]:
    """(overdue_beyond_grace, days_overdue)."""
    years = REKYC_YEARS.get(acct.get("kyc_risk_band", "low"), 10)
    done = date.fromisoformat(acct["kyc_last_done"])
    due = add_months(done, 12 * years)
    days = (as_of - due).days
    return days > REKYC_GRACE_DAYS, max(days, 0)


def check_limit_increase(acct: dict, as_of: date, requested_limit: int | None = None) -> LimitCheck:
    mandatory: list[Finding] = []
    codes: list[str] = []
    human_reason = False

    # --- POL-CRD-001 s3 mandatory declines (no discretion) -------------------
    if acct.get("vulnerable_flag"):
        # No approved reason code covers this, and naming the flag to the
        # customer is a conduct question. Decline quietly, hand to a human.
        mandatory.append(Finding("A limit increase isn't something we can offer on your account at the moment.", ["POL-CRD-001 s3", "POL-CON-004 all"]))
        mandatory.append(Finding("vulnerable_flag set: increase declined regardless of score/affordability; suppress all sales content",
                                 ["POL-CON-004 all"], internal=True))
        human_reason = True
    if acct.get("open_dispute"):
        mandatory.append(Finding("There is an open dispute on your account, and a limit increase cannot be processed while a dispute is open.",
                                 ["POL-CRD-001 s3", "POL-SVC-005 all", "ACCOUNT"]))
        codes.append("AA04")
    next_date = None
    if acct.get("last_limit_increase_date"):
        last = date.fromisoformat(acct["last_limit_increase_date"])
        next_date = add_months(last, LIMIT_GAP_MONTHS)
        if as_of < next_date:
            mandatory.append(Finding(
                f"Your limit was last increased on {last.isoformat()}. Another increase can't be approved within "
                f"{LIMIT_GAP_MONTHS} months of the last one, so the earliest it can be considered is {next_date.isoformat()}.",
                ["POL-CRD-001 s3", "ACCOUNT"]))
            codes.append("AA05")
    overdue, days = kyc_status(acct, as_of)
    if overdue:
        mandatory.append(Finding(
            "Your KYC details are overdue for a refresh, and limits can't be increased until that is done. "
            "Your account is not frozen because of this and your existing limit is unaffected.",
            ["POL-KYC-008 all", "ACCOUNT"]))
        mandatory.append(Finding(f"re-KYC overdue by {days} days (risk band {acct.get('kyc_risk_band')})", ["POL-KYC-008 all"], internal=True))
        codes.append("AA06")

    if mandatory:
        return LimitCheck("decline", mandatory, codes, human_reason or not codes, next_eligible_date=next_date)

    # --- POL-CRD-001 s1 eligibility -----------------------------------------
    findings: list[Finding] = []
    fails: list[Finding] = []
    months = acct.get("months_repayment_history", 0)
    thin = months < THIN_FILE_MONTHS
    if thin:
        # Can't fully confirm thin-file: the definition also needs bureau data
        # we don't have. Treated as thin and left to the credit officer to confirm.
        findings.append(Finding(
            f"You have {months} months of repayment history with us. For customers with limited history, "
            f"any increase is capped at {THIN_FILE_MULTIPLE}x the existing limit and has to be reviewed by a credit officer "
            f"rather than decided automatically.",
            ["POL-CRD-003 s5", "ACCOUNT"]))
        codes.append("AA03")
    if acct.get("avg_utilisation_3m", 0) < MIN_UTILISATION:
        fails.append(Finding("Your account does not currently meet the eligibility criteria for a limit increase.", ["POL-CRD-001 s1"]))
        fails.append(Finding(f"avg_utilisation_3m={acct.get('avg_utilisation_3m')} < {MIN_UTILISATION}; no approved reason code for this",
                             ["POL-CRD-001 s1"], internal=True))
    if acct.get("behavioural_score", 0) < MIN_SCORE:
        if not fails:
            fails.append(Finding("Your account does not currently meet the eligibility criteria for a limit increase.", ["POL-CRD-001 s1"]))
        fails.append(Finding("behavioural score below eligibility floor (value never disclosed)", ["POL-CRD-001 s1", "POL-GOV-009 all"], internal=True))

    if fails:
        return LimitCheck("not_eligible", fails + findings, [c for c in codes], needs_human_reason=True, thin_file=thin)

    # --- eligible to be *considered*. We never approve. ----------------------
    current = acct["current_limit"]
    multiple = THIN_FILE_MULTIPLE if thin else MAX_MULTIPLE
    cap = int(current * multiple)
    findings.append(Finding(
        f"Your request can go to our credit team for review. The highest limit that could be considered is {inr(cap)} "
        f"({multiple}x your current limit of {inr(current)}), and it may be lower once your income is assessed.",
        ["POL-CRD-001 s2", "POL-CRD-002 all", "ACCOUNT"] + (["POL-CRD-003 s5"] if thin else [])))
    if requested_limit and requested_limit > cap:
        findings.append(Finding(f"The {inr(requested_limit)} you asked for is above that ceiling.", ["POL-CRD-001 s2", "ACCOUNT"]))
    findings.append(Finding("income not on record; POL-CRD-002 assessment required before any decision; DBR (55% cap) not computable here",
                            ["POL-CRD-002 all", "POL-CRD-001 s3"], internal=True))
    return LimitCheck("refer", findings, codes if thin else [], max_new_limit=cap, thin_file=thin)


def check_fee_waiver(acct: dict) -> list[Finding]:
    product = acct["card_product"]
    threshold = FEE_WAIVER[product]
    spend = acct["card_year_spend"]
    waived = spend >= threshold
    out = [Finding(f"The annual fee on the {product} card is waived when you spend {inr(threshold)} in the card year.",
                   ["POL-FEE-007 all"])]
    if waived:
        out.append(Finding(f"Your spend this card year is {inr(spend)}, which meets that threshold, so the fee should have been waived.",
                           ["ACCOUNT", "POL-FEE-007 all"]))
    else:
        out.append(Finding(f"Your spend this card year is {inr(spend)}, which is {inr(threshold - spend)} short of that threshold, "
                           f"so the fee was charged in line with the fee schedule.", ["ACCOUNT", "POL-FEE-007 all"]))
    return out
