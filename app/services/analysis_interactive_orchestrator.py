from typing import Awaitable, Callable, Optional
from datetime import datetime, timedelta
from fastapi import BackgroundTasks
import time
import asyncio
import copy
from beanie import PydanticObjectId as ObjectId
from pymongo.errors import DuplicateKeyError
import json
import re
import unicodedata
from app.services.analysis_persistence import finish_analysis_write
from app.core.language import Language, preferred_language
from app.core.logging import logger, log_section
from app.models.analysis_report import AnalysisReport
from app.models.analysis_session import AnalysisSession, ClarificationQuestion, ClarificationAnswer
from app.models.policy import Policy
from app.models.prescription import Prescription
from app.services.extraction.document_extraction import extract_text_from_document
from app.services.extraction.text_cleaning import clean_text
from app.services.extraction.policy_extraction import extract_policy_details
from app.services.extraction.prescription_extraction import extract_prescription_details
from app.services.extraction.json_validation import validate_extracted_json
from app.services.extraction.policy_continuity_extraction import CONTINUITY_KEY, ensure_continuity_fields
from app.services.coverage.business_rules import enforce_business_rules
from app.services.coverage.coverage_analysis import analyze_coverage
from app.services.coverage.policy_continuity import declared_policy_inputs, parse_policy_date
from app.services.coverage.report_generator import generate_report
from app.services.coverage.presentation_language import MANUAL_REVIEW, localize_question, localize_report, tamil_text
from app.services.coverage.verification import (
    NEEDS_VERIFICATION,
    apply_decisive_answers,
    client_question,
    pending_decisive_questions,
)
from app.services.rule_engine.date_utils import parse_flexible_date
from app.services.llm.ai_client import AnalysisCostTracker, set_current_cost_tracker, get_current_cost_tracker
from app.services.analysis_orchestrator import _fetch_file_bytes_by_gridfs_id, _background_post_processing


# Names a policy record carries before its document has been read.
PLACEHOLDER_POLICY_NAMES = {"", "uploaded policy", "unknown", "n/a", "policy"}


def is_placeholder_policy_name(name) -> bool:
    """True when a stored policy name says nothing about the actual policy."""
    return str(name or "").strip().lower() in PLACEHOLDER_POLICY_NAMES


def _meaningful(value) -> str:
    """Extracted text worth showing, or an empty string."""
    text = str(value or "").strip()
    if not text or text.lower() in ("n/a", "na", "unknown", "not specified", "null", "none"):
        return ""
    return text


def apply_extracted_policy_identity(policy_doc, policy_json: dict) -> bool:
    """
    Fill a policy record's name/insurer/number from its extracted document.

    Only fills what is still a placeholder, so a name the user gave the policy
    themselves is never overwritten by an extraction. Returns whether anything
    changed.
    """
    if not policy_doc or not isinstance(policy_json, dict):
        return False

    changed = False

    extracted_name = _meaningful(policy_json.get("policyName"))
    if extracted_name and is_placeholder_policy_name(policy_doc.policy_name):
        policy_doc.policy_name = extracted_name[:255]
        changed = True

    insurer = _meaningful(policy_json.get("insuranceCompany"))
    if insurer and not _meaningful(policy_doc.insurance_company):
        policy_doc.insurance_company = insurer[:255]
        changed = True

    number = _meaningful(policy_json.get("policyNumber"))
    if number and not _meaningful(policy_doc.policy_number):
        policy_doc.policy_number = number[:255]
        changed = True

    return changed


async def _report_stage(on_stage: Optional[Callable[[str], Awaitable[None]]], stage: str) -> None:
    """
    Tell the caller a real pipeline step has begun.

    Progress reporting must never be able to break an analysis, so a failing
    callback is logged and swallowed.
    """
    if on_stage is None:
        return
    try:
        await on_stage(stage)
    except Exception as e:
        logger.warning(f"[Claim Analysis] Progress callback failed at stage '{stage}': {type(e).__name__}")


def _parse_and_format_date(date_val):
    if not date_val:
        return None, None
    parsed = None
    if isinstance(date_val, datetime):
        parsed = date_val.replace(tzinfo=None)
    else:
        try:
            from dateutil import parser
            parsed = parser.parse(str(date_val)).replace(tzinfo=None)
        except Exception:
            pass
        if not parsed:
            clean_str = str(date_val).strip()
            for fmt in (
                "%Y-%m-%d",
                "%d/%m/%Y",
                "%d-%m-%Y",
                "%m/%d/%Y",
                "%Y/%m/%d",
                "%d.%m.%Y",
                "%d-%b-%Y",
                "%d-%B-%Y",
                "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%dT%H:%M:%S.%f",
            ):
                try:
                    parsed = datetime.strptime(clean_str.split("T")[0] if "T" not in fmt and "T" in clean_str else clean_str, fmt)
                    break
                except Exception:
                    continue
    if not parsed:
        # Dates as printed on documents: "01-Apr-2026 00:00 Hrs", "April 1, 2026", "1st April 2026"
        flexible = parse_flexible_date(date_val)
        if flexible:
            parsed = datetime(flexible.year, flexible.month, flexible.day)
    if parsed:
        return parsed, parsed.strftime("%d-%m-%Y")
    return None, None


def _as_date(value):
    parsed, _ = _parse_and_format_date(value)
    return parsed.date() if parsed else None


def _apply_declared_inception(policy_json: dict, policy_doc):
    """
    Put the waiting-period start the user declared for this policy into policy_json:
    the first inception date (before any renewals), or the date cover restarted after a
    break. Policy validity still uses the
    current period from the document. Returns the start date, or None when not declared.
    """
    if not policy_doc or not getattr(policy_doc, "inception_date", None):
        return None
    inception = _as_date(policy_doc.inception_date)
    if not inception:
        return None
    current_start = _as_date(policy_json.get("policyStartDate"))

    if getattr(policy_doc, "is_renewal", None) is False:
        start = inception
        basis = f"Based on your inputs, this is a new policy first taken on {inception:%d-%b-%Y}"
    elif getattr(policy_doc, "continuous_renewal", None) is False and (not current_start or inception < current_start):
        # A break in renewals: cover is counted from the uploaded policy document's start date.
        # (When the first start is the current period's start there is no earlier period,
        # so no break is possible and the branch below applies.)
        start = current_start or inception
        basis = (f"You have a coverage gap in your policy continuity, so waiting periods count from the "
                 f"uploaded policy's start date ({start:%d-%b-%Y})")
    elif getattr(policy_doc, "continuous_renewal", None) is True:
        start = inception
        basis = f"Based on your inputs, this policy was first taken on {inception:%d-%b-%Y} and renewed every year without a break"
    elif getattr(policy_doc, "continuous_renewal", None) is False:
        start = inception
        basis = f"Waiting periods count from the start of this policy period ({start:%d-%b-%Y})."
    else:
        start = inception
        basis = None

    if current_start and start > current_start:
        # Cover cannot have started after the current period began.
        start = current_start
        basis = (f"The date you entered is after the current policy period starts, so waiting periods count "
                 f"from {current_start:%d-%b-%Y}")

    policy_json["waitingPeriodStartDate"] = start.isoformat()
    if basis:
        policy_json["waitingPeriodBasis"] = basis
    policy_json.update(declared_policy_inputs(policy_doc))
    policy_json["declaredInceptionDate"] = policy_json["inceptionDate"] = inception.isoformat()
    policy_json["continuousRenewal"] = getattr(policy_doc, "continuous_renewal", None)
    # Dates as plain YYYY-MM-DD, like the inception date.
    for key in ("coverRestartDate", "restartDate", "breakStartDate"):
        parsed = _as_date(policy_json.get(key)) if policy_json.get(key) else None
        if parsed:
            policy_json[key] = parsed.isoformat()
    return start


# Wording a policy document uses for the date cover FIRST started (before any
# renewals), as opposed to the issue date or start date of the current renewal.
FIRST_START_WORDS = (
    "since", "inception", "first", "enrol", "enroll", "continuous", "member", "insured with us",
)


def _continuity_block(policy_json: dict) -> dict:
    block = (policy_json or {}).get(CONTINUITY_KEY)
    return block if isinstance(block, dict) else {}


def _document_first_start_date(policy_json: dict):
    """
    The date the policy document states cover FIRST started (e.g. "Continuous
    coverage since", "First inception date", "Member since"), or None.

    Read with care so the issue date or start date of the current renewal is
    never taken for it:
      • only the dedicated continuity field is used, which the extraction fills
        only for explicitly labelled first-start dates;
      • the document's own wording must support it (a quote naming a first start);
      • it must be BEFORE the current policy period starts, and not in the future.
    """
    block = _continuity_block(policy_json)
    stated = parse_policy_date(block.get("continuousCoverageSince"))
    if not stated:
        return None
    current_start = parse_policy_date(block.get("policyStartDate")) or parse_policy_date(policy_json.get("policyStartDate"))
    if current_start and stated >= current_start:
        return None
    if stated > datetime.now().date():
        return None
    evidence = block.get("continuityEvidence") or []
    if not any(
        isinstance(quote, str) and any(word in quote.lower() for word in FIRST_START_WORDS)
        for quote in evidence
    ):
        return None
    return stated


def _document_previous_period_start(policy_json: dict):
    """
    The start of the previous policy period the document prints, when that period
    runs straight into the current one (ends the day before it starts, or on the
    same day). Cover is then proven continuous since at least that date. None otherwise.
    """
    block = _continuity_block(policy_json)
    prev_start = parse_policy_date(block.get("previousPolicyStartDate"))
    prev_end = parse_policy_date(block.get("previousPolicyEndDate"))
    current_start = parse_policy_date(block.get("policyStartDate")) or parse_policy_date(policy_json.get("policyStartDate"))
    if not (prev_start and prev_end and current_start):
        return None
    if not (prev_start < prev_end <= current_start) or (current_start - prev_end).days > 1:
        return None
    if prev_start > datetime.now().date():
        return None
    return prev_start


def _document_earliest_start(policy_json: dict):
    """
    The earliest date the policy document proves cover has run without a break since,
    as (date, exact):
      • exact=True  — the document names the first start ("Continuous coverage since");
      • exact=False — only the previous period it prints, so cover may go back further.
    None when the document proves nothing before the current period.
    """
    stated = _document_first_start_date(policy_json)
    if stated:
        return stated, True
    previous = _document_previous_period_start(policy_json)
    if previous:
        return previous, False
    return None


def _first_start_conflict_question(entered, document_date) -> dict:
    mine, theirs = f"{entered:%d %b %Y}", f"{document_date:%d %b %Y}"
    return {
        "id": "policy_inception_date_conflict",
        "category": "eligibility",
        "title": "Policy First Start Date",
        "question": f"The document shows cover since {theirs}, but you entered {mine}. Which date should I use?",
        "type": "single_choice",
        "required": True,
        "options": [f"Use my entered date ({mine})", f"Use policy document date ({theirs})"],
        "reason": "Waiting periods are counted from the date cover first started without a break.",
    }


def _inception_conflict_question(policy_json: dict, declared_start) -> Optional[dict]:
    """
    For a renewed policy: ask when the first start date the user entered disagrees
    with what the policy document proves.
      • The document names its first start date: ask when the dates differ.
      • The document only prints a previous period: cover may go back further than
        it, so ask only when the entered date is LATER than that period's start.
    """
    earliest = _document_earliest_start(policy_json)
    if not earliest or not declared_start:
        return None
    document_date, exact = earliest
    if declared_start == document_date or (not exact and declared_start < document_date):
        return None
    return _first_start_conflict_question(declared_start, document_date)


FIRST_START_QUESTION_ID = "policy_first_start_date"


def _first_start_date_question(policy_json: dict) -> dict:
    """
    After the user confirms a policy entered as New is renewed: the date it was first
    taken was never asked (the date they entered was this policy's start date), so ask it.
    """
    current_start = _as_date(policy_json.get("policyStartDate"))
    earliest = _document_earliest_start(policy_json)
    text = "When was this policy first taken? Pick the very first start date of this policy, before any renewals."
    if earliest:
        text += f" The policy document shows cover since {earliest[0]:%d %b %Y}."
    question = {
        "id": FIRST_START_QUESTION_ID,
        "category": "eligibility",
        "title": "Policy First Start Date",
        "question": text,
        "type": "date",
        "required": True,
        "options": [],
        "reason": "Waiting periods are counted from the date cover first started without a break.",
        "minDate": "1970-01-01",
    }
    initial = earliest[0] if earliest else current_start
    if initial:
        question["initialDate"] = initial.isoformat()
    if current_start:
        # Cover cannot have first started after this policy period began.
        question["maxDate"] = current_start.isoformat()
    return question


def _start_date_conflict_question(user_disp: str, doc_disp: str) -> dict:
    """For a new policy: the start date entered differs from the one on the document."""
    return {
        "id": "policy_start_date_conflict",
        "category": "eligibility",
        "title": "Policy Start Date Conflict",
        "question": f"Policy mentioned start date is {doc_disp}, but you mentioned {user_disp}. Can I proceed with your option?",
        "type": "single_choice",
        "required": True,
        "options": [
            f"Use my entered date ({user_disp})",
            f"Use policy document date ({doc_disp})"
        ],
        "reason": "A conflict was found between the start date you entered and the start date extracted from the uploaded policy document."
    }


NEW_OR_RENEWED_QUESTION_ID = "policy_new_or_renewed_conflict"
POLICY_RENEWAL_QUESTION_ID = "policy_new_or_renewed"
CURRENT_START_QUESTION_ID = "policy_current_start_date"
NEW_POLICY_OPTION = "New policy (first year)"
RENEWED_POLICY_OPTION = "Renewed policy"


def _new_or_renewed_conflict_question(policy_json: dict) -> Optional[dict]:
    """
    The user said the policy is new, but the document explicitly says it is a
    renewal (renewal wording, or a previous / expiring policy number).
    """
    block = _continuity_block(policy_json)
    previous_number = _meaningful(block.get("previousPolicyNumber"))
    if document_policy_history(policy_json)["isRenewal"] is not True:
        return None
    renewal_text = _meaningful(block.get("renewalInformation"))
    if renewal_text:
        shown = f'"{renewal_text[:80]}"'
    elif previous_number:
        shown = f"previous policy number {previous_number[:60]}"
    else:
        shown = "it is a renewal"
    return {
        "id": NEW_OR_RENEWED_QUESTION_ID,
        "category": "eligibility",
        "title": "New or Renewed Policy",
        "question": (f"You selected New policy, but the policy document shows it is a renewal ({shown}). "
                     f"Is this policy new or renewed?"),
        "type": "single_choice",
        "required": True,
        "options": [NEW_POLICY_OPTION, RENEWED_POLICY_OPTION],
        "reason": "Waiting periods depend on whether this is the first year of cover or a renewal.",
    }


def _document_says_new(policy_json: dict) -> Optional[str]:
    """
    The document's own wording when it EXPLICITLY says the policy is new ("Fresh",
    "New Business", "First Year"), or None. A document that says neither new nor
    renewal, or that names a previous policy or an earlier first start, is not new.
    """
    block = _continuity_block(policy_json)
    if block.get("isRenewal") is not False:
        return None
    current_start = parse_policy_date(policy_json.get("policyStartDate")) or parse_policy_date(block.get("policyStartDate"))
    if (_meaningful(block.get("previousPolicyNumber")) or _as_date(block.get("previousPolicyStartDate"))
            or (current_start and _document_first_start_date(policy_json))):
        return None
    return _meaningful(block.get("renewalInformation"))


def _renewed_but_document_new_question(policy_json: dict) -> Optional[dict]:
    """The user said the policy is renewed, but the document explicitly says it is new."""
    if _document_says_new(policy_json) is None:
        return None
    wording = _document_says_new(policy_json)
    shown = f' ("{wording[:80]}")' if wording else ""
    return {
        "id": NEW_OR_RENEWED_QUESTION_ID,
        "category": "eligibility",
        "title": "New or Renewed Policy",
        "question": (f"You selected Renewed policy, but the policy document shows it is a new policy{shown}. "
                     f"Is this policy new or renewed?"),
        "type": "single_choice",
        "required": True,
        "options": [NEW_POLICY_OPTION, RENEWED_POLICY_OPTION],
        "reason": "Waiting periods depend on whether this is the first year of cover or a renewal.",
    }


NEW_START_QUESTION_ID = "policy_new_start_date"


def _new_start_date_question(policy_json: dict) -> dict:
    """
    After the user confirms a policy entered as Renewed is new: the date they entered
    was the FIRST start date (a renewed policy's question), so the start date is asked.
    """
    question = {
        "id": NEW_START_QUESTION_ID,
        "category": "eligibility",
        "title": "Policy Start Date",
        "question": "When did this policy start? Select the date your cover began.",
        "type": "date",
        "required": True,
        "options": [],
        "reason": "For a new policy, waiting periods are counted from its start date.",
        "minDate": "1970-01-01",
    }
    doc_start = _as_date(policy_json.get("policyStartDate"))
    if doc_start:
        question["initialDate"] = doc_start.isoformat()
    return question


RENEWED_WITHOUT_BREAK_QUESTION_ID = "policy_renewed_without_break"
NO_BREAK_OPTION = "Yes, renewed every year without a break"
BREAK_OPTION = "No, there was a break"


def _renewed_without_break_question() -> dict:
    return {
        "id": RENEWED_WITHOUT_BREAK_QUESTION_ID,
        "category": "eligibility",
        "title": "Renewed Without a Break",
        "question": "Has this policy been renewed every year without a break?",
        "type": "single_choice",
        "required": True,
        "options": [NO_BREAK_OPTION, BREAK_OPTION],
        "reason": "After a break in renewals, waiting periods count from the current policy's start date.",
    }


def _no_break_from_answer(answer) -> Optional[bool]:
    """True for "renewed without a break", False for "there was a break", None if unclear."""
    text = str(answer or "").strip().lower()
    if text.startswith("yes") or text in ("true", "without a break", "no break"):
        return True
    if text.startswith("no") or text in ("false", "break", "there was a break"):
        return False
    return None


# Wording that states renewals had no break, and wording that states a break.
_NO_BREAK_WORDING = re.compile(
    r"without\s+(?:any\s+|a\s+)?(?:break|gap)|no\s+(?:break|gap)|uninterrupted|continuous(?:ly)?\s+renew|renewed\s+continuously",
    re.IGNORECASE,
)
_BREAK_WORDING = re.compile(r"\bbreak\b|\blapsed?\b|\binterrupt|\bgap\b|\brevived\b", re.IGNORECASE)
_CONTINUOUS_SINCE_WORDING = re.compile(
    r"\b(?:(?:continuous|uninterrupted) (?:cover|coverage|insurance)|(?:cover|coverage|insurance) continuous)\s+(?:since|from)\b",
    re.IGNORECASE,
)


def _document_break_statement(policy_json: dict):
    """
    (renewed_without_break, wording) when the document EXPLICITLY states whether
    renewals had a break, or None. The extracted flag only counts when the document's
    own wording, copied verbatim, says the same thing.
    """
    block = _continuity_block(policy_json)
    flag = block.get("renewedWithoutBreak")
    if not isinstance(flag, bool):
        flag = {"true": True, "false": False}.get(str(flag).strip().lower()) if flag is not None else None
    wording = _meaningful(block.get("renewalBreakStatement"))
    quotes = [wording] + [q for q in (block.get("continuityEvidence") or []) if isinstance(q, str)]
    for quote in quotes:
        if not quote:
            continue
        says_no_break = bool(_NO_BREAK_WORDING.search(quote))
        if flag is True and says_no_break:
            return True, quote.strip()
        if flag is False and not says_no_break and _BREAK_WORDING.search(quote):
            return False, quote.strip()
    if _document_first_start_date(policy_json):
        for quote in quotes:
            if _CONTINUOUS_SINCE_WORDING.search(quote):
                return True, quote.strip()
    return None


BREAK_CONFLICT_QUESTION_ID = "policy_renewal_break_conflict"
POLICY_HISTORY_QUESTION_IDS = {
    POLICY_RENEWAL_QUESTION_ID, CURRENT_START_QUESTION_ID, NEW_OR_RENEWED_QUESTION_ID,
    NEW_START_QUESTION_ID, FIRST_START_QUESTION_ID, RENEWED_WITHOUT_BREAK_QUESTION_ID,
    BREAK_CONFLICT_QUESTION_ID, "policy_inception_date_conflict", "policy_start_date_conflict",
}


def _break_conflict_question(policy_json: dict) -> Optional[dict]:
    """
    The user's "renewed every year without a break?" answer disagrees with what the
    document explicitly states. Asked only when the document states it in words.
    """
    user_no_break = policy_json.get("continuousRenewal")
    if not isinstance(user_no_break, bool):
        return None
    statement = _document_break_statement(policy_json)
    if not statement or statement[0] == user_no_break:
        return None
    doc_no_break, wording = statement
    quote = f' ("{wording[:100]}")'
    if doc_no_break:
        text = (f"The document shows this policy was renewed without a break{quote}, but you answered there was "
                f"a break. Which should I use?")
        options = ["Use my answer (there was a break)", "Use policy document (renewed without a break)"]
    else:
        text = (f"The document shows there was a break in this policy's renewals{quote}, but you answered it was "
                f"renewed every year without a break. Which should I use?")
        options = ["Use my answer (renewed without a break)", "Use policy document (there was a break)"]
    return {
        "id": BREAK_CONFLICT_QUESTION_ID,
        "category": "eligibility",
        "title": "Renewal Break Conflict",
        "question": text,
        "type": "single_choice",
        "required": True,
        "options": options,
        "reason": "After a break in renewals, waiting periods count from the current policy's start date.",
    }


def _was_asked(session: AnalysisSession, question_id: str) -> bool:
    return any(q.id == question_id for q in (session.questions or []))


def valid_policy_history_answer(question: dict, answer) -> bool:
    if question.get("type") == "date":
        picked = parse_policy_date(answer)
        minimum = parse_policy_date(question.get("minDate"))
        maximum = parse_policy_date(question.get("maxDate"))
        return bool(picked and (not minimum or picked >= minimum) and (not maximum or picked <= maximum))
    return answer in (question.get("options") or [])


def document_policy_history(policy_json: dict, *, renewal: Optional[bool] = None) -> dict:
    """Policy history the document supports, for both upload and analysis."""
    block = _continuity_block(policy_json)
    current_start = parse_policy_date(policy_json.get("policyStartDate")) or parse_policy_date(block.get("policyStartDate"))
    document_first = _document_first_start_date(policy_json)
    if renewal is None:
        if (block.get("isRenewal") is True or _meaningful(block.get("previousPolicyNumber"))
                or parse_policy_date(block.get("previousPolicyStartDate")) or (current_start and document_first)):
            renewal = True
        elif _document_says_new(policy_json) is not None:
            renewal = False
    first = None
    if renewal is True:
        first = document_first
    elif renewal is False:
        first = current_start or document_first
    break_statement = _document_break_statement(policy_json) if renewal is True else None
    return {
        "isRenewal": renewal,
        "startDate": first,
        "renewedWithoutBreak": break_statement[0] if break_statement else None,
        "currentStartDate": current_start,
    }


async def _complete_policy_history(session: AnalysisSession) -> Optional[dict]:
    """Fill policy history from the PDF and pause for any remaining answers."""
    pj = session.policy_json
    renewal = pj.get("isRenewal")
    facts = document_policy_history(pj, renewal=renewal if isinstance(renewal, bool) else None)
    renewal = facts["isRenewal"]
    if renewal is None:
        if _was_asked(session, POLICY_RENEWAL_QUESTION_ID):
            return None
        return await _ask_clarification(session, [{
            "id": POLICY_RENEWAL_QUESTION_ID,
            "category": "eligibility",
            "title": "New or Renewed Policy",
            "question": "Is this a new policy in its first year, or a renewed policy?",
            "type": "single_choice",
            "required": True,
            "options": [NEW_POLICY_OPTION, RENEWED_POLICY_OPTION],
            "reason": "Waiting periods depend on whether this is the first year of cover or a renewal.",
        }])

    pj["isRenewal"] = renewal
    current_start = facts["currentStartDate"]
    declared_first = parse_policy_date(pj.get("declaredInceptionDate"))
    first = declared_first or facts["startDate"]
    declared_break_answer = isinstance(pj.get("continuousRenewal"), bool)
    questions = []
    if renewal:
        if not current_start:
            question = _new_start_date_question(pj)
            question.update(id=CURRENT_START_QUESTION_ID, title="Current Policy Start Date",
                            question="When did the current policy period start?",
                            reason="The current policy period helps determine coverage on the treatment date.")
            if not _was_asked(session, CURRENT_START_QUESTION_ID):
                return await _ask_clarification(session, [question])
        if not first:
            questions.append(_first_start_date_question(pj))
        if not declared_break_answer:
            pj["continuousRenewal"] = facts["renewedWithoutBreak"]
        if pj["continuousRenewal"] is None:
            questions.append(_renewed_without_break_question())
    elif not first:
        questions.append(_new_start_date_question(pj))

    if current_start:
        pj["policyStartDate"] = current_start.isoformat()
    questions = [q for q in questions if not _was_asked(session, q["id"])]
    if questions:
        return await _ask_clarification(session, questions)

    if not renewal and first:
        pj["policyStartDate"] = (current_start or first).isoformat()
        pj["waitingPeriodStartDate"] = first.isoformat()
        pj.setdefault("waitingPeriodBasis", f"This new policy started on {first:%d-%b-%Y}.")
    if renewal and first and isinstance(pj.get("continuousRenewal"), bool):
        if current_start:
            first = min(first, current_start)
        if declared_break_answer and not declared_first:
            pj["documentedInceptionDate"] = first.isoformat()
        start = first if pj["continuousRenewal"] else current_start
        if start:
            pj["waitingPeriodStartDate"] = start.isoformat()
            if not pj["continuousRenewal"] and first < start:
                pj["waitingPeriodBasis"] = f"After a break in renewals, waiting periods count from {start:%d-%b-%Y}."
            else:
                pj.setdefault("waitingPeriodBasis", f"Waiting periods count from {start:%d-%b-%Y}.")
    return None


def _renewed_next_question(session: AnalysisSession, policy_json: dict) -> Optional[dict]:
    """
    The next question a renewed policy still needs, in order, each asked at most once:
      1. the break answer disagrees with what the document explicitly states;
      2. renewed without a break: the first start date disagrees with the document's.
    None when nothing is left to ask.
    """
    if not _was_asked(session, BREAK_CONFLICT_QUESTION_ID):
        question = _break_conflict_question(policy_json)
        if question:
            return question
    # After a break, cover counts from the current policy's start, so the first start
    # date does not change the result and is not checked.
    if policy_json.get("continuousRenewal") is not False and not _was_asked(session, "policy_inception_date_conflict"):
        return _inception_conflict_question(policy_json, _as_date(policy_json.get("declaredInceptionDate")))
    return None


def _apply_renewed_waiting_start(policy_json: dict):
    """
    Waiting-period start for a renewed policy from its answers in policy_json: the first
    start date, or, after a break in renewals, the current policy's start date.
    """
    current_start = _as_date(policy_json.get("policyStartDate"))
    first = _as_date(policy_json.get("declaredInceptionDate")) or current_start
    if not first:
        return None
    if current_start and first > current_start:
        # Cover cannot have first started after the current period began.
        first = current_start
    policy_json["declaredInceptionDate"] = policy_json["inceptionDate"] = first.isoformat()
    no_break = policy_json.get("continuousRenewal")
    if no_break is False and current_start and first < current_start:
        start = current_start
        basis = (f"You have a coverage gap in your policy continuity, so waiting periods count from the "
                 f"uploaded policy's start date ({start:%d-%b-%Y})")
    elif no_break is True:
        start = first
        basis = (f"Based on your answers, this policy was first taken on {first:%d-%b-%Y} and renewed every "
                 f"year without a break")
    else:
        start = first
        basis = f"Based on your answers, this is a renewed policy first taken on {first:%d-%b-%Y}"
    policy_json["waitingPeriodStartDate"] = start.isoformat()
    policy_json["waitingPeriodBasis"] = basis
    return start


async def _save_policy_answers(session: AnalysisSession, **fields) -> None:
    """Keep the Policy record in step with the answers, for the report and later analyses."""
    if not session.policy_id or len(str(session.policy_id)) != 24:
        return
    try:
        pol_record = await Policy.get(ObjectId(session.policy_id))
        if pol_record:
            for key, value in fields.items():
                setattr(pol_record, key, value)
            await finish_analysis_write(pol_record.save())
    except Exception as pe:
        logger.error(f"[Clarification] Error saving policy answers {list(fields)}: {type(pe).__name__}")


def _as_datetime(d):
    return datetime(d.year, d.month, d.day) if d else None


async def _continue_renewed(session: AnalysisSession) -> Optional[dict]:
    """
    After any answer on the renewed path: ask the next question it still needs, or
    settle the waiting-period start and save the answers. Returns the clarification
    payload when a question is asked, else None.
    """
    pj = session.policy_json
    question = _renewed_next_question(session, pj)
    if question:
        logger.info(f"[Clarification] Renewed policy: asking '{question['id']}'.")
        return await _ask_clarification(session, [question])
    start = _apply_renewed_waiting_start(pj)
    logger.info(f"[Clarification] Renewed policy settled; waiting periods count from {start}.")
    await _save_policy_answers(
        session,
        is_renewal=True,
        continuous_renewal=pj.get("continuousRenewal") if isinstance(pj.get("continuousRenewal"), bool) else None,
        inception_date=_as_datetime(_as_date(pj.get("declaredInceptionDate"))),
        break_start_date=None,
        cover_restart_date=None,
    )
    return None


async def _ask_clarification(session: AnalysisSession, questions: list) -> dict:
    """Store the questions on the session and pause it for the user's answers."""
    questions = [localize_question(q, session.response_language) for q in questions]
    for q in questions:
        session.questions.append(ClarificationQuestion(
            id=q["id"],
            title=q["title"],
            question=q["question"],
            type=q["type"],
            category=q["category"],
            required=q["required"],
            options=q["options"],
            reason=q["reason"],
            initialDate=q.get("initialDate"),
            minDate=q.get("minDate"),
            maxDate=q.get("maxDate"),
            displayOptions=q.get("displayOptions"),
            responseLanguage=q["responseLanguage"],
            canonicalQuestion=q.get("canonicalQuestion"),
        ))
    session.status = "waiting_for_user"
    await finish_analysis_write(session.save())
    return {
        "status": "needs_clarification",
        "sessionId": str(session.id),
        "responseLanguage": session.response_language,
        "questions": questions,
    }


def _date_from_answer(answer) -> Optional[datetime]:
    """A date from a clarification answer: a picked date ("14-Oct-2026"), an option containing one, or today/yesterday."""
    text = str(answer or "").strip()
    if not text:
        return None
    parsed, _ = _parse_and_format_date(text)
    if parsed:
        return parsed
    import re
    match = re.search(r"\d{1,2}[-/ ][A-Za-z]{3,9}[-/ ]\d{4}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4}|\d{4}-\d{2}-\d{2}", text)
    if match:
        parsed, _ = _parse_and_format_date(match.group(0))
        if parsed:
            return parsed
    lower = text.lower()
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    if "yesterday" in lower:
        return today - timedelta(days=1)
    if "today" in lower:
        return today
    return None

class PrescriptionContext:
    """
    Resolved prescription inputs, shared by the single-policy and multi-policy flows.

    Holds everything needed to turn a `prescription_id` (which may be a Prescription
    id, a StoredFile id, or raw manual text) into cleaned text + normalized JSON.
    """

    def __init__(self, prescription_id: str, rx_doc=None, is_manual: bool = False,
                 manual_text: Optional[str] = None, target_file_id: Optional[str] = None):
        self.prescription_id = prescription_id
        self.rx_doc = rx_doc
        self.is_manual = is_manual
        self.manual_text = manual_text
        self.target_file_id = target_file_id
        self.text: str = ""
        self.json: dict = {}


# Keys that hold the user's own continuity answers or derived dates, not facts read
# from the policy document. A stored JSON with only these (or only empty lists) has
# never been extracted.
_NON_EXTRACTED_KEYS = {
    "policy_id", "continuity", "inceptionDate", "declaredInceptionDate", "isRenewal",
    "continuousRenewal", "renewedWithoutBreak", "breakStartDate", "coverRestartDate",
    "restartDate", "waitingPeriodStartDate", "waitingPeriodBasis", "authorityLevel",
}


def has_extracted_policy_details(policy_json: Optional[dict]) -> bool:
    """
    True when a stored policy JSON holds facts actually read from the document.

    The policy text can be cached at upload time without the structured details,
    and validation can leave behind a skeleton of empty lists. Neither may be
    reused as an extraction, or every analysis of that policy reports
    "Invalid policy" without the document ever being read.
    """
    if not isinstance(policy_json, dict):
        return False
    for key, value in policy_json.items():
        if key in _NON_EXTRACTED_KEYS:
            continue
        if value not in (None, "", [], {}):
            return True
    return False


class PolicyContext:
    """Resolved policy inputs for one policy (document record + any cached extraction)."""

    def __init__(self, policy_doc=None, policy_file_id: Optional[str] = None,
                 cached_text: str = "", cached_json: Optional[dict] = None):
        self.policy_doc = policy_doc
        self.policy_file_id = policy_file_id
        self.cached_text = cached_text
        # Only a real extraction counts as cached; otherwise the text is extracted again.
        self.cached_json = cached_json if has_extracted_policy_details(cached_json) else None
        self.text: str = ""

    @property
    def has_cached_text(self) -> bool:
        return bool(self.cached_text)

    @property
    def identifier(self) -> str:
        return str(self.policy_doc.id) if self.policy_doc else (self.policy_file_id or "")


async def _process_document(doc_id, user_id: str, doc_label: str = "Document") -> str:
    """Fetch a stored file and extract + clean its text."""
    logger.debug(f"[Claim Analysis] Fetching file bytes from storage for {doc_label} (ID: {doc_id})...")
    bytes_data, mime = await _fetch_file_bytes_by_gridfs_id(doc_id, user_id)
    raw_text = await extract_text_from_document(bytes_data, mime, doc_label=doc_label)
    return clean_text(raw_text)


async def _resolve_prescription_context(user_id: str, prescription_id: str) -> PrescriptionContext:
    """Resolve which prescription record / file / manual text a request refers to."""
    rx_doc = None
    if prescription_id:
        try:
            if len(str(prescription_id)) == 24:
                rx_doc = await Prescription.get(ObjectId(prescription_id))
                if rx_doc is None:
                    rx_doc = await Prescription.find_one(
                        Prescription.grid_fs_file_id == prescription_id, Prescription.user_id == user_id,
                    )
        except Exception:
            rx_doc = None

    ctx = PrescriptionContext(prescription_id=prescription_id, target_file_id=prescription_id)
    if not rx_doc and prescription_id and not re.fullmatch(r"[0-9a-fA-F]{24}", str(prescription_id).strip()):
        # Not a record or file id: the app passed the typed prescription itself
        # (e.g. "hernia" when saving the record failed). Treat it as manual text.
        ctx.is_manual = True
        ctx.manual_text = str(prescription_id).strip()
        ctx.target_file_id = None
        return ctx
    if rx_doc:
        if rx_doc.user_id != user_id or getattr(rx_doc, "is_deleted", False) is True:
            raise FileNotFoundError("The prescription is no longer available. Please upload it again.")
        ctx.rx_doc = rx_doc
        if rx_doc.is_manual:
            ctx.is_manual = True
            ctx.manual_text = rx_doc.extracted_prescription_text or ""
        elif rx_doc.grid_fs_file_id:
            ctx.target_file_id = rx_doc.grid_fs_file_id
    return ctx


async def _load_prescription_text(ctx: PrescriptionContext, user_id: str) -> str:
    """Use manual input or extract text from the uploaded document."""
    if ctx.is_manual and ctx.manual_text:
        logger.debug("[Claim Analysis] Prescription is self-entered manual text by user.")
        return clean_text(ctx.manual_text)
    try:
        return await _process_document(ctx.target_file_id, user_id, doc_label="Prescription Document")
    except Exception as e:
        # If target_file_id is raw manual text directly passed
        if ctx.prescription_id and len(ctx.prescription_id) > 10 and not ctx.prescription_id.isalnum():
            return clean_text(ctx.prescription_id)
        raise e


async def _resolve_policy_context(
    user_id: str,
    policy_doc_id: Optional[str] = None,
    policy_file_id: Optional[str] = None,
) -> PolicyContext:
    """
    Resolve a policy and its cached extraction. Enforces ownership for stored policies.
    """
    if policy_doc_id:
        policy_doc = await Policy.get(ObjectId(policy_doc_id))
        if not policy_doc or policy_doc.user_id != user_id:
            raise ValueError("Invalid Policy ID or unauthorized")
        if policy_doc.extracted_policy_text:
            logger.info(
                f"[Document] Using cached text for Policy {policy_doc.id} ({len(policy_doc.extracted_policy_text)} chars)"
            )
            return PolicyContext(
                policy_doc=policy_doc,
                cached_text=policy_doc.extracted_policy_text,
                cached_json=policy_doc.extracted_policy_json or {},
            )
        return PolicyContext(policy_doc=policy_doc)
    return PolicyContext(policy_file_id=policy_file_id)


OUTPATIENT_TERMS = ("opd", "outpatient", "out-patient", "out patient", "clinic visit", "no admission")


def _apply_manual_prescription_defaults(prescription_json: dict, rx_text: str) -> dict:
    """
    Tag self-entered prescriptions. They are a check before treatment ("if I go to hospital
    for this today, is it covered?"), so the treatment date is always today and the case is
    evaluated as a hospital admission unless the text says out-patient.
    """
    today_str = datetime.now().strftime("%Y-%m-%d")
    prescription_json["isManual"] = True
    prescription_json["prescriptionSource"] = "Self-entered Prescription"
    prescription_json["manualText"] = rx_text
    prescription_json["visitDate"] = today_str
    prescription_json["consultationDate"] = today_str
    if any(t in (rx_text or "").lower() for t in OUTPATIENT_TERMS):
        prescription_json["hospitalizationRequired"] = False
    else:
        prescription_json["hospitalizationRequired"] = True
        prescription_json["admissionAssumed"] = True
    return prescription_json


# Name used by the durable analysis-job runner; same behaviour as above.
_add_manual_prescription_context = _apply_manual_prescription_defaults


async def _persist_prescription_extraction(
    ctx: PrescriptionContext,
    user_id: str,
    rx_text: str,
    prescription_json: dict,
    fallback_original_name: str = "",
) -> Optional[str]:
    """
    Persist extracted prescription text & JSON for instant reuse.
    Returns the prescription id when a new Prescription record was created.
    """
    rx_doc = ctx.rx_doc
    if rx_doc:
        facts = {key: str(prescription_json[key]) for key in (
            "patientName", "doctorName", "hospitalName", "diagnosis", "prescriptionNumber",
        ) if prescription_json.get(key)}
        visit_date = prescription_json.get("visitDate") or prescription_json.get("consultationDate")
        if visit_date:
            facts["visitDate"] = visit_date
        await finish_analysis_write(Prescription.get_motor_collection().update_one(
            {"_id": rx_doc.id, "userId": user_id},
            {"$set": {
                "extractedPrescriptionText": rx_text or "",
                "extractedPrescriptionJson": prescription_json or {},
                "isManual": ctx.is_manual, "processingStatus": "completed", "updatedAt": datetime.now(),
                **facts,
            }},
        ))
        logger.info(f"[Claim Analysis] Saved extracted prescription text & JSON to prescription {rx_doc.id}")
        return str(rx_doc.id) if str(rx_doc.id) != ctx.prescription_id else None

    if ctx.target_file_id:
        try:
            new_rx_doc = Prescription(
                user_id=user_id,
                hospital_name=str(prescription_json.get("hospitalName") or ""),
                doctor_name=str(prescription_json.get("doctorName") or ""),
                patient_name=str(prescription_json.get("patientName") or ""),
                prescription_number=str(prescription_json.get("prescriptionNumber") or ""),
                visit_date=prescription_json.get("visitDate") or prescription_json.get("consultationDate") or "",
                diagnosis=str(prescription_json.get("diagnosis") or ""),
                is_manual=ctx.is_manual,
                grid_fs_file_id="" if ctx.is_manual else str(ctx.target_file_id),
                original_file_name=fallback_original_name or "",
                extracted_prescription_text=rx_text or "",
                extracted_prescription_json=prescription_json or {},
                processing_status="completed"
            )
            from app.services.storage.file_upload_service import FileUploadService

            async with FileUploadService.hold_owned_reference(str(ctx.target_file_id), user_id):
                await finish_analysis_write(new_rx_doc.insert())
            ctx.rx_doc = new_rx_doc
            logger.info(f"[Claim Analysis] Saved prescription {new_rx_doc.id}")
            return str(new_rx_doc.id)
        except Exception as rx_err:
            logger.warning(f"[Claim Analysis] Could not save prescription record: {type(rx_err).__name__}")
    return None


def _build_invalid_document_report(
    validation: dict,
    policy_json: dict,
    prescription_json: dict,
    is_manual_rx: bool,
    processing_time_ms: int,
) -> dict:
    """Build (but never persist) the report returned when a document fails validation."""
    is_policy_valid = validation.get("isPolicyValid", True)
    is_rx_valid = validation.get("isPrescriptionValid", True)

    p_reason = ""
    rx_reason = ""
    if not is_policy_valid:
        p_reason = "The uploaded policy document contains no recognizable insurance policy clauses, covered treatments, benefit rules, or insurance terms."
    if not is_rx_valid:
        if is_manual_rx:
            rx_reason = "The self-entered text contains no recognizable medical details (no diagnosis, symptoms, diseases, medicines, or medical tests)."
        else:
            rx_reason = "The uploaded document contains no valid diagnosis, medicines, medical tests, procedures, or symptoms."

    if not is_policy_valid and not is_rx_valid:
        inv_status = "Invalid Policy and Prescription"
    elif not is_policy_valid:
        inv_status = "Invalid Policy"
    else:
        inv_status = "Invalid Prescription"

    return generate_report(
        policy_json=policy_json,
        prescription_json=prescription_json,
        business_rule_results={},
        coverage_analysis={
            "documentValidity": {
                "policyValid": is_policy_valid,
                "prescriptionValid": is_rx_valid,
                "isPolicyValid": is_policy_valid,
                "isPrescriptionValid": is_rx_valid,
                "policyInvalidReason": p_reason,
                "prescriptionInvalidReason": rx_reason,
                "errors": validation.get("errors", [])
            },
            "overallStatus": inv_status,
            "comparison": []
        },
        processing_time_ms=processing_time_ms
    )


async def run_single_policy_analysis(
    session: AnalysisSession,
    *,
    user_id: str,
    validation: dict,
    policy_ctx: PolicyContext,
    policy_text: str,
    is_manual_rx: bool,
    start_time: float,
    background_tasks: Optional[BackgroundTasks] = None,
    on_stage: Optional[Callable[[str], Awaitable[None]]] = None,
) -> dict:
    """
    Reusable core: validated policy + prescription JSON → decision for ONE policy.

    `on_stage`, when supplied, is awaited as each real step begins
    ("rule_engine", "coverage_analysis", "report"), letting a caller record
    progress that matches the work actually done.

    Runs document-validity gating, the policy start date conflict check, the
    deterministic rule engine and the LLM coverage analysis for exactly one
    policy. Used by both `start_analysis_session` (single policy) and the
    multi-policy orchestrator (once per selected policy).
    """
    policy_json = validation["validatedPolicyJson"]
    prescription_json = validation["validatedPrescriptionJson"]
    policy_doc = policy_ctx.policy_doc

    # Cache the policy extraction on the Policy record for instant reuse next time
    if policy_doc and (
        not policy_doc.extracted_policy_text
        or not has_extracted_policy_details(policy_doc.extracted_policy_json)
    ):
        previous = policy_doc.extracted_policy_json if isinstance(policy_doc.extracted_policy_json, dict) else {}
        if CONTINUITY_KEY not in policy_json and isinstance(previous.get(CONTINUITY_KEY), dict):
            policy_json[CONTINUITY_KEY] = previous[CONTINUITY_KEY]
        policy_doc.extracted_policy_text = policy_text
        policy_doc.extracted_policy_json = policy_json
        if policy_json.get("policyHolder") and not policy_doc.policy_holder_name:
            policy_doc.policy_holder_name = policy_json.get("policyHolder")
        # A freshly uploaded policy is stored under a placeholder name because
        # nothing is known about it yet. Now that the document has been read,
        # give it its real identity so every later screen can name it.
        apply_extracted_policy_identity(policy_doc, policy_json)
        await finish_analysis_write(policy_doc.save())
        logger.info(f"[Claim Analysis] Cached extracted text for policy {policy_doc.id}")

    session.policy_json = policy_json
    session.prescription_json = prescription_json

    # Early check for document validity
    is_policy_valid = validation.get("isPolicyValid", True)
    is_rx_valid = validation.get("isPrescriptionValid", True)

    if not is_policy_valid or not is_rx_valid:
        logger.warning(
            f"[Claim Analysis] Document validation failed for policy {session.policy_id}: "
            f"policyValid={is_policy_valid}, prescriptionValid={is_rx_valid}"
        )
        extraction_time_ms = int((time.time() - start_time) * 1000)
        session.extraction_time_ms = extraction_time_ms
        session.accumulated_processing_time_ms = extraction_time_ms
        session.status = "completed"
        await finish_analysis_write(session.save())

        final_report = _build_invalid_document_report(
            validation=validation,
            policy_json=policy_json,
            prescription_json=prescription_json,
            is_manual_rx=is_manual_rx,
            processing_time_ms=extraction_time_ms,
        )

        # Do NOT store invalid coverage summary report in DB as per user requirement
        final_report["status"] = "complete"
        return localize_report(final_report, {}, session.response_language)

    # Policies extracted before the continuity check existed are read for their
    # coverage-history facts once; the result is cached on the Policy record.
    if await ensure_continuity_fields(policy_json, policy_text) and policy_doc:
        stored = dict(policy_doc.extracted_policy_json or {})
        stored[CONTINUITY_KEY] = policy_json[CONTINUITY_KEY]
        policy_doc.extracted_policy_json = stored
        await finish_analysis_write(policy_doc.save())

    # Waiting periods run from the inception date the user declared (first start,
    # before any renewals). The user's manual inputs are authoritative and not overridden by the document.
    policy_json.update(declared_policy_inputs(policy_doc))
    current_start = document_policy_history(policy_json)["currentStartDate"]
    if current_start:
        policy_json["policyStartDate"] = current_start.isoformat()
    elif policy_doc and (saved_start := parse_policy_date(policy_doc.policy_start_date)):
        policy_json["policyStartDate"] = saved_start.isoformat()
    if not parse_policy_date(policy_json.get("policyEndDate")):
        document_end = parse_policy_date(_continuity_block(policy_json).get("policyEndDate"))
        if document_end:
            policy_json["policyEndDate"] = document_end.isoformat()
    declared_start = _apply_declared_inception(policy_json, policy_doc)
    declared_renewal = getattr(policy_doc, "is_renewal", None)

    # New or renewed disagrees with what the document explicitly says: confirm that
    # first, because it decides which date the waiting periods count from.
    if declared_renewal is False:
        type_question = _new_or_renewed_conflict_question(policy_json)
        if type_question:
            logger.info("[Claim Analysis] Policy declared new, but the document says renewal; asking the user.")
            return await _ask_clarification(session, [type_question])
    if declared_renewal is True:
        type_question = _renewed_but_document_new_question(policy_json)
        if type_question:
            logger.info("[Claim Analysis] Policy declared renewed, but the document says new; asking the user.")
            return await _ask_clarification(session, [type_question])

    # Renewed: the break answer and the first start date are checked against what the
    # document explicitly states (break first, then the first start date when no break).
    if declared_renewal is True:
        renewed_question = _renewed_next_question(session, policy_json)
        if renewed_question:
            logger.info(f"[Claim Analysis] Renewed policy answers differ from the document; asking '{renewed_question['id']}'.")
            return await _ask_clarification(session, [renewed_question])

    # Policies saved before the inception question existed: the start date the user
    # entered is checked against the document's current period start.
    user_entered_start_date = None
    if declared_start and getattr(policy_doc, "is_renewal", None) is False:
        # A new policy starts on the date printed on it, so a different entered date is asked
        # about. A renewed policy's first start is naturally earlier, so it is not.
        user_entered_start_date = policy_doc.inception_date
    elif declared_start:
        pass
    elif policy_doc and policy_doc.policy_start_date:
        user_entered_start_date = policy_doc.policy_start_date
    elif policy_ctx.policy_file_id:
        try:
            p_by_file = await Policy.find_one(
                Policy.grid_fs_file_id == policy_ctx.policy_file_id,
                Policy.user_id == user_id,
            )
            if p_by_file and p_by_file.policy_start_date:
                user_entered_start_date = p_by_file.policy_start_date
        except Exception:
            pass

    user_dt, user_disp = _parse_and_format_date(user_entered_start_date)
    doc_dt, doc_disp = _parse_and_format_date(policy_json.get("policyStartDate"))

    if user_dt and doc_dt and user_dt.date() != doc_dt.date():
        logger.info(f"[Claim Analysis] Policy start date conflict: user entered {user_disp}, doc extracted {doc_disp}")
        return await _ask_clarification(session, [_start_date_conflict_question(user_disp, doc_disp)])
    elif user_dt and not doc_dt:
        policy_json["policyStartDate"] = user_dt.strftime("%Y-%m-%d")
    elif user_dt and doc_dt and user_dt.date() == doc_dt.date():
        policy_json["policyStartDate"] = user_dt.strftime("%Y-%m-%d")

    history_question = await _complete_policy_history(session)
    if history_question:
        return history_question

    log_section("Rule Engine & Eligibility")
    logger.info("[Rule Engine] Evaluating policy rules, waiting periods, and exclusions...")
    await _report_stage(on_stage, "rule_engine")
    br_results = enforce_business_rules(policy_json, prescription_json, policy_text=policy_text)
    session.business_rules = br_results
    det_res = br_results.get("deterministicResult") or {}
    det_status = det_res.get("status") or ("ELIGIBLE" if br_results.get("overallEligible") else "NOT_ELIGIBLE")
    det_reason = det_res.get("reasonCode") or ""
    logger.info(f"[Rule Engine] Decision: {det_status} ({det_reason})")

    # Track extraction & business rule processing time
    extraction_time_ms = int((time.time() - start_time) * 1000)
    session.extraction_time_ms = extraction_time_ms
    session.accumulated_processing_time_ms = extraction_time_ms
    session.status = "analyzing"
    await finish_analysis_write(session.save())

    return await _run_llm_analysis(
        session, policy_json, prescription_json, br_results, background_tasks, on_stage=on_stage
    )


async def start_analysis_session(
    user_id: str,
    prescription_id: str,
    policy_file_id: Optional[str] = None,
    policy_doc_id: Optional[str] = None,
    background_tasks: Optional[BackgroundTasks] = None,
) -> dict:
    start_time = time.time()
    log_section("Claim Analysis Started")
    logger.info(f"[Claim Analysis] Started session")

    session = AnalysisSession(
        user_id=user_id,
        policy_id=policy_doc_id or policy_file_id,
        prescription_id=prescription_id,
        response_language=await preferred_language(user_id),
        status="extracting"
    )
    await finish_analysis_write(session.insert())

    tracker = AnalysisCostTracker(session_id=str(session.id))
    set_current_cost_tracker(tracker)

    try:
        rx_ctx = await _resolve_prescription_context(user_id, prescription_id)

        log_section("Document Processing")
        policy_ctx = await _resolve_policy_context(
            user_id, policy_doc_id=policy_doc_id, policy_file_id=policy_file_id
        )

        if policy_ctx.has_cached_text:
            policy_text = policy_ctx.cached_text
            existing_policy_json = policy_ctx.cached_json
            rx_text = await _load_prescription_text(rx_ctx, user_id)
        else:
            logger.info("[Document] Extracting text from policy and prescription documents...")
            existing_policy_json = None
            policy_source_id = (
                policy_ctx.policy_doc.grid_fs_file_id if policy_ctx.policy_doc else policy_file_id
            )
            policy_text, rx_text = await asyncio.gather(
                _process_document(policy_source_id, user_id, doc_label="Policy Document"),
                _load_prescription_text(rx_ctx, user_id)
            )

        policy_ctx.text = policy_text
        session.policy_text = policy_text
        session.prescription_text = rx_text

        if existing_policy_json:
            log_section("Prescription Extraction")
            policy_data = {"extractedJson": existing_policy_json}
            rx_data = await extract_prescription_details(rx_text)
        else:
            log_section("Policy & Prescription Extraction")
            policy_data, rx_data = await asyncio.gather(
                extract_policy_details(policy_text),
                extract_prescription_details(rx_text)
            )

        validation = validate_extracted_json(
            policy_data.get("extractedJson"),
            rx_data.get("extractedJson")
        )

        prescription_json = validation["validatedPrescriptionJson"]

        if rx_ctx.is_manual:
            _apply_manual_prescription_defaults(prescription_json, rx_text)

        # Always persist extracted text and JSON on documents in MongoDB for instant reuse
        new_rx_id = await _persist_prescription_extraction(
            rx_ctx,
            user_id=user_id,
            rx_text=rx_text,
            prescription_json=prescription_json,
            fallback_original_name=session.prescription_id or "",
        )
        if new_rx_id:
            session.prescription_id = new_rx_id

        return await run_single_policy_analysis(
            session,
            user_id=user_id,
            validation=validation,
            policy_ctx=policy_ctx,
            policy_text=policy_text,
            is_manual_rx=rx_ctx.is_manual,
            start_time=start_time,
            background_tasks=background_tasks,
        )

    except Exception as e:
        from app.core.telemetry import record_failure

        record_failure("analysis")
        logger.error(f"[Claim Analysis] Session {session.id} failed: {type(e).__name__}")
        session.status = "failed"
        await finish_analysis_write(session.save())
        raise e

def _clarification_history(session: AnalysisSession) -> list:
    """Answered questions of a session, in the shape the coverage prompt and the report use."""
    history = []
    for q in session.questions:
        # Support both `question_id` and `questionId` field name due to Pydantic alias
        answer_obj = next(
            (a for a in session.answers if getattr(a, 'question_id', None) == q.id or getattr(a, 'questionId', None) == q.id),
            None
        )
        if answer_obj:
            history.append({
                "Question_ID": q.id,
                "Title": q.title,
                "Question": getattr(q, "canonicalQuestion", None) or q.question,
                "User_Answer": answer_obj.answer
            })
    return history


def _clarification_display_history(session: AnalysisSession, history: list) -> list:
    questions = {question.id: question for question in session.questions}
    displayed = []
    for row in history:
        question = questions.get(row["Question_ID"])
        if question is None or getattr(question, "responseLanguage", None) != "ta":
            displayed.append(row)
            continue
        answer = row["User_Answer"]
        labels = getattr(question, "displayOptions", None) or {}
        displayed.append({
            **row,
            "responseLanguage": "ta",
            "displayQuestion": question.question,
            "displayAnswer": (
                [labels.get(value, value) if isinstance(value, str) else value for value in answer]
                if isinstance(answer, list) else labels.get(answer, answer) if isinstance(answer, str) else answer
            ),
        })
    return displayed


def _question_key(text) -> str:
    """Wording of a question reduced to letters/digits, to spot the same question re-asked."""
    normalized = unicodedata.normalize("NFC", str(text or "")).casefold()
    return " ".join("".join(
        char if unicodedata.category(char)[0] in ("L", "M", "N") else " "
        for char in normalized
    ).split())


def _already_asked(session: AnalysisSession, q_data: dict, also: list = ()) -> bool:
    """
    True when this question was already asked in the session (or is in `also`) —
    by id, or by the same wording under a different id. The AI sometimes
    re-asks an answered question with a new id; the user must never see it twice.
    """
    q_id = q_data.get("id")
    key = _question_key(q_data.get("canonicalQuestion") or q_data.get("question"))
    for q in list(session.questions) + list(also):
        other_id = q.id if hasattr(q, "id") else q.get("id")
        other_text = (getattr(q, "canonicalQuestion", None) or q.question) if hasattr(q, "question") else (
            q.get("canonicalQuestion") or q.get("question")
        )
        if q_id and other_id == q_id:
            return True
        if key and key == _question_key(other_text):
            return True
    return False


def _new_questions(session: AnalysisSession, questions: list) -> list:
    """The valid questions in `questions` that the user has not been asked yet."""
    fresh = []
    for q_data in questions or []:
        if not isinstance(q_data, dict):
            continue
        if not q_data.get("id") or not q_data.get("title") or not q_data.get("question"):
            continue
        if not _already_asked(session, q_data, fresh):
            fresh.append(q_data)
    return fresh


DECIDE_WITH_ANSWERS_INSTRUCTION = (
    "IMPORTANT — FINAL ROUND: every question needed has already been asked and answered in the "
    "PREVIOUS CLARIFICATION HISTORY above. Do NOT ask any of them again, in any wording. Decide every "
    "item using those answers and set \"next_action\" to \"generate_report\" (use \"manual_review\" only "
    "if the policy text itself cannot decide)."
)


def _manual_review_result(
    policy_json: dict, prescription_json: dict, br_results: dict, reason: str, language: Language,
) -> dict:
    """A complete Coverage Summary for an undecided case, so the app never opens an empty screen."""
    report = generate_report(
        policy_json=policy_json or {},
        prescription_json=prescription_json or {},
        business_rule_results=br_results or {},
        coverage_analysis={"comparison": [], "summary": reason},
        processing_time_ms=0,
    )
    report["status"] = "manual_review_required"
    report["reason"] = MANUAL_REVIEW if language == "ta" else reason
    return localize_report(report, {"summary": report["reason"]}, language)


async def _run_llm_analysis(
    session: AnalysisSession,
    policy_json: dict,
    prescription_json: dict,
    br_results: dict,
    background_tasks: Optional[BackgroundTasks],
    on_stage: Optional[Callable[[str], Awaitable[None]]] = None,
) -> dict:
    from app.models.analysis_audit_log import AnalysisAuditLog
    llm_start_time = time.time()
    
    session.round_count += 1
    await finish_analysis_write(session.save())

    # Rounds: the first analysis plus follow-up rounds of clarification answers.
    if session.round_count > 5:
        logger.warning(f"[Claim Analysis] Session {session.id} exceeded max rounds. Forcing manual review.")
        session.status = "manual_review_required"
        await finish_analysis_write(session.save())
        return _manual_review_result(
            policy_json, prescription_json, br_results,
            "The information provided was not enough to decide automatically. This case needs manual review.",
            session.response_language,
        )

    clarification_history = _clarification_history(session)

    log_section("AI Analysis")
    if clarification_history:
        logger.info(f"[AI Analysis] Evaluating with {len(clarification_history)} clarification answers (Round {session.round_count})...")
    else:
        logger.info(f"[AI Analysis] Evaluating coverage and generating explanation with Gemini (Round {session.round_count})...")

    coverage_analysis = await analyze_coverage(
        policy_text=session.policy_text or "",
        prescription_text=session.prescription_text or "",
        business_rule_results=br_results,
        prescription_json=prescription_json,
        clarification_history=clarification_history,
        policy_json=session.policy_json or {},
        # Reports the whole-policy clause search and coverage analysis stages.
        on_stage=lambda stage: _report_stage(on_stage, stage),
        response_language=session.response_language,
    )

    # The AI only re-asked questions the user has already answered: run it once
    # more, telling it to decide with those answers, instead of asking again.
    if (
        clarification_history
        and coverage_analysis.get("next_action") == "ask_questions"
        and not _new_questions(session, coverage_analysis.get("questions", []))
    ):
        logger.info(
            f"[Claim Analysis] Session {session.id}: AI repeated already-answered questions; "
            "re-running it to decide with the answers given."
        )
        coverage_analysis = await analyze_coverage(
            policy_text=session.policy_text or "",
            prescription_text=session.prescription_text or "",
            business_rule_results=br_results,
            prescription_json=prescription_json,
            clarification_history=clarification_history,
            policy_json=session.policy_json or {},
            on_stage=lambda stage: _report_stage(on_stage, stage),
            extra_instruction=DECIDE_WITH_ANSWERS_INSTRUCTION,
            response_language=session.response_language,
        )

    llm_round_duration_ms = int((time.time() - llm_start_time) * 1000)
    extraction_time = getattr(session, "extraction_time_ms", None) or session.accumulated_processing_time_ms or 0
    total_processing_time = extraction_time + llm_round_duration_ms

    next_action = coverage_analysis.get("next_action", "manual_review")
    confidence = coverage_analysis.get("confidence", 0)
    
    # Audit log
    audit_log = AnalysisAuditLog(
        session_id=str(session.id),
        analysis_round=session.round_count,
        prompt_version="2.1.0",
        prescription_id=session.prescription_id,
        policy_id=session.policy_id,
        clarification_context={"history": clarification_history},
        llm_response=coverage_analysis,
        confidence_score=confidence,
        final_decision=next_action
    )

    if next_action == "ask_questions":
        new_questions = coverage_analysis.get("questions", [])
        filtered_questions = []
        for q_data in new_questions:
            q_id = q_data.get("id")
            
            # Validation
            if not q_id or not q_data.get("title") or not q_data.get("question"):
                continue
            
            # Deduplication — by id and by wording, so a re-worded id never
            # shows the user a question they have already answered.
            if not _already_asked(session, q_data, filtered_questions):
                if len(session.questions) + len(filtered_questions) >= 10:
                    logger.warning(f"[Claim Analysis] Session {session.id} reached max 10 questions.")
                    break
                
                q_data = localize_question(q_data, session.response_language)
                session.questions.append(ClarificationQuestion(
                    id=q_id,
                    title=q_data.get("title", ""),
                    question=q_data.get("question", ""),
                    type=q_data.get("type", "text"),
                    category=q_data.get("category"),
                    required=q_data.get("required", True),
                    options=q_data.get("options", []),
                    reason=q_data.get("reason", ""),
                    displayOptions=q_data.get("displayOptions"),
                    responseLanguage=q_data["responseLanguage"],
                    canonicalQuestion=q_data.get("canonicalQuestion"),
                ))
                filtered_questions.append(q_data)
        
        audit_log.generated_questions = filtered_questions
        await finish_analysis_write(audit_log.insert())

        if not filtered_questions:
            logger.warning("[Claim Analysis] LLM returned duplicate or invalid questions. Forcing manual review.")
            session.status = "manual_review_required"
            await finish_analysis_write(session.save())
            return _manual_review_result(
                policy_json, prescription_json, br_results,
                "Coverage could not be decided automatically from the information provided. This case needs manual review.",
                session.response_language,
            )

        session.status = "waiting_for_user"
        tracker = get_current_cost_tracker()
        if tracker:
            session.cost_steps = tracker.to_dict_list()
        await finish_analysis_write(session.save())
        
        return {
            "status": "needs_clarification",
            "sessionId": str(session.id),
            "responseLanguage": session.response_language,
            "questions": filtered_questions
        }

    # Otherwise complete (generate_report or manual_review)
    analysis_data = coverage_analysis.get("analysis", coverage_analysis)

    # Items whose coverage depends on one fact the documents do not give are
    # held back until the user answers the decisive question for that fact.
    if next_action == "generate_report":
        paused = await _pause_for_decisive_questions(
            session,
            policy_json=policy_json,
            prescription_json=prescription_json,
            br_results=br_results,
            analysis_data=analysis_data,
            confidence=confidence,
            total_processing_time=total_processing_time,
            audit_log=audit_log,
        )
        if paused is not None:
            return paused

    return await _complete_with_report(
        session,
        policy_json=policy_json,
        prescription_json=prescription_json,
        br_results=br_results,
        analysis_data=analysis_data,
        next_action=next_action,
        confidence=confidence,
        total_processing_time=total_processing_time,
        clarification_history=clarification_history,
        audit_log=audit_log,
        error_reason=coverage_analysis.get("reason") if next_action == "manual_review" else None,
        background_tasks=background_tasks,
        on_stage=on_stage,
    )


async def _pause_for_decisive_questions(
    session: AnalysisSession,
    *,
    policy_json: dict,
    prescription_json: dict,
    br_results: dict,
    analysis_data: dict,
    confidence,
    total_processing_time: int,
    audit_log,
) -> Optional[dict]:
    """
    Ask the decisive questions of the analysis's "Needs Verification" items, if any.

    The finished analysis is kept on the session; the answers are applied to it
    from the outcomes returned with each question, without another AI call.
    Returns the needs_clarification payload, or None to finish normally.
    """
    try:
        # The report as it would be issued, so items the rule engine has already
        # decided (expired policy, waiting period, ...) never trigger a question.
        preview = generate_report(
            policy_json=copy.deepcopy(policy_json),
            prescription_json=copy.deepcopy(prescription_json),
            business_rule_results=copy.deepcopy(br_results),
            coverage_analysis=copy.deepcopy(analysis_data),
            processing_time_ms=0,
        )
        # Ask only when the issued report would actually be "Needs Verification";
        # a rejection or manual review by the rule engine makes the answer moot.
        if preview.get("overallStatus") != NEEDS_VERIFICATION:
            return None

        room = max(0, 10 - len(session.questions))
        questions = pending_decisive_questions(
            preview.get("comparison") or [],
            asked_ids={q.id for q in session.questions},
        )
        # Never re-ask an answered question under a different id.
        questions = [dq for dq in questions if not _already_asked(session, client_question(dq))][:room]
        if not questions:
            return None

        # Keep the same questions and conditions the report checks prepared.
        stored_analysis = json.loads(json.dumps({
            **analysis_data, "comparison": preview["comparison"],
        }, default=str))
    except Exception as e:
        logger.warning(f"[Claim Analysis] Could not prepare verification questions: {type(e).__name__}")
        return None

    client_questions = [localize_question(client_question(dq), session.response_language) for dq in questions]
    for q_data in client_questions:
        session.questions.append(ClarificationQuestion(
            id=q_data["id"],
            title=q_data.get("title", ""),
            question=q_data.get("question", ""),
            type=q_data.get("type", "single_choice"),
            category=q_data.get("category"),
            required=q_data.get("required", True),
            options=q_data.get("options", []),
            reason=q_data.get("reason", ""),
            displayOptions=q_data.get("displayOptions"),
            optionStatuses=q_data.get("optionStatuses"),
            responseLanguage=q_data["responseLanguage"],
            canonicalQuestion=q_data.get("canonicalQuestion"),
        ))

    session.pending_analysis = {
        "analysis": stored_analysis,
        "confidence": confidence,
        "questionIds": [q["id"] for q in client_questions],
        "responseLanguage": session.response_language,
    }
    session.accumulated_processing_time_ms = total_processing_time
    session.status = "waiting_for_user"
    tracker = get_current_cost_tracker()
    if tracker:
        session.cost_steps = tracker.to_dict_list()
    await finish_analysis_write(session.save())

    audit_log.generated_questions = client_questions
    await finish_analysis_write(audit_log.insert())

    logger.info(
        f"[Claim Analysis] {len(client_questions)} item detail(s) need verification; asking the user before the report."
    )
    return {
        "status": "needs_clarification",
        "sessionId": str(session.id),
        "responseLanguage": session.response_language,
        "questions": client_questions,
    }


async def _complete_from_decisive_answers(
    session: AnalysisSession,
    *,
    policy_json: dict,
    prescription_json: dict,
    br_results: dict,
    answers: dict,
    background_tasks: Optional[BackgroundTasks],
    on_stage: Optional[Callable[[str], Awaitable[None]]] = None,
) -> Optional[dict]:
    """
    Finish a session held back for decisive questions by applying the answers to
    the stored analysis. Returns None when an answer has no usable outcome, so the
    caller re-runs the AI analysis with the answers instead.
    """
    from app.models.analysis_audit_log import AnalysisAuditLog

    start = time.time()
    pending = session.pending_analysis or {}
    question_ids = pending.get("questionIds") or []
    analysis_data = copy.deepcopy(pending.get("analysis") or {})
    response_language = pending.get("responseLanguage") or session.response_language
    session.pending_analysis = {}

    resolved, unresolved = apply_decisive_answers(
        analysis_data.get("comparison") or [],
        {qid: answers[qid] for qid in question_ids if qid in answers},
    )
    if unresolved:
        logger.info(f"[Clarification] No stored outcome for {unresolved}; re-running the AI analysis with the answers.")
        await finish_analysis_write(session.save())
        return None
    analysis_data["comparison"] = resolved

    clarification_history = _clarification_history(session)
    confidence = pending.get("confidence", 0)
    total_processing_time = (session.accumulated_processing_time_ms or 0) + int((time.time() - start) * 1000)
    audit_log = AnalysisAuditLog(
        session_id=str(session.id),
        analysis_round=session.round_count,
        prompt_version="2.1.0",
        prescription_id=session.prescription_id,
        policy_id=session.policy_id,
        clarification_context={"history": clarification_history},
        llm_response={"next_action": "generate_report", "resolvedFromDecisiveAnswers": question_ids},
        confidence_score=confidence,
        final_decision="generate_report",
    )
    logger.info(f"[Clarification] Applied {len(question_ids)} verification answer(s) without another AI call.")

    return await _complete_with_report(
        session,
        policy_json=policy_json,
        prescription_json=prescription_json,
        br_results=br_results,
        analysis_data=analysis_data,
        next_action="generate_report",
        confidence=confidence,
        total_processing_time=total_processing_time,
        clarification_history=clarification_history,
        audit_log=audit_log,
        error_reason=None,
        background_tasks=background_tasks,
        on_stage=on_stage,
        response_language=response_language,
    )


async def _complete_with_report(
    session: AnalysisSession,
    *,
    policy_json: dict,
    prescription_json: dict,
    br_results: dict,
    analysis_data: dict,
    next_action: str,
    confidence,
    total_processing_time: int,
    clarification_history: list,
    audit_log,
    error_reason: Optional[str],
    background_tasks: Optional[BackgroundTasks],
    on_stage: Optional[Callable[[str], Awaitable[None]]] = None,
    response_language: Language | None = None,
) -> dict:
    """Generate, persist and return the final report of a session."""
    language = response_language or session.response_language
    await _report_stage(on_stage, "report")
    session.accumulated_processing_time_ms = total_processing_time
    session.status = "completed" if next_action == "generate_report" else "manual_review_required"
    await finish_analysis_write(session.save())

    await finish_analysis_write(audit_log.insert())

    final_report = generate_report(
        policy_json=policy_json,
        prescription_json=prescription_json,
        business_rule_results=br_results,
        coverage_analysis=analysis_data,
        processing_time_ms=total_processing_time
    )
    localize_report(final_report, analysis_data, language)
    if language == "ta" and error_reason:
        error_reason = tamil_text(error_reason) or MANUAL_REVIEW

    if str(final_report.get("overallStatus", "")).startswith("Invalid"):
        logger.info("[Claim Analysis] Invalid report status; skipping DB insertion as requested.")
        return final_report

    report = AnalysisReport(
        id=session.id if session.durable_job else None,
        user_id=session.user_id,
        policy_id=session.policy_id,
        prescription_id=session.prescription_id,
        response_language=language,
        status="completed" if next_action == "generate_report" else "manual_review_required",
        analysis_version="2.1.0",
        model="gemini-2.5-flash",
        model_version="2.5-flash",
        prompt_version="1.2.0",
        rule_engine_version="2.0.0-deterministic",
        policy_text=session.policy_text,
        prescription_text=session.prescription_text,
        policy_json=policy_json,
        prescription_json=prescription_json,
        business_rules=br_results,
        localized_prescription=final_report.get("localizedPrescription") or {},
        coverage_analysis=analysis_data,
        document_validity=final_report.get("documentValidity"),
        overall_status=final_report.get("overallStatus"),
        dominance_score=final_report.get("dominanceScore"),
        coverage_breakdown=final_report.get("coverageBreakdown"),
        summary=final_report.get("summary"),
        comparison=final_report.get("comparison"),
        processing_time_ms=total_processing_time,
        policy_continuity=final_report.get("policyContinuity") or {},
        major_terms=final_report.get("majorTerms") or [],
        financial_summary=final_report.get("financialSummary") or {},
        next_steps=final_report.get("nextSteps") or [],

        decision_type="Automatic" if next_action == "generate_report" else "Manual Review",
        confidence_score=confidence,
        policy_clauses_used=analysis_data.get("policyClausesUsed", []),
        prescription_evidence=analysis_data.get("prescriptionEvidence", []),
        clarification_answers_used=_clarification_display_history(session, clarification_history),
        session_id=str(session.id),
        parent_session_id=session.parent_session_id or "",
        error_message=error_reason
    )
    try:
        await finish_analysis_write(report.insert())
    except DuplicateKeyError:
        if not session.durable_job:
            raise
        existing = await AnalysisReport.get(session.id)
        if existing is None or existing.user_id != session.user_id or existing.session_id != str(session.id):
            raise
        report = existing
    log_section("Claim Decision Summary")
    logger.info(f"  - Report Number:   #{report.report_number} | ID: {report.id}")
    logger.info(f"  - Decision:        {report.overall_status} ({report.decision_type})")
    logger.info(f"  - Dominance Score: {report.dominance_score}%")
    logger.info(f"  - Processing Time: {total_processing_time}ms ({total_processing_time/1000.0:.2f}s)")
    logger.info(f"  - Session ID:      {session.id}")
    if session.parent_session_id:
        logger.info(f"  - Parent Session:  {session.parent_session_id} | Policy: {session.policy_id}")

    tracker = get_current_cost_tracker()
    if tracker:
        session.cost_steps = tracker.to_dict_list()
        tracker.report_number = report.report_number
        tracker.print_summary_table(doc_summary=f"End-to-End Pipeline ({report.overall_status})")
    
    session.report_id = str(report.id)
    await finish_analysis_write(session.save())

    if background_tasks:
        background_tasks.add_task(
            _background_post_processing,
            user_id=session.user_id,
            report_id=str(report.id),
            policy_doc_id=session.policy_id if len(session.policy_id or "") > 20 else None,
            policy_file_id=None, 
            prescription_id=session.prescription_id,
            skip_prescription_metadata=bool(session.parent_session_id)
        )
    else:
        await _background_post_processing(
            user_id=session.user_id,
            report_id=str(report.id),
            policy_doc_id=session.policy_id if len(session.policy_id or "") > 20 else None,
            policy_file_id=None,
            prescription_id=session.prescription_id,
            skip_prescription_metadata=bool(session.parent_session_id)
        )

    fresh = await AnalysisReport.get(report.id)
    result = fresh.dict(by_alias=True)
    result["status"] = "complete" if next_action == "generate_report" else "manual_review_required"
    return result

def _new_policy_start_date_question(session: AnalysisSession) -> Optional[dict]:
    """
    After the user confirms the policy is new: the start-date check that a new
    policy normally gets (entered date vs the document's start date).
    """
    pj = session.policy_json or {}
    if any(q.id == "policy_start_date_conflict" for q in session.questions):
        return None
    user_dt, user_disp = _parse_and_format_date(pj.get("declaredInceptionDate"))
    doc_dt, doc_disp = _parse_and_format_date(pj.get("policyStartDate"))
    if user_dt and doc_dt and user_dt.date() != doc_dt.date():
        return _start_date_conflict_question(user_disp, doc_disp)
    if user_dt and not doc_dt:
        pj["policyStartDate"] = user_dt.strftime("%Y-%m-%d")
    return None


async def _apply_confirmed_renewal(session: AnalysisSession) -> None:
    """
    The user confirmed the policy is renewed (they had selected New). Waiting
    periods count from the first start date the document states, or, when it
    states none, from this policy's own start date (the earliest date known for
    certain). The answer is saved on the policy for later analyses.
    """
    pj = session.policy_json
    pj["isRenewal"] = True
    # "Renewed every year without a break?" was never asked for this policy (it was
    # entered as New). Any break answer still stored from an earlier upload or app
    # version does not belong to this answer, so it is cleared and not read as a gap.
    for key in ("continuousRenewal", "renewedWithoutBreak", "breakStartDate", "coverRestartDate", "restartDate"):
        pj[key] = None
    # Until the user answers the first start date question, the earliest date the
    # document proves is used, or this policy's own start date when it proves none.
    earliest = _document_earliest_start(pj)
    start = earliest[0] if earliest else _as_date(pj.get("policyStartDate"))
    if start:
        pj["waitingPeriodStartDate"] = start.isoformat()
        pj["declaredInceptionDate"] = pj["inceptionDate"] = start.isoformat()
        pj["waitingPeriodBasis"] = (
            f"Based on your answer, this is a renewed policy, and the policy document shows continuous cover "
            f"since {start:%d-%b-%Y}"
            if earliest else
            f"Based on your answer, this is a renewed policy. Its first start date is not known, so waiting "
            f"periods count from this policy's start date ({start:%d-%b-%Y}). To count them from an earlier "
            f"date, upload the policy again with its first start date"
        )
    logger.info(f"[Clarification] Renewed policy confirmed; waiting periods count from {start}.")

    if session.policy_id and len(str(session.policy_id)) == 24:
        try:
            pol_record = await Policy.get(ObjectId(session.policy_id))
            if pol_record:
                pol_record.is_renewal = True
                pol_record.continuous_renewal = None
                pol_record.break_start_date = None
                pol_record.cover_restart_date = None
                if start:
                    pol_record.inception_date = datetime(start.year, start.month, start.day)
                await finish_analysis_write(pol_record.save())
        except Exception as pe:
            logger.error(f"[Clarification] Error saving renewed policy answer: {type(pe).__name__}")



async def resume_analysis_session(
    session_id: str,
    user_id: str,
    answers: dict,
    background_tasks: Optional[BackgroundTasks] = None,
    on_stage: Optional[Callable[[str], Awaitable[None]]] = None,
    recovering: bool = False,
    response_language: Language | None = None,
) -> dict:
    log_section("Clarification Session")
    logger.info(f"[Clarification] Resuming session {session_id} with {len(answers)} user answers")
    session = await AnalysisSession.get(ObjectId(session_id))
    if not session or session.user_id != user_id or (session.durable_job and not recovering):
        raise ValueError("Session not found or unauthorized")

    allowed_statuses = ("waiting_for_user", "needs_clarification", "reanalyzing", "completed", "manual_review_required") if recovering else (
        "waiting_for_user", "needs_clarification",
    )
    if session.status not in allowed_statuses:
        logger.warning(f"[Clarification] Session {session_id} has unexpected status '{session.status}'")
        raise ValueError(f"Session is not waiting for user input (current status: {session.status})")

    if response_language is not None:
        session.response_language = response_language

    tracker = AnalysisCostTracker(session_id=str(session.id))
    if session.cost_steps:
        tracker.load_steps(session.cost_steps)
    set_current_cost_tracker(tracker)

    logger.debug(f"[Clarification] Storing {len(answers)} answers for session {session_id}")
    previously_answered = {answer.question_id for answer in session.answers} if recovering else set()
    for q_id, answer_val in answers.items():
        if q_id in previously_answered:
            continue
        session.answers.append(ClarificationAnswer(
            questionId=q_id,
            answer=answer_val
        ))

    renewal_answer = answers.get(POLICY_RENEWAL_QUESTION_ID)
    if renewal_answer in (NEW_POLICY_OPTION, RENEWED_POLICY_OPTION):
        session.policy_json["isRenewal"] = renewal_answer == RENEWED_POLICY_OPTION
        await _save_policy_answers(session, is_renewal=session.policy_json["isRenewal"])

    current_start_answer = parse_policy_date(answers.get(CURRENT_START_QUESTION_ID))
    if current_start_answer:
        session.policy_json["policyStartDate"] = current_start_answer.isoformat()
        await _save_policy_answers(session, policy_start_date=_as_datetime(current_start_answer))
    
    # New or renewed: asked when the user's answer disagrees with what the document
    # explicitly says (entered New, document says renewal; or entered Renewed,
    # document says new).
    type_ans = str(answers.get(NEW_OR_RENEWED_QUESTION_ID, "") or "").lower()
    if type_ans:
        if not session.policy_json:
            session.policy_json = {}
        pj = session.policy_json
        entered_renewed = pj.get("isRenewal") is True
        if "renew" in type_ans and not entered_renewed:
            # Entered New, confirmed Renewed. The date entered was this policy's START
            # date, so ask when it was FIRST taken and whether renewals had a break.
            await _apply_confirmed_renewal(session)
            if not _was_asked(session, FIRST_START_QUESTION_ID):
                logger.info("[Clarification] Renewed policy confirmed; asking first start date and breaks.")
                return await _ask_clarification(
                    session, [_first_start_date_question(pj), _renewed_without_break_question()]
                )
        elif "renew" in type_ans:
            # Entered Renewed, confirmed Renewed: the upload answers (first start date,
            # renewed without a break) stand and are checked against the document.
            follow_up = await _continue_renewed(session)
            if follow_up:
                return follow_up
        elif entered_renewed:
            # Entered Renewed, confirmed New. The date entered was the FIRST start date
            # (a renewed policy's question) and the break answer no longer applies.
            pj["isRenewal"] = False
            for key in ("continuousRenewal", "renewedWithoutBreak", "breakStartDate", "coverRestartDate", "restartDate"):
                pj[key] = None
            await _save_policy_answers(
                session, is_renewal=False, continuous_renewal=None, break_start_date=None, cover_restart_date=None,
            )
            if not _was_asked(session, NEW_START_QUESTION_ID):
                logger.info("[Clarification] New policy confirmed; asking its start date.")
                return await _ask_clarification(session, [_new_start_date_question(pj)])
        else:
            # Entered New, confirmed New: the entered start date is checked against the document's.
            follow_up = _new_policy_start_date_question(session)
            if follow_up:
                logger.info("[Clarification] New policy confirmed; start dates differ, asking which to use.")
                return await _ask_clarification(session, [follow_up])

    # The start date of a policy confirmed New after it was entered as Renewed.
    new_start_ans = answers.get(NEW_START_QUESTION_ID)
    if new_start_ans:
        if not session.policy_json:
            session.policy_json = {}
        pj = session.policy_json
        picked = parse_policy_date(new_start_ans)
        doc_start = parse_policy_date(pj.get("policyStartDate"))
        if not picked:
            # Unreadable: the document's start date is used.
            logger.warning(f"[Clarification] Policy start date answer not understood")
            picked = doc_start
        if picked and doc_start and picked != doc_start and not _was_asked(session, "policy_start_date_conflict"):
            logger.info("[Clarification] Entered start date differs from the document's; asking which to use.")
            return await _ask_clarification(
                session, [_start_date_conflict_question(f"{picked:%d-%m-%Y}", f"{doc_start:%d-%m-%Y}")]
            )
        if picked:
            pj["declaredInceptionDate"] = pj["inceptionDate"] = pj["waitingPeriodStartDate"] = picked.isoformat()
            if not doc_start:
                pj["policyStartDate"] = picked.isoformat()
            pj["waitingPeriodBasis"] = f"Based on your answer, this is a new policy first taken on {picked:%d-%b-%Y}"
            await _save_policy_answers(session, is_renewal=False, inception_date=_as_datetime(picked))

    # Check if policy start date conflict was answered
    date_ans = answers.get("policy_start_date_conflict")
    if date_ans:
        chosen_parsed = _date_from_answer(date_ans)
        if chosen_parsed:
            chosen_iso_date = chosen_parsed.strftime("%Y-%m-%d")
            if not session.policy_json:
                session.policy_json = {}
            session.policy_json["policyStartDate"] = chosen_iso_date
            logger.info(f"[Clarification] Resolved policy start date from user answer: {chosen_iso_date}")
            # A new policy was first taken on its start date, so waiting periods count from it too.
            is_new_policy = session.policy_json.get("isRenewal") is False
            if is_new_policy:
                session.policy_json["declaredInceptionDate"] = chosen_iso_date
                session.policy_json["inceptionDate"] = chosen_iso_date
                session.policy_json["waitingPeriodStartDate"] = chosen_iso_date
                session.policy_json["waitingPeriodBasis"] = (
                    f"Based on your answer, this is a new policy first taken on {chosen_parsed:%d-%b-%Y}"
                )

            # Persist chosen start date in Policy MongoDB record
            if session.policy_id:
                try:
                    if len(str(session.policy_id)) == 24:
                        pol_record = await Policy.get(ObjectId(session.policy_id))
                        if pol_record:
                            pol_record.policy_start_date = chosen_parsed
                            if is_new_policy:
                                pol_record.inception_date = chosen_parsed
                            if pol_record.extracted_policy_json:
                                pol_record.extracted_policy_json["policyStartDate"] = chosen_iso_date
                            await finish_analysis_write(pol_record.save())
                            logger.debug(f"[Clarification] Saved resolved policy start date {chosen_parsed} to Policy {pol_record.id}")
                except Exception as pe:
                    logger.error(f"[Clarification] Error updating policy start date in DB: {type(pe).__name__}")

    # Renewed path answers: the first start date and "renewed without a break?" (asked
    # together after New was corrected to Renewed), and the two conflict questions.
    first_start_ans = answers.get(FIRST_START_QUESTION_ID)
    break_ans = answers.get(RENEWED_WITHOUT_BREAK_QUESTION_ID)
    break_conflict_ans = str(answers.get(BREAK_CONFLICT_QUESTION_ID, "") or "").lower()
    inception_ans = answers.get("policy_inception_date_conflict")
    if first_start_ans or break_ans or break_conflict_ans or inception_ans:
        if not session.policy_json:
            session.policy_json = {}
        pj = session.policy_json
        if first_start_ans:
            picked = parse_policy_date(first_start_ans)
            if picked:
                current_start = parse_policy_date(pj.get("policyStartDate"))
                if current_start and picked > current_start:
                    # Cover cannot have first started after this policy period began.
                    picked = current_start
                pj["declaredInceptionDate"] = pj["inceptionDate"] = picked.isoformat()
            else:
                # Unreadable: the default set when Renewed was confirmed stays in place.
                logger.warning(f"[Clarification] First start date answer not understood")
        if break_ans:
            no_break = _no_break_from_answer(break_ans)
            if no_break is None:
                logger.warning(f"[Clarification] Renewed-without-break answer not understood")
            else:
                pj["continuousRenewal"] = no_break
        if break_conflict_ans and "document" in break_conflict_ans:
            statement = _document_break_statement(pj)
            if statement:
                pj["continuousRenewal"] = statement[0]
        if inception_ans:
            chosen = _date_from_answer(inception_ans)
            if chosen:
                pj["declaredInceptionDate"] = pj["inceptionDate"] = chosen.date().isoformat()
        if _was_asked(session, NEW_OR_RENEWED_QUESTION_ID) or break_conflict_ans or inception_ans:
            follow_up = await _continue_renewed(session)
            if follow_up:
                return follow_up
        else:
            fields = {}
            if first_start_ans and picked:
                fields["inception_date"] = _as_datetime(picked)
            if break_ans and no_break is not None:
                fields["continuous_renewal"] = no_break
            if fields:
                await _save_policy_answers(session, **fields)
            follow_up = _renewed_next_question(session, pj)
            if follow_up:
                return await _ask_clarification(session, [follow_up])

    if answers.keys() & POLICY_HISTORY_QUESTION_IDS:
        follow_up = await _complete_policy_history(session)
        if follow_up:
            return follow_up

    # Check if treatment date was answered (a picked date such as "14-Oct-2026", or today/yesterday)
    treatment_date_ans = answers.get("prescription_treatment_date")
    if treatment_date_ans:
        chosen_parsed = _date_from_answer(treatment_date_ans)
        if chosen_parsed:
            if not session.prescription_json:
                session.prescription_json = {}
            session.prescription_json["visitDate"] = chosen_parsed.strftime("%Y-%m-%d")
            session.prescription_json["consultationDate"] = chosen_parsed.strftime("%Y-%m-%d")

    # Check if hospitalization status was answered
    hosp_ans = str(answers.get("hospitalization_status", "") or answers.get("admission_type", "")).lower()
    if hosp_ans:
        if not session.prescription_json:
            session.prescription_json = {}
        # Order matters: "Not decided yet" contains "no", and "Outpatient" contains "patient".
        if any(k in hosp_ans for k in ("not decided", "not sure", "don't know", "dont know")):
            # Purpose of the check is "if I go to hospital": evaluate as an admission, and say so.
            session.prescription_json["hospitalizationRequired"] = True
            session.prescription_json["admissionAssumed"] = True
        elif any(k in hosp_ans for k in ("opd", "outpatient", "out-patient", "clinic", "not required", "not admitted")) \
                or hosp_ans.strip() == "no":
            session.prescription_json["hospitalizationRequired"] = False
        elif any(k in hosp_ans for k in ("yes", "admitted", "admission", "planned", "inpatient", "in-patient", "daycare", "day care")):
            session.prescription_json["hospitalizationRequired"] = True

    # Check if pre-existing status was answered
    ped_ans = str(answers.get("pre_existing_status", "")).lower()
    if ped_ans:
        if not session.prescription_json:
            session.prescription_json = {}
        if "yes" in ped_ans or "pre-existing" in ped_ans:
            session.prescription_json["isPreExisting"] = True
        elif "no" in ped_ans or "first time" in ped_ans or "new" in ped_ans:
            session.prescription_json["isPreExisting"] = False

    # Check if symptom onset / duration / past medical history was answered
    onset_ans = str(answers.get("symptom_onset_duration", "")).lower()
    pmh_ans = str(answers.get("past_medical_history", "")).lower()
    onset_date = _date_from_answer(answers.get("symptom_onset_duration")) if "today" not in onset_ans else None
    if onset_date:
        # The user entered the actual onset date: pre-existing if it is before the policy started.
        if not session.prescription_json:
            session.prescription_json = {}
        session.prescription_json["diagnosisDate"] = onset_date.strftime("%Y-%m-%d")
        pol_start_dt, _ = _parse_and_format_date((session.policy_json or {}).get("policyStartDate"))
        if pol_start_dt:
            session.prescription_json["isPreExisting"] = onset_date < pol_start_dt
    elif "pre-existing" in onset_ans or "pre-existing" in pmh_ans or "prior to policy" in onset_ans or "yes, previously" in pmh_ans or "years ago" in onset_ans or "months before" in onset_ans or "chronic" in onset_ans:
        if not session.prescription_json:
            session.prescription_json = {}
        session.prescription_json["isPreExisting"] = True
        import re
        from datetime import timedelta
        match = re.search(r"(\d{2}[-/]\d{2}[-/]\d{4}|\d{4}[-/]\d{2}[-/]\d{2})", str(onset_ans))
        if match:
            parsed_onset, _ = _parse_and_format_date(match.group(1))
            if parsed_onset:
                session.prescription_json["diagnosisDate"] = parsed_onset.strftime("%Y-%m-%d")
        else:
            # Approximate diagnosis date relative to policy start date
            pol_start_dt = None
            if session.policy_json and session.policy_json.get("policyStartDate"):
                pol_start_dt, _ = _parse_and_format_date(session.policy_json.get("policyStartDate"))
            base_date = pol_start_dt or datetime.now()

            if "more than 2 years" in onset_ans or "> 2 years" in onset_ans or "long-standing" in onset_ans:
                session.prescription_json["diagnosisDate"] = (base_date - timedelta(days=750)).strftime("%Y-%m-%d")
            elif "1 to 2 years" in onset_ans or "1 year" in onset_ans:
                session.prescription_json["diagnosisDate"] = (base_date - timedelta(days=400)).strftime("%Y-%m-%d")
            elif "1 to 6 months" in onset_ans or "recent" in onset_ans:
                session.prescription_json["diagnosisDate"] = (base_date - timedelta(days=90)).strftime("%Y-%m-%d")
            else:
                session.prescription_json["diagnosisDate"] = (base_date - timedelta(days=180)).strftime("%Y-%m-%d")
    elif "today" in onset_ans or "first time" in pmh_ans or "new illness" in onset_ans:
        if not session.prescription_json:
            session.prescription_json = {}
        session.prescription_json["isPreExisting"] = False

    policy_json = session.policy_json if hasattr(session, "policy_json") and session.policy_json else {}
    prescription_json = session.prescription_json or {}
    await _report_stage(on_stage, "rule_engine")
    br_results = enforce_business_rules(policy_json, prescription_json, policy_text=session.policy_text)
    session.business_rules = br_results
    session.status = "reanalyzing"
    await finish_analysis_write(session.save())

    # Answers to the decisive questions of a held-back analysis are applied
    # from the outcomes stored with it: no further AI call is needed.
    pending = session.pending_analysis or {}
    if pending:
        pending_ids = pending.get("questionIds") or []
        if pending.get("analysis") and pending_ids and all(qid in answers for qid in pending_ids):
            completed = await _complete_from_decisive_answers(
                session,
                policy_json=policy_json,
                prescription_json=prescription_json,
                br_results=br_results,
                answers=answers,
                background_tasks=background_tasks,
                on_stage=on_stage,
            )
            if completed is not None:
                return completed
        else:
            session.pending_analysis = {}
            await finish_analysis_write(session.save())

    logger.info(f"[Claim Analysis] Re-running AI analysis for session {session_id}")
    return await _run_llm_analysis(
        session, policy_json, prescription_json, br_results, background_tasks, on_stage=on_stage
    )
