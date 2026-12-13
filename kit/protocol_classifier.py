"""
Deterministic 16-category bot message classifier, `/games` menu parser,
ActionDecision (`NO_REPLY` default policy), and independent trusted authorisation gate.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Coroutine, Optional


class MessageCategory(str, Enum):
    NEW_QUESTION = "NEW_QUESTION"
    QUESTION_CONTINUATION = "QUESTION_CONTINUATION"
    QUESTION_UPDATE = "QUESTION_UPDATE"
    QUESTION_REMINDER = "QUESTION_REMINDER"
    QUESTION_LIST = "QUESTION_LIST"
    COMMAND_RESPONSE = "COMMAND_RESPONSE"
    ANSWER_RECORDED = "ANSWER_RECORDED"
    ANSWER_ACCEPTED = "ANSWER_ACCEPTED"
    ANSWER_REJECTED = "ANSWER_REJECTED"
    ANSWER_FEEDBACK = "ANSWER_FEEDBACK"
    DEADLINE_UPDATE = "DEADLINE_UPDATE"
    QUESTION_EXPIRED = "QUESTION_EXPIRED"
    QUESTION_ALREADY_ANSWERED = "QUESTION_ALREADY_ANSWERED"
    INFORMATIONAL_MESSAGE = "INFORMATIONAL_MESSAGE"
    ERROR_MESSAGE = "ERROR_MESSAGE"
    UNKNOWN_MESSAGE = "UNKNOWN_MESSAGE"


class ActionDecision(str, Enum):
    NO_REPLY = "NO_REPLY"
    SOLVE_AND_SUBMIT = "SOLVE_AND_SUBMIT"
    SOLVE_AND_RETRY = "SOLVE_AND_RETRY"
    DISCOVER_OPEN = "DISCOVER_OPEN"
    APPEND_CONTINUATION = "APPEND_CONTINUATION"
    UPDATE_STATE_NO_REPLY = "UPDATE_STATE_NO_REPLY"


@dataclass
class GameMenuEntry:
    title: str
    marks: Optional[float] = None
    status_line: str = ""
    is_attempted: bool = False
    is_not_attempted: bool = False
    is_completed: bool = False
    is_graded: bool = False
    is_closed: bool = False
    recorded_answer: Optional[str] = None
    open_button_text: Optional[str] = None


@dataclass
class ParsedMessage:
    category: MessageCategory
    raw_text: str
    question_key: Optional[str] = None
    canonical_title: Optional[str] = None
    slug: Optional[str] = None
    submission_prefix: Optional[str] = None
    already_answered: bool = False
    recorded_answer: Optional[str] = None
    changes_left: Optional[int] = None
    is_closed: bool = False
    retry_allowed: Optional[bool] = None
    feedback_summary: Optional[str] = None
    deadline_hint: Optional[str] = None
    menu_entries: list[GameMenuEntry] = field(default_factory=list)
    open_buttons: list[str] = field(default_factory=list)
    command_correlated: Optional[str] = None
    should_solve: bool = False
    confidence: str = "deterministic"
    recommended_action: ActionDecision = ActionDecision.NO_REPLY
    ai_reason: Optional[str] = None


def compute_content_hash(text: str) -> str:
    norm = re.sub(r"\s+", " ", (text or "").strip())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def normalize_title_slug(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").strip().lower()).strip("-")
    return slug[:64] if slug else "unknown"


def _flatten_buttons(buttons: Any) -> list[str]:
    if not buttons:
        return []
    out: list[str] = []
    for item in buttons:
        if isinstance(item, (list, tuple)):
            out.extend(_flatten_buttons(item))
        elif isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif hasattr(item, "text") and str(getattr(item, "text", "") or "").strip():
            out.append(str(getattr(item, "text")).strip())
        elif isinstance(item, dict) and item.get("text"):
            out.append(str(item["text"]).strip())
    return out


def extract_question_metadata(text: str) -> dict[str, Any]:
    """Extract canonical slug, title, submission prefix, recorded answer, closed status."""
    t = text or ""
    slug: Optional[str] = None
    sub_prefix: Optional[str] = None

    m_reply = re.search(r"Reply to this message to submit to\s+([A-Za-z0-9_-]+)", t, re.I)
    if m_reply:
        slug = m_reply.group(1).strip().lower()

    m_cmd = re.search(r"(/answer(?:@[A-Za-z0-9_]+)?\s+([A-Za-z0-9_-]+))\b", t, re.I)
    if m_cmd:
        slug = slug or m_cmd.group(2).strip().lower()
        sub_prefix = f"/answer {slug}"

    m_test = re.search(r"Practice task\s+([A-Za-z0-9_-]+)", t, re.I)
    is_test_agent = bool(
        re.search(r"\bAgent test\s*\(\d+\s*marks?\)", t, re.I)
        or re.search(r"Send\s+/test_agent\s+HASH", t, re.I)
    )
    test_token = m_test.group(1).strip() if m_test else None

    title: Optional[str] = None
    m_hdr = re.search(r"(?m)^([^\n·]{2,80}?)\s*·\s*(\d+(?:\.\d+)?)\s*marks?(?:\s|$)", t)
    if m_hdr:
        title = m_hdr.group(1).strip()

    recorded_answer: Optional[str] = None
    already_answered = False
    for pat in (
        r"Your current guess is\s+([^\n.]+)",
        r"Your checkpoint guess\s*\([^)]*\)\s*:\s*([^\n.]+)",
        r"Your answer:\s*([^\n]+)",
        r"Guess recorded:\s*([^\n.]+)",
        r"Answer recorded:\s*([^\n.]+)",
    ):
        m = re.search(pat, t, re.I)
        if m:
            recorded_answer = m.group(1).strip().rstrip(".")
            already_answered = True
            break

    if re.search(r"(?:You[’']ve|You have)\s+already\s+(?:completed|answered|submitted)", t, re.I):
        already_answered = True

    changes_left: Optional[int] = None
    m_chg = re.search(r"\b(\d+)\s+changes?\s+left\b", t, re.I)
    if m_chg:
        changes_left = int(m_chg.group(1))
        if changes_left == 0:
            already_answered = True

    is_closed = bool(
        re.search(
            r"Submissions are closed|Deadline has passed|Question is closed|Submissions closed",
            t,
            re.I,
        )
    )

    m_deadline = re.search(r"(?im)^.*?(?:Deadline|Ends?|Due|Closes?)\s*(?:is|:)?\s*([^\n]{4,80})$", t)
    deadline_hint = m_deadline.group(1).strip() if m_deadline else None

    question_key: Optional[str] = None
    if is_test_agent:
        question_key = (
            f"test_agent:{test_token}"
            if test_token
            else f"test_agent:{hashlib.sha256(t.strip().encode('utf-8')).hexdigest()[:16]}"
        )
        title = title or "Agent test"
        sub_prefix = "/test_agent"
    elif slug:
        question_key = f"slug:{slug}"
        title = title or slug.replace("-", " ").title()
    elif title:
        question_key = f"title:{normalize_title_slug(title)}"

    return {
        "slug": slug,
        "title": title,
        "question_key": question_key,
        "submission_prefix": sub_prefix,
        "already_answered": already_answered,
        "recorded_answer": recorded_answer,
        "changes_left": changes_left,
        "is_closed": is_closed,
        "is_test_agent": is_test_agent,
        "deadline_hint": deadline_hint,
    }


def parse_games_menu(text: str, buttons: Any = None) -> list[GameMenuEntry]:
    """Parse `/games` listing text and inline `Open <title>` buttons."""
    btn_list = _flatten_buttons(buttons)
    open_btns = {b[5:].strip().lower(): b for b in btn_list if b.lower().startswith("open ")}
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    entries: list[GameMenuEntry] = []

    i = 0
    while i < len(lines):
        m = re.match(r"^(.+?)\s*·\s*(\d+(?:\.\d+)?)\s*marks?$", lines[i], re.I)
        if m:
            title = m.group(1).strip()
            try:
                marks = float(m.group(2))
            except ValueError:
                marks = None
            status_parts: list[str] = []
            j = i + 1
            while j < len(lines) and len(status_parts) < 2:
                nxt = lines[j]
                if re.match(r"^(.+?)\s*·\s*(\d+(?:\.\d+)?)\s*marks?$", nxt, re.I):
                    break
                if nxt.startswith(("We will add new questions", "Reply to ")):
                    break
                status_parts.append(nxt)
                j += 1
            status_line = " | ".join(status_parts)
            sl = status_line.lower()
            is_graded = "graded" in sl
            is_completed = "completed" in sl
            is_not_attempted = "not attempted" in sl
            is_attempted = ("attempted" in sl) and not is_not_attempted
            is_closed = "submissions are closed" in sl or "closed" in sl
            rec = None
            m_rec = re.search(
                r"(?:Your current guess is|Your answer:|Your checkpoint guess[^:]*:)\s*([^\n|]+)",
                status_line,
                re.I,
            )
            if m_rec:
                rec = m_rec.group(1).strip().rstrip(".")
                is_attempted = True

            entries.append(
                GameMenuEntry(
                    title=title,
                    marks=marks,
                    status_line=status_line,
                    is_attempted=is_attempted,
                    is_not_attempted=is_not_attempted,
                    is_completed=is_completed,
                    is_graded=is_graded,
                    is_closed=is_closed,
                    recorded_answer=rec,
                    open_button_text=open_btns.get(title.lower()),
                )
            )
            i = max(i + 1, j)
            continue

        m_grp = re.match(r"^([A-Za-z0-9][A-Za-z0-9 _-]{2,60}):\s*(.+)$", lines[i])
        if m_grp:
            cand_title = m_grp.group(1).strip()
            if cand_title.lower() not in {"p2 group", "total marks earned", "group", "signed in as"} and cand_title.lower() in open_btns:
                status_line = m_grp.group(2).strip()
                sl = status_line.lower()
                entries.append(
                    GameMenuEntry(
                        title=cand_title,
                        status_line=status_line,
                        is_attempted="confirmed" in sl or "attempted" in sl,
                        is_not_attempted="not attempted" in sl,
                        is_closed="closed" in sl,
                        open_button_text=open_btns.get(cand_title.lower()),
                    )
                )
        i += 1
    return entries


def _looks_like_standalone_question(text: str) -> bool:
    t = (text or "").strip()
    if len(t) < 20:
        return False
    has_task = bool(
        re.search(
            r"(?i)\b(?:task|question|problem|challenge|compute|calculate|find the|determine|"
            r"write a|download|query|fetch|parse|convert|count|how many|what is the|"
            r"run git|return only|send\s+/|reply with|submit|dataset|csv|json|sql|duckdb|github|http[s]?://)\b",
            t,
        )
    )
    has_cue = bool(
        re.search(r"(?i)(?:\?|return\b|compute\b|calculate\b|find\b|determine\b|reply\b|submit\b|send\b|output\b|answer\b)", t)
    )
    return has_task and has_cue


def classify_message(
    text: str,
    *,
    buttons: Any = None,
    reply_to_msg_id: Optional[int] = None,
    pending_command: Optional[str] = None,
    known_questions: Optional[dict[str, dict[str, Any]]] = None,
    known_source_msg_ids: Optional[dict[int, str]] = None,
) -> ParsedMessage:
    """Deterministically classify a bot message into one of 16 MessageCategory values."""
    raw = (text or "").strip()
    btn_list = _flatten_buttons(buttons)
    open_btns = [b for b in btn_list if b.lower().startswith("open ") and b.lower() != "open bot privately"]
    lower = raw.lower()

    if not raw and not btn_list:
        return ParsedMessage(category=MessageCategory.UNKNOWN_MESSAGE, raw_text=raw)

    if ("signed in as" not in lower) and (
        ("total marks earned:" in lower or "we will add new questions" in lower or any("refresh games" in b.lower() for b in btn_list))
        and (bool(open_btns) or "project" in lower)
    ):
        return ParsedMessage(
            category=MessageCategory.QUESTION_LIST,
            raw_text=raw,
            menu_entries=parse_games_menu(raw, buttons),
            open_buttons=open_btns,
            command_correlated=pending_command if pending_command and "/games" in pending_command else None,
        )

    if ("signed in as" in lower and "questions available" in lower) or (
        pending_command in {"/start", "/help"} and "play games" in [b.lower() for b in btn_list]
    ):
        return ParsedMessage(
            category=MessageCategory.COMMAND_RESPONSE,
            raw_text=raw,
            open_buttons=[b for b in btn_list if b.lower() == "play games"],
            command_correlated=pending_command,
        )

    meta = extract_question_metadata(raw)
    is_opened = bool(
        meta["is_test_agent"]
        or meta["slug"]
        or re.search(r"(?m)^[^\n·]{2,80}\s*·\s*\d+(?:\.\d+)?\s*marks?(?:\s|$)", raw)
    )

    if not is_opened:
        if any(
            p in lower
            for p in (
                "open a question from games before sending an answer",
                "invalid command",
                "unknown command",
                "submission failed",
                "submissions are not open",
                "no changes left today",
                "rate limit exceeded",
            )
        ) or re.match(r"^(?:error|failed)\s*:", lower):
            return ParsedMessage(category=MessageCategory.ERROR_MESSAGE, raw_text=raw, feedback_summary=raw[:200])

        if re.match(r"^(?:✅\s*)?correct(?:[!.\s]|$)", lower) or any(
            p in lower for p in ("answer accepted", "marked correct", "full marks awarded", "send a correct answer")
        ):
            return ParsedMessage(category=MessageCategory.ANSWER_ACCEPTED, raw_text=raw, feedback_summary=raw[:240], retry_allowed=False)

        if any(
            p in lower
            for p in (
                "your answer is unchanged",
                "your mark must be",
                "incorrect",
                "wrong answer",
                "answer rejected",
                "invalid answer format",
                "does not match expected",
                "try again",
            )
        ):
            retry_ok = not any(p in lower for p in ("submissions are closed", "0 changes left", "no changes left"))
            return ParsedMessage(category=MessageCategory.ANSWER_REJECTED, raw_text=raw, feedback_summary=raw[:300], retry_allowed=retry_ok)

        m_rec = re.match(r"^(?:✅\s*)?(?:guess|answer|submission)\s+recorded\s*:?\s*(.*)$", raw, re.I | re.S)
        if m_rec or "has been recorded" in lower or "answer saved" in lower:
            val = m_rec.group(1).strip().split(".")[0] if m_rec else None
            return ParsedMessage(
                category=MessageCategory.ANSWER_RECORDED,
                raw_text=raw,
                already_answered=True,
                recorded_answer=val[:120] if val else "recorded",
                feedback_summary=raw[:240],
                retry_allowed=False,
            )

    if (
        re.search(r"\bcheckpoint\s*:", lower)
        or re.search(r"\bdeadline\s+(?:extended|updated|is now|reminder)\b", lower)
        or raw.lstrip().startswith("⏰")
    ) and "reply to this message to submit" not in lower:
        return ParsedMessage(category=MessageCategory.DEADLINE_UPDATE, raw_text=raw, feedback_summary=raw[:240])

    if re.match(r"^(?:🔔\s*)?(?:reminder|gentle reminder|don[’']t forget)\b", lower) and "reply to this message to submit" not in lower:
        qkey = meta["question_key"]
        qtitle = meta["title"]
        if not qkey and known_questions:
            for k, info in known_questions.items():
                t = (info.get("canonical_title") or "").strip()
                if t and t.lower() in lower:
                    qkey = k
                    qtitle = t
                    break
        return ParsedMessage(category=MessageCategory.QUESTION_REMINDER, raw_text=raw, question_key=qkey, canonical_title=qtitle, slug=meta["slug"])

    if not is_opened and re.match(r"^(?:feedback|evaluation|score|result)\s*:", lower):
        return ParsedMessage(category=MessageCategory.ANSWER_FEEDBACK, raw_text=raw, feedback_summary=raw[:300])

    if is_opened:
        qkey = meta["question_key"] or f"content:{compute_content_hash(raw)[:16]}"
        if meta["is_closed"] and not meta["already_answered"]:
            return ParsedMessage(category=MessageCategory.QUESTION_EXPIRED, raw_text=raw, question_key=qkey, canonical_title=meta["title"], slug=meta["slug"], is_closed=True, deadline_hint=meta["deadline_hint"])
        if meta["already_answered"] or meta["is_closed"]:
            return ParsedMessage(category=MessageCategory.QUESTION_ALREADY_ANSWERED, raw_text=raw, question_key=qkey, canonical_title=meta["title"], slug=meta["slug"], submission_prefix=meta["submission_prefix"], already_answered=True, recorded_answer=meta["recorded_answer"], changes_left=meta["changes_left"], is_closed=meta["is_closed"], deadline_hint=meta["deadline_hint"])
        if known_questions and qkey in known_questions:
            prev = known_questions[qkey]
            st = str(prev.get("status") or "").upper()
            if st in {"ANSWER_RECORDED", "ACCEPTED", "EXPIRED", "CLOSED", "SUBMISSION_PENDING", "SUBMISSION_UNKNOWN", "SOLUTION_VERIFIED", "PROCESSING"}:
                return ParsedMessage(category=MessageCategory.QUESTION_REMINDER, raw_text=raw, question_key=qkey, canonical_title=meta["title"], slug=meta["slug"], already_answered=st in {"ANSWER_RECORDED", "ACCEPTED"}, recorded_answer=prev.get("recorded_answer") or prev.get("answer"))
            if (prev.get("question_text") or "").strip() == raw:
                return ParsedMessage(category=MessageCategory.QUESTION_REMINDER, raw_text=raw, question_key=qkey, canonical_title=meta["title"], slug=meta["slug"])
            return ParsedMessage(category=MessageCategory.QUESTION_UPDATE, raw_text=raw, question_key=qkey, canonical_title=meta["title"], slug=meta["slug"], submission_prefix=meta["submission_prefix"])
        return ParsedMessage(category=MessageCategory.NEW_QUESTION, raw_text=raw, question_key=qkey, canonical_title=meta["title"], slug=meta["slug"], submission_prefix=meta["submission_prefix"], changes_left=meta["changes_left"], deadline_hint=meta["deadline_hint"], should_solve=True, recommended_action=ActionDecision.SOLVE_AND_SUBMIT)

    if reply_to_msg_id and known_source_msg_ids and reply_to_msg_id in known_source_msg_ids:
        return ParsedMessage(category=MessageCategory.QUESTION_CONTINUATION, raw_text=raw, question_key=known_source_msg_ids[reply_to_msg_id])

    if any(p in lower for p in ("announcement:", "notice:", "maintenance", "good morning", "thank you", "signed in as", "we will add new questions", "each student must send /join", "can your ai work while you sleep")) or re.match(r"^(?:hi|hello|hey|welcome|ok|okay|noted|thanks)[!.\s]*$", lower):
        return ParsedMessage(category=MessageCategory.INFORMATIONAL_MESSAGE, raw_text=raw)

    if _looks_like_standalone_question(raw):
        qkey = meta["question_key"] or f"content:{compute_content_hash(raw)[:16]}"
        if known_questions and qkey in known_questions:
            return ParsedMessage(category=MessageCategory.QUESTION_REMINDER, raw_text=raw, question_key=qkey, canonical_title=meta["title"])
        return ParsedMessage(category=MessageCategory.NEW_QUESTION, raw_text=raw, question_key=qkey, canonical_title=meta["title"] or raw.splitlines()[0][:64], should_solve=True, recommended_action=ActionDecision.SOLVE_AND_SUBMIT)

    return ParsedMessage(category=MessageCategory.UNKNOWN_MESSAGE, raw_text=raw, command_correlated=pending_command)


async def classify_with_ai_fallback(
    text: str,
    *,
    ai_classifier: Optional[Callable[[str, dict[str, Any]], Coroutine[Any, Any, Any]]] = None,
    context: Optional[dict[str, Any]] = None,
    cached_result: Optional[dict[str, Any]] = None,
    **kwargs: Any,
) -> ParsedMessage:
    parsed = classify_message(text, **kwargs)
    if parsed.category != MessageCategory.UNKNOWN_MESSAGE:
        return parsed

    raw_ai = cached_result
    if raw_ai is not None:
        parsed.confidence = "cached_ai"
    elif ai_classifier is not None:
        try:
            raw_ai = await ai_classifier(text, context or {})
            parsed.confidence = "contextual_ai"
        except Exception:
            return parsed

    if not raw_ai:
        return parsed

    try:
        if isinstance(raw_ai, str):
            data = json.loads(raw_ai) if raw_ai.strip().startswith("{") else {"category": raw_ai.strip()}
        elif isinstance(raw_ai, dict):
            data = raw_ai
        else:
            return parsed
        cat = MessageCategory(str(data.get("category") or "").strip().upper())
        try:
            rec = ActionDecision(str(data.get("recommended_action") or "NO_REPLY").strip().upper())
        except ValueError:
            rec = ActionDecision.NO_REPLY
        parsed.category = cat
        parsed.recommended_action = rec
        parsed.ai_reason = str(data.get("reason") or "")[:300] or None
        parsed.should_solve = cat == MessageCategory.NEW_QUESTION
        if cat == MessageCategory.NEW_QUESTION and not parsed.question_key:
            parsed.question_key = f"content:{compute_content_hash(text)[:16]}"
    except Exception:
        return parsed
    return parsed


def authorise_action(
    parsed: ParsedMessage,
    existing_question: Optional[dict[str, Any]] = None,
    *,
    correlated_question: Optional[dict[str, Any]] = None,
) -> tuple[ActionDecision, str]:
    """
    Independent orchestrator security & policy gate.
    AI recommendations are advisory only; default decision is always NO_REPLY.
    """
    cat = parsed.category
    q = existing_question or correlated_question
    label = parsed.canonical_title or parsed.question_key or (q.get("canonical_title") if q else None) or "this item"

    if cat == MessageCategory.INFORMATIONAL_MESSAGE:
        return ActionDecision.NO_REPLY, "I received an announcement from the bot. It does not require an answer or any further action, so I will not reply."
    if cat == MessageCategory.DEADLINE_UPDATE:
        return ActionDecision.NO_REPLY, "I received a deadline or checkpoint update. No reply is required, so I will take no action."
    if cat == MessageCategory.QUESTION_ALREADY_ANSWERED:
        rec = parsed.recorded_answer or (q.get("recorded_answer") if q else None) or "existing submission"
        return ActionDecision.UPDATE_STATE_NO_REPLY, f"An answer ({rec}) is already recorded for {label}. I will preserve the submission and take no further action."
    if cat == MessageCategory.QUESTION_REMINDER:
        if q and (q.get("manual_protected") or str(q.get("status") or "").upper() in {"ANSWER_RECORDED", "ACCEPTED", "EXPIRED", "CLOSED", "SUBMISSION_PENDING", "SUBMISSION_UNKNOWN"}):
            return ActionDecision.NO_REPLY, f"This is a reminder for an existing question ({label}). An answer is already recorded, so I will preserve the submission and take no further action."
        return ActionDecision.NO_REPLY, f"This is a reminder for {label}, which is already tracked. I will not create a duplicate task or send a reply."
    if cat in {MessageCategory.ANSWER_RECORDED, MessageCategory.ANSWER_ACCEPTED}:
        return ActionDecision.UPDATE_STATE_NO_REPLY, f"The bot confirmed the answer for {label} ({cat.value}). I updated state and will not reply."
    if cat == MessageCategory.QUESTION_EXPIRED:
        return ActionDecision.UPDATE_STATE_NO_REPLY, f"The question ({label}) is expired or closed. I recorded its status and will not reply."
    if cat == MessageCategory.ERROR_MESSAGE:
        return ActionDecision.UPDATE_STATE_NO_REPLY, "I received an error notice from the bot. I will not reply or retry automatically."
    if cat == MessageCategory.QUESTION_CONTINUATION:
        return ActionDecision.APPEND_CONTINUATION, f"I received a continuation for {label} and attached it to internal state without replying."
    if cat == MessageCategory.QUESTION_UPDATE:
        if q and str(q.get("status") or "").upper() in {"DISCOVERED", "OPENING"} and not q.get("manual_protected"):
            return ActionDecision.SOLVE_AND_SUBMIT, f"I opened the previously discovered unanswered question ({label}) and queued it for solving."
        return ActionDecision.NO_REPLY, f"I received an update for {label}, but it is not an explicitly eligible unopened question; no task was created."
    if cat == MessageCategory.QUESTION_LIST:
        return ActionDecision.DISCOVER_OPEN, "I parsed the /games list. Protected items are preserved; only unattempted open questions are eligible for inspection."
    if cat == MessageCategory.ANSWER_REJECTED:
        if q is None or q.get("manual_protected") or str(q.get("status") or "").upper() == "ACCEPTED":
            return ActionDecision.NO_REPLY, "I received rejection or ambiguous feedback that will not overwrite any existing or protected answer."
        if not parsed.retry_allowed or int(q.get("attempt_count") or 0) >= 3:
            return ActionDecision.UPDATE_STATE_NO_REPLY, f"The bot rejected the answer for {label} and no retry is permitted."
        return ActionDecision.SOLVE_AND_RETRY, f"The bot explicitly rejected the answer for {label} and permits resubmission. I will revise it internally before submitting."
    if cat == MessageCategory.NEW_QUESTION:
        if q and (q.get("manual_protected") or str(q.get("status") or "").upper() in {"ANSWER_RECORDED", "ACCEPTED", "EXPIRED", "CLOSED", "SUBMISSION_PENDING", "SUBMISSION_UNKNOWN", "SOLUTION_VERIFIED", "PROCESSING"}):
            return ActionDecision.NO_REPLY, f"This message refers to an already protected question ({label}). I will take no action."
        return ActionDecision.SOLVE_AND_SUBMIT, f"I identified a new unanswered question ({label}) and queued it for internal solving and verification."
    return ActionDecision.NO_REPLY, "I received a message whose required action is unclear. I will not submit anything or modify any existing answers."
