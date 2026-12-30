"""Keep one list per rule so the tests enforce the same wording."""
import re

# The report sheet names the reference of the engine's side word: that word -> what a row of the sheet reads. The SSL
# columns of Session and Progress keep the engine's word.
SHEET_SSL_WORDS = {"Higher": "Above SSL", "Lower": "Below SSL"}

# "No chevron expanders": the characters a drawn page must not hold. A test adds its own extras to the class.
CHEVRON_CHARS = "›»▶▸▾▼⌄❯"
CHEVRONS = f"[{CHEVRON_CHARS}]"  # a regex class of them

# The decimal rule of ui/src/format.ts: a mean under 10 keeps one decimal and drops ".0" ("2.4%", "2%"), any other
# percent is whole. A regex of the percents that the app never writes ("12.5%", "2.45%", "2.0%").
UNWRITTEN_PERCENT = r"\d{2,}\.\d+%|\d\.(?:0|\d{2,})%"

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
