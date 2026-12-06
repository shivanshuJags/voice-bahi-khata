"""Abuse detection for what the person says and what the agent says.

A small word list (Roman Hindi/Hinglish, Devanagari, Roman/Tamil-script Tamil, English), matched on word starts after
normalising case, punctuation and stretched letters ("chuuutiya"). Two levels:
  severe - slurs and sexual abuse: counted; repeated use is escalated to the owner and ends the session
  mild   - everyday insults (pagal, idiot): logged only; the agent stays polite
This is a deliberately simple, explainable filter. It does not understand context or sarcasm, and Gemini's own
safety behaviour and the system prompt remain the first line of defence.
"""
from __future__ import annotations

import re
import unicodedata

# Matched at the start of a word, so stems also catch their inflections (chutiye, bhosdike).
SEVERE = [
    # Hindi / Hinglish (Roman)
    "chutiya", "chutiye", "chutia", "madarchod", "madarc", "maderchod", "behenchod", "bhenchod", "benchod",
    "bhosd", "bhosad", "gandu", "randi", "kutiya", "jhaant", "chodu",
    "teri maa ki", "teri ma ki",
    # Devanagari
    "चूतिय", "चुतिय", "मादरचोद", "बहनचोद", "बहिनचोद", "भेनचोद", "भोसड", "भोसड़", "गांडू", "गाण्डू", "रंडी",
    "लौड़", "लौडा", "लंड", "कुतिया", "तेरी माँ की", "तेरी मां की",
    # Tamil (Roman and Tamil script)
    "thevdiya", "thevidiya", "thevudiya", "pundai", "koothi", "oombu",
    "தேவடியா", "தேவிடியா", "புண்டை", "கூதி", "ஓத்தா", "ஓம்பு",
    # English
    "fuck", "motherfuck", "bitch", "bastard", "asshole", "cunt", "whore",
]
SEVERE_EXACT = {"bc", "mc", "bsdk", "mf", "fck", "fk",  # only as whole words: short stems would hit real words
                "lund", "lunde", "loda", "lode", "lauda", "laude", "lavda", "lavde", "otha", "punda"}

MILD = [
    "pagal", "bewakoof", "bevakoof", "bewkoof", "idiot", "stupid", "harami", "kamina", "kamine", "kutta", "kutte",
    "ullu", "gadha", "gadhe", "nalayak", "bakwas", "shut up", "useless", "dumb",
    "पागल", "बेवकूफ", "हरामी", "कमीना", "कमीने", "कुत्ता", "कुत्ते", "उल्लू", "गधा", "गधे", "नालायक", "बकवास",
    "loosu", "muttal", "லூசு", "முட்டாள்",
]

_STRETCH = re.compile(r"(.)\1{2,}")       # 3+ repeats -> 1 ("chuuutiya" -> "chutiya")


def _norm(text: str) -> str:
    # Drop punctuation and symbols only: Devanagari/Tamil vowel signs are combining marks and must stay.
    t = "".join(" " if unicodedata.category(c)[0] in "PSZ" else c for c in (text or "").lower())
    t = _STRETCH.sub(r"\1", t)
    return " " + re.sub(r"\s+", " ", t).strip() + " "


def _compile(stems: list[str]) -> re.Pattern:
    parts = sorted({_norm(s).strip() for s in stems}, key=len, reverse=True)
    # A stem must start a word: preceded by a space (the text is padded with spaces).
    return re.compile(r"(?<= )(?:" + "|".join(re.escape(p) for p in parts) + r")", re.UNICODE)


_SEVERE_RE = _compile(SEVERE)
_MILD_RE = _compile(MILD)


def classify(text: str) -> str | None:
    """'severe', 'mild' or None."""
    t = _norm(text)
    if _SEVERE_RE.search(t) or any(f" {w} " in t for w in SEVERE_EXACT):
        return "severe"
    if _MILD_RE.search(t):
        return "mild"
    return None


# The model's own reasoning or tool plumbing read aloud ("The user confirmed... I need to call create_customer").
# Never valid speech for a shop assistant: tool names, or English talk about "the user", tools or instructions.
_INTERNAL = re.compile(
    r"\b(create_customer|prepare_entry|commit_entry|request_owner_approval|undo_entry|list_khatas|"
    r"get_customer_account|check_stock|escalate_to_owner|end_session|find_customer|draft_id|user_confirmed)\b"
    r"|\bthe user\b|\bsystem (prompt|event|instruction)|\b(i|we) (need|should|must|will) (to )?(call|ask|use|check)\b"
    r"|\bthe tool\b|\bfunction call|\btell (them|the person|the shopkeeper)\b|\bthe person\b"
    r"|\bnothing (has been|was) (recorded|written|saved)\b", re.IGNORECASE)


def leaks_internal(text: str) -> bool:
    """True when agent speech exposes reasoning or tool internals instead of talking to the shopkeeper."""
    return bool(_INTERNAL.search(text or ""))


# The agent saying an entry is saved ("darj ho gaya", "likh diya"; "darj" is often transcribed "dard"/"darz"). Only true right after commit_entry succeeds;
# the bridge checks that. Future-tense read-backs ("naya balance hoga", "likh doon?") do not match.
_SAVED = re.compile(
    r"\bdar(j|z|d) (ho|kar) ?(gaya|gayi|gai|gaye|diya|diye|di|dia)\b|\bjama ho ?(gaya|gayi|gai|gaye)\b|\blikh (diya|diye|di|dia|liya|liye|li)\b|\bjo(d|r) (diya|diye|di)\b"
    r"|\bju(d|r) (gaya|gayi|gaye|gai)\b|\bchadha (diya|di)\b|\bchadh (gaya|gayi|gaye)\b"
    r"|\bentry (ho gayi|ho gaya|ho gai|ban gayi|ban gaya)\b|\bsave (ho gaya|ho gayi|kar diya)\b"
    r"|दर्(ज|ज़|द) (हो|कर) ?(गया|गयी|गई|गए|दिया|दिए|दी)|जमा हो ?(गया|गयी|गई|गए)|लिख (दिया|दिए|दी|लिया)|जु(ड़|ड) (गया|गए|गई)|एंट्री (हो|बन) (गयी|गई|गया)",
    re.IGNORECASE)


def claims_saved(text: str) -> bool:
    """True when agent speech says something was written to the khata."""
    return bool(_SAVED.search(text or ""))
