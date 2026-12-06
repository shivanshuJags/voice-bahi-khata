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
