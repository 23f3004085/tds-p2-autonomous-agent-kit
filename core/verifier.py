"""Deterministic answer verification and output formatting."""

from __future__ import annotations

import re
import ast
import operator
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Optional

from kit.telegram_policy import contains_secret, scan_text_for_violations

_BINARY_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPERATORS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


@dataclass(frozen=True)
class VerificationResult:
    passed: bool
    confidence: float
    evidence: tuple[str, ...]


def _eval_arithmetic(node: ast.AST):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY_OPERATORS:
        left, right = _eval_arithmetic(node.left), _eval_arithmetic(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > 10:
            raise ValueError("Exponent too large for deterministic verifier")
        return _BINARY_OPERATORS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPERATORS:
        return _UNARY_OPERATORS[type(node.op)](_eval_arithmetic(node.operand))
    raise ValueError("Unsupported arithmetic expression")


def _numeric_check(question: str, answer: str) -> Optional[tuple[bool, str]]:
    expression = re.search(
        r"(?i)\b(?:what is|calculate|compute|evaluate)\s+([0-9().+\-*/% ]{3,80})[?\.]?",
        question,
    )
    if not expression:
        return None
    expr = expression.group(1).strip()
    try:
        expected = _eval_arithmetic(ast.parse(expr, mode="eval").body)
    except (SyntaxError, ValueError, ZeroDivisionError, OverflowError):
        return None

    answer_matches = re.findall(r"(?<![A-Za-z])[-+]?\d+(?:,\d{3})*(?:\.\d+)?", answer)
    if not answer_matches:
        return False, "arithmetic_expression_found_but_no_numeric_answer"
    try:
        observed = Decimal(answer_matches[-1].replace(",", ""))
        expected_decimal = Decimal(str(expected))
    except InvalidOperation:
        return False, "numeric_answer_could_not_be_parsed"
    equal = observed == expected_decimal
    return equal, f"independent_arithmetic: {expr} = {expected_decimal}; candidate={observed}"

def format_answer(answer: str, submission_prefix: str | None = None) -> str:
    text = str(answer or "").strip()
    if not text:
        raise ValueError("Empty answer blocked")
    if contains_secret(text):
        raise PermissionError("Secret-shaped answer blocked")
    violations = scan_text_for_violations(text)
    if violations:
        raise PermissionError("PII or sensitive-path answer blocked")
    prefix = (submission_prefix or "").strip()
    if prefix:
        if text.startswith(prefix):
            return text
        if prefix == "/test_agent" and re.search(r"^/test_agent(?:\s|$)", text, re.I):
            return text
        return f"{prefix} {text}"
    return text


def verify_answer(answer: str, submission_prefix: str | None = None) -> str:
    formatted = format_answer(answer, submission_prefix)
    if len(formatted) > 4000:
        raise ValueError("Answer exceeds Telegram message limit")
    return formatted


def verify_candidate(
    question: str,
    answer: str,
    submission_prefix: str | None = None,
) -> VerificationResult:
    """Verify formatting and only claim correctness when a deterministic check exists."""
    try:
        formatted = verify_answer(answer, submission_prefix)
    except (ValueError, PermissionError) as exc:
        return VerificationResult(False, 0.0, (f"format_or_safety_check_failed: {exc}",))

    normalized_question = (question or "").strip()
    if len(normalized_question) < 15:
        return VerificationResult(False, 0.0, ("question_is_incomplete_or_too_short",))
    if normalized_question.endswith(("+", "-", "*", "/", "=", "because", "such as")):
        return VerificationResult(False, 0.0, ("question_appears_truncated",))

    evidence = ["answer_format_and_secret_scan_passed"]
    numerical = _numeric_check(normalized_question, formatted)
    if numerical is not None:
        passed, detail = numerical
        evidence.append(detail)
        return VerificationResult(passed, 0.99 if passed else 0.0, tuple(evidence))

    code = formatted
    if "```" in code:
        match = re.search(r"```(?:python|py)?\s*(.*?)```", code, re.I | re.S)
        if match:
            try:
                ast.parse(match.group(1))
            except SyntaxError as exc:
                return VerificationResult(False, 0.0, tuple(evidence + [f"python_syntax_failed: {exc.msg}"]))
            evidence.append("python_syntax_passed")

    evidence.append("independent_correctness_check_unavailable; refusing submission")
    return VerificationResult(False, 0.0, tuple(evidence))
