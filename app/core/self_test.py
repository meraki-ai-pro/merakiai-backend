"""Self-Test rules (sql/034): the question bank and how it is written.

Everyone on a module draws from one bank, written in advance and checked by the
instructor. A student answers five sets of five and never sees a repeat, so
each level holds the most any path through the levels can use.
"""

from __future__ import annotations

import asyncio
import re

LEVELS = ("basic", "intermediate", "advanced")
SET_SIZE = 5
SETS = 5
# Start at basic, move one level at a time: basic can fill all five sets,
# intermediate sets 2-5, advanced sets 3-5.
NEEDED = {"basic": 25, "intermediate": 20, "advanced": 15}

_WINDOW = 8  # passages per batch

_SYSTEM = r"""You write multiple-choice questions for a university self-test.

Return JSON only:
{"questions": [{"question": "...", "explanation": "...",
  "options": {"A": "...", "B": "...", "C": "...", "D": "..."},
  "correct_answer": "..."}]}

Rules:
- Use ONLY the reference material. Every question must be answerable from it.
- Work the answer out in "explanation" first, in one or two sentences, before
  writing the options. The instructor reads it to check the answer.
- Exactly four different options, exactly one of them correct.
  "correct_answer" copies the full text of the correct option exactly.
- The wrong options are plausible mistakes and definitely wrong, even to an
  expert reading the question another way.
- Keep options short, and put reasons in "explanation", not in the right option.
  The right option must not stand out by its length or detail.
- The options are shuffled later. Never refer to an option by letter or
  position, and never write "all of the above" or "none of the above".
- Each question stands on its own: never mention "the text", "the passage",
  "the slide", "the reference material" or a figure the student cannot see.
- Do not repeat or reword a question from ALREADY WRITTEN. Test another idea, or
  the same idea with a new function, new numbers and a new situation.
- Students see these questions together, so none may give away another's answer.
  Never write a pair where one asks for a value and the next supplies it.
- Work out every number and condition you state in a question. They must be
  true, agree with each other, and not already settle the answer.
- Write mathematics as LaTeX inside $...$, with every backslash doubled as JSON
  requires: "$\\frac{1}{2}$".

Levels:
- basic: recall or recognise one definition, fact or single step.
- intermediate: apply one idea to a new case, or link two ideas.
- advanced: multi-step reasoning, a comparison, or finding an error."""

# LaTeX commands that begin like a JSON escape: "\times" would be read as a tab.
# \b and \f need no list, because nobody writes a real backspace or form feed.
_LOOKALIKES = (
    r"n(?:eq?|abla|ot|otin|u|eg|i|mid|leq|geq|exists|parallel|subseteq)"
    r"|t(?:imes|heta|anh?|ext[a-z]*|frac|o|op|riangle[a-z]*|au|ilde|herefore)"
    r"|r(?:ho|ight[a-z]*|angle|ceil|floor)"
)
_ESCAPES = re.compile(
    r'(\\\\|\\["/]|\\u[0-9a-fA-F]{4}|\\(?!(?:' + _LOOKALIKES + r")(?![A-Za-z]))[nrt])|\\"
)
# These stop making sense once the options are shuffled.
_POSITIONAL = re.compile(r"\bof (?:the )?(?:above|below|these)\b", re.I)
_UNSEEN = re.compile(r"\breference material\b", re.I)
# Told not to, the model still writes a question twice, or one that states the
# answer to another. Both reuse most of the wording and numbers.
# Short questions share most of their words by nature ("sample mean", "sample
# variance"), so those are dropped only when they are the same.
# ponytail: word overlap, measured on real banks; the same idea in fresh words
# gets through, so the instructor's read is still needed.
_TOO_ALIKE = 0.8
_LONG = 15  # different words
_SPARE = 3  # extra questions asked for, to cover the ones dropped


def keep_latex(reply: str) -> str:
    """Double the backslashes a model forgot to double, so $\\frac$ and $\\times$
    are not read as a form feed and a tab. Proper escapes are left alone."""
    return _ESCAPES.sub(lambda m: m.group(1) or r"\\", reply)


def _words(text: str) -> set[str]:
    return set(re.findall(r"\d+(?:\.\d+)?|[^\W\d_]+", text.casefold()))


def repeats(prompt: str, others: list[str]) -> bool:
    """Whether a question is the same as, or a near-copy of, one of the others."""
    words = _words(prompt)
    for other in others:
        if " ".join(prompt.split()).casefold() == " ".join(other.split()).casefold():
            return True
        theirs = _words(other)
        shorter = min(len(words), len(theirs))
        if shorter >= _LONG and len(words & theirs) >= _TOO_ALIKE * shorter:
            return True
    return False


def next_gap(counts: dict[str, int]) -> tuple[str, int] | None:
    """The first level short of its number, and how many to write now."""
    for level in LEVELS:
        missing = NEEDED[level] - counts.get(level, 0)
        if missing > 0:
            return level, min(missing, SET_SIZE)
    return None


def next_level(level: str, correct: int) -> str:
    """4-5 right goes up a level, 3 stays, 0-2 goes down."""
    step = 1 if correct >= 4 else 0 if correct == 3 else -1
    return LEVELS[min(max(LEVELS.index(level) + step, 0), len(LEVELS) - 1)]


def pick_set(bank: list[dict], level: str, used: set[str]) -> list[dict]:
    """The next five at this level, in bank order, so that everyone on the same
    path through the levels answers the same questions."""
    unused = [q for q in bank if q["difficulty"] == level and q["id"] not in used]
    return sorted(unused, key=lambda q: (q["position"], q["id"]))[:SET_SIZE]


def mark(questions: list[dict], answers: list[dict]) -> tuple[int, list[dict]]:
    """Score and per-question record. ValueError unless every question has
    exactly one answer, chosen from its own options."""
    by_id = {q["id"]: q for q in questions}
    if sorted(a["question_id"] for a in answers) != sorted(by_id):
        raise ValueError("one answer per question")
    if any(a["choice"] not in by_id[a["question_id"]]["options"] for a in answers):
        raise ValueError("not one of the options")
    marked = [{
        "question_id": a["question_id"], "choice": a["choice"],
        "correct": a["choice"] == by_id[a["question_id"]]["correct_answer"],
        # Reported by the browser: kept for analysis, never trusted for marking.
        "seconds": min(max(round(a["seconds"] or 0), 0), 86400),
    } for a in answers]
    return sum(a["correct"] for a in marked), marked


def answerable(options: list[str], correct_answer: str) -> bool:
    """Four different options, one of them the answer."""
    return len(options) == 4 and all(options) and len(set(options)) == 4 and correct_answer in options


def usable_questions(raw: list, existing_prompts: list[str]) -> list[dict]:
    """The questions worth keeping, options shuffled, repeats dropped."""
    from app.ai.rag.modes_sessions.service import shuffle_mcq

    seen = list(existing_prompts)
    kept = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        prompt = str(item.get("question") or "").strip()
        keyed = shuffle_mcq({"options": item.get("options"),
                             "correct_answer": str(item.get("correct_answer") or "")})
        if not prompt or not keyed or _UNSEEN.search(prompt) or repeats(prompt, seen):
            continue
        options = list(keyed["options"].values())
        if not answerable(options, keyed["correct_answer"]) or any(map(_POSITIONAL.search, options)):
            continue
        seen.append(prompt)
        kept.append({
            "prompt": prompt, "options": options, "correct_answer": keyed["correct_answer"],
            "explanation": str(item.get("explanation") or "").strip(),
        })
    return kept


async def module_passages(course_id: str, module_id: str, query: str) -> list[str]:
    """Passages from this module's files only, best match first.

    A file is stored under each mode it was uploaded for, so all are read and
    one uploaded for several counts once.
    """
    from app.ai.rag.retriever import retrieve

    found = await asyncio.gather(*(
        retrieve(query, mode, course_id, top_k=40, candidates=60, module_id=module_id, strict_module=True)
        for mode in ("learn", "review", "application")
    ))
    chunks = sorted((c for batch in found for c in batch), key=lambda c: c.dense_score, reverse=True)
    return list(dict.fromkeys(c.context_text for c in chunks))


def passage_window(passages: list[str], written: int) -> list[str]:
    """A different stretch of the module for each batch, wrapping round."""
    if len(passages) <= _WINDOW:
        return passages
    start = written // SET_SIZE * _WINDOW % len(passages)
    return (passages + passages)[start:start + _WINDOW]


async def write_questions(module: dict, level: str, count: int, passages: list[str],
                          existing_prompts: list[str]) -> list[dict]:
    """Ask for ``count`` questions. May return fewer; raises if the reply is unreadable."""
    from app.ai.rag.claude import generate_response
    from app.ai.rag.modes_sessions.service import safe_parse_json_with_retry

    prompt = (
        f"Module: {module['title']}\nLevel: {level}\nWrite {count + _SPARE} questions.\n\n"
        "REFERENCE MATERIAL:\n" + "\n\n".join(passages)
        + "\n\nALREADY WRITTEN:\n" + ("\n".join(f"- {p}" for p in existing_prompts) or "(none)")
    )

    async def ask() -> str:
        return keep_latex(await generate_response(
            prompt=prompt, mode="self_test_generation",
            system_parts=[{"type": "text", "text": _SYSTEM}],
        ))

    parsed = await safe_parse_json_with_retry(await ask(), ask, label="self-test questions")
    raw = parsed.get("questions") if isinstance(parsed, dict) else None
    return usable_questions(raw, existing_prompts)[:count]
