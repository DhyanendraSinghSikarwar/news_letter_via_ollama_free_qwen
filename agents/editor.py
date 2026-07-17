"""Editor agent: compose the editorial wrapper in one LLM call."""

from __future__ import annotations

from core import llm
from core.state import Article, IssueState


def compose(state: IssueState, cfg: dict) -> IssueState:
    """Single editor-model call producing title, intro, top pick, closing.

    If the model's ``top_pick_title`` does not exactly match a selected story,
    fall back to the highest-scored article's title.
    """
    model = cfg["models"]["editor"]
    num_ctx = cfg["models"]["num_ctx"]
    tone = cfg["issue"].get("tone", "professional, factual")

    stories = state.selected
    highest = max(stories, key=lambda a: a.score) if stories else None

    listing = "\n".join(
        f"{i+1}. [{a.category}] {a.title} (score {a.score})\n   {a.summary}"
        for i, a in enumerate(stories)
    )

    prompt = (
        "You are the editor of a weekly AI newsletter.\n"
        f"Tone: {tone}.\n\n"
        "Given the selected stories below, write the editorial framing.\n"
        'Respond as JSON with exactly these keys:\n'
        '{"issue_title": "<4-8 words, punchy>", '
        '"intro": "<2-3 sentences connecting this week\'s themes>", '
        '"top_pick_title": "<the EXACT title of the single most important '
        'story from the list>", '
        '"closing": "<1-2 sentences>"}\n\n'
        f"STORIES:\n{listing}"
    )

    def validate(parsed):
        required = {"issue_title", "intro", "top_pick_title", "closing"}
        if not isinstance(parsed, dict) or not required.issubset(parsed):
            raise ValueError(f"JSON must contain keys: {', '.join(sorted(required))}.")
        for key in required:
            if not str(parsed[key]).strip():
                raise ValueError(f'"{key}" must be non-empty.')
        return {k: str(parsed[k]).strip() for k in required}

    try:
        res = llm.json_call(
            model=model, prompt=prompt, validate=validate,
            kind="editor", num_ctx=num_ctx,
        )
        state.issue_title = res["issue_title"]
        state.intro = res["intro"]
        state.top_pick_title = res["top_pick_title"]
        state.closing = res["closing"]
    except llm.LLMValidationError:
        # Deterministic fallback so a run never dies at the last step.
        state.issue_title = f"AI Weekly — {state.date_str}"
        state.intro = "This week's most notable developments in AI, curated automatically."
        state.top_pick_title = highest.title if highest else ""
        state.closing = "See you next week."

    # Enforce that top_pick_title matches a real selected story.
    titles = {a.title for a in stories}
    if state.top_pick_title not in titles:
        state.top_pick_title = highest.title if highest else ""

    return state
