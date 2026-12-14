"""Owner rulings that many tests check: one list each (AGENTS.md, "Pin a rule once")."""
import re

# "No chevron expanders": the characters a drawn page must not hold. A test adds its own extras to the class.
CHEVRON_CHARS = "›»▶▸▾▼⌄❯"
CHEVRONS = f"[{CHEVRON_CHARS}]"  # a regex class of them

# "Stats only: no coach, no advice words": the judgement words a drawn page must not hold (whole words, lower case).
JUDGEMENT_WORDS = ("great", "bad", "poor", "improve", "should", "needs work", "try to", "focus on", "well done")

# Comparison words that several judgement checks add to the shared list.
COMPARISON_WORDS = ("better", "worse")

# Other forms of a listed word that judge the same: a check that names the word refuses them too. Whole words still,
# so "badge" and "greater" stay clear.
WORD_FORMS = {
    "improve": ("improves", "improved", "improving", "improvement", "improvements"),
    "should": ("shouldn't", "shoulda"),
    "better": ("betters", "bettered", "bettering", "betterment"),
    "worse": ("worsen", "worsens", "worsened", "worsening"),
    "avoid": ("avoids", "avoided", "avoiding", "avoidance"),
    "healthy": ("unhealthy",),
}


def judgement_words_in(text, extra=()):
    """The judgement words (the shared list plus a check's extras) that text holds, each with its WORD_FORMS: whole
    words, any case, either apostrophe, a phrase matched across any run of white space."""
    low = text.lower().replace("\u2019", "'")
    hits = []
    for word in (*JUDGEMENT_WORDS, *extra):
        forms = "|".join(r"\s+".join(map(re.escape, form.split())) for form in (word, *WORD_FORMS.get(word, ())))
        if re.search(rf"\b(?:{forms})\b", low):
            hits.append(word)
    return hits
