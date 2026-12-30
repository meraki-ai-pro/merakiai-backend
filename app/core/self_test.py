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
- The wrong options are plausible mistakes, similar in length and style to the
  right one, and definitely wrong.
- The options are shuffled later. Never refer to an option by letter or
  position, and never write "all of the above" or "none of the above".
- Each question stands on its own: never mention "the text", "the passage",
  "the slide" or a figure the student cannot see.
- Do not repeat or reword a question from ALREADY WRITTEN. Test another idea.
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


def keep_latex(reply: str) -> str:
    """Double the backslashes a model forgot to double, so $\\frac$ and $\\times$
    are not read as a form feed and a tab. Proper escapes are left alone."""
    return _ESCAPES.sub(lambda m: m.group(1) or r"\\", reply)


def _same(text: str) -> str:
    return " ".join(text.split()).casefold()


def next_gap(counts: dict[str, int]) -> tuple[str, int] | None:
    """The first level short of its number, and how many to write now."""
    for level in LEVELS:
        missing = NEEDED[level] - counts.get(level, 0)
        if missing > 0:
            return level, min(missing, SET_SIZE)
    return None


def answerable(options: list[str], correct_answer: str) -> bool:
    """Four different options, one of them the answer."""
    return len(options) == 4 and all(options) and len(set(options)) == 4 and correct_answer in options


def usable_questions(raw: list, existing_prompts: list[str]) -> list[dict]:
    """The questions worth keeping, options shuffled, repeats dropped."""
    from app.ai.rag.modes_sessions.service import shuffle_mcq

    seen = {_same(p) for p in existing_prompts}
    kept = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        prompt = str(item.get("question") or "").strip()
        keyed = shuffle_mcq({"options": item.get("options"),
                             "correct_answer": str(item.get("correct_answer") or "")})
        if not prompt or _same(prompt) in seen or not keyed:
            continue
        options = list(keyed["options"].values())
        if not answerable(options, keyed["correct_answer"]) or any(map(_POSITIONAL.search, options)):
            continue
        seen.add(_same(prompt))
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
        f"Module: {module['title']}\nLevel: {level}\nWrite {count} questions.\n\n"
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
