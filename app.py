"""Chitralahari — Minimalist Dark Cinema movie recommender powered by Gemini."""

import base64
import hashlib
import hmac
import html
import io
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote_plus

import requests
import streamlit as st
import streamlit.components.v1 as components
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from PIL import Image
from pydantic import BaseModel, Field

try:
    import firebase_admin
    from firebase_admin import credentials, firestore
    from google.api_core.exceptions import AlreadyExists
    from google.cloud.firestore_v1.base_query import FieldFilter

    HAS_FIREBASE = True
except ImportError:
    firebase_admin = None
    credentials = None
    firestore = None
    AlreadyExists = Exception
    FieldFilter = None
    HAS_FIREBASE = False

st.set_page_config(page_title="Chitralahari", page_icon="assets/logo.png", layout="wide")

# Load environment variables from a local .env file (if present)
load_dotenv(override=True)

# ---------------------------------------------------------------------------
# Constants & App Configuration
# ---------------------------------------------------------------------------

MODEL_NAME = "gemini-3.5-flash-lite"
FALLBACK_MODEL_NAME = "gemini-2.5-flash"
RETRYABLE_STATUS_CODES = {500, 502, 503, 504}
RETRY_DELAY_SECONDS = 1.5
MOVIES_PER_BATCH = 5
RESCUE_ROUND_THRESHOLD = 10

REACTIONS = [
    ("Caught", "Caught"),
    ("Skip", "Skip"),
]

AUDIO_PREF_OPTIONS = [
    "Dubbed in my preferred language",
    "Original audio with subtitles",
]

UNCERTAINTY_PHRASES = [
    "i don't know",
    "i dont know",
    "idk",
    "dont know",
    "don't know",
    "no idea",
    "not sure",
    "teliyadu",
    "anything",
    "whatever",
    "you decide",
    "surprise me",
]

LOGO_PATH = Path(__file__).resolve().parent / "assets" / "logo.png"
DB_PATH = Path(__file__).resolve().parent / "chitralahari.db"
FIREBASE_KEY_PATH = Path(__file__).resolve().parent / "firebase_key.json"

WATCH_MODES = [
    "Only New",
    "Open to Rewatch",
]

DISCOVERY_VIBES = [
    "Any Vibe",
    "Top Rated",
    "Open to Hidden Gems",
]

RELEASE_TIMELINES = [
    "Any Era",
    "1990s (1990–1999)",
    "2000s (2000–2009)",
    "2010s (2010–2019)",
    "Latest (2020–Present)",
]

LANGUAGES = [
    "Telugu",
    "Hindi",
    "English",
    "Tamil",
    "Malayalam",
    "Any",
]

LANG_META = {
    "Telugu": {"label": "Telugu", "native": "తెలుగు"},
    "Hindi": {"label": "Hindi", "native": "हिन्दी"},
    "English": {"label": "English", "native": "English"},
    "Tamil": {"label": "Tamil", "native": "தமிழ்"},
    "Malayalam": {"label": "Malayalam", "native": "മലയാളം"},
    "Any": {"label": "Any Language", "native": "All"},
}

MOODS = [
    "Light Comedy",
    "Feel-Good Rom-Com",
    "Gripping Thriller",
    "Spine-Chilling Horror",
    "Mind-bending Sci-Fi",
    "Heartwarming Drama",
    "Action",
]

TMDB_HORROR_GENRE_ID = 27

# Strict TMDB genre ID rules enforced as HARD filters after TMDB verification.
# TMDB returns genres ordered by prominence, so genre_ids[0] reflects primary tone.
TMDB_GENRE_RULES: dict[str, dict[str, set[int]]] = {
    "Light Comedy": {
        "required_any": {35},          # Comedy
        "excluded_any": {27, 53},      # Never Horror or Thriller
        "excluded_primary": {18, 53, 27},  # Primary tone cannot be heavy Drama, Thriller, or Horror
    },
    "Feel-Good Rom-Com": {
        "required_any": {10749, 35},   # Romance and/or Comedy
        "excluded_any": {27, 53},      # Never Horror or Thriller
        "excluded_primary": {18, 53, 27},  # Exclude tragic dramas, thrillers, horror as primary
    },
    "Gripping Thriller": {
        "required_any": {53, 9648, 80},  # Thriller, Mystery, or Crime
        "excluded_any": set(),
        "excluded_primary": {35, 10751, 10749},  # Exclude light comedies and family dramas
    },
    "Mind-bending Sci-Fi": {
        "required_any": {878},         # Science Fiction
        "excluded_any": set(),
        "excluded_primary": set(),
    },
    "Heartwarming Drama": {
        "required_any": {18},          # Drama
        "excluded_any": {27},          # Exclude Horror / slasher
        "excluded_primary": {28, 53, 27},  # Exclude pure Action / Thriller / Horror
    },
    "Action": {
        "required_any": {28},          # Action
        "excluded_any": set(),
        "excluded_primary": {35, 10749, 18},  # Exclude pure comedies, romance, or slow dramas
    },
    "Horror": {
        "required_any": {27},          # Horror
        "excluded_any": set(),
        "excluded_primary": {35, 10751},  # Exclude light comedies and family-friendly overrides
    },
    "Spine-Chilling Horror": {
        "required_any": {27},          # Horror
        "excluded_any": set(),
        "excluded_primary": {35, 10751},  # Exclude light comedies and family-friendly overrides
    },
}

TMDB_GENRE_NAME_TO_ID: dict[str, int] = {
    "action": 28,
    "adventure": 12,
    "animation": 16,
    "comedy": 35,
    "crime": 80,
    "documentary": 99,
    "drama": 18,
    "family": 10751,
    "fantasy": 14,
    "history": 36,
    "horror": 27,
    "music": 10402,
    "mystery": 9648,
    "romance": 10749,
    "science fiction": 878,
    "sci-fi": 878,
    "thriller": 53,
    "war": 10752,
    "western": 37,
}


def _resolve_tmdb_genre_rule(mood: str) -> dict[str, set[int]] | None:
    """Look up the strict TMDB genre rule for a mood/genre option."""
    if mood in TMDB_GENRE_RULES:
        return TMDB_GENRE_RULES[mood]
    mood_lower = mood.strip().lower()
    for key, rule in TMDB_GENRE_RULES.items():
        if key.lower() == mood_lower:
            return rule
    if "horror" in mood_lower:
        return TMDB_GENRE_RULES["Horror"]
    return None

DURATIONS = [
    "Under 1.5 hours",
    "1.5–2 hours",
    "2–2.5 hours",
    "Any",
]

WATCHING_WITH = [
    "Solo",
    "Friends",
    "Family",
    "Partner",
]


# ---------------------------------------------------------------------------
# Structured Output Schema (Pydantic)
# ---------------------------------------------------------------------------


class MovieRecommendation(BaseModel):
    """A single movie recommendation returned by Gemini."""

    title: str = Field(
        description="Official movie title without the release year."
    )
    year: int = Field(description="Four-digit theatrical release year.")
    runtime: str = Field(
        description="Accurate runtime formatted cleanly, e.g. '2h 08m (128 min)'."
    )
    language: str = Field(description="Primary language of the film.")
    rating_summary: str = Field(
        description=(
            "Verified rating and audience sentiment snippet, e.g. "
            "'IMDb 8.1 · Loved for sharp writing' or "
            "'IMDb 7.6 · Cult favorite for deadpan humor'."
        )
    )
    streaming_platform: str = Field(
        description=(
            "Most likely Indian OTT streaming platform, e.g. 'Netflix', "
            "'Amazon Prime Video', 'Aha', 'Disney+ Hotstar', 'ZEE5', "
            "'Sun NXT', or 'Check local OTT availability'."
        )
    )
    hook: str = Field(
        description="One crisp, spoiler-free sentence that hooks the viewer."
    )
    why_it_fits: str = Field(
        description=(
            "1 to 2 concise sentences explaining why this movie matches the "
            "requested mood, duration, and watching company."
        )
    )
    why_this_pick: str = Field(
        description=(
            "One crisp line explaining why this movie passed the IMDb/audience "
            "review filter and fits the user's current round and reactions."
        )
    )


class RecommendationResponse(BaseModel):
    """Wrapper containing exactly five curated movie recommendations."""

    movies: list[MovieRecommendation] = Field(
        description="Exactly 5 distinct movie recommendations."
    )


# ---------------------------------------------------------------------------
# Dark Cinema Styling (#181818 charcoal + #E2B36C warm gold)
# ---------------------------------------------------------------------------

CUSTOM_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Cormorant+Garamond:ital,wght@0,500;0,600;0,700;1,500&family=DM+Sans:wght@400;500;600&display=swap');

:root {
    --bg-canvas: #181818;
    --bg-surface: #202020;
    --bg-input: #252525;
    --bg-popover: #222222;
    --border-subtle: rgba(255, 248, 232, 0.09);
    --border-hover: rgba(226, 179, 108, 0.42);
    --text-primary: #F3EDE2;
    --text-secondary: #B8AFA1;
    --text-muted: #847C70;
    --gold: #E2B36C;
    --gold-bright: #F2CC8A;
    --gold-soft: rgba(226, 179, 108, 0.14);
}

/* Base dark cinema canvas */
html, body, .stApp {
    background-color: var(--bg-canvas) !important;
    color: var(--text-primary) !important;
    font-family: 'DM Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
}

.stApp {
    background:
        radial-gradient(ellipse 68% 48% at 14% 10%, rgba(226, 179, 108, 0.22) 0%, rgba(213, 133, 31, 0.08) 38%, rgba(24, 24, 24, 0) 70%),
        radial-gradient(ellipse 64% 46% at 88% 18%, rgba(213, 133, 31, 0.19) 0%, rgba(226, 179, 108, 0.09) 42%, rgba(24, 24, 24, 0) 72%),
        radial-gradient(ellipse 72% 52% at 50% 88%, rgba(226, 179, 108, 0.18) 0%, rgba(213, 133, 31, 0.07) 44%, rgba(24, 24, 24, 0) 74%),
        radial-gradient(ellipse 55% 42% at 78% 62%, rgba(246, 220, 157, 0.12) 0%, rgba(213, 133, 31, 0.05) 45%, rgba(24, 24, 24, 0) 72%),
        linear-gradient(168deg, #191612 0%, #181818 48%, #161410 100%) !important;
    background-attachment: fixed !important;
}

div[data-testid="stAppViewContainer"] {
    background: transparent !important;
    position: relative;
    z-index: 1;
}

section.main,
div[data-testid="stMain"],
.block-container {
    position: relative;
    z-index: 2;
}

.block-container {
    max-width: 960px;
    padding-top: 2.6rem;
    padding-bottom: 3.5rem;
}

/* Hide sidebar and default Streamlit chrome completely */
section[data-testid="stSidebar"],
div[data-testid="collapsedControl"],
div[data-testid="stSidebarCollapsedControl"],
header[data-testid="stHeader"],
#MainMenu,
footer {
    display: none !important;
}

/* Keep the zero-height cursor sparkle script iframe out of layout flow */
iframe[title="st.iframe"],
div[data-testid="stCustomComponentV1"] {
    position: fixed !important;
    width: 0 !important;
    height: 0 !important;
    border: 0 !important;
    padding: 0 !important;
    margin: 0 !important;
    overflow: hidden !important;
    pointer-events: none !important;
}

/* ------------------------------------------------------------------ */
/* Hero Header & Left-to-Right Golden Sparkle Reveal                   */
/* ------------------------------------------------------------------ */

.hero-wrap {
    text-align: center;
    padding: 0.2rem 0 1.25rem 0;
}

.brand-logo-wrap {
    display: flex;
    justify-content: center;
    align-items: center;
    margin: 0 auto 0.55rem auto;
}

.brand-logo {
    width: 180px;
    max-width: 60vw;
    height: auto;
    aspect-ratio: 1 / 1;
    display: block;
    mix-blend-mode: lighten;
    -webkit-mask-image: radial-gradient(ellipse 76% 76% at 50% 50%, #000 62%, transparent 100%);
    mask-image: radial-gradient(ellipse 76% 76% at 50% 50%, #000 62%, transparent 100%);
    filter: none;
    opacity: 1;
    transform: none;
}

.brand-logo.compact {
    width: 158px;
    margin-bottom: 0.35rem;
}

.hero-eyebrow {
    display: inline-block;
    font-size: 0.7rem;
    font-weight: 600;
    letter-spacing: 0.24em;
    text-transform: uppercase;
    color: var(--gold);
    opacity: 0.88;
    margin-bottom: 0.55rem;
}

.hero-title-stage {
    position: relative;
    display: inline-block;
    padding: 0 1.1rem;
    line-height: 1.06;
}

.hero-title {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-size: 4.25rem;
    font-weight: 700;
    line-height: 1.04;
    margin: 0;
    letter-spacing: 0.01em;
    background: linear-gradient(
        100deg,
        #F3EDE2 0%,
        #F3EDE2 34%,
        #E2B36C 46%,
        #FFF3D4 52%,
        #E2B36C 58%,
        #F3EDE2 70%,
        #F3EDE2 100%
    );
    background-size: 260% 100%;
    background-position: 100% 0;
    -webkit-background-clip: text;
    background-clip: text;
    -webkit-text-fill-color: transparent;
    color: var(--text-primary);
    clip-path: inset(0 100% 0 0);
    animation:
        titleReveal 1.5s cubic-bezier(0.22, 1, 0.36, 1) 0.12s forwards,
        titleShimmer 2.1s ease-in-out 0.12s forwards;
}

.sparkle-runner {
    position: absolute;
    top: 48%;
    left: 0.6rem;
    font-size: 1.35rem;
    line-height: 1;
    color: #FFF0C8;
    text-shadow:
        0 0 12px rgba(226, 179, 108, 1),
        0 0 28px rgba(226, 179, 108, 0.72);
    pointer-events: none;
    opacity: 0;
    transform: translate(-50%, -50%) scale(0.4) rotate(0deg);
    animation: sparkleSweep 1.5s cubic-bezier(0.22, 1, 0.36, 1) 0.12s forwards;
}

.sparkle-dot {
    position: absolute;
    color: var(--gold-bright);
    pointer-events: none;
    opacity: 0;
    text-shadow: 0 0 10px rgba(226, 179, 108, 0.9);
}

.sparkle-dot.s1 {
    top: 6%;
    left: 16%;
    font-size: 0.78rem;
    animation: twinklePop 0.95s ease-out 0.36s forwards;
}

.sparkle-dot.s2 {
    bottom: 6%;
    left: 50%;
    font-size: 0.68rem;
    animation: twinklePop 1.0s ease-out 0.72s forwards;
}

.sparkle-dot.s3 {
    top: 10%;
    right: 12%;
    font-size: 0.85rem;
    animation: twinklePop 1.05s ease-out 1.1s forwards;
}

@keyframes titleReveal {
    0% {
        clip-path: inset(0 100% 0 0);
    }
    100% {
        clip-path: inset(0 -4% 0 0);
    }
}

@keyframes titleShimmer {
    0% {
        background-position: 100% 0;
    }
    70% {
        background-position: 26% 0;
    }
    100% {
        background-position: 0% 0;
    }
}

@keyframes sparkleSweep {
    0% {
        left: 0.6rem;
        opacity: 0;
        transform: translate(-50%, -50%) scale(0.35) rotate(0deg);
    }
    12% {
        opacity: 1;
        transform: translate(-50%, -50%) scale(1.2) rotate(45deg);
    }
    84% {
        left: calc(100% - 0.6rem);
        opacity: 1;
        transform: translate(-50%, -50%) scale(1.0) rotate(180deg);
    }
    100% {
        left: calc(100% - 0.25rem);
        opacity: 0;
        transform: translate(-50%, -50%) scale(0.25) rotate(225deg);
    }
}

@keyframes twinklePop {
    0% {
        opacity: 0;
        transform: scale(0.3) rotate(0deg);
    }
    40% {
        opacity: 1;
        transform: scale(1.15) rotate(45deg);
    }
    100% {
        opacity: 0;
        transform: scale(0.45) rotate(90deg);
    }
}

.hero-tagline {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-style: italic;
    font-size: 1.3rem;
    color: var(--text-secondary);
    margin: 0.3rem 0 0 0;
    letter-spacing: 0.02em;
}

.horizon-rule {
    height: 1px;
    width: 100%;
    background: linear-gradient(
        90deg,
        rgba(226, 179, 108, 0) 0%,
        rgba(226, 179, 108, 0.38) 50%,
        rgba(226, 179, 108, 0) 100%
    );
    margin: 0 0 1.35rem 0;
}

.lang-prompt {
    text-align: center;
    font-size: 0.7rem;
    font-weight: 500;
    letter-spacing: 0.22em;
    text-transform: uppercase;
    color: var(--text-muted);
    margin: 0 0 0.85rem 0;
}

/* ------------------------------------------------------------------ */
/* Floating Glass Cinema-Lantern Language Buttons (No Wrapper Bar)     */
/* ------------------------------------------------------------------ */

div[class*="st-key-lang_pill_"],
div[class*="st-key-lang_pill_"] div[data-testid="stVerticalBlock"] {
    gap: 0 !important;
}

div[class*="st-key-lang_pill_"] div[data-testid="stElementContainer"],
div[class*="st-key-lang_pill_"] div[data-testid="stMarkdownContainer"] {
    margin-bottom: 0 !important;
}

/* Independent organic levitation for each cinema lantern */
div[class*="st-key-lang_pill_"] {
    padding: 0.45rem 0.08rem 0.25rem 0.08rem !important;
    will-change: transform;
    animation: langFloat 4.2s ease-in-out infinite;
    transition: transform 0.3s cubic-bezier(0.22, 1, 0.36, 1);
}

div[class*="st-key-lang_pill_Telugu"]    { animation: langFloatA 3.9s ease-in-out 0.0s infinite; }
div[class*="st-key-lang_pill_Hindi"]     { animation: langFloatB 4.5s ease-in-out 0.6s infinite; }
div[class*="st-key-lang_pill_English"]   { animation: langFloatA 4.8s ease-in-out 1.2s infinite; }
div[class*="st-key-lang_pill_Tamil"]     { animation: langFloatB 3.7s ease-in-out 0.35s infinite; }
div[class*="st-key-lang_pill_Malayalam"] { animation: langFloatA 4.3s ease-in-out 1.55s infinite; }
div[class*="st-key-lang_pill_Any"]       { animation: langFloatB 4.9s ease-in-out 0.9s infinite; }

div[class*="st-key-lang_pill_"]:hover {
    animation-play-state: paused !important;
    transform: translateY(-8px) scale(1.06) !important;
    z-index: 5;
}

@keyframes langFloatA {
    0%, 100% { transform: translateY(0px); }
    50%      { transform: translateY(-9px); }
}

@keyframes langFloatB {
    0%, 100% { transform: translateY(-3px); }
    50%      { transform: translateY(6px); }
}

div[class*="st-key-lang_pill_"] div[data-testid="stButton"] > button {
    border-radius: 999px !important;
    padding: 0.68rem 0.85rem !important;
    min-height: 2.85rem !important;
    font-family: 'DM Sans', sans-serif !important;
    font-size: 0.88rem !important;
    font-weight: 600 !important;
    letter-spacing: 0.03em;
    white-space: nowrap !important;
    background: rgba(24, 24, 24, 0.70) !important;
    backdrop-filter: blur(8px);
    -webkit-backdrop-filter: blur(8px);
    border: 1px solid rgba(226, 179, 108, 0.35) !important;
    box-shadow:
        0 14px 32px rgba(0, 0, 0, 0.55),
        0 0 18px rgba(226, 179, 108, 0.10),
        inset 0 1px 0 rgba(255, 248, 235, 0.20) !important;
    transition:
        border-color 0.26s ease,
        box-shadow 0.28s ease,
        background 0.26s ease,
        color 0.22s ease,
        transform 0.22s ease !important;
}

div[class*="st-key-lang_pill_"] button[kind="secondary"],
div[class*="st-key-lang_pill_"] button[data-testid="stBaseButton-secondary"] {
    color: #F3EDE2 !important;
}

div[class*="st-key-lang_pill_"] button[kind="secondary"]:hover,
div[class*="st-key-lang_pill_"] button[data-testid="stBaseButton-secondary"]:hover {
    color: #FFF8EB !important;
    background: radial-gradient(
        ellipse 115% 110% at 50% 0%,
        rgba(226, 179, 108, 0.26) 0%,
        rgba(24, 24, 24, 0.78) 72%
    ) !important;
    border-color: #E2B36C !important;
    box-shadow:
        0 18px 40px rgba(226, 179, 108, 0.28),
        0 10px 26px rgba(0, 0, 0, 0.5),
        inset 0 1px 0 rgba(255, 248, 235, 0.36) !important;
    text-shadow: 0 0 12px rgba(226, 179, 108, 0.35);
}

div[class*="st-key-lang_pill_"] button[kind="secondary"]:active,
div[class*="st-key-lang_pill_"] button[data-testid="stBaseButton-secondary"]:active {
    transform: scale(0.97);
}

/* Active / selected luminous gold-ringed lantern */
div[class*="st-key-lang_pill_"] button[kind="primary"],
div[class*="st-key-lang_pill_"] button[data-testid="stBaseButton-primary"] {
    color: #FFF8EB !important;
    font-weight: 700 !important;
    background: linear-gradient(
        160deg,
        rgba(226, 179, 108, 0.34) 0%,
        rgba(176, 126, 56, 0.22) 55%,
        rgba(24, 24, 24, 0.78) 100%
    ) !important;
    border: 1.5px solid #E2B36C !important;
    box-shadow:
        0 18px 40px rgba(226, 179, 108, 0.32),
        0 0 26px rgba(226, 179, 108, 0.24),
        inset 0 1px 0 rgba(255, 248, 235, 0.44),
        inset 0 0 18px rgba(226, 179, 108, 0.14) !important;
    text-shadow: 0 0 14px rgba(226, 179, 108, 0.45);
}

div[class*="st-key-lang_pill_"] button[kind="primary"]:hover,
div[class*="st-key-lang_pill_"] button[data-testid="stBaseButton-primary"]:hover {
    border-color: #F6DC9D !important;
    box-shadow:
        0 20px 44px rgba(226, 179, 108, 0.4),
        0 0 32px rgba(226, 179, 108, 0.32),
        inset 0 1px 0 rgba(255, 248, 235, 0.5) !important;
}

.pill-native {
    text-align: center;
    font-size: 0.74rem;
    color: #A8A29A;
    opacity: 0.72;
    margin-top: 0.38rem;
    line-height: 1.15;
    letter-spacing: 0.03em;
    transition: all 0.26s ease;
}

.pill-native.selected,
div[class*="st-key-lang_pill_"]:hover .pill-native {
    color: #E2B36C;
    opacity: 1;
    text-shadow: 0 0 12px rgba(226, 179, 108, 0.55);
}

@media (prefers-reduced-motion: reduce) {
    div[class*="st-key-lang_pill_"] {
        animation: none !important;
    }
}

/* ------------------------------------------------------------------ */
/* Step 2 Top Bar ("← Change Language" + active language badge)        */
/* ------------------------------------------------------------------ */

.step2-header-compact {
    text-align: center;
    padding: 0 0 0.7rem 0;
}

.step2-header-compact .hero-title {
    font-size: 3.1rem;
}

.step2-header-compact .hero-tagline {
    font-size: 1.08rem;
}

div[class*="st-key-back_to_lang_btn"] div[data-testid="stButton"] > button {
    background-color: transparent !important;
    color: var(--text-secondary) !important;
    border: 1px solid rgba(255, 248, 232, 0.16) !important;
    border-radius: 999px !important;
    padding: 0.36rem 1.0rem !important;
    min-height: 2.15rem !important;
    font-size: 0.82rem !important;
    font-weight: 500 !important;
    letter-spacing: 0.03em;
    box-shadow: none !important;
    transition: all 0.2s ease !important;
}

div[class*="st-key-back_to_lang_btn"] div[data-testid="stButton"] > button:hover {
    color: var(--gold-bright) !important;
    border-color: var(--gold) !important;
    background-color: rgba(226, 179, 108, 0.08) !important;
}

.selected-lang-chip-wrap {
    display: flex;
    justify-content: flex-end;
    align-items: center;
    height: 100%;
}

.selected-lang-chip {
    display: inline-flex;
    align-items: center;
    gap: 0.45rem;
    padding: 0.36rem 1.05rem;
    border-radius: 999px;
    background: linear-gradient(180deg, rgba(226, 179, 108, 0.2) 0%, rgba(226, 179, 108, 0.1) 100%);
    border: 1px solid var(--gold);
    color: var(--gold-bright);
    font-size: 0.84rem;
    font-weight: 600;
    letter-spacing: 0.03em;
    box-shadow: 0 0 16px rgba(226, 179, 108, 0.22);
}

.selected-lang-chip .chip-native {
    font-weight: 400;
    font-size: 0.78rem;
    color: var(--gold);
    opacity: 0.88;
}

/* ------------------------------------------------------------------ */
/* Dark Glass Bento Grid Form Controls                                 */
/* ------------------------------------------------------------------ */

div[data-testid="stForm"] {
    background: rgba(20, 20, 20, 0.72) !important;
    backdrop-filter: blur(8px);
    -webkit-backdrop-filter: blur(8px);
    border: 1px solid rgba(226, 179, 108, 0.3) !important;
    border-top: 1px solid rgba(255, 242, 214, 0.2) !important;
    border-radius: 20px !important;
    padding: 1.5rem 1.65rem 1.35rem 1.65rem !important;
    margin-top: 0.9rem !important;
    box-shadow:
        0 20px 48px rgba(0, 0, 0, 0.5),
        inset 0 1px 0 rgba(255, 255, 255, 0.1),
        inset 0 -12px 28px rgba(226, 179, 108, 0.03) !important;
}

div[data-testid="stForm"] div[data-testid="stHorizontalBlock"] > div[data-testid="column"] {
    background: rgba(255, 248, 232, 0.022);
    border: 1px solid rgba(226, 179, 108, 0.11);
    border-radius: 14px;
    padding: 0.65rem 0.72rem 0.55rem 0.72rem;
    transition: border-color 0.22s ease, background-color 0.22s ease;
}

div[data-testid="stForm"] div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:hover {
    border-color: rgba(226, 179, 108, 0.28);
    background: rgba(226, 179, 108, 0.035);
}

div[data-testid="stSelectbox"] label p,
div[data-testid="stTextInput"] label p,
div[data-testid="stTextArea"] label p {
    font-size: 0.78rem !important;
    font-weight: 600 !important;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: var(--text-secondary) !important;
}

div[data-testid="stSelectbox"] div[data-baseweb="select"] > div,
div[data-baseweb="select"] > div,
div[data-baseweb="base-input"],
div[data-baseweb="input"],
div[data-baseweb="input"] > div,
div[data-baseweb="textarea"],
div[data-baseweb="textarea"] > div,
div[data-testid="stTextArea"] textarea,
div[data-testid="stTextInput"] input {
    background-color: #252525 !important;
    border-color: rgba(255, 248, 232, 0.12) !important;
    border-radius: 10px !important;
    color: #F3EDE2 !important;
    -webkit-text-fill-color: #F3EDE2 !important;
    caret-color: #E2B36C !important;
}

div[data-baseweb="textarea"] > div,
div[data-baseweb="input"] > div {
    border-width: 1px !important;
    border-style: solid !important;
}

div[data-testid="stSelectbox"] div[data-baseweb="select"] > div:hover,
div[data-baseweb="base-input"]:hover,
div[data-baseweb="textarea"]:hover,
div[data-baseweb="textarea"] > div:hover {
    border-color: var(--border-hover) !important;
}

div[data-testid="stSelectbox"] div[data-baseweb="select"] > div:focus-within,
div[data-baseweb="base-input"]:focus-within,
div[data-baseweb="textarea"]:focus-within,
div[data-baseweb="textarea"] > div:focus-within {
    border-color: var(--gold) !important;
    box-shadow: 0 0 0 1px var(--gold) !important;
}

div[data-baseweb="select"] > div div,
div[data-baseweb="select"] span,
div[data-baseweb="select"] input,
div[data-baseweb="select"] svg,
input,
textarea {
    color: #F3EDE2 !important;
    -webkit-text-fill-color: #F3EDE2 !important;
    fill: var(--text-secondary) !important;
    background-color: transparent !important;
}

div[data-testid="stTextArea"] textarea,
div[data-testid="stTextInput"] input {
    background-color: #252525 !important;
}

input::placeholder,
textarea::placeholder {
    color: #8E8579 !important;
    -webkit-text-fill-color: #8E8579 !important;
    opacity: 1 !important;
}

/* BaseWeb dropdown popover menu in dark charcoal (#252525) */
div[data-baseweb="popover"],
div[data-baseweb="popover"] > div,
div[data-baseweb="menu"],
div[data-testid="stSelectboxVirtualDropdown"],
ul[role="listbox"] {
    background-color: #252525 !important;
    border: 1px solid rgba(255, 248, 232, 0.14) !important;
    color: #F3EDE2 !important;
    border-radius: 10px !important;
    box-shadow: 0 14px 32px rgba(0, 0, 0, 0.55) !important;
}

div[data-baseweb="menu"] li,
li[role="option"],
li[role="option"] * {
    color: #F3EDE2 !important;
    -webkit-text-fill-color: #F3EDE2 !important;
    background-color: transparent !important;
}

li[role="option"]:hover,
li[role="option"][aria-selected="true"],
li[role="option"][aria-selected="true"] * {
    background-color: rgba(226, 179, 108, 0.18) !important;
    color: var(--gold-bright) !important;
    -webkit-text-fill-color: var(--gold-bright) !important;
}

div[data-testid="stTooltipHoverTarget"] svg {
    color: var(--text-muted) !important;
}

/* Liquid Glass Floating Recommend Button (Glass 1 + Glass 6 + Bounce) */
div[data-testid="stFormSubmitButton"] > button {
    position: relative !important;
    overflow: hidden !important;
    min-height: 56px !important;
    height: 56px !important;
    border-radius: 999px !important;
    padding: 0 2rem !important;
    margin-top: 0.6rem !important;
    font-family: 'DM Sans', sans-serif !important;
    font-weight: 700 !important;
    font-size: 1.15rem !important;
    letter-spacing: 0.8px !important;
    color: #FFF8EB !important;
    text-shadow: 0 2px 4px rgba(0, 0, 0, 0.5) !important;
    background: linear-gradient(
        135deg,
        rgba(226, 179, 108, 0.28),
        rgba(213, 133, 31, 0.42)
    ) !important;
    backdrop-filter: blur(8px) !important;
    -webkit-backdrop-filter: blur(8px) !important;
    border: 2px solid rgba(255, 248, 235, 0.45) !important;
    box-shadow:
        0 12px 36px rgba(213, 133, 31, 0.35),
        inset 0 2px 8px rgba(255, 255, 255, 0.35),
        inset 0 -2px 12px rgba(0, 0, 0, 0.4) !important;
    will-change: transform, box-shadow;
    animation: floatButton 3.8s ease-in-out infinite !important;
    transition:
        transform 0.32s cubic-bezier(0.34, 1.56, 0.64, 1),
        box-shadow 0.28s ease,
        border-color 0.26s ease,
        text-shadow 0.26s ease !important;
}

div[data-testid="stFormSubmitButton"] > button p,
div[data-testid="stFormSubmitButton"] > button span {
    position: relative;
    z-index: 2;
    color: #FFF8EB !important;
    -webkit-text-fill-color: #FFF8EB !important;
    font-weight: 700 !important;
    font-size: 1.15rem !important;
    letter-spacing: 0.8px !important;
}

/* Looping gold-light shimmer overlay */
div[data-testid="stFormSubmitButton"] > button::before {
    content: "";
    position: absolute;
    inset: 0;
    background: linear-gradient(
        110deg,
        transparent 15%,
        rgba(255, 248, 235, 0.28) 42%,
        rgba(246, 220, 157, 0.38) 50%,
        rgba(255, 248, 235, 0.22) 58%,
        transparent 85%
    );
    background-size: 200% 100%;
    background-position: -100% center;
    pointer-events: none;
    z-index: 1;
    animation: shimmer 3.2s linear infinite;
}

/* Subtle pulsing golden sparkle dot inside the capsule */
div[data-testid="stFormSubmitButton"] > button::after {
    content: "✦";
    position: absolute;
    right: 1.5rem;
    top: 50%;
    transform: translateY(-50%) scale(0.9);
    font-size: 0.95rem;
    color: #FFF3D4;
    text-shadow: 0 0 12px rgba(246, 220, 157, 0.95);
    pointer-events: none;
    z-index: 2;
    animation: sparklePulse 2.1s ease-in-out infinite;
}

div[data-testid="stFormSubmitButton"] > button:hover {
    animation-play-state: paused !important;
    transform: translateY(-6px) scale(1.03) !important;
    border-color: rgba(255, 248, 235, 0.72) !important;
    box-shadow:
        0 16px 44px rgba(226, 179, 108, 0.55),
        0 0 24px rgba(226, 179, 108, 0.3),
        inset 0 2px 10px rgba(255, 255, 255, 0.45),
        inset 0 -2px 12px rgba(0, 0, 0, 0.32) !important;
    text-shadow:
        0 0 14px rgba(255, 244, 214, 0.85),
        0 2px 6px rgba(0, 0, 0, 0.5) !important;
}

div[data-testid="stFormSubmitButton"] > button:active {
    animation-play-state: paused !important;
    transform: translateY(2px) scale(0.97) !important;
    box-shadow:
        0 6px 20px rgba(213, 133, 31, 0.32),
        inset 0 3px 12px rgba(0, 0, 0, 0.45) !important;
}

/* Keep Sign In / Create Account submit buttons slightly more compact */
div[class*="st-key-glass_auth_card"] div[data-testid="stFormSubmitButton"] > button {
    min-height: 46px !important;
    height: 46px !important;
    font-size: 0.96rem !important;
}

div[class*="st-key-glass_auth_card"] div[data-testid="stFormSubmitButton"] > button p,
div[class*="st-key-glass_auth_card"] div[data-testid="stFormSubmitButton"] > button span {
    font-size: 0.96rem !important;
}

div[class*="st-key-glass_auth_card"] div[data-testid="stFormSubmitButton"] > button::after {
    display: none;
}

@keyframes floatButton {
    0%, 100% {
        transform: translateY(0);
    }
    50% {
        transform: translateY(-4px);
    }
}

@keyframes shimmer {
    100% {
        background-position: 200% center;
    }
}

@keyframes sparklePulse {
    0%, 100% {
        opacity: 0.5;
        transform: translateY(-50%) scale(0.82) rotate(0deg);
    }
    50% {
        opacity: 1;
        transform: translateY(-50%) scale(1.18) rotate(22deg);
    }
}

@media (prefers-reduced-motion: reduce) {
    div[data-testid="stFormSubmitButton"] > button,
    div[data-testid="stFormSubmitButton"] > button::before,
    div[data-testid="stFormSubmitButton"] > button::after {
        animation: none !important;
    }
}

div[data-testid="stSpinner"] p {
    color: var(--gold) !important;
}

/* ------------------------------------------------------------------ */
/* Movie Result Cards                                                  */
/* ------------------------------------------------------------------ */

.results-header {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 0.5rem;
    margin: 2.2rem 0 1.05rem 0;
    padding-bottom: 0.55rem;
    border-bottom: 1px solid var(--border-subtle);
}

.results-title {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-size: 1.9rem;
    font-weight: 600;
    color: var(--text-primary);
    margin: 0;
}

.results-title .spark {
    color: var(--gold);
    font-size: 1.15rem;
    vertical-align: middle;
    margin-right: 0.4rem;
}

.results-meta {
    font-size: 0.8rem;
    letter-spacing: 0.04em;
    color: var(--text-muted);
}

.movie-card {
    background-color: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-left: 3px solid var(--gold);
    border-radius: 14px;
    padding: 1.4rem 1.55rem;
    margin-bottom: 1rem;
    box-shadow: 0 10px 28px rgba(0, 0, 0, 0.32);
    transition: border-color 0.2s ease, transform 0.2s ease;
}

.movie-card:hover {
    border-color: rgba(226, 179, 108, 0.32);
    border-left-color: var(--gold-bright);
    transform: translateY(-2px);
}

.movie-card-top {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    flex-wrap: wrap;
    gap: 0.65rem;
    margin-bottom: 0.65rem;
}

.movie-index {
    font-size: 0.68rem;
    font-weight: 600;
    letter-spacing: 0.18em;
    text-transform: uppercase;
    color: var(--gold);
    margin-bottom: 0.22rem;
}

.movie-title {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-size: 1.75rem;
    font-weight: 700;
    line-height: 1.12;
    color: var(--text-primary);
    margin: 0;
}

.movie-badges {
    display: flex;
    flex-wrap: wrap;
    gap: 0.4rem;
    align-items: center;
}

.badge {
    display: inline-block;
    font-size: 0.76rem;
    font-weight: 500;
    padding: 0.22rem 0.65rem;
    border-radius: 999px;
    white-space: nowrap;
}

.badge-lang {
    background-color: rgba(255, 248, 232, 0.07);
    color: var(--text-secondary);
    border: 1px solid var(--border-subtle);
}

.badge-runtime {
    background-color: rgba(255, 248, 232, 0.05);
    color: var(--text-secondary);
    border: 1px solid var(--border-subtle);
}

.badge-ott {
    background: linear-gradient(180deg, rgba(226, 179, 108, 0.2) 0%, rgba(226, 179, 108, 0.1) 100%);
    color: var(--gold-bright);
    border: 1px solid rgba(226, 179, 108, 0.42);
    font-weight: 600;
    letter-spacing: 0.02em;
    box-shadow: 0 0 12px rgba(226, 179, 108, 0.12);
}

.badge-trailer {
    background: rgba(24, 24, 24, 0.75);
    color: #F3EDE2 !important;
    border: 1px solid rgba(226, 179, 108, 0.48);
    font-weight: 500;
    letter-spacing: 0.02em;
    text-decoration: none !important;
    transition: all 0.2s ease;
    cursor: pointer;
}

.badge-trailer:hover {
    color: #FFF8EB !important;
    background: rgba(226, 179, 108, 0.18);
    border-color: #E2B36C;
    box-shadow: 0 0 14px rgba(226, 179, 108, 0.28);
    transform: translateY(-1px);
    text-decoration: none !important;
}

/* Secondary dark-glass "↺ Start Fresh" buttons */
div[class*="st-key-start_fresh_"] div[data-testid="stButton"] > button {
    background: rgba(24, 24, 24, 0.68) !important;
    backdrop-filter: blur(6px);
    -webkit-backdrop-filter: blur(6px);
    color: var(--text-secondary) !important;
    border: 1px solid rgba(255, 248, 232, 0.18) !important;
    border-radius: 999px !important;
    padding: 0.36rem 1.0rem !important;
    min-height: 2.15rem !important;
    font-size: 0.82rem !important;
    font-weight: 500 !important;
    letter-spacing: 0.03em;
    box-shadow: none !important;
    white-space: nowrap !important;
    transition: all 0.22s ease !important;
}

div[class*="st-key-start_fresh_"] div[data-testid="stButton"] > button:hover {
    color: var(--gold-bright) !important;
    border-color: rgba(226, 179, 108, 0.55) !important;
    background: rgba(226, 179, 108, 0.1) !important;
    transform: translateY(-1px);
}

div[class*="st-key-start_fresh_action"] div[data-testid="stButton"] > button {
    border-radius: 11px !important;
    min-height: 2.75rem !important;
    padding: 0.65rem 1rem !important;
    font-weight: 500 !important;
}

.movie-rating-line {
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    font-size: 0.8rem;
    font-weight: 500;
    color: var(--gold-bright);
    background-color: rgba(226, 179, 108, 0.09);
    border: 1px solid rgba(226, 179, 108, 0.22);
    border-radius: 999px;
    padding: 0.2rem 0.72rem;
    margin: 0.15rem 0 0.55rem 0;
}

.movie-curator-note {
    font-size: 0.81rem;
    line-height: 1.48;
    color: var(--text-muted);
    margin: 0.62rem 0 0 0;
    padding-left: 0.68rem;
    border-left: 2px solid rgba(226, 179, 108, 0.36);
}

.movie-curator-note strong {
    color: var(--gold);
    font-weight: 600;
    letter-spacing: 0.02em;
}

.grounded-pill {
    display: inline-block;
    font-size: 0.68rem;
    font-weight: 600;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: var(--gold-bright);
    background-color: rgba(226, 179, 108, 0.12);
    border: 1px solid rgba(226, 179, 108, 0.32);
    border-radius: 999px;
    padding: 0.16rem 0.58rem;
    margin-left: 0.5rem;
    vertical-align: middle;
}

.movie-card {
    background: rgba(20, 20, 20, 0.74);
    backdrop-filter: blur(8px);
    -webkit-backdrop-filter: blur(8px);
    border: 1px solid rgba(226, 179, 108, 0.3);
    border-top: 1px solid rgba(255, 242, 214, 0.18);
    border-left: 3px solid var(--gold);
    border-radius: 20px;
    padding: 1.4rem 1.6rem 1.25rem 1.6rem;
    margin-bottom: 0.52rem;
    box-shadow:
        0 18px 40px rgba(0, 0, 0, 0.44),
        inset 0 1px 0 rgba(255, 255, 255, 0.1);
    contain: layout style;
    transform: translateZ(0);
    transition: border-color 0.24s ease, transform 0.24s ease, box-shadow 0.24s ease;
}

.movie-card:hover {
    border-color: rgba(226, 179, 108, 0.36);
    border-left-color: var(--gold-bright);
    transform: translateY(-2px);
    box-shadow:
        0 20px 44px rgba(0, 0, 0, 0.46),
        0 0 22px rgba(226, 179, 108, 0.08),
        inset 0 1px 0 rgba(255, 245, 220, 0.14);
}

/* Liquid Glass floating pill dock for the 3 clean card actions (Caught / Skip / Lock) */
div[class*="st-key-liquid_rx_dock_"] {
    display: inline-block;
    background: linear-gradient(
        180deg,
        rgba(255, 255, 255, 0.05) 0%,
        rgba(26, 24, 22, 0.72) 100%
    ) !important;
    backdrop-filter: blur(8px);
    -webkit-backdrop-filter: blur(8px);
    border: 1px solid rgba(255, 255, 255, 0.09) !important;
    border-top: 1px solid rgba(255, 255, 255, 0.16) !important;
    border-radius: 999px !important;
    padding: 0.3rem 0.38rem !important;
    box-shadow:
        0 10px 26px rgba(0, 0, 0, 0.36),
        inset 0 1px 0 rgba(255, 255, 255, 0.14),
        inset 0 -6px 14px rgba(226, 179, 108, 0.03) !important;
    max-width: 390px;
}

div[class*="st-key-liquid_rx_dock_"] div[data-testid="stVerticalBlock"],
div[class*="st-key-liquid_rx_dock_"] div[data-testid="stElementContainer"] {
    gap: 0 !important;
    margin-bottom: 0 !important;
}

div[class*="st-key-react_"] div[data-testid="stButton"] > button {
    border-radius: 999px !important;
    padding: 0.3rem 0.5rem !important;
    min-height: 2.0rem !important;
    font-size: 0.76rem !important;
    font-weight: 500 !important;
    letter-spacing: 0.02em;
    white-space: nowrap !important;
    transition:
        transform 0.32s cubic-bezier(0.34, 1.56, 0.64, 1),
        background 0.22s ease,
        border-color 0.22s ease,
        color 0.2s ease,
        box-shadow 0.24s ease !important;
}

div[class*="st-key-react_"] button[kind="secondary"],
div[class*="st-key-react_"] button[data-testid="stBaseButton-secondary"] {
    background-color: transparent !important;
    color: var(--text-secondary) !important;
    border: 1px solid transparent !important;
    box-shadow: none !important;
}

div[class*="st-key-react_"] button[kind="secondary"]:hover,
div[class*="st-key-react_"] button[data-testid="stBaseButton-secondary"]:hover {
    background: radial-gradient(
        ellipse 110% 100% at 50% 0%,
        rgba(226, 179, 108, 0.2) 0%,
        rgba(226, 179, 108, 0.06) 76%
    ) !important;
    color: var(--text-primary) !important;
    border-color: rgba(226, 179, 108, 0.42) !important;
    box-shadow:
        0 4px 14px rgba(226, 179, 108, 0.14),
        inset 0 1px 0 rgba(255, 245, 218, 0.22) !important;
    transform: translateY(-1.5px) scale(1.04);
}

div[class*="st-key-react_"] button[kind="secondary"]:active,
div[class*="st-key-react_"] button[data-testid="stBaseButton-secondary"]:active {
    transform: scale(0.96);
}

div[class*="st-key-react_"] button[kind="primary"],
div[class*="st-key-react_"] button[data-testid="stBaseButton-primary"] {
    background: radial-gradient(
        ellipse 120% 120% at 50% 0%,
        rgba(242, 204, 138, 0.28) 0%,
        rgba(226, 179, 108, 0.12) 72%
    ) !important;
    color: var(--gold-bright) !important;
    border: 1px solid rgba(226, 179, 108, 0.85) !important;
    border-top: 1px solid rgba(255, 240, 200, 0.58) !important;
    font-weight: 600 !important;
    box-shadow:
        0 0 16px rgba(226, 179, 108, 0.28),
        inset 0 1px 0 rgba(255, 245, 218, 0.3) !important;
    transform: scale(1.03);
}

.card-spacer {
    height: 0.9rem;
}

/* Lock & More Action Row */
.action-divider {
    height: 1px;
    width: 100%;
    background: linear-gradient(
        90deg,
        rgba(226, 179, 108, 0) 0%,
        rgba(226, 179, 108, 0.32) 50%,
        rgba(226, 179, 108, 0) 100%
    );
    margin: 1.4rem 0 1.2rem 0;
}

div[class*="st-key-lock_action_btn"] div[data-testid="stButton"] > button {
    background: linear-gradient(135deg, #E7BC78 0%, #CFA055 100%) !important;
    color: #181818 !important;
    border: none !important;
    border-radius: 11px !important;
    padding: 0.65rem 1.2rem !important;
    min-height: 2.75rem !important;
    font-weight: 600 !important;
    letter-spacing: 0.04em;
    box-shadow: 0 6px 20px rgba(226, 179, 108, 0.25) !important;
    transition: all 0.2s ease !important;
}

div[class*="st-key-lock_action_btn"] div[data-testid="stButton"] > button:hover {
    filter: brightness(1.07);
    transform: translateY(-1px);
    box-shadow: 0 10px 24px rgba(226, 179, 108, 0.36) !important;
}

div[class*="st-key-more_action_btn"] div[data-testid="stButton"] > button,
div[class*="st-key-rescue_submit_btn"] div[data-testid="stButton"] > button,
div[class*="st-key-new_session_btn"] div[data-testid="stButton"] > button {
    background-color: rgba(226, 179, 108, 0.1) !important;
    color: var(--gold-bright) !important;
    border: 1px solid rgba(226, 179, 108, 0.55) !important;
    border-radius: 11px !important;
    padding: 0.65rem 1.2rem !important;
    min-height: 2.75rem !important;
    font-weight: 600 !important;
    letter-spacing: 0.04em;
    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.28) !important;
    transition: all 0.2s ease !important;
}

div[class*="st-key-more_action_btn"] div[data-testid="stButton"] > button:hover,
div[class*="st-key-rescue_submit_btn"] div[data-testid="stButton"] > button:hover,
div[class*="st-key-new_session_btn"] div[data-testid="stButton"] > button:hover {
    background-color: rgba(226, 179, 108, 0.2) !important;
    border-color: var(--gold-bright) !important;
    transform: translateY(-1px);
}

/* Persistent Wishlist Section */
.wishlist-header {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 0.5rem;
    margin: 2rem 0 0.85rem 0;
    padding-bottom: 0.45rem;
    border-bottom: 1px solid rgba(226, 179, 108, 0.24);
}

.wishlist-title {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-size: 1.6rem;
    font-weight: 600;
    color: var(--gold-bright);
    margin: 0;
}

.wishlist-count {
    font-size: 0.78rem;
    color: var(--text-muted);
    letter-spacing: 0.06em;
    text-transform: uppercase;
}

.wishlist-item {
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 0.5rem;
    background-color: #1D1B17;
    border: 1px solid rgba(226, 179, 108, 0.2);
    border-radius: 11px;
    padding: 0.72rem 1rem;
    margin-bottom: 0.35rem;
    transition: border-color 0.22s ease, box-shadow 0.22s ease, background-color 0.22s ease;
}

.wishlist-item.locked {
    background: linear-gradient(
        135deg,
        rgba(226, 179, 108, 0.14) 0%,
        rgba(29, 27, 23, 0.92) 65%
    );
    border: 1px solid #E2B36C;
    box-shadow:
        0 0 20px rgba(226, 179, 108, 0.22),
        inset 0 1px 0 rgba(255, 245, 218, 0.18);
}

.wishlist-final-tag {
    display: inline-block;
    margin-left: 0.55rem;
    padding: 0.1rem 0.52rem;
    border-radius: 999px;
    font-size: 0.66rem;
    font-weight: 600;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: var(--gold-bright);
    background-color: rgba(226, 179, 108, 0.18);
    border: 1px solid rgba(226, 179, 108, 0.48);
    vertical-align: middle;
}

.final-pick-banner {
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    padding: 0.28rem 0.9rem;
    margin: 0.25rem 0 0.9rem 0;
    border-radius: 999px;
    font-size: 0.76rem;
    font-weight: 700;
    letter-spacing: 0.14em;
    text-transform: uppercase;
    color: #181818;
    background: linear-gradient(135deg, #F0CB88 0%, #D9A44F 100%);
    box-shadow: 0 4px 16px rgba(226, 179, 108, 0.34);
}

.wishlist-item-title {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-size: 1.24rem;
    font-weight: 600;
    color: var(--text-primary);
}

.wishlist-item-meta {
    font-size: 0.78rem;
    color: var(--text-muted);
    margin-left: 0.45rem;
}

div[class*="st-key-wl_lock_"] div[data-testid="stButton"] > button {
    border-radius: 999px !important;
    padding: 0.25rem 0.65rem !important;
    min-height: 2rem !important;
    font-size: 0.76rem !important;
    font-weight: 500 !important;
    white-space: nowrap !important;
    box-shadow: none !important;
    transition: all 0.2s ease !important;
}

div[class*="st-key-wl_lock_"] button[kind="secondary"],
div[class*="st-key-wl_lock_"] button[data-testid="stBaseButton-secondary"] {
    background-color: rgba(24, 24, 24, 0.6) !important;
    color: var(--text-secondary) !important;
    border: 1px solid rgba(226, 179, 108, 0.34) !important;
}

div[class*="st-key-wl_lock_"] button[kind="secondary"]:hover,
div[class*="st-key-wl_lock_"] button[data-testid="stBaseButton-secondary"]:hover {
    color: var(--gold-bright) !important;
    border-color: #E2B36C !important;
    background-color: rgba(226, 179, 108, 0.12) !important;
}

div[class*="st-key-wl_lock_"] button[kind="primary"],
div[class*="st-key-wl_lock_"] button[data-testid="stBaseButton-primary"] {
    background: linear-gradient(135deg, rgba(226, 179, 108, 0.34), rgba(213, 133, 31, 0.42)) !important;
    color: #FFF8EB !important;
    border: 1px solid #E2B36C !important;
    font-weight: 600 !important;
    box-shadow: 0 0 14px rgba(226, 179, 108, 0.32) !important;
}

div[class*="st-key-wl_rm_"] div[data-testid="stButton"] > button {
    background-color: transparent !important;
    color: var(--text-muted) !important;
    border: 1px solid rgba(255, 248, 232, 0.12) !important;
    border-radius: 999px !important;
    padding: 0.25rem 0.75rem !important;
    min-height: 2rem !important;
    font-size: 0.76rem !important;
    box-shadow: none !important;
}

div[class*="st-key-wl_rm_"] div[data-testid="stButton"] > button:hover {
    color: #F2B5A7 !important;
    border-color: rgba(242, 181, 167, 0.42) !important;
    background-color: rgba(242, 181, 167, 0.08) !important;
}

/* 10-Round Comment Box & Rescue Card */
.rescue-card {
    background: linear-gradient(160deg, #211E19 0%, #1C1C1C 100%);
    border: 1px solid rgba(226, 179, 108, 0.34);
    border-radius: 16px;
    padding: 1.25rem 1.45rem 0.65rem 1.45rem;
    margin-top: 1.6rem;
    margin-bottom: 0.65rem;
    box-shadow: 0 12px 30px rgba(0, 0, 0, 0.38);
}

.rescue-title {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-size: 1.55rem;
    font-weight: 600;
    color: var(--gold-bright);
    margin: 0 0 0.2rem 0;
}

.rescue-subtitle {
    font-size: 0.86rem;
    color: var(--text-secondary);
    margin: 0;
}

/* Dark Radio buttons in Rescue Flow */
div[data-testid="stRadio"] label p,
div[data-testid="stRadio"] div[role="radiogroup"] label span,
div[data-testid="stRadio"] div[role="radiogroup"] label p {
    color: var(--text-primary) !important;
    font-size: 0.88rem !important;
}

/* Locked Watchlist Celebratory Screen */
.locked-hero {
    text-align: center;
    padding: 1.6rem 1.4rem;
    margin: 1rem 0 1.4rem 0;
    background: radial-gradient(ellipse 80% 90% at 50% 0%, rgba(226, 179, 108, 0.16) 0%, #1F1D19 72%);
    border: 1px solid rgba(226, 179, 108, 0.42);
    border-radius: 18px;
    box-shadow: 0 16px 40px rgba(0, 0, 0, 0.4);
}

.locked-eyebrow {
    font-size: 0.7rem;
    font-weight: 600;
    letter-spacing: 0.24em;
    text-transform: uppercase;
    color: var(--gold);
    margin-bottom: 0.4rem;
}

.locked-title {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-size: 2.3rem;
    font-weight: 700;
    color: var(--text-primary);
    margin: 0;
}

.locked-sub {
    font-size: 0.92rem;
    color: var(--text-secondary);
    margin: 0.45rem 0 0 0;
}

.movie-hook {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-style: italic;
    font-size: 1.2rem;
    line-height: 1.45;
    color: #EBE4D7;
    margin: 0.45rem 0 0.85rem 0;
}

.movie-why {
    font-size: 0.9rem;
    line-height: 1.58;
    color: var(--text-secondary);
    background-color: #191919;
    border: 1px solid rgba(255, 248, 232, 0.05);
    border-radius: 10px;
    padding: 0.78rem 1rem;
    margin: 0;
}

.movie-why strong {
    color: var(--gold);
    font-weight: 600;
}

/* Alerts & Captions */
div[data-testid="stAlert"] {
    background-color: #24201B !important;
    border: 1px solid rgba(226, 179, 108, 0.28) !important;
    border-radius: 12px !important;
    color: var(--text-primary) !important;
}

div[data-testid="stAlert"] p {
    color: var(--text-primary) !important;
}

div[data-testid="stCaptionContainer"] p {
    color: var(--text-muted) !important;
}

/* Empty state */
.empty-state {
    text-align: center;
    padding: 1.75rem 1.2rem;
    margin-top: 1.2rem;
    color: var(--text-muted);
}

.empty-state p {
    margin: 0.22rem 0;
    font-size: 0.9rem;
}

.empty-state strong {
    color: var(--gold);
    font-weight: 500;
}

.app-footer {
    text-align: center;
    margin-top: 2.4rem;
    font-size: 0.76rem;
    letter-spacing: 0.08em;
    color: var(--text-muted);
    opacity: 0.84;
}

.status-mode-badge {
    display: inline-flex;
    align-items: center;
    gap: 0.32rem;
    margin-left: 0.65rem;
    padding: 0.14rem 0.56rem;
    border-radius: 999px;
    font-size: 0.66rem;
    font-weight: 600;
    letter-spacing: 0.09em;
    text-transform: uppercase;
    vertical-align: middle;
}

.status-mode-badge.live {
    color: var(--gold-bright);
    background: rgba(226, 179, 108, 0.14);
    border: 1px solid rgba(226, 179, 108, 0.42);
}

.status-mode-badge.fallback {
    color: var(--text-secondary);
    background: rgba(255, 248, 232, 0.04);
    border: 1px solid rgba(255, 248, 232, 0.14);
}

/* Top navigation pills (Discover / Watchlist) */
div[class*="st-key-top_nav_"] div[data-testid="stButton"] > button {
    border-radius: 999px !important;
    padding: 0.3rem 0.9rem !important;
    min-height: 2.05rem !important;
    font-size: 0.8rem !important;
    font-weight: 500 !important;
    letter-spacing: 0.03em;
    white-space: nowrap !important;
    box-shadow: none !important;
    transition: all 0.2s ease !important;
}

div[class*="st-key-top_nav_"] button[kind="secondary"],
div[class*="st-key-top_nav_"] button[data-testid="stBaseButton-secondary"] {
    background-color: rgba(255, 248, 232, 0.03) !important;
    color: var(--text-secondary) !important;
    border: 1px solid rgba(255, 248, 232, 0.12) !important;
}

div[class*="st-key-top_nav_"] button[kind="secondary"]:hover,
div[class*="st-key-top_nav_"] button[data-testid="stBaseButton-secondary"]:hover {
    color: var(--gold-bright) !important;
    border-color: rgba(226, 179, 108, 0.48) !important;
    background-color: rgba(226, 179, 108, 0.08) !important;
}

div[class*="st-key-top_nav_"] button[kind="primary"],
div[class*="st-key-top_nav_"] button[data-testid="stBaseButton-primary"] {
    background: linear-gradient(180deg, rgba(226, 179, 108, 0.22) 0%, rgba(226, 179, 108, 0.1) 100%) !important;
    color: var(--gold-bright) !important;
    border: 1px solid rgba(226, 179, 108, 0.72) !important;
    font-weight: 600 !important;
    box-shadow: 0 0 14px rgba(226, 179, 108, 0.22) !important;
}

/* Minimal "Enjoy your movie!" confirmation card */
.enjoy-card {
    max-width: 620px;
    margin: 2.2rem auto 1.6rem auto;
    padding: 2.4rem 2.1rem;
    text-align: center;
    background: radial-gradient(ellipse 85% 90% at 50% 0%, rgba(226, 179, 108, 0.16) 0%, rgba(20, 20, 20, 0.86) 72%);
    border: 1px solid rgba(226, 179, 108, 0.45);
    border-radius: 22px;
    box-shadow:
        0 24px 56px rgba(0, 0, 0, 0.48),
        0 0 32px rgba(226, 179, 108, 0.12),
        inset 0 1px 0 rgba(255, 248, 235, 0.2);
}

.enjoy-eyebrow {
    font-size: 0.7rem;
    font-weight: 600;
    letter-spacing: 0.24em;
    text-transform: uppercase;
    color: var(--gold);
    margin-bottom: 0.65rem;
}

.enjoy-title {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-size: 2.5rem;
    font-weight: 700;
    line-height: 1.12;
    color: #FFF8EB;
    margin: 0 0 0.75rem 0;
}

.enjoy-message {
    font-size: 1.1rem;
    color: var(--gold-bright);
    margin: 0 0 1.25rem 0;
    font-weight: 500;
}

.enjoy-meta {
    display: flex;
    justify-content: center;
    flex-wrap: wrap;
    gap: 0.45rem;
}

/* Profile bar & Auth panel */
.profile-chip-wrap {
    display: flex;
    justify-content: flex-end;
    align-items: center;
    gap: 0.45rem;
    min-height: 2.1rem;
}

.profile-chip {
    display: inline-flex;
    align-items: center;
    gap: 0.4rem;
    padding: 0.32rem 0.85rem;
    border-radius: 999px;
    background-color: rgba(255, 248, 232, 0.04);
    border: 1px solid rgba(255, 248, 232, 0.12);
    color: var(--text-secondary);
    font-size: 0.78rem;
    font-weight: 500;
    white-space: nowrap;
}

.profile-chip.signed-in {
    background: linear-gradient(180deg, rgba(226, 179, 108, 0.16) 0%, rgba(226, 179, 108, 0.07) 100%);
    border-color: rgba(226, 179, 108, 0.42);
    color: var(--gold-bright);
}

.profile-chip .saved-count {
    color: var(--text-muted);
    font-weight: 400;
    font-size: 0.73rem;
}

div[class*="st-key-profile_action_btn"] div[data-testid="stButton"] > button {
    background-color: transparent !important;
    color: var(--gold-bright) !important;
    border: 1px solid rgba(226, 179, 108, 0.42) !important;
    border-radius: 999px !important;
    padding: 0.28rem 0.85rem !important;
    min-height: 2.0rem !important;
    font-size: 0.78rem !important;
    font-weight: 500 !important;
    white-space: nowrap !important;
    box-shadow: none !important;
    transition: all 0.2s ease !important;
}

div[class*="st-key-profile_action_btn"] div[data-testid="stButton"] > button:hover {
    background-color: rgba(226, 179, 108, 0.12) !important;
    border-color: var(--gold-bright) !important;
}

div[class*="st-key-guest_continue_btn"] div[data-testid="stButton"] > button {
    background-color: transparent !important;
    color: var(--text-secondary) !important;
    border: 1px solid rgba(255, 248, 232, 0.16) !important;
    border-radius: 10px !important;
    padding: 0.45rem 1.0rem !important;
    min-height: 2.35rem !important;
    font-size: 0.84rem !important;
    box-shadow: none !important;
}

div[class*="st-key-guest_continue_btn"] div[data-testid="stButton"] > button:hover {
    color: var(--text-primary) !important;
    border-color: rgba(226, 179, 108, 0.45) !important;
    background-color: rgba(226, 179, 108, 0.06) !important;
}

/* Centered Soft-Shadow Dark Glass Auth Card */
div[class*="st-key-glass_auth_card"] {
    background: rgba(20, 20, 20, 0.74) !important;
    backdrop-filter: blur(8px);
    -webkit-backdrop-filter: blur(8px);
    border: 1px solid rgba(226, 179, 108, 0.3) !important;
    border-top: 1px solid rgba(255, 242, 214, 0.22) !important;
    border-radius: 22px !important;
    padding: 1.5rem 1.55rem 1.35rem 1.55rem !important;
    margin: 0.75rem 0 1.25rem 0 !important;
    box-shadow:
        0 28px 64px rgba(0, 0, 0, 0.6),
        0 0 36px rgba(226, 179, 108, 0.08),
        inset 0 1px 0 rgba(255, 255, 255, 0.12) !important;
}

div[class*="st-key-glass_auth_card"] div[data-testid="stForm"] {
    background: transparent !important;
    border: none !important;
    padding: 0.45rem 0 0.2rem 0 !important;
    margin-top: 0.35rem !important;
    box-shadow: none !important;
    backdrop-filter: none !important;
}

div[class*="st-key-glass_auth_card"] div[data-baseweb="input"] > div:focus-within {
    border-color: var(--gold) !important;
    box-shadow: 0 0 0 1px var(--gold), 0 0 18px rgba(226, 179, 108, 0.22) !important;
}

div[class*="st-key-auth_mode_toggle"] {
    background: rgba(255, 255, 255, 0.04) !important;
    border: 1px solid rgba(255, 255, 255, 0.1) !important;
    border-top: 1px solid rgba(255, 255, 255, 0.16) !important;
    border-radius: 999px !important;
    padding: 0.24rem !important;
    margin: 0.65rem 0 0.4rem 0 !important;
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.08) !important;
}

div[class*="st-key-auth_mode_toggle"] div[data-testid="stButton"] > button {
    border-radius: 999px !important;
    min-height: 2.15rem !important;
    font-size: 0.82rem !important;
    font-weight: 500 !important;
    padding: 0.28rem 0.6rem !important;
    transition: all 0.28s cubic-bezier(0.34, 1.56, 0.64, 1) !important;
}

div[class*="st-key-auth_mode_toggle"] button[kind="secondary"],
div[class*="st-key-auth_mode_toggle"] button[data-testid="stBaseButton-secondary"] {
    background: transparent !important;
    color: var(--text-muted) !important;
    border: 1px solid transparent !important;
    box-shadow: none !important;
}

div[class*="st-key-auth_mode_toggle"] button[kind="secondary"]:hover,
div[class*="st-key-auth_mode_toggle"] button[data-testid="stBaseButton-secondary"]:hover {
    color: var(--text-primary) !important;
}

div[class*="st-key-auth_mode_toggle"] button[kind="primary"],
div[class*="st-key-auth_mode_toggle"] button[data-testid="stBaseButton-primary"] {
    background: radial-gradient(
        ellipse 120% 120% at 50% 0%,
        rgba(242, 204, 138, 0.26) 0%,
        rgba(226, 179, 108, 0.12) 72%
    ) !important;
    color: var(--gold-bright) !important;
    border: 1px solid rgba(226, 179, 108, 0.72) !important;
    font-weight: 600 !important;
    box-shadow:
        0 0 16px rgba(226, 179, 108, 0.24),
        inset 0 1px 0 rgba(255, 245, 218, 0.26) !important;
}

.auth-banner {
    text-align: center;
    padding: 0 0 0.35rem 0;
    margin: 0;
}

.auth-title {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-size: 1.75rem;
    font-weight: 600;
    color: var(--gold-bright);
    margin: 0 0 0.2rem 0;
}

.auth-sub {
    font-size: 0.83rem;
    line-height: 1.45;
    color: var(--text-secondary);
    margin: 0;
}

/* Subtle gold checkmark welcome banner after login / signup */
.welcome-toast {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 0.5rem;
    width: fit-content;
    max-width: 100%;
    margin: 0.45rem auto 0.2rem auto;
    padding: 0.42rem 1.05rem;
    border-radius: 999px;
    background: linear-gradient(180deg, rgba(226, 179, 108, 0.18) 0%, rgba(226, 179, 108, 0.08) 100%);
    backdrop-filter: blur(8px);
    -webkit-backdrop-filter: blur(8px);
    border: 1px solid rgba(226, 179, 108, 0.48);
    color: var(--gold-bright);
    font-size: 0.82rem;
    font-weight: 500;
    box-shadow: 0 6px 20px rgba(0, 0, 0, 0.3), 0 0 16px rgba(226, 179, 108, 0.18);
    animation: welcomeFadeIn 0.55s cubic-bezier(0.22, 1, 0.36, 1) forwards;
}

.welcome-check {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 18px;
    height: 18px;
    border-radius: 999px;
    background-color: var(--gold);
    color: #181818;
    font-size: 0.68rem;
    font-weight: 700;
}

@keyframes welcomeFadeIn {
    0% {
        opacity: 0;
        transform: translateY(-6px) scale(0.97);
    }
    100% {
        opacity: 1;
        transform: translateY(0) scale(1);
    }
}

/* Dark tabs inside auth panel */
div[data-testid="stTabs"] button[role="tab"] {
    color: var(--text-muted) !important;
    font-weight: 500 !important;
}

div[data-testid="stTabs"] button[role="tab"][aria-selected="true"] {
    color: var(--gold-bright) !important;
}

div[data-testid="stTabs"] div[data-baseweb="tab-highlight"] {
    background-color: var(--gold) !important;
}

/* Subtle Rewatch, Top Rated & Hidden Gem Badges */
.badge-top-rated {
    background-color: rgba(226, 179, 108, 0.22);
    color: var(--gold-bright);
    border: 1px solid rgba(226, 179, 108, 0.58);
}
.badge-rewatch {
    background-color: rgba(168, 189, 209, 0.12);
    color: #CBD9E8;
    border: 1px solid rgba(168, 189, 209, 0.34);
    font-weight: 500;
}

.badge-old-days {
    background-color: rgba(214, 168, 108, 0.14);
    color: #F0CFA0;
    border: 1px solid rgba(214, 168, 108, 0.38);
    font-weight: 500;
}

.badge-hidden-gem {
    background-color: rgba(148, 186, 162, 0.13);
    color: #C4DFCE;
    border: 1px solid rgba(148, 186, 162, 0.36);
    font-weight: 500;
}

@media (prefers-reduced-motion: reduce) {
    .brand-logo {
        opacity: 1;
        transform: none;
        animation: none;
    }
    .hero-title {
        clip-path: none;
        animation: none;
        background-position: 0% 0;
    }
    .sparkle-runner,
    .sparkle-dot {
        display: none;
    }
}

@media (max-width: 768px) {
    /* Crisp, lightweight Dark Cinema surface on mobile — eliminate scroll lag */
    .hero-title {
        font-size: 2.9rem;
        clip-path: none !important;
        animation: none !important;
        background-position: 0% 0 !important;
    }
    .logo-img,
    .sparkle-runner,
    .sparkle-dot,
    .ch-gold-dust-canvas,
    .ch-sparkle-layer,
    .welcome-toast,
    div[class*="st-key-lang_pill_"],
    div[class*="st-key-recommend_btn"] div[data-testid="stButton"] > button,
    div[class*="st-key-recommend_btn"] div[data-testid="stButton"] > button::before,
    div[class*="st-key-recommend_btn"] div[data-testid="stButton"] > button::after {
        animation: none !important;
        transition: none !important;
    }
    .sparkle-runner,
    .sparkle-dot,
    .ch-gold-dust-canvas,
    .ch-sparkle-layer {
        display: none !important;
    }
    /* Remove GPU-heavy backdrop-filter blurs & multi-layer box-shadows on phones */
    .movie-card,
    .wishlist-item,
    .enjoy-card,
    .locked-hero,
    .rescue-card,
    .welcome-toast,
    div[class*="st-key-bento_prefs"],
    div[class*="st-key-glass_auth_card"],
    div[class*="st-key-liquid_rx_dock_"],
    div[class*="st-key-lang_pill_"] div[data-testid="stButton"] > button,
    div[class*="st-key-recommend_btn"] div[data-testid="stButton"] > button,
    div[class*="st-key-top_nav_"] div[data-testid="stButton"] > button {
        backdrop-filter: none !important;
        -webkit-backdrop-filter: none !important;
        box-shadow: 0 2px 8px rgba(0, 0, 0, 0.32) !important;
    }
    .movie-card,
    .wishlist-item,
    .enjoy-card,
    .rescue-card,
    div[class*="st-key-bento_prefs"],
    div[class*="st-key-glass_auth_card"] {
        background-color: #1F1E1C !important;
        border-color: rgba(226, 179, 108, 0.28) !important;
    }
    div[class*="st-key-liquid_rx_dock_"] {
        width: 100% !important;
        max-width: 100% !important;
        background: #201E1B !important;
        padding: 0.26rem 0.3rem !important;
        box-shadow: none !important;
    }
    div[class*="st-key-react_"] div[data-testid="stButton"] > button,
    div[class*="st-key-wl_lock_card_"] div[data-testid="stButton"] > button {
        font-size: 0.78rem !important;
        padding: 0.34rem 0.4rem !important;
        min-height: 2.15rem !important;
        transition: none !important;
    }
    div[class*="st-key-lang_pill_"] div[data-testid="stButton"] > button {
        font-size: 0.78rem !important;
        padding: 0.46rem 0.38rem !important;
        background: #22201D !important;
    }
}

/* Final 60fps Dark Cinema performance layer (desktop + mobile) */
html, body, .stApp, [data-testid="stAppViewContainer"] {
    -webkit-overflow-scrolling: touch;
    scroll-behavior: smooth;
    background-color: #0d0d0d !important;
    background-image: radial-gradient(ellipse 90% 55% at 50% 0%, rgba(226, 179, 108, 0.08) 0%, #181818 52%, #0d0d0d 100%) !important;
}

.ch-gold-dust-canvas,
.ch-sparkle-layer,
.sparkle-runner,
.sparkle-dot {
    display: none !important;
}

/* Replace heavy continuous animations, blurs & layered shadows with crisp 1px gold cards */
.movie-card,
.wishlist-item,
.enjoy-card,
.locked-hero,
.rescue-card,
.welcome-toast,
div[class*="st-key-bento_prefs"],
div[class*="st-key-glass_auth_card"],
div[class*="st-key-liquid_rx_dock_"],
div[class*="st-key-lang_pill_"] div[data-testid="stButton"] > button,
div[class*="st-key-recommend_btn"] div[data-testid="stButton"] > button,
div[class*="st-key-top_nav_"] div[data-testid="stButton"] > button {
    backdrop-filter: none !important;
    -webkit-backdrop-filter: none !important;
    box-shadow: 0 2px 10px rgba(0, 0, 0, 0.35) !important;
}

.movie-card,
.wishlist-item,
.enjoy-card,
.locked-hero,
.rescue-card,
div[class*="st-key-bento_prefs"],
div[class*="st-key-glass_auth_card"] {
    background: linear-gradient(180deg, #1b1a18 0%, #141312 100%) !important;
    border: 1px solid rgba(226, 179, 108, 0.28) !important;
}

div[class*="st-key-liquid_rx_dock_"] {
    background: #1c1b19 !important;
    border: 1px solid rgba(226, 179, 108, 0.26) !important;
}

div[class*="st-key-lang_pill_"],
div[class*="st-key-recommend_btn"] div[data-testid="stButton"] > button,
div[class*="st-key-recommend_btn"] div[data-testid="stButton"] > button::before,
div[class*="st-key-recommend_btn"] div[data-testid="stButton"] > button::after,
.welcome-toast {
    animation: none !important;
}

div[class*="st-key-lang_pill_"] div[data-testid="stButton"] > button,
div[class*="st-key-recommend_btn"] div[data-testid="stButton"] > button,
div[class*="st-key-react_"] div[data-testid="stButton"] > button,
div[class*="st-key-wl_lock_card_"] div[data-testid="stButton"] > button {
    will-change: transform;
    transition: transform 0.16s ease, border-color 0.16s ease, background-color 0.16s ease !important;
}
</style>
"""


# ---------------------------------------------------------------------------
# Interactive Cursor Sparkle Trail (parent DOM)
# ---------------------------------------------------------------------------

SPARKLE_TRAIL_HTML = """
<script>
(function () {
    const parentWin = window.parent;
    const parentDoc = parentWin && parentWin.document;
    if (!parentDoc) return;

    const FX_VERSION = 4;
    if (parentWin.__chFxVersion === FX_VERSION) return;

    // Clean up any previous animation loops / event listeners and remove particle layers
    if (typeof parentWin.__chCleanup === "function") {
        try { parentWin.__chCleanup(); } catch (e) {}
    }
    parentWin.__chFxVersion = FX_VERSION;
    parentWin.__chitralahariFxLoaded = true;

    const oldCanvas = parentDoc.querySelector(".ch-gold-dust-canvas");
    if (oldCanvas && oldCanvas.parentNode) oldCanvas.parentNode.removeChild(oldCanvas);
    const oldLayer = parentDoc.querySelector(".ch-sparkle-layer");
    if (oldLayer && oldLayer.parentNode) oldLayer.parentNode.removeChild(oldLayer);
    const oldStyle = parentDoc.getElementById("chitralahari-sparkle-style");
    if (oldStyle && oldStyle.parentNode) oldStyle.parentNode.removeChild(oldStyle);
    parentWin.__chCleanup = function () {};
    return;

    let style = parentDoc.getElementById("chitralahari-sparkle-style");
    if (!style) {
        style = parentDoc.createElement("style");
        style.id = "chitralahari-sparkle-style";
        parentDoc.head.appendChild(style);
    }
    style.textContent = `
        .ch-gold-dust-canvas {
            position: fixed;
            inset: 0;
            width: 100vw;
            height: 100vh;
            pointer-events: none;
            z-index: 0;
            will-change: transform;
            transform: translateZ(0);
        }
        .ch-sparkle-layer {
            position: fixed;
            inset: 0;
            pointer-events: none;
            overflow: hidden;
            z-index: 99999;
            will-change: transform;
            transform: translateZ(0);
        }
        .ch-cursor-sparkle {
            position: fixed;
            left: 0;
            top: 0;
            pointer-events: none;
            user-select: none;
            line-height: 1;
            transform: translate3d(-50%, -50%, 0) scale(0.5);
            opacity: 0;
            will-change: transform, opacity;
            animation: chSparkleFade var(--dur, 620ms) cubic-bezier(0.22, 1, 0.36, 1) forwards;
        }
        @keyframes chSparkleFade {
            0% {
                opacity: 0;
                transform: translate3d(-50%, -50%, 0) scale(0.4) rotate(0deg);
            }
            20% {
                opacity: 0.92;
                transform: translate3d(-50%, -50%, 0) scale(1.0) rotate(25deg);
            }
            100% {
                opacity: 0;
                transform: translate3d(
                    calc(-50% + var(--dx, 0px)),
                    calc(-50% + var(--dy, -20px)),
                    0
                ) scale(0.22) rotate(var(--rot, 100deg));
            }
        }
    `;

    let dustRafId = null;
    let cursorRafId = null;

    // Lightweight 60 FPS ambient gold dust canvas (~30 particles, pre-rendered glow sprites)
    const host = parentDoc.querySelector(".stApp") || parentDoc.body;
    let canvas = parentDoc.querySelector(".ch-gold-dust-canvas");
    if (!canvas) {
        canvas = parentDoc.createElement("canvas");
        canvas.className = "ch-gold-dust-canvas";
        host.insertBefore(canvas, host.firstChild);
    } else if (canvas.parentNode !== host) {
        host.insertBefore(canvas, host.firstChild);
    }

    const ctx = canvas.getContext("2d");
    const palette = [
        [226, 179, 108], // #E2B36C
        [246, 220, 157], // #F6DC9D
        [213, 133, 31],  // #D5851F
    ];

    // Pre-render soft glow sprites once to avoid per-frame gradient allocation
    function makeGlowSprite(rgb, isSparkle) {
        const size = isSparkle ? 32 : 16;
        const off = parentDoc.createElement("canvas");
        off.width = size;
        off.height = size;
        const octx = off.getContext("2d");
        const c = size / 2;
        const grad = octx.createRadialGradient(c, c, 0, c, c, c);
        grad.addColorStop(0, "rgba(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + ",0.9)");
        grad.addColorStop(0.42, "rgba(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + ",0.28)");
        grad.addColorStop(1, "rgba(" + rgb[0] + "," + rgb[1] + "," + rgb[2] + ",0)");
        octx.fillStyle = grad;
        octx.fillRect(0, 0, size, size);
        if (isSparkle) {
            octx.fillStyle = "rgba(255,246,220,0.95)";
            const len = 7.5;
            const thin = 1.25;
            octx.beginPath();
            octx.moveTo(c, c - len);
            octx.lineTo(c + thin, c - thin);
            octx.lineTo(c + len, c);
            octx.lineTo(c + thin, c + thin);
            octx.lineTo(c, c + len);
            octx.lineTo(c - thin, c + thin);
            octx.lineTo(c - len, c);
            octx.lineTo(c - thin, c - thin);
            octx.closePath();
            octx.fill();
        }
        return off;
    }

    const seedSprites = palette.map((rgb) => makeGlowSprite(rgb, false));
    const sparkleSprites = palette.map((rgb) => makeGlowSprite(rgb, true));

    let width = 0;
    let height = 0;
    let particles = [];

    function seedParticles() {
        const count = 30;
        particles = [];
        for (let i = 0; i < count; i++) {
            const ci = i % palette.length;
            const isSparkle = i % 4 === 0;
            const size = isSparkle ? 18 + Math.random() * 10 : 7 + Math.random() * 7;
            particles.push({
                x: Math.random() * width,
                y: Math.random() * height,
                vx: (Math.random() - 0.5) * 0.16,
                vy: -0.08 - Math.random() * 0.18,
                size: size,
                sprite: isSparkle ? sparkleSprites[ci] : seedSprites[ci],
                baseAlpha: 0.32 + Math.random() * 0.52,
                phase: Math.random() * Math.PI * 2,
                twinkleSpeed: 0.012 + Math.random() * 0.018,
            });
        }
    }

    function resize() {
        const dpr = Math.min(parentWin.devicePixelRatio || 1, 1.5);
        width = parentWin.innerWidth;
        height = parentWin.innerHeight;
        canvas.width = Math.floor(width * dpr);
        canvas.height = Math.floor(height * dpr);
        canvas.style.width = width + "px";
        canvas.style.height = height + "px";
        if (ctx) ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        if (!particles.length) seedParticles();
    }

    function drawFrame() {
        if (!ctx) return;
        ctx.clearRect(0, 0, width, height);
        for (let i = 0; i < particles.length; i++) {
            const p = particles[i];
            if (!prefersReduced) {
                p.x += p.vx;
                p.y += p.vy;
                p.phase += p.twinkleSpeed;
                if (p.y < -24) {
                    p.y = height + 24;
                    p.x = Math.random() * width;
                }
                if (p.x < -24) p.x = width + 24;
                if (p.x > width + 24) p.x = -24;
            }
            const pulse = 0.58 + 0.42 * Math.sin(p.phase);
            ctx.globalAlpha = Math.max(0.22, Math.min(0.85, p.baseAlpha * pulse));
            const half = p.size / 2;
            ctx.drawImage(p.sprite, p.x - half, p.y - half, p.size, p.size);
        }
        ctx.globalAlpha = 1;
        if (!prefersReduced) {
            dustRafId = parentWin.requestAnimationFrame(drawFrame);
        }
    }

    resize();
    parentWin.addEventListener("resize", resize, { passive: true });
    drawFrame();

    // rAF-throttled golden cursor sparkle trail (max 22 active particles)
    let layer = parentDoc.querySelector(".ch-sparkle-layer");
    if (!layer) {
        layer = parentDoc.createElement("div");
        layer.className = "ch-sparkle-layer";
        parentDoc.body.appendChild(layer);
    }

    const glyphs = ["✦", "✧", "·"];
    const colors = ["#E2B36C", "#F6DC9D", "#D5851F", "#FFF2D1"];
    let lastTime = 0;
    let lastX = -999;
    let lastY = -999;
    let pendingMove = null;

    function spawnSparkle(x, y) {
        if (layer.childElementCount >= 22) return;
        const el = parentDoc.createElement("span");
        el.className = "ch-cursor-sparkle";
        const glyph = glyphs[Math.floor(Math.random() * glyphs.length)];
        const color = colors[Math.floor(Math.random() * colors.length)];
        const size = glyph === "·" ? 12 + Math.random() * 4 : 8 + Math.random() * 7;
        const dx = (Math.random() - 0.5) * 28;
        const dy = -12 - Math.random() * 20;
        const rot = (Math.random() > 0.5 ? 1 : -1) * (55 + Math.random() * 85);
        const dur = 560 + Math.floor(Math.random() * 180);

        el.textContent = glyph;
        el.style.left = x + "px";
        el.style.top = y + "px";
        el.style.fontSize = size.toFixed(1) + "px";
        el.style.color = color;
        el.style.textShadow = "0 0 6px rgba(226, 179, 108, 0.78)";
        el.style.setProperty("--dx", dx.toFixed(1) + "px");
        el.style.setProperty("--dy", dy.toFixed(1) + "px");
        el.style.setProperty("--rot", rot.toFixed(0) + "deg");
        el.style.setProperty("--dur", dur + "ms");

        layer.appendChild(el);
        parentWin.setTimeout(function () {
            if (el.parentNode) el.parentNode.removeChild(el);
        }, dur + 40);
    }

    function onPointerMove(ev) {
        pendingMove = { x: ev.clientX, y: ev.clientY };
        if (cursorRafId !== null) return;
        cursorRafId = parentWin.requestAnimationFrame(function () {
            cursorRafId = null;
            if (!pendingMove) return;
            const now = performance.now();
            const dist = Math.hypot(pendingMove.x - lastX, pendingMove.y - lastY);
            if (now - lastTime >= 42 && dist >= 10) {
                lastTime = now;
                lastX = pendingMove.x;
                lastY = pendingMove.y;
                spawnSparkle(pendingMove.x, pendingMove.y);
            }
            pendingMove = null;
        });
    }

    if (!prefersReduced) {
        parentDoc.addEventListener("pointermove", onPointerMove, { passive: true });
    }

    parentWin.__chCleanup = function () {
        if (dustRafId !== null) parentWin.cancelAnimationFrame(dustRafId);
        if (cursorRafId !== null) parentWin.cancelAnimationFrame(cursorRafId);
        parentWin.removeEventListener("resize", resize);
        parentDoc.removeEventListener("pointermove", onPointerMove);
    };
})();
</script>
"""


# ---------------------------------------------------------------------------
# Helper Functions
# ---------------------------------------------------------------------------


@st.cache_data(show_spinner=False)
def load_logo_data_uri() -> str | None:
    """Load assets/logo.png, trim outer margin, resize, and return a base64 data URI."""
    if not LOGO_PATH.is_file():
        return None

    with Image.open(LOGO_PATH) as img:
        rgba = img.convert("RGBA")
        # Crop out excess outer dark margin (and corner watermark) around the emblem
        w, h = rgba.size
        if w >= 1600 and h >= 1600:
            rgba = rgba.crop((460, 460, 1588, 1588))
        rgba.thumbnail((360, 360), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        rgba.save(buffer, format="PNG", optimize=True)

    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def render_logo_html(compact: bool = False) -> str:
    """Return centered HTML markup for the blended Chitralahari logo with fixed dimensions."""
    logo_uri = load_logo_data_uri()
    if not logo_uri:
        return ""
    cls = "brand-logo compact" if compact else "brand-logo"
    dim = 158 if compact else 180
    return (
        '<div class="brand-logo-wrap">'
        f'<img src="{logo_uri}" alt="Chitralahari logo" class="{cls}" '
        f'width="{dim}" height="{dim}" decoding="async" />'
        '</div>'
    )


def movie_to_dict(movie: MovieRecommendation) -> dict:
    """Serialize a MovieRecommendation into a plain dict for session storage."""
    return movie.model_dump()


# ---------------------------------------------------------------------------
# Persistent Taste Storage (Firebase Firestore with SQLite Fallback)
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _firestore_doc_id(username: str, movie_title: str) -> str:
    """Build a safe deterministic Firestore document ID for a user/movie pair."""
    digest = hashlib.sha1(movie_title.strip().lower().encode("utf-8")).hexdigest()[:16]
    return f"{username}__{digest}"


def _load_firebase_credentials_dict() -> dict | None:
    """Check st.secrets['firebase'] first (Cloud), then local firebase_key.json."""
    try:
        if "firebase" in st.secrets:
            secret_data = dict(st.secrets["firebase"])
            private_key = secret_data.get("private_key")
            if isinstance(private_key, str) and "\\n" in private_key:
                secret_data["private_key"] = private_key.replace("\\n", "\n")
            if secret_data.get("project_id") and secret_data.get("private_key"):
                return secret_data
    except Exception:
        pass

    if FIREBASE_KEY_PATH.is_file():
        try:
            with FIREBASE_KEY_PATH.open("r", encoding="utf-8") as fh:
                key_data = json.load(fh)
            if isinstance(key_data, dict) and key_data.get("project_id"):
                return key_data
            print(
                "[Chitralahari] firebase_key.json found, but missing 'project_id'."
            )
        except Exception as exc:
            print(f"[Chitralahari] Failed to read firebase_key.json: {exc}")

    return None


_FIRESTORE_CLIENT = None
_DB_INITIALIZED = False


@st.cache_data(ttl=15, show_spinner=False)
def _get_gemini_api_key() -> str:
    """Read GEMINI_API_KEY from st.secrets first, falling back to local .env."""
    try:
        if "GEMINI_API_KEY" in st.secrets:
            sec_key = str(st.secrets["GEMINI_API_KEY"]).strip()
            if sec_key and sec_key != "your_key_here":
                return sec_key
    except Exception:
        pass
    load_dotenv(override=True)
    return os.getenv("GEMINI_API_KEY", "").strip()


@st.cache_data(ttl=15, show_spinner=False)
def _get_tmdb_api_key() -> str:
    """Read TMDB_API_KEY from st.secrets first, falling back to local .env."""
    try:
        if "TMDB_API_KEY" in st.secrets:
            sec_key = str(st.secrets["TMDB_API_KEY"]).strip()
            if sec_key and sec_key != "your_tmdb_key_here":
                return sec_key
    except Exception:
        pass
    load_dotenv(override=True)
    env_key = os.getenv("TMDB_API_KEY", "").strip()
    if env_key and env_key != "your_tmdb_key_here":
        return env_key
    return ""


# ---------------------------------------------------------------------------
# TMDB v3 Verification, Trailers & Indian OTT Providers (Cached 24h)
# ---------------------------------------------------------------------------

TMDB_BASE_URL = "https://api.themoviedb.org/3"
MIN_FEATURE_RUNTIME_MINUTES = 60


def _timeline_year_bounds(release_timeline: str) -> tuple[int | None, int | None]:
    """Return inclusive (min_year, max_year) for a Release Timeline option."""
    mapping = {
        "1990s (1990–1999)": (1990, 1999),
        "2000s (2000–2009)": (2000, 2009),
        "2010s (2010–2019)": (2010, 2019),
        "Latest (2020–Present)": (2020, None),
    }
    return mapping.get(release_timeline, (None, None))


def _year_in_timeline(year_val: object, release_timeline: str) -> bool:
    """Return True if year_val falls strictly inside the selected release timeline."""
    min_y, max_y = _timeline_year_bounds(release_timeline)
    if min_y is None and max_y is None:
        return True
    try:
        y = int(str(year_val).strip()[:4])
    except (ValueError, TypeError):
        return False
    if y <= 0:
        return False
    if min_y is not None and y < min_y:
        return False
    if max_y is not None and y > max_y:
        return False
    return True


def _format_runtime_minutes(minutes: int) -> str:
    """Format runtime minutes cleanly like '2h 08m (128 min)'."""
    h, m = divmod(int(minutes), 60)
    if h > 0:
        return f"{h}h {m:02d}m ({minutes} min)"
    return f"{m}m ({minutes} min)"


@st.cache_data(ttl=3600, show_spinner=False)
def _tmdb_search_movies(query: str, year: int, tmdb_api_key: str) -> list[dict]:
    """Cached TMDB /search/movie lookup (1 hour TTL)."""
    if not tmdb_api_key or not query.strip():
        return []
    params: dict = {
        "api_key": tmdb_api_key,
        "query": query.strip(),
        "include_adult": "false",
    }
    if year:
        params["year"] = int(year)
    resp = requests.get(f"{TMDB_BASE_URL}/search/movie", params=params, timeout=6)
    resp.raise_for_status()
    return resp.json().get("results") or []


@st.cache_data(ttl=3600, show_spinner=False)
def _tmdb_get_movie_details(movie_id: int, tmdb_api_key: str) -> dict:
    """Cached TMDB /movie/{id} details + videos + watch/providers lookup (1 hour TTL)."""
    resp = requests.get(
        f"{TMDB_BASE_URL}/movie/{int(movie_id)}",
        params={
            "api_key": tmdb_api_key,
            "append_to_response": "videos,watch/providers",
        },
        timeout=6,
    )
    resp.raise_for_status()
    return resp.json() or {}


@st.cache_data(ttl=3600, show_spinner=False)
def _tmdb_get_watch_providers(movie_id: int, tmdb_api_key: str) -> dict:
    """Cached TMDB /movie/{id}/watch/providers lookup (1 hour TTL)."""
    resp = requests.get(
        f"{TMDB_BASE_URL}/movie/{int(movie_id)}/watch/providers",
        params={"api_key": tmdb_api_key},
        timeout=6,
    )
    resp.raise_for_status()
    return (resp.json() or {}).get("results") or {}


@st.cache_data(ttl=3600, show_spinner=False)
def tmdb_verify_movie(title: str, year: int, tmdb_api_key: str) -> dict | None:
    """Verify official runtime, year, rating, genres, trailer, and IN OTT via TMDB v3."""
    if not tmdb_api_key or not title.strip():
        return None
    try:
        results = _tmdb_search_movies(title.strip(), int(year or 0), tmdb_api_key)

        # Retry without year constraint if theatrical/OTT year differed by 1
        if not results and year:
            results = _tmdb_search_movies(title.strip(), 0, tmdb_api_key)

        if not results:
            return None

        # Choose best match preferring close title and release year
        target_title = title.strip().lower()

        def _score_candidate(item: dict) -> tuple[int, int, float]:
            cand_title = str(item.get("title") or "").strip().lower()
            orig_title = str(item.get("original_title") or "").strip().lower()
            exact = 1 if target_title in (cand_title, orig_title) else 0
            rdate = str(item.get("release_date") or "")
            cand_year = int(rdate[:4]) if len(rdate) >= 4 and rdate[:4].isdigit() else 0
            year_diff = -abs(cand_year - year) if (year and cand_year) else -99
            pop = float(item.get("popularity") or 0.0)
            return (exact, year_diff, pop)

        best = max(results[:8], key=_score_candidate)
        movie_id = best.get("id")
        if not movie_id:
            return None

        details = _tmdb_get_movie_details(int(movie_id), tmdb_api_key)

        rdate = str(details.get("release_date") or "")
        verified_year = int(rdate[:4]) if len(rdate) >= 4 and rdate[:4].isdigit() else int(year or 0)
        runtime_mins = int(details.get("runtime") or 0)
        genres = [
            str(g.get("name"))
            for g in (details.get("genres") or [])
            if g.get("name")
        ]
        genre_ids = [
            int(g.get("id"))
            for g in (details.get("genres") or [])
            if g.get("id") is not None
        ]
        vote_avg = float(details.get("vote_average") or 0.0)
        vote_count = int(details.get("vote_count") or 0)
        popularity = float(details.get("popularity") or best.get("popularity") or 0.0)

        # Pick best real official YouTube trailer link
        videos = (details.get("videos") or {}).get("results") or []
        yt_videos = [
            v for v in videos if v.get("site") == "YouTube" and v.get("key")
        ]

        def _score_video(v: dict) -> tuple[int, int, int]:
            vtype = str(v.get("type") or "")
            is_trailer = 2 if vtype == "Trailer" else (1 if vtype == "Teaser" else 0)
            is_official = 1 if v.get("official") else 0
            is_en = 1 if v.get("iso_639_1") in ("en", "te", "hi", "ta", "ml") else 0
            return (is_trailer, is_official, is_en)

        trailer_url = ""
        if yt_videos:
            best_vid = max(yt_videos, key=_score_video)
            trailer_url = f"https://www.youtube.com/watch?v={best_vid['key']}"

        # Indian flatrate OTT streaming providers (results.IN.flatrate)
        wp_results = (details.get("watch/providers") or {}).get("results")
        if wp_results is None:
            try:
                wp_results = _tmdb_get_watch_providers(int(movie_id), tmdb_api_key)
            except Exception:
                wp_results = {}
        in_providers = (wp_results or {}).get("IN") or {}
        flatrate = in_providers.get("flatrate") or []
        provider_names: list[str] = []
        seen_p: set[str] = set()
        for p in flatrate:
            pname = str(p.get("provider_name") or "").strip()
            if pname and pname.lower() not in seen_p:
                seen_p.add(pname.lower())
                provider_names.append(pname)
        ott_label = ", ".join(provider_names[:2]) if provider_names else ""

        return {
            "tmdb_id": movie_id,
            "year": verified_year,
            "runtime_minutes": runtime_mins,
            "runtime": _format_runtime_minutes(runtime_mins) if runtime_mins > 0 else "",
            "vote_average": round(vote_avg, 1) if vote_avg > 0 else 0.0,
            "vote_count": vote_count,
            "popularity": round(popularity, 2),
            "genres": genres,
            "genre_ids": genre_ids,
            "trailer_url": trailer_url,
            "streaming_platform": ott_label,
        }
    except Exception as exc:
        print(f"[Chitralahari] TMDB lookup failed for '{title}': {exc}")
        return None


TOP_RATED_MIN_TMDB = 7.2
TOP_RATED_MIN_IMDB_FALLBACK = 7.5
HIDDEN_GEM_MIN_RATING = 6.5
HIDDEN_GEM_MAX_MAINSTREAM_VOTES = 15000


def _parse_imdb_rating(rating_summary: str) -> float | None:
    """Extract an IMDb numeric rating from a summary string like 'IMDb 8.1 · ...'."""
    text = str(rating_summary or "")
    m = re.search(r"imdb\s*[:\-]?\s*(\d(?:\.\d)?)", text, flags=re.IGNORECASE)
    if not m:
        return None
    try:
        val = float(m.group(1))
        return val if 0.0 < val <= 10.0 else None
    except ValueError:
        return None


def _passes_tmdb_filter(
    tmdb_data: dict,
    mood: str,
    duration: str,
    release_timeline: str = "Any Era",
    custom_note: str = "",
    discovery_vibe: str = "Any Vibe",
) -> tuple[bool, str, bool]:
    """Validate a TMDB-verified movie against hard and soft constraints.

    Returns (passes_all, reason, is_hard_reject).
    Hard rejects (short films < 60m, out-of-era release years, and strict TMDB
    genre_ids mismatches) must NEVER be re-added from fallback pools.
    """
    _ = custom_note  # reserved for future note-specific verification tweaks

    # HARD CHECK 1: Feature films only (reject short films < 60 minutes)
    r_mins = int(tmdb_data.get("runtime_minutes") or 0)
    if 0 < r_mins < MIN_FEATURE_RUNTIME_MINUTES:
        return False, f"short film ({r_mins}m < {MIN_FEATURE_RUNTIME_MINUTES}m)", True

    # HARD CHECK 2: Strict release year range matching selected Release Timeline
    verified_year = tmdb_data.get("year")
    if release_timeline != "Any Era" and not _year_in_timeline(
        verified_year, release_timeline
    ):
        return (
            False,
            f"release year {verified_year} outside {release_timeline}",
            True,
        )

    # Runtime ceiling check (soft if strictly needed to avoid returning 0 cards)
    _, max_mins = _duration_bounds_minutes(duration)
    if max_mins is not None and r_mins > 0 and r_mins > max_mins + 5:
        return False, f"runtime {r_mins}m > {max_mins}m", False

    # HARD CHECK 3: Strict TMDB genre_ids match for ALL moods/genres
    genre_rule = _resolve_tmdb_genre_rule(mood)
    raw_genre_ids = tmdb_data.get("genre_ids") or []
    genre_ids_list: list[int] = []
    if raw_genre_ids:
        for gid in raw_genre_ids:
            try:
                genre_ids_list.append(int(gid))
            except (TypeError, ValueError):
                continue
    elif tmdb_data.get("genres"):
        for gname in tmdb_data.get("genres") or []:
            mapped = TMDB_GENRE_NAME_TO_ID.get(str(gname).strip().lower())
            if mapped is not None:
                genre_ids_list.append(mapped)

    if genre_rule and genre_ids_list:
        genre_id_set = set(genre_ids_list)
        primary_gid = genre_ids_list[0]
        genre_label = ", ".join(tmdb_data.get("genres") or []) or str(genre_ids_list)

        required_any = genre_rule.get("required_any") or set()
        excluded_any = genre_rule.get("excluded_any") or set()
        excluded_primary = genre_rule.get("excluded_primary") or set()

        if required_any and not (genre_id_set & required_any):
            return (
                False,
                f"strict genre mismatch for {mood}: missing required TMDB ID {sorted(required_any)} ({genre_label})",
                True,
            )
        if excluded_any and (genre_id_set & excluded_any):
            hit = sorted(genre_id_set & excluded_any)
            return (
                False,
                f"strict genre mismatch for {mood}: contains excluded TMDB ID {hit} ({genre_label})",
                True,
            )
        if excluded_primary and primary_gid in excluded_primary:
            return (
                False,
                f"strict primary-genre mismatch for {mood}: primary TMDB ID {primary_gid} is excluded ({genre_label})",
                True,
            )

    # HARD CHECK 4: Strict Discovery Vibe enforcement (zero cross-category mixing)
    vibe_norm = discovery_vibe.strip().lower()
    vote_avg = float(tmdb_data.get("vote_average") or 0.0)
    vote_count = int(tmdb_data.get("vote_count") or 0)
    if vibe_norm in ("top rated", "top-rated & balanced"):
        if vote_avg > 0 and vote_avg < TOP_RATED_MIN_TMDB:
            return (
                False,
                f"Top Rated minimum rating failed (TMDB {vote_avg:.1f} < {TOP_RATED_MIN_TMDB})",
                True,
            )
    elif vibe_norm == "open to hidden gems":
        if vote_avg > 0 and vote_avg < HIDDEN_GEM_MIN_RATING:
            return (
                False,
                f"Hidden Gem minimum rating failed (TMDB {vote_avg:.1f} < {HIDDEN_GEM_MIN_RATING})",
                True,
            )
        if vote_count >= HIDDEN_GEM_MAX_MAINSTREAM_VOTES:
            return (
                False,
                f"Hidden Gem excluded mainstream blockbuster ({vote_count} votes >= {HIDDEN_GEM_MAX_MAINSTREAM_VOTES})",
                True,
            )

    return True, "ok", False


def _normalize_title_key(title: str) -> str:
    """Normalize a movie title (stripping optional trailing '(YYYY)') for strict matching."""
    cleaned = str(title or "").strip()
    cleaned = re.sub(r"\s*\(\d{4}\)\s*$", "", cleaned)
    cleaned = re.sub(r"[^a-zA-Z0-9]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def _format_movie_entry(title: str, year: object = "") -> str:
    """Format a movie entry like 'Title (2022)' when a 4-digit release year is available."""
    clean_title = str(title or "").strip()
    year_str = str(year or "").strip()
    if len(year_str) >= 4 and year_str[:4].isdigit() and int(year_str[:4]) > 0:
        return f"{clean_title} ({year_str[:4]})"
    return clean_title


def _merge_movie_entries(base_list: list[str], extra_list: list[str]) -> list[str]:
    """Merge two movie label lists while deduplicating by normalized title."""
    merged: list[str] = []
    seen: set[str] = set()
    for raw in list(base_list) + list(extra_list):
        entry = str(raw or "").strip()
        key = _normalize_title_key(entry)
        if key and key not in seen:
            seen.add(key)
            merged.append(entry)
    return merged


def apply_tmdb_verification(
    movie_dicts: list[dict],
    mood: str,
    duration: str,
    release_timeline: str = "Any Era",
    custom_note: str = "",
    excluded_titles: set[str] | None = None,
    discovery_vibe: str = "Any Vibe",
) -> tuple[list[dict], int]:
    """Enrich recommendations with TMDB v3 data and enforce hard/soft filters.

    Hard-discards short films (< 60 min), movies outside the selected
    Release Timeline, strict genre mismatches, Discovery Vibe violations, and
    any title matching the user's saved caught_movies / skipped_movies lists.
    """
    tmdb_key = _get_tmdb_api_key()
    vibe_norm = discovery_vibe.strip().lower()
    excluded_norm = {
        _normalize_title_key(t) for t in (excluded_titles or set()) if _normalize_title_key(t)
    }
    verified_passing: list[dict] = []
    verified_soft_fallback: list[dict] = []
    unverified_fallback: list[dict] = []
    verified_count = 0

    for item in movie_dicts:
        enriched = dict(item)
        item_title_key = _normalize_title_key(str(enriched.get("title", "")))
        if item_title_key and item_title_key in excluded_norm:
            print(
                f"[Chitralahari] HARD-DISCARDED (caught/skipped): '{enriched.get('title')}'"
            )
            continue
        raw_year = int(item.get("year") or 0) if str(item.get("year") or "").isdigit() else 0
        tmdb = (
            tmdb_verify_movie(str(item.get("title", "")), raw_year, tmdb_key)
            if tmdb_key
            else None
        )
        if not tmdb:
            # Still enforce hard year, short-film & fallback IMDb vibe checks
            est_mins = _parse_runtime_minutes(str(enriched.get("runtime") or ""))
            if est_mins is not None and 0 < est_mins < MIN_FEATURE_RUNTIME_MINUTES:
                print(
                    f"[Chitralahari] Hard-discarded short film (unverified): "
                    f"'{enriched.get('title')}' ({est_mins}m)"
                )
                continue
            if release_timeline != "Any Era" and not _year_in_timeline(
                enriched.get("year"), release_timeline
            ):
                print(
                    f"[Chitralahari] Hard-discarded out-of-era (unverified): "
                    f"'{enriched.get('title')}' ({enriched.get('year')}) outside {release_timeline}"
                )
                continue
            imdb_val = _parse_imdb_rating(str(enriched.get("rating_summary") or ""))
            if vibe_norm in ("top rated", "top-rated & balanced") and imdb_val is not None:
                if imdb_val < TOP_RATED_MIN_IMDB_FALLBACK:
                    print(
                        f"[Chitralahari] Hard-discarded below Top Rated IMDb bar (unverified): "
                        f"'{enriched.get('title')}' (IMDb {imdb_val:.1f} < {TOP_RATED_MIN_IMDB_FALLBACK})"
                    )
                    continue
            elif vibe_norm == "open to hidden gems" and imdb_val is not None:
                if imdb_val < HIDDEN_GEM_MIN_RATING:
                    print(
                        f"[Chitralahari] Hard-discarded below Hidden Gem IMDb bar (unverified): "
                        f"'{enriched.get('title')}' (IMDb {imdb_val:.1f} < {HIDDEN_GEM_MIN_RATING})"
                    )
                    continue
            unverified_fallback.append(enriched)
            continue

        verified_count += 1
        enriched["tmdb_verified"] = True
        enriched["tmdb_vote_average"] = float(tmdb.get("vote_average") or 0.0)
        enriched["tmdb_vote_count"] = int(tmdb.get("vote_count") or 0)
        enriched["tmdb_popularity"] = float(tmdb.get("popularity") or 0.0)
        if tmdb.get("year"):
            enriched["year"] = tmdb["year"]
        if tmdb.get("runtime"):
            enriched["runtime"] = tmdb["runtime"]
        if tmdb.get("streaming_platform"):
            enriched["streaming_platform"] = tmdb["streaming_platform"]
        if tmdb.get("trailer_url"):
            enriched["trailer_url"] = tmdb["trailer_url"]
        if tmdb.get("genres"):
            enriched["genres"] = tmdb["genres"]
        if tmdb.get("genre_ids"):
            enriched["genre_ids"] = tmdb["genre_ids"]

        # Blend verified TMDB rating & official genres into rating_summary cleanly
        if tmdb.get("vote_average"):
            genre_str = ", ".join((tmdb.get("genres") or [])[:2])
            parts = [f"TMDB {tmdb['vote_average']:.1f}"]
            if genre_str:
                parts.append(genre_str)
            existing_rating = str(enriched.get("rating_summary") or "")
            if existing_rating and "·" in existing_rating:
                parts.append(existing_rating.split("·", 1)[1].strip())
            enriched["rating_summary"] = " · ".join(parts)

        ok, reason, is_hard_reject = _passes_tmdb_filter(
            tmdb,
            mood=mood,
            duration=duration,
            release_timeline=release_timeline,
            custom_note=custom_note,
            discovery_vibe=discovery_vibe,
        )
        if ok:
            verified_passing.append(enriched)
        elif is_hard_reject:
            print(
                f"[Chitralahari] TMDB HARD-DISCARDED '{enriched.get('title')}': {reason}"
            )
            # Never re-add hard rejects (short films, out-of-era years, genre/vibe mismatches)
            continue
        else:
            print(
                f"[Chitralahari] TMDB filtered out '{enriched.get('title')}': {reason}"
            )
            verified_soft_fallback.append(enriched)

    # Order verified picks strictly by Discovery Vibe intent
    if vibe_norm in ("top rated", "top-rated & balanced"):
        # Prefer higher vote counts, popularity, and ratings so obscure picks don't lead
        verified_passing.sort(
            key=lambda m: (
                int(m.get("tmdb_vote_count") or 0),
                float(m.get("tmdb_popularity") or 0.0),
                float(m.get("tmdb_vote_average") or 0.0),
            ),
            reverse=True,
        )
    elif vibe_norm == "open to hidden gems":
        # Prefer lesser-known quality gems (lower vote counts, strong ratings) first
        verified_passing.sort(
            key=lambda m: (
                1 if int(m.get("tmdb_vote_count") or 0) >= 2000 else 0,
                -round(float(m.get("tmdb_vote_average") or 0.0), 1),
                int(m.get("tmdb_vote_count") or 0),
            )
        )

    # Prefer TMDB-passing movies first; top up only with non-hard-rejected pools
    combined = list(verified_passing)
    if len(combined) < MOVIES_PER_BATCH:
        for pool in (unverified_fallback, verified_soft_fallback):
            for candidate in pool:
                if len(combined) >= MOVIES_PER_BATCH:
                    break
                combined.append(candidate)

    print(
        f"[Chitralahari] TMDB verified {verified_count}/{len(movie_dicts)} "
        f"| passed_filter={len(verified_passing)} | displayed={min(len(combined), MOVIES_PER_BATCH)}"
    )
    return combined[:MOVIES_PER_BATCH], verified_count


def _get_firestore_db():
    """Initialize and cache Firebase Firestore once if credentials exist; else return None."""
    global _FIRESTORE_CLIENT
    if _FIRESTORE_CLIENT is not None:
        return _FIRESTORE_CLIENT
    if not HAS_FIREBASE:
        print("[Chitralahari] firebase-admin is not installed; using SQLite fallback.")
        return None
    try:
        if not firebase_admin._apps:
            cred_dict = _load_firebase_credentials_dict()
            if not cred_dict:
                return None
            cred = credentials.Certificate(cred_dict)
            firebase_admin.initialize_app(cred)
            print(
                f"[Chitralahari] Firebase Firestore connected "
                f"(project_id={cred_dict.get('project_id')})"
            )
        _FIRESTORE_CLIENT = firestore.client()
        return _FIRESTORE_CLIENT
    except Exception as exc:
        print(f"[Chitralahari] Firebase init failed: {exc}")
        return None


def get_storage_backend_label() -> str:
    """Return a concise label describing the active persistence backend."""
    return "Cloud sync · Firebase" if _get_firestore_db() is not None else "Local storage · SQLite"


@contextmanager
def _get_conn():
    """Open a SQLite connection, yield it, and guarantee it closes cleanly."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    """Initialize active persistence backend once per process."""
    global _DB_INITIALIZED
    if _DB_INITIALIZED:
        return
    if _get_firestore_db() is not None:
        _DB_INITIALIZED = True
        return
    with _get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_feedback (
                username TEXT NOT NULL,
                movie_title TEXT NOT NULL,
                language TEXT,
                streaming_platform TEXT,
                reaction TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                PRIMARY KEY (username, movie_title),
                FOREIGN KEY (username) REFERENCES users(username)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_wishlist (
                username TEXT NOT NULL,
                movie_title TEXT NOT NULL,
                year INTEGER,
                runtime TEXT,
                language TEXT,
                streaming_platform TEXT,
                rating_summary TEXT,
                hook TEXT,
                why_it_fits TEXT,
                why_this_pick TEXT,
                timestamp TEXT NOT NULL,
                PRIMARY KEY (username, movie_title),
                FOREIGN KEY (username) REFERENCES users(username)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_sessions (
                token_hash TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                display_name TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()
    _DB_INITIALIZED = True


def _hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_persistent_session(username: str, display_name: str) -> str:
    """Create a cryptographically random opaque session token in Firestore/SQLite."""
    token = secrets.token_urlsafe(32)
    token_hash = _hash_session_token(token)
    now = _utc_now()

    db = _get_firestore_db()
    if db is not None:
        try:
            db.collection("user_sessions").document(token_hash).set(
                {
                    "username": username,
                    "display_name": display_name,
                    "created_at": now,
                }
            )
            return token
        except Exception as exc:
            print(f"[Chitralahari] Failed to save Firestore session: {exc}")

    try:
        with _get_conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_sessions (
                    token_hash TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT OR REPLACE INTO user_sessions "
                "(token_hash, username, display_name, created_at) VALUES (?, ?, ?, ?)",
                (token_hash, username, display_name, now),
            )
            conn.commit()
    except Exception as exc:
        print(f"[Chitralahari] Failed to save SQLite session: {exc}")
    return token


def lookup_persistent_session(token: str) -> tuple[str, str] | None:
    """Return (username, display_name) if token is valid, else None."""
    cleaned = (token or "").strip()
    if len(cleaned) < 16:
        return None
    token_hash = _hash_session_token(cleaned)

    db = _get_firestore_db()
    if db is not None:
        try:
            snap = db.collection("user_sessions").document(token_hash).get()
            if snap.exists:
                data = snap.to_dict() or {}
                if data.get("username"):
                    return (
                        str(data["username"]),
                        str(data.get("display_name") or data["username"]),
                    )
            return None
        except Exception as exc:
            print(f"[Chitralahari] Firestore session lookup failed: {exc}")
            return None

    try:
        with _get_conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_sessions (
                    token_hash TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            row = conn.execute(
                "SELECT username, display_name FROM user_sessions WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if row:
                return str(row["username"]), str(row["display_name"] or row["username"])
    except Exception:
        pass
    return None


def delete_persistent_session(token: str) -> None:
    """Revoke a session token from Firestore/SQLite on Sign Out."""
    cleaned = (token or "").strip()
    if not cleaned:
        return
    token_hash = _hash_session_token(cleaned)

    db = _get_firestore_db()
    if db is not None:
        try:
            db.collection("user_sessions").document(token_hash).delete()
        except Exception as exc:
            print(f"[Chitralahari] Firestore session delete failed: {exc}")
        return

    try:
        with _get_conn() as conn:
            conn.execute(
                "DELETE FROM user_sessions WHERE token_hash = ?",
                (token_hash,),
            )
            conn.commit()
    except Exception:
        pass


def render_session_sync_script() -> None:
    """Sync persistent login token with browser localStorage safely (zero loops)."""
    current_user = st.session_state.get("current_user")
    token = str(st.session_state.get("session_token") or "")
    should_clear = bool(st.session_state.pop("_clear_local_session", False))

    if should_clear:
        js_body = """
        try {
            parentWin.localStorage.removeItem("ch_session");
            const url = new URL(parentWin.location.href);
            if (url.searchParams.has("session")) {
                url.searchParams.delete("session");
                parentWin.history.replaceState({}, "", url.toString());
            }
        } catch (e) {}
        """
    elif current_user and token:
        safe_token = json.dumps(token)
        js_body = f"""
        try {{
            const tok = {safe_token};
            parentWin.localStorage.setItem("ch_session", tok);
            parentWin.sessionStorage.removeItem("ch_session_tried_" + tok);
        }} catch (e) {{}}
        """
    else:
        js_body = """
        try {
            const url = new URL(parentWin.location.href);
            if (!url.searchParams.has("session")) {
                const saved = parentWin.localStorage.getItem("ch_session");
                if (saved && saved.length >= 16) {
                    const guardKey = "ch_session_tried_" + saved;
                    if (!parentWin.sessionStorage.getItem(guardKey)) {
                        parentWin.sessionStorage.setItem(guardKey, "1");
                        url.searchParams.set("session", saved);
                        parentWin.location.replace(url.toString());
                    }
                }
            }
        } catch (e) {}
        """

    components.html(
        f"<script>(function(){{const parentWin=window.parent;if(!parentWin)return;{js_body}}})();</script>",
        height=0,
        width=0,
    )


def restore_session_if_available() -> None:
    """Auto sign-in from persistent session token on page reload or restart."""
    if st.session_state.get("current_user"):
        return
    try:
        raw_param = st.query_params.get("session", "")
        token = str(raw_param).strip() if raw_param else ""
    except Exception:
        token = ""
    if not token:
        return

    found = lookup_persistent_session(token)
    if found:
        norm_user, display_name = found
        db_fb, db_wl = load_user_state(norm_user)
        db_caught, db_skipped = fetch_user_taste_lists(norm_user)
        st.session_state["current_user"] = norm_user
        st.session_state["display_name"] = display_name
        st.session_state["session_token"] = token
        st.session_state["feedback"] = db_fb
        st.session_state["caught_movies"] = db_caught
        st.session_state["skipped_movies"] = db_skipped
        st.session_state["taste_lists_synced_user"] = norm_user
        st.session_state["taste_lists_synced_at"] = time.time()
        st.session_state["wishlist"] = db_wl
    else:
        try:
            st.query_params.pop("session", None)
        except Exception:
            pass
        st.session_state["_clear_local_session"] = True


def _hash_password(password: str) -> str:
    """Hash a password with a per-user random salt using PBKDF2-HMAC-SHA256."""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), 120_000
    ).hex()
    return f"{salt}${digest}"


def _verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored salt$digest hash."""
    try:
        salt_hex, expected_hex = stored_hash.split("$", 1)
        computed_hex = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 120_000
        ).hex()
        return hmac.compare_digest(computed_hex, expected_hex)
    except ValueError:
        return False


def _query_user_docs(collection_ref, username: str):
    """Query a Firestore collection by username without deprecation warnings."""
    if FieldFilter is not None:
        return collection_ref.where(filter=FieldFilter("username", "==", username)).stream()
    return collection_ref.where("username", "==", username).stream()


def create_user(username: str, password: str) -> tuple[bool, str, str]:
    """Create a new user account in Firestore (or SQLite fallback)."""
    display = username.strip()
    norm = display.lower()
    if len(norm) < 2 or not re.fullmatch(r"[a-z0-9_.\-]+", norm):
        return (
            False,
            "Username must be at least 2 characters (letters, numbers, `_`, `.`, or `-`).",
            "",
        )
    if len(password) < 4:
        return False, "Password must be at least 4 characters.", ""

    pw_hash = _hash_password(password)
    now = _utc_now()
    db = _get_firestore_db()
    if db is not None:
        doc_ref = db.collection("users").document(norm)
        try:
            doc_ref.create(
                {
                    "username": norm,
                    "display_name": display,
                    "password_hash": pw_hash,
                    "created_at": now,
                    "caught_movies": [],
                    "skipped_movies": [],
                }
            )
            return True, display, norm
        except AlreadyExists:
            return False, f"Username `{display}` is already taken. Try signing in.", ""
        except Exception as exc:
            return False, f"Could not create account in Firestore: {exc}", ""

    try:
        with _get_conn() as conn:
            conn.execute(
                "INSERT INTO users (username, display_name, password_hash, created_at) "
                "VALUES (?, ?, ?, ?)",
                (norm, display, pw_hash, now),
            )
            conn.commit()
    except sqlite3.IntegrityError:
        return False, f"Username `{display}` is already taken. Try signing in.", ""
    return True, display, norm


def authenticate_user(username: str, password: str) -> tuple[bool, str, str]:
    """Verify credentials in Firestore (or SQLite fallback)."""
    norm = username.strip().lower()
    if not norm or not password:
        return False, "Please enter both username and password.", ""

    db = _get_firestore_db()
    if db is not None:
        try:
            snap = db.collection("users").document(norm).get()
            if not snap.exists:
                return False, "Invalid username or password.", ""
            data = snap.to_dict() or {}
            if not _verify_password(password, str(data.get("password_hash", ""))):
                return False, "Invalid username or password.", ""
            return True, str(data.get("display_name") or norm), norm
        except Exception as exc:
            return False, f"Could not verify account in Firestore: {exc}", ""

    with _get_conn() as conn:
        row = conn.execute(
            "SELECT display_name, password_hash FROM users WHERE username = ?",
            (norm,),
        ).fetchone()

    if not row or not _verify_password(password, row["password_hash"]):
        return False, "Invalid username or password.", ""
    return True, row["display_name"], norm


def _normalize_reaction(raw_reaction: str) -> str:
    """Normalize legacy feedback labels ('Not for me', 'Suboptimal') into 'Skip'."""
    rx = str(raw_reaction or "").strip()
    if rx in ("Not for me", "Suboptimal"):
        return "Skip"
    return rx


def fetch_user_taste_lists(username: str) -> tuple[list[str], list[str]]:
    """Fetch saved caught_movies and skipped_movies lists from Firebase (or SQLite fallback)."""
    if not username:
        return [], []
    caught: list[str] = []
    skipped: list[str] = []
    db = _get_firestore_db()
    if db is not None:
        try:
            snap = db.collection("users").document(username).get()
            if snap.exists:
                data = snap.to_dict() or {}
                raw_caught = data.get("caught_movies") or []
                raw_skipped = data.get("skipped_movies") or []
                if isinstance(raw_caught, list):
                    caught.extend(str(x).strip() for x in raw_caught if str(x).strip())
                if isinstance(raw_skipped, list):
                    skipped.extend(str(x).strip() for x in raw_skipped if str(x).strip())
            # Also merge any legacy user_feedback docs so older accounts stay consistent
            fb_caught: list[str] = []
            fb_skipped: list[str] = []
            for fb_snap in _query_user_docs(db.collection("user_feedback"), username):
                d = fb_snap.to_dict() or {}
                title = str(d.get("movie_title") or "").strip()
                rx = _normalize_reaction(str(d.get("reaction") or ""))
                if not title:
                    continue
                label = _format_movie_entry(title, d.get("year") or "")
                if rx == "Caught":
                    fb_caught.append(label)
                elif rx == "Skip":
                    fb_skipped.append(label)
            caught = _merge_movie_entries(caught, fb_caught)
            skipped = _merge_movie_entries(skipped, fb_skipped)
            return caught, skipped
        except Exception as exc:
            print(f"[Chitralahari] Could not fetch taste lists from Firestore: {exc}")
            return [], []

    with _get_conn() as conn:
        rows = conn.execute(
            "SELECT movie_title, reaction FROM user_feedback "
            "WHERE username = ? ORDER BY timestamp ASC",
            (username,),
        ).fetchall()
        for row in rows:
            rx = _normalize_reaction(row["reaction"])
            title = str(row["movie_title"] or "").strip()
            if rx == "Caught":
                caught.append(title)
            elif rx == "Skip":
                skipped.append(title)
    return _merge_movie_entries([], caught), _merge_movie_entries([], skipped)


def _sync_firestore_user_taste_lists(
    db, username: str, title: str, year: object, reaction: str
) -> None:
    """Update caught_movies and skipped_movies arrays on users/{username} in Firestore."""
    user_ref = db.collection("users").document(username)
    snap = user_ref.get()
    data = snap.to_dict() or {} if snap.exists else {}
    caught = [str(x).strip() for x in (data.get("caught_movies") or []) if str(x).strip()]
    skipped = [str(x).strip() for x in (data.get("skipped_movies") or []) if str(x).strip()]
    target_key = _normalize_title_key(title)
    entry = _format_movie_entry(title, year)

    caught = [x for x in caught if _normalize_title_key(x) != target_key]
    skipped = [x for x in skipped if _normalize_title_key(x) != target_key]

    if reaction == "Caught":
        caught.append(entry)
    elif reaction == "Skip":
        skipped.append(entry)

    user_ref.set(
        {"caught_movies": caught, "skipped_movies": skipped},
        merge=True,
    )


def load_user_state(username: str) -> tuple[dict[str, str], dict[str, dict]]:
    """Load saved feedback reactions and wishlist items from Firestore or SQLite."""
    feedback: dict[str, str] = {}
    wishlist: dict[str, dict] = {}
    db = _get_firestore_db()
    if db is not None:
        try:
            fb_items = []
            for snap in _query_user_docs(db.collection("user_feedback"), username):
                d = snap.to_dict() or {}
                if d.get("movie_title") and d.get("reaction"):
                    fb_items.append(d)
            fb_items.sort(key=lambda x: str(x.get("timestamp", "")))
            for d in fb_items:
                feedback[str(d["movie_title"])] = _normalize_reaction(str(d["reaction"]))

            wl_items = []
            for snap in _query_user_docs(db.collection("user_wishlist"), username):
                d = snap.to_dict() or {}
                if d.get("movie_title"):
                    wl_items.append(d)
            wl_items.sort(key=lambda x: str(x.get("timestamp", "")))
            for d in wl_items:
                title = str(d["movie_title"])
                wishlist[title] = {
                    "title": title,
                    "year": d.get("year") or "",
                    "runtime": str(d.get("runtime") or ""),
                    "language": str(d.get("language") or ""),
                    "streaming_platform": str(
                        d.get("streaming_platform") or "Check local OTT availability"
                    ),
                    "rating_summary": str(d.get("rating_summary") or ""),
                    "hook": str(d.get("hook") or ""),
                    "why_it_fits": str(d.get("why_it_fits") or ""),
                    "why_this_pick": str(d.get("why_this_pick") or ""),
                }
        except Exception:
            pass
        return feedback, wishlist

    with _get_conn() as conn:
        fb_rows = conn.execute(
            "SELECT movie_title, reaction FROM user_feedback "
            "WHERE username = ? ORDER BY timestamp ASC",
            (username,),
        ).fetchall()
        for row in fb_rows:
            feedback[row["movie_title"]] = _normalize_reaction(row["reaction"])

        wl_rows = conn.execute(
            "SELECT movie_title, year, runtime, language, streaming_platform, "
            "rating_summary, hook, why_it_fits, why_this_pick "
            "FROM user_wishlist WHERE username = ? ORDER BY timestamp ASC",
            (username,),
        ).fetchall()
        for row in wl_rows:
            wishlist[row["movie_title"]] = {
                "title": row["movie_title"],
                "year": row["year"] or "",
                "runtime": row["runtime"] or "",
                "language": row["language"] or "",
                "streaming_platform": row["streaming_platform"] or "Check local OTT availability",
                "rating_summary": row["rating_summary"] or "",
                "hook": row["hook"] or "",
                "why_it_fits": row["why_it_fits"] or "",
                "why_this_pick": row["why_this_pick"] or "",
            }
    return feedback, wishlist


def save_user_reaction(username: str, movie_data: dict, reaction: str) -> None:
    """Persist a user reaction and sync taste lists + wishlist in Firestore or SQLite."""
    title = str(movie_data.get("title", "")).strip()
    if not username or not title:
        return
    reaction = _normalize_reaction(reaction)
    year_val = int(movie_data.get("year") or 0) if str(movie_data.get("year") or "").isdigit() else 0
    now = _utc_now()
    db = _get_firestore_db()
    if db is not None:
        doc_id = _firestore_doc_id(username, title)
        try:
            db.collection("user_feedback").document(doc_id).set(
                {
                    "username": username,
                    "movie_title": title,
                    "year": year_val,
                    "language": str(movie_data.get("language", "")),
                    "streaming_platform": str(movie_data.get("streaming_platform", "")),
                    "reaction": reaction,
                    "timestamp": now,
                }
            )
            if reaction in ("Caught", "Skip"):
                _sync_firestore_user_taste_lists(db, username, title, year_val, reaction)
            wl_ref = db.collection("user_wishlist").document(doc_id)
            if reaction == "Missed":
                wl_ref.set(
                    {
                        "username": username,
                        "movie_title": title,
                        "year": year_val,
                        "runtime": str(movie_data.get("runtime", "")),
                        "language": str(movie_data.get("language", "")),
                        "streaming_platform": str(movie_data.get("streaming_platform", "")),
                        "rating_summary": str(movie_data.get("rating_summary", "")),
                        "hook": str(movie_data.get("hook", "")),
                        "why_it_fits": str(movie_data.get("why_it_fits", "")),
                        "why_this_pick": str(movie_data.get("why_this_pick", "")),
                        "timestamp": now,
                    }
                )
            else:
                wl_ref.delete()
        except Exception as exc:
            print(f"[Chitralahari] Could not save reaction in Firestore: {exc}")
        return

    with _get_conn() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO user_feedback
                (username, movie_title, language, streaming_platform, reaction, timestamp)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                username,
                title,
                str(movie_data.get("language", "")),
                str(movie_data.get("streaming_platform", "")),
                reaction,
                now,
            ),
        )
        if reaction == "Missed":
            conn.execute(
                """
                INSERT OR REPLACE INTO user_wishlist
                    (username, movie_title, year, runtime, language,
                     streaming_platform, rating_summary, hook, why_it_fits,
                     why_this_pick, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    username,
                    title,
                    int(movie_data.get("year") or 0),
                    str(movie_data.get("runtime", "")),
                    str(movie_data.get("language", "")),
                    str(movie_data.get("streaming_platform", "")),
                    str(movie_data.get("rating_summary", "")),
                    str(movie_data.get("hook", "")),
                    str(movie_data.get("why_it_fits", "")),
                    str(movie_data.get("why_this_pick", "")),
                    now,
                ),
            )
        else:
            conn.execute(
                "DELETE FROM user_wishlist WHERE username = ? AND movie_title = ?",
                (username, title),
            )
        conn.commit()


def delete_user_wishlist_item(username: str, title: str) -> None:
    """Remove a movie from the wishlist (Firestore or SQLite) and clear 'Missed'."""
    if not username or not title:
        return
    db = _get_firestore_db()
    if db is not None:
        doc_id = _firestore_doc_id(username, title)
        try:
            db.collection("user_wishlist").document(doc_id).delete()
            fb_ref = db.collection("user_feedback").document(doc_id)
            snap = fb_ref.get()
            if snap.exists and (snap.to_dict() or {}).get("reaction") == "Missed":
                fb_ref.delete()
        except Exception:
            pass
        return

    with _get_conn() as conn:
        conn.execute(
            "DELETE FROM user_wishlist WHERE username = ? AND movie_title = ?",
            (username, title),
        )
        conn.execute(
            "DELETE FROM user_feedback WHERE username = ? AND movie_title = ? AND reaction = 'Missed'",
            (username, title),
        )
        conn.commit()


def init_session_state() -> None:
    """Initialize all discovery, feedback, wishlist, auth, and rescue state keys."""
    st.session_state.setdefault("step", 1)
    st.session_state.setdefault("active_view", "discover")
    st.session_state.setdefault("selected_language", LANGUAGES[0])
    st.session_state.setdefault("current_user", None)
    st.session_state.setdefault("display_name", "Guest")
    st.session_state.setdefault("session_token", "")
    st.session_state.setdefault("show_auth_panel", False)
    st.session_state.setdefault("feedback", {})
    st.session_state.setdefault("caught_movies", [])
    st.session_state.setdefault("skipped_movies", [])
    st.session_state.setdefault("wishlist", {})
    st.session_state.setdefault("more_count", 0)
    st.session_state.setdefault("shown_titles", [])
    st.session_state.setdefault("locked", False)
    st.session_state.setdefault("locked_movie", None)
    st.session_state.setdefault("locked_titles", [])
    st.session_state.setdefault("custom_note", "")
    st.session_state.setdefault("audio_pref", "")
    st.session_state.setdefault("show_rescue_card", False)
    st.session_state.setdefault("prefs", {})


def set_active_view(view: str) -> None:
    """Switch between the Discover flow and dedicated Watchlist section."""
    st.session_state["active_view"] = view
    if view == "watchlist":
        st.session_state["locked"] = False


def open_auth_panel() -> None:
    """Toggle the Sign In / Create Account panel."""
    st.session_state["show_auth_panel"] = not st.session_state.get(
        "show_auth_panel", False
    )


def continue_as_guest() -> None:
    """Dismiss the auth panel and keep browsing immediately as a Guest."""
    st.session_state["show_auth_panel"] = False


def sign_out_user() -> None:
    """Sign out completely, revoke persistent session token, and clear browser storage."""
    token = str(st.session_state.get("session_token") or "")
    if not token:
        try:
            token = str(st.query_params.get("session", "") or "")
        except Exception:
            token = ""
    if token:
        delete_persistent_session(token)
    try:
        st.query_params.pop("session", None)
    except Exception:
        pass
    st.session_state["_clear_local_session"] = True
    st.session_state["session_token"] = ""
    st.session_state["current_user"] = None
    st.session_state["display_name"] = "Guest"
    st.session_state["feedback"] = {}
    st.session_state["caught_movies"] = []
    st.session_state["skipped_movies"] = []
    st.session_state.pop("taste_lists_synced_user", None)
    st.session_state.pop("taste_lists_synced_at", None)
    st.session_state["wishlist"] = {}
    st.session_state["show_auth_panel"] = False
    st.session_state["active_view"] = "discover"
    st.session_state["locked"] = False
    st.session_state["locked_movie"] = None
    st.session_state["locked_titles"] = []
    st.session_state["more_count"] = 0
    st.session_state["shown_titles"] = []
    st.session_state.pop("last_movies", None)
    st.session_state.pop("last_meta", None)
    st.session_state.pop("last_excluded", None)


def reset_session() -> None:
    """Start a brand-new discovery session from Step 1 (preserving logged-in taste memory)."""
    st.session_state["step"] = 1
    st.session_state["active_view"] = "discover"
    st.session_state["locked"] = False
    st.session_state["locked_movie"] = None
    st.session_state["locked_titles"] = []
    st.session_state["more_count"] = 0
    st.session_state["shown_titles"] = []
    current_user = st.session_state.get("current_user")
    if current_user:
        db_fb, db_wl = load_user_state(current_user)
        db_caught, db_skipped = fetch_user_taste_lists(current_user)
        st.session_state["feedback"] = db_fb
        st.session_state["caught_movies"] = db_caught
        st.session_state["skipped_movies"] = db_skipped
        st.session_state["wishlist"] = db_wl
    else:
        st.session_state["feedback"] = {}
        st.session_state["caught_movies"] = []
        st.session_state["skipped_movies"] = []
        st.session_state["wishlist"] = {}
    st.session_state["custom_note"] = ""
    st.session_state["audio_pref"] = ""
    st.session_state["show_rescue_card"] = False
    st.session_state["prefs"] = {}
    st.session_state.pop("last_movies", None)
    st.session_state.pop("last_meta", None)
    st.session_state.pop("last_excluded", None)


def select_language(lang: str) -> None:
    """Save the chosen language and advance to Step 2 (preferences screen)."""
    previous = st.session_state.get("selected_language")
    st.session_state["selected_language"] = lang
    st.session_state["step"] = 2
    st.session_state["locked"] = False
    if previous != lang:
        st.session_state.pop("last_movies", None)
        st.session_state.pop("last_meta", None)
        st.session_state.pop("last_excluded", None)
        st.session_state["more_count"] = 0
        st.session_state["shown_titles"] = []
        st.session_state["custom_note"] = ""
        st.session_state["audio_pref"] = ""
        st.session_state["show_rescue_card"] = False


def go_to_language_step() -> None:
    """Return to Step 1 (language selection screen)."""
    st.session_state["step"] = 1
    st.session_state["locked"] = False


def start_fresh() -> None:
    """Clear current session's rounds, recs, and comment box & return to Step 1.

    Strictly preserves any logged-in user's SQLite/Firestore history, feedback,
    and wishlist.
    """
    st.session_state["step"] = 1
    st.session_state["active_view"] = "discover"
    st.session_state["locked"] = False
    st.session_state["locked_movie"] = None
    st.session_state["locked_titles"] = []
    st.session_state["more_count"] = 0
    st.session_state["shown_titles"] = []
    st.session_state["custom_note"] = ""
    st.session_state["audio_pref"] = ""
    st.session_state["show_rescue_card"] = False
    st.session_state["prefs"] = {}
    for key in (
        "last_movies",
        "last_meta",
        "last_excluded",
        "last_vibe",
        "last_timeline",
        "last_grounded",
        "last_grounding_reason",
        "last_tmdb_count",
    ):
        st.session_state.pop(key, None)


def set_movie_reaction(movie_data: dict, reaction: str) -> None:
    """Record a reaction in session state (and SQLite/Firestore if signed in) & sync lists."""
    title = str(movie_data.get("title", "")).strip()
    if not title:
        return
    reaction = _normalize_reaction(reaction)
    entry = _format_movie_entry(title, movie_data.get("year") or "")
    title_key = _normalize_title_key(title)

    feedback = st.session_state.setdefault("feedback", {})
    wishlist = st.session_state.setdefault("wishlist", {})
    caught_list = [
        x for x in st.session_state.get("caught_movies", [])
        if _normalize_title_key(x) != title_key
    ]
    skipped_list = [
        x for x in st.session_state.get("skipped_movies", [])
        if _normalize_title_key(x) != title_key
    ]

    feedback[title] = reaction
    if reaction == "Caught":
        caught_list.append(entry)
        wishlist.pop(title, None)
    elif reaction == "Skip":
        skipped_list.append(entry)
        wishlist.pop(title, None)
    elif reaction == "Missed":
        wishlist[title] = dict(movie_data)
    else:
        wishlist.pop(title, None)

    if reaction != "Missed":
        locked_titles = st.session_state.get("locked_titles", [])
        if title in locked_titles:
            locked_titles.remove(title)

    st.session_state["caught_movies"] = caught_list
    st.session_state["skipped_movies"] = skipped_list

    current_user = st.session_state.get("current_user")
    if current_user:
        save_user_reaction(current_user, movie_data, reaction)


def toggle_wishlist_lock(title: str) -> None:
    """Toggle whether a movie inside the Wishlist is individually locked for tonight."""
    locked_titles = list(st.session_state.get("locked_titles", []))
    if title in locked_titles:
        locked_titles.remove(title)
    else:
        locked_titles.append(title)
    st.session_state["locked_titles"] = locked_titles


def remove_from_wishlist(title: str) -> None:
    """Remove a movie from the Wishlist (and SQLite/Firestore if signed in)."""
    wishlist = st.session_state.get("wishlist", {})
    wishlist.pop(title, None)
    locked_titles = st.session_state.get("locked_titles", [])
    if title in locked_titles:
        locked_titles.remove(title)
    feedback = st.session_state.get("feedback", {})
    if feedback.get(title) == "Missed":
        feedback.pop(title, None)

    current_user = st.session_state.get("current_user")
    if current_user:
        delete_user_wishlist_item(current_user, title)


def lock_movie_for_tonight(movie_data: dict) -> None:
    """Auto-save a movie to Watchlist (Firebase/SQLite) and open the clean Enjoy screen."""
    title = str(movie_data.get("title", "")).strip()
    if not title:
        return
    set_movie_reaction(movie_data, "Missed")
    st.session_state["locked_movie"] = dict(movie_data)
    st.session_state["locked"] = True
    st.session_state["active_view"] = "discover"
    st.session_state.pop("last_movies", None)
    st.session_state["locked_titles"] = [title]


def browse_more_after_lock() -> None:
    """Return cleanly from the Enjoy confirmation screen back to Step 2."""
    st.session_state["locked"] = False
    st.session_state["locked_movie"] = None
    st.session_state["active_view"] = "discover"
    st.session_state["step"] = 2


def unlock_watchlist() -> None:
    """Return from the locked confirmation screen back to the active view."""
    st.session_state["locked"] = False
    st.session_state["locked_movie"] = None


def is_uncertain_response(text: str) -> bool:
    """Return True if the user's Round 10 comment indicates uncertainty."""
    cleaned = text.strip().lower()
    if not cleaned:
        return True
    return any(phrase in cleaned for phrase in UNCERTAINTY_PHRASES)


def make_safe_key(text: str) -> str:
    """Convert arbitrary text into a compact alphanumeric Streamlit widget key slug."""
    return re.sub(r"[^a-zA-Z0-9]+", "_", text).strip("_").lower()[:36] or "item"


def parse_watched_movies(raw_text: str) -> list[str]:
    """Split and deduplicate a comma- or newline-separated list of watched movies."""
    if not raw_text.strip():
        return []
    parts = re.split(r"[,\n;]+", raw_text)
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in parts:
        title = item.strip()
        if title and title.lower() not in seen:
            seen.add(title.lower())
            cleaned.append(title)
    return cleaned


def _parse_runtime_minutes(runtime_str: str) -> int | None:
    """Extract total minutes from strings like '2h 08m (128 min)' or '1h 55m'."""
    text = str(runtime_str or "").lower()
    paren_match = re.search(r"(\d{2,3})\s*(?:min|mins|minutes?)", text)
    if paren_match:
        return int(paren_match.group(1))
    hm_match = re.search(r"(\d)\s*h(?:ours?|rs?)?\s*(\d{1,2})\s*m?", text)
    if hm_match:
        return int(hm_match.group(1)) * 60 + int(hm_match.group(2))
    h_only = re.search(r"(\d)\s*h(?:ours?|rs?)?", text)
    if h_only:
        return int(h_only.group(1)) * 60
    return None


def _duration_bounds_minutes(duration: str) -> tuple[int | None, int | None]:
    """Return (min_minutes, max_minutes) for a selected duration option."""
    if duration == "Under 1.5 hours":
        return None, 90
    if duration == "1.5–2 hours":
        return 85, 120
    if duration == "2–2.5 hours":
        return 115, 150
    return None, None


def _extract_grounding_query_count(response: object) -> int:
    """Count web search queries executed by Google Search grounding, if present."""
    try:
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return 0
        gm = getattr(candidates[0], "grounding_metadata", None)
        if not gm:
            return 0
        queries = getattr(gm, "web_search_queries", None) or []
        return len(queries)
    except Exception:
        return 0


def build_prompts(
    language: str,
    mood: str,
    duration: str,
    watching_with: str,
    watched_movies: list[str],
    shown_titles: list[str] | None = None,
    feedback: dict[str, str] | None = None,
    more_count: int = 0,
    custom_note: str = "",
    audio_pref: str = "",
    watch_mode: str = "Only New",
    discovery_vibe: str = "Any Vibe",
    release_timeline: str = "Any Era",
    caught_movies: list[str] | None = None,
    skipped_movies: list[str] | None = None,
) -> tuple[str, str]:
    """Build fact-verified, genre-gated, round-aware prompts for Gemini."""
    system_instruction = (
        "You are Chitralahari, a rigorous, accuracy-first film curator with deep "
        "knowledge of world and Indian cinema, critic consensus (Times of India, "
        "The Hindu, Rotten Tomatoes, Letterboxd pacing notes), and current Indian "
        "OTT streaming availability.\n"
        "STRICT FACT-VERIFICATION RULES:\n"
        "- NEVER guess or fabricate a movie's official runtime (in minutes), true "
        "primary genre, release year, critic reception, or Indian OTT platform. "
        "When Google Search is available, verify each fact live BEFORE including the film.\n"
        "- If you are not highly confident about a film's true runtime and true genre, "
        "DO NOT include it — pick a different well-verified movie instead. For OTT, "
        "write 'Check local OTT availability' rather than guessing Netflix/Prime.\n"
        "- FEATURE FILMS ONLY: Strictly exclude short films (< 60 minutes), "
        "documentaries, TV episodes, and web series. Every movie must be a "
        "full-length feature film.\n"
        "- STRICT GENRE FIDELITY: Recommend ONLY movies where the user's selected "
        "Mood/Genre is the PRIMARY genre and dominant tone of the film. Do NOT include "
        "films that merely have minor elements or side-characters of that genre (e.g., "
        "do not suggest emotional road-trip dramas with minor comic relief for Light "
        "Comedy, or family comedies for Gripping Thriller). Never misclassify a film's "
        "true genre or runtime, and never impose a family-friendly or anti-thriller "
        "override when the user asks for Thrillers, Horror, Sci-Fi, Action, or Drama.\n"
        "- Never rely only on raw IMDb numeric scores (niche cult films often carry "
        "inflated fan votes). Require balanced critic + audience consensus.\n"
        "- HARD DIVERSITY RULE: Never include more than 1 movie by the same "
        "director OR the same lead actor within a single batch of 5.\n"
        f"- Keep every hook strictly spoiler-free (1 sentence) and return exactly "
        f"{MOVIES_PER_BATCH} distinct movies."
    )

    feedback = feedback or {}
    is_rewatch_mode = watch_mode == "Open to Rewatch"

    # Merge explicit Firebase caught/skipped lists with in-session feedback map
    fb_caught = [t for t, rx in feedback.items() if _normalize_reaction(rx) == "Caught"]
    fb_skipped = [t for t, rx in feedback.items() if _normalize_reaction(rx) == "Skip"]
    all_caught = _merge_movie_entries(list(caught_movies or []), fb_caught)
    all_skipped = _merge_movie_entries(list(skipped_movies or []), fb_skipped)
    combined_caught_skipped = _merge_movie_entries(all_caught, all_skipped)

    # Build strict exclusion list combining caught, skipped, watched, shown, and wishlist
    exclusions: list[str] = []
    seen_ex: set[str] = set()

    def _add_exclusion(title: str) -> None:
        norm = _normalize_title_key(title)
        if norm and norm not in seen_ex:
            seen_ex.add(norm)
            exclusions.append(title.strip())

    for item in combined_caught_skipped + list(watched_movies) + list(shown_titles or []):
        _add_exclusion(item)
    if not is_rewatch_mode:
        for title in feedback.keys():
            _add_exclusion(title)

    if combined_caught_skipped:
        cs_list_str = ", ".join(combined_caught_skipped)
        strict_feedback_rule = (
            "NEVER recommend any movie from this list (the user has already watched "
            f"or skipped them): [{cs_list_str}]. Use the caught movies as a subtle "
            "reference for the user's taste when picking fresh suggestions."
        )
    else:
        strict_feedback_rule = ""

    if exclusions:
        ex_block = "\n".join(f"- {movie}" for movie in exclusions)
        exclusion_rule = (
            f"{strict_feedback_rule}\n\n" if strict_feedback_rule else ""
        ) + (
            "STRICT EXCLUSION — Never recommend ANY of these excluded titles "
            "(including alternate spellings, remakes, or translations):\n"
            f"{ex_block}"
        )
    else:
        exclusion_rule = "No excluded movies were specified."

    if is_rewatch_mode:
        watch_mode_guidance = (
            "Open to Rewatch — Still strictly exclude every movie in the user's "
            "caught_movies and skipped_movies feedback lists above."
            if combined_caught_skipped
            else "Open to Rewatch — Recommend the absolute best films for this mood and vibe."
        )
    else:
        watch_mode_guidance = (
            "Only New — Every single recommendation MUST be brand new to the user. "
            "Strictly exclude all Caught, Skipped, and previously watched movies."
        )

    feedback_lines: list[str] = []
    if all_caught:
        feedback_lines.append(
            f"- Caught (EXCLUDED — already watched; use subtly as taste reference): "
            f"{', '.join(all_caught)}"
        )
    if all_skipped:
        feedback_lines.append(
            f"- Skipped (HARD EXCLUDE — user is not interested; steer away from "
            f"similar weak tone/pacing): {', '.join(all_skipped)}"
        )
    wishlist_titles = [t for t, rx in feedback.items() if _normalize_reaction(rx) == "Missed"]
    if wishlist_titles:
        feedback_lines.append(
            f"- Locked / Watchlist (POSITIVE SIGNAL — pick films with similar craft "
            f"and resonance): {', '.join(wishlist_titles)}"
        )

    if feedback_lines:
        feedback_section = (
            "ADAPTIVE FEEDBACK CALIBRATION:\n" + "\n".join(feedback_lines)
        )
    else:
        feedback_section = (
            "ADAPTIVE FEEDBACK: None yet (Round 0 — initial discovery)."
        )

    # Unique round-by-round fetching strategy based on more_count progression
    if more_count == 0:
        round_guidance = (
            "ROUND 0 (Crowd-Pleasers & Standouts): Pick top-rated, universally "
            "loved crowd-pleasers for this language and mood — films that thrill "
            "both cinephiles and newcomers alike."
        )
    elif more_count in (1, 2):
        round_guidance = (
            f"ROUND {more_count} (Informed Shift): Shift deeper based on the user's "
            "Caught / Skip / Lock reactions. Blend acclaimed "
            "hits with smart, tightly written mid-tier discoveries."
        )
    elif more_count in (3, 4, 5):
        round_guidance = (
            f"ROUND {more_count} (Sub-Genre Diversity Rule): NEVER return 5 movies "
            "with the exact same plot formula. Explicitly mix at least 3 distinct "
            "styles (for example: dark/deadpan, situational chaos, slice-of-life, "
            "witty satire, or retro charm)."
        )
    elif more_count in (6, 7, 8, 9):
        round_guidance = (
            f"ROUND {more_count} (Deep-Cut Cinephile Mode): Prioritize critically "
            "praised regional gems, forgotten classics, festival standouts, and "
            "high-audience-rating films with under ~15k mainstream buzz / votes."
        )
    else:
        round_guidance = (
            f"ROUND {more_count} (Precision Curation Mode): Stay razor-sharp, "
            "prioritizing exact tonal match, verified review strength, and fresh "
            "left-field gems tuned to the user's reactions and latest note."
        )

    custom_section = ""
    if custom_note.strip():
        custom_section += (
            f"\nUSER'S EXACT REQUEST (HIGHEST PRIORITY): \"{custom_note.strip()}\"\n"
            "Tailor all 5 movies tightly to this exact description.\n"
        )
    if audio_pref.strip():
        custom_section += (
            f"\nAUDIO / SUBTITLE PREFERENCE: {audio_pref.strip()}.\n"
            "Prioritize films easily watchable with this preference (e.g. popular "
            "dubbed releases on Indian OTT if dubbed, or acclaimed originals if subtitled).\n"
        )

    min_mins, max_mins = _duration_bounds_minutes(duration)
    if duration == "Any":
        duration_guidance = "Any runtime is acceptable, but ALWAYS report the verified exact runtime."
    elif min_mins is None and max_mins is not None:
        duration_guidance = (
            f"HARD LIMIT: Prioritize films {max_mins} minutes or less ({duration}). "
            f"If fewer than {MOVIES_PER_BATCH} genuinely fit, fill remaining slots with "
            "the shortest brisk matches (reporting their TRUE runtime — never shave minutes)."
        )
    else:
        duration_guidance = (
            f"Target runtime strictly within {duration} (approx. {min_mins}–{max_mins} minutes). "
            f"Never shave minutes off a longer film or invent a shorter runtime; if fewer than "
            f"{MOVIES_PER_BATCH} verified films fit strictly, pick the closest brisk matches "
            f"(max ~{max_mins + 15} min) and report their TRUE official runtime."
        )

    lower_note = custom_note.lower()
    user_wants_slowburn = any(
        k in lower_note for k in ("slow-burn", "slow burn", "art-house", "arthouse", "experimental")
    )
    mood_lower = mood.lower()
    is_light_comedy_mood = mood_lower in ("light comedy", "feel-good rom-com")

    pacing_gate_lines = [
        "- PRIMARY GENRE RULE: Recommend ONLY movies where the user's selected "
        "Mood/Genre is the PRIMARY genre and dominant tone of the film. Do NOT include "
        "films that merely have minor elements or side-characters of that genre (e.g., "
        "do not suggest emotional road-trip dramas with minor comic relief for Light "
        "Comedy, or family comedies for Gripping Thriller).",
        "- FEATURE FILMS ONLY: Strictly exclude short films (runtime < 60 minutes), "
        "student shorts, TV episodes, and web series.",
        "- BALANCED CRITIC + AUDIENCE GATE: Do NOT pick movies based on raw IMDb "
        "scores alone (cult/fan-brigaded films get inflated scores). Verify balanced "
        "critic + audience consensus from sources like Times of India, The Hindu, "
        "Rotten Tomatoes, and Letterboxd pacing notes.",
    ]
    if is_light_comedy_mood and not user_wants_slowburn:
        pacing_gate_lines.append(
            "- LIGHT COMEDY / ROM-COM GATE: Since the user specifically chose a "
            "light/comedy/rom-com mood, reject slow-burn experimental films, heavy "
            "thrillers, neo-noir mysteries, and grim crime dramas. Every pick must "
            "genuinely feel breezy, well-paced, and true to the selected mood."
        )
    elif mood_lower == "gripping thriller":
        pacing_gate_lines.append(
            "- THRILLER GENRE LOCK: The user explicitly asked for Gripping Thrillers. "
            "Recommend ONLY genuine suspense, thriller, mystery, or crime-thriller "
            "feature films with tense, engaging pacing. Do NOT steer clear of dark "
            "themes, suspense, or thriller intensity, and NEVER substitute comedies."
        )
    elif "horror" in mood_lower:
        pacing_gate_lines.append(
            "- HORROR GENRE LOCK (TMDB Genre ID 27): The user explicitly asked for "
            "Spine-Chilling Horror. Recommend ONLY genuine horror, supernatural horror, "
            "folk horror, psychological horror, or eerie slasher/paranormal feature films. "
            "Embrace genuinely scary, unsettling, atmospheric tone — do NOT soften picks "
            "with comedy or family-friendly overrides (avoid horror-comedies unless asked)."
        )
    elif mood_lower == "mind-bending sci-fi":
        pacing_gate_lines.append(
            "- SCI-FI GENRE LOCK: Recommend ONLY genuine science-fiction / high-concept "
            "speculative feature films. Do NOT substitute unrelated genres."
        )
    elif mood_lower == "action":
        pacing_gate_lines.append(
            "- ACTION GENRE LOCK: Recommend ONLY genuine action feature films with "
            "strong energy and crowd-pleasing set pieces."
        )
    elif mood_lower == "heartwarming drama":
        pacing_gate_lines.append(
            "- DRAMA GENRE LOCK: Recommend ONLY emotionally resonant, acclaimed "
            "drama feature films that fit the selected company and pacing."
        )
    pacing_gate_block = "\n".join(pacing_gate_lines)
    if release_timeline != "Any Era":
        timeline_guidance = (
            f"STRICT RELEASE ERA — ALL {MOVIES_PER_BATCH} movies MUST have been "
            f"released strictly within: {release_timeline}. Do NOT include any film "
            "outside this exact period."
        )
    else:
        timeline_guidance = "Any release era is acceptable."

    if discovery_vibe in ("Top Rated", "Top-Rated & Balanced"):
        vibe_guidance = (
            "Top Rated — STRICTLY recommend ONLY widely acclaimed super hits, cult "
            "classics, or mainstream blockbusters matching the chosen genre, language, "
            "and era. Every pick MUST hold strong acclaim (TMDB >= 7.2 or IMDb >= 7.5) "
            "with broad audience recognition and high vote counts. DO NOT include "
            "obscure, low-budget, or under-the-radar hidden gems — zero mixing with "
            "the Open to Hidden Gems category."
        )
    elif discovery_vibe == "Open to Hidden Gems":
        vibe_guidance = (
            "Open to Hidden Gems — STRICTLY prioritize underrated, lesser-known "
            "quality films and under-the-radar regional/indie discoveries (rating >= 6.5 "
            "with lower mainstream vote counts). DO NOT include obvious mainstream "
            "blockbusters, mega-hits, or heavily repeated crowd-pleasers — zero mixing "
            "with the Top Rated category."
        )
    else:
        vibe_guidance = (
            "Any Vibe — Apply NO extra vibe restriction. Pick the best 5 diverse "
            "matches across top-rated hits, classics, and hidden-gem films based purely "
            "on the selected language, mood, duration, watching company, watch mode, "
            "release timeline, and feedback history."
        )

    language_guidance = (
        "Pick from any language (a diverse mix is welcome)."
        if language == "Any"
        else f"All {MOVIES_PER_BATCH} movies must have {language} as their primary language."
    )

    user_prompt = (
        f"Recommend exactly {MOVIES_PER_BATCH} distinct movies for the following vibe:\n"
        f"- Language: {language} ({language_guidance})\n"
        f"- Mood / Genre: {mood}\n"
        f"- Duration: {duration} ({duration_guidance})\n"
        f"- Watching With: {watching_with} (ensure tone and content suit this company)\n"
        f"- Watch Mode: {watch_mode_guidance}\n"
        f"- Discovery Vibe: {discovery_vibe} ({vibe_guidance})\n"
        f"- Release Timeline: {release_timeline} ({timeline_guidance})\n"
        f"- Fetching Strategy: {round_guidance}\n"
        "- Anti-Pattern & Diversity Rule: Maximum 1 film per director AND maximum "
        "1 film per lead actor in this batch of 5. Verify strong balanced IMDb, "
        "Rotten Tomatoes, Times of India, The Hindu, or Letterboxd sentiment before selecting.\n"
        f"{pacing_gate_block}\n"
        f"{custom_section}\n"
        f"{feedback_section}\n\n"
        f"{exclusion_rule}\n\n"
        f"For each of the {MOVIES_PER_BATCH} movies, provide:\n"
        "1. title (official name, without the year)\n"
        "2. year (4-digit release year)\n"
        "3. runtime (formatted like '2h 04m (124 min)')\n"
        "4. language (primary language)\n"
        "5. rating_summary (concise verified rating + sentiment, e.g. 'IMDb 8.1 · Loved for sharp writing')\n"
        "6. streaming_platform (most likely Indian OTT platform such as 'Netflix', "
        "'Amazon Prime Video', 'Aha', 'Disney+ Hotstar', 'ZEE5', 'Sun NXT', or "
        "'Check local OTT availability')\n"
        "7. hook (one-line, completely spoiler-free hook)\n"
        "8. why_it_fits (1–2 sentences on why it matches the mood, duration, and company)\n"
        "9. why_this_pick (one crisp line explaining why it passed the IMDb/audience-review "
        "filter and fits this specific round's reactions)"
    )
    return system_instruction, user_prompt


def _is_search_tool_fallback_error(exc: errors.APIError) -> bool:
    """Return True if google_search grounding was rejected or quota-limited."""
    code = getattr(exc, "code", None)
    message = str(getattr(exc, "message", exc) or "").lower()
    if code in (400, 403, 404, 429):
        return True
    return any(
        token in message
        for token in ("google_search", "search", "grounding", "tool", "mime")
    )


def _generate_with_grounding_and_retry(
    client: genai.Client,
    model_name: str,
    user_prompt: str,
    system_instruction: str,
    temperature: float,
) -> tuple[object, bool, str]:
    """Try Google Search grounding first; fall back cleanly and report exact reason."""
    grounded_config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        tools=[types.Tool(google_search=types.GoogleSearch())],
        response_mime_type="application/json",
        response_schema=RecommendationResponse,
        temperature=temperature,
    )
    standard_config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        response_mime_type="application/json",
        response_schema=RecommendationResponse,
        temperature=temperature,
    )

    try:
        resp = client.models.generate_content(
            model=model_name,
            contents=user_prompt,
            config=grounded_config,
        )
        return resp, True, "google_search_active"
    except errors.APIError as exc:
        if _is_search_tool_fallback_error(exc):
            code = getattr(exc, "code", None)
            reason = f"search_fallback_http_{code}" if code else "search_tool_rejected"
            resp = client.models.generate_content(
                model=model_name,
                contents=user_prompt,
                config=standard_config,
            )
            return resp, False, reason
        raise


def fetch_recommendations(
    api_key: str,
    language: str,
    mood: str,
    duration: str,
    watching_with: str,
    watched_movies: list[str],
    shown_titles: list[str] | None = None,
    feedback: dict[str, str] | None = None,
    more_count: int = 0,
    custom_note: str = "",
    audio_pref: str = "",
    watch_mode: str = "Only New",
    discovery_vibe: str = "Any Vibe",
    release_timeline: str = "Any Era",
    caught_movies: list[str] | None = None,
    skipped_movies: list[str] | None = None,
    metadata: dict | None = None,
) -> list[MovieRecommendation]:
    """Call Gemini with optional Google Search grounding, retry, and Flash fallback."""
    client = genai.Client(api_key=api_key)
    system_instruction, user_prompt = build_prompts(
        language=language,
        mood=mood,
        duration=duration,
        watching_with=watching_with,
        watched_movies=watched_movies,
        shown_titles=shown_titles,
        feedback=feedback,
        more_count=more_count,
        custom_note=custom_note,
        audio_pref=audio_pref,
        watch_mode=watch_mode,
        discovery_vibe=discovery_vibe,
        release_timeline=release_timeline,
        caught_movies=caught_movies,
        skipped_movies=skipped_movies,
    )

    # Keep temperature conservative to prevent hallucinated runtimes/genres/OTT
    temperature = min(0.68, 0.45 + more_count * 0.025)
    used_model = MODEL_NAME
    used_grounding = False
    grounding_reason = "not_run"

    try:
        response, used_grounding, grounding_reason = _generate_with_grounding_and_retry(
            client=client,
            model_name=MODEL_NAME,
            user_prompt=user_prompt,
            system_instruction=system_instruction,
            temperature=temperature,
        )
    except errors.APIError as exc:
        if getattr(exc, "code", None) not in RETRYABLE_STATUS_CODES:
            raise
        time.sleep(RETRY_DELAY_SECONDS)
        try:
            response, used_grounding, grounding_reason = _generate_with_grounding_and_retry(
                client=client,
                model_name=MODEL_NAME,
                user_prompt=user_prompt,
                system_instruction=system_instruction,
                temperature=temperature,
            )
        except errors.APIError as retry_exc:
            if (
                getattr(retry_exc, "code", None) not in RETRYABLE_STATUS_CODES
                or FALLBACK_MODEL_NAME == MODEL_NAME
            ):
                raise
            used_model = FALLBACK_MODEL_NAME
            response, used_grounding, grounding_reason = _generate_with_grounding_and_retry(
                client=client,
                model_name=FALLBACK_MODEL_NAME,
                user_prompt=user_prompt,
                system_instruction=system_instruction,
                temperature=temperature,
            )

    query_count = _extract_grounding_query_count(response) if used_grounding else 0
    status_label = "LIVE_VERIFIED" if used_grounding else "FALLBACK_MODE"
    print(
        f"[Chitralahari] model={used_model} | status={status_label} | "
        f"reason={grounding_reason} | search_queries={query_count} | temp={temperature:.2f}"
    )

    if metadata is not None:
        metadata["grounded"] = used_grounding
        metadata["model"] = used_model
        metadata["reason"] = grounding_reason
        metadata["search_queries"] = query_count

    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, RecommendationResponse) and parsed.movies:
        movies = parsed.movies
    else:
        raw_text = (getattr(response, "text", None) or "").strip()
        if not raw_text:
            raise ValueError("The model returned an empty response. Please try again.")
        data = json.loads(raw_text)
        validated = RecommendationResponse.model_validate(data)
        movies = validated.movies

    if not movies:
        raise ValueError(
            "No verified movies matched these exact filters. Please widen the duration or try again."
        )

    # Log any runtime outside the selected duration window for easy debugging
    _, max_mins = _duration_bounds_minutes(duration)
    if max_mins is not None:
        for m in movies[:MOVIES_PER_BATCH]:
            parsed_mins = _parse_runtime_minutes(m.runtime)
            if parsed_mins is not None and parsed_mins > max_mins + 5:
                print(
                    f"[Chitralahari] WARNING runtime_mismatch: '{m.title}' "
                    f"reported '{m.runtime}' ({parsed_mins}m > cap {max_mins}m)"
                )

    return movies[:MOVIES_PER_BATCH]


def list_available_models(api_key: str) -> list[str]:
    """Return sorted generateContent-capable model names available to this API key."""
    if not api_key:
        return []
    try:
        client = genai.Client(api_key=api_key)
        names = [
            m.name.removeprefix("models/")
            for m in client.models.list()
            if "generateContent"
            in (
                getattr(m, "supported_actions", None)
                or getattr(m, "supported_generation_methods", None)
                or []
            )
        ]
        return sorted(set(names))
    except Exception:
        return []


def format_api_error(exc: Exception, api_key: str = "") -> str:
    """Convert SDK and runtime exceptions into clear, beginner-friendly messages."""
    if isinstance(exc, errors.APIError):
        code = getattr(exc, "code", None)
        message = str(getattr(exc, "message", exc) or "").strip()
        lower_msg = message.lower()

        if code in (401, 403) or "api key" in lower_msg or "api_key_invalid" in lower_msg:
            return (
                "Your `GEMINI_API_KEY` in `.env` appears invalid or lacks permission. "
                "Please double-check your key and try again."
            )
        if code == 429 or "quota" in lower_msg or "rate" in lower_msg:
            return (
                "Rate limit or quota exceeded for this Gemini API key. "
                "Please wait a moment and try again."
            )
        if code == 404:
            available = list_available_models(api_key)
            if available:
                preview = ", ".join(f"`{name}`" for name in available)
                return (
                    f"The model `{MODEL_NAME}` is not available for this API key/region.\n\n"
                    f"**Available models:** {preview}"
                )
            return (
                f"The model `{MODEL_NAME}` could not be found for this account/region. "
                "Please double-check `MODEL_NAME` in `app.py`."
            )
        if code in (500, 502, 503, 504):
            return (
                "Gemini is temporarily busy or unavailable right now. "
                "Please try again in a few seconds."
            )
        return f"Gemini API error ({code or 'unknown'}): {message or 'Request failed.'}"

    if isinstance(exc, (ConnectionError, TimeoutError)):
        return (
            "Could not reach the Gemini API. Please check your internet connection "
            "and try again."
        )

    if isinstance(exc, json.JSONDecodeError):
        return (
            "Received an unexpected response format from Gemini. "
            "Please click **Recommend Movies** to try again."
        )

    if isinstance(exc, ValueError):
        return str(exc)

    return f"Something went wrong while fetching recommendations: {exc}"


def render_movie_card(
    index: int,
    movie: dict,
    is_rewatch: bool = False,
    vibe_badge: str = "",
) -> str:
    """Return escaped HTML for a single dark-cinema movie recommendation card."""
    raw_title = str(movie.get("title", ""))
    raw_year = str(movie.get("year", ""))
    raw_lang = str(movie.get("language", ""))
    title = html.escape(raw_title)
    year = html.escape(raw_year)
    runtime = html.escape(str(movie.get("runtime", "")))
    lang = html.escape(raw_lang)
    rating = html.escape(str(movie.get("rating_summary") or ""))
    platform = html.escape(
        str(movie.get("streaming_platform") or "Check local OTT availability")
    )
    hook = html.escape(str(movie.get("hook", "")))
    why = html.escape(str(movie.get("why_it_fits", "")))
    curator_note = html.escape(str(movie.get("why_this_pick") or ""))

    # Prefer direct verified YouTube trailer URL from TMDB when available
    direct_trailer = str(movie.get("trailer_url") or "").strip()
    if direct_trailer.startswith(("https://www.youtube.com/", "https://youtu.be/")):
        trailer_url = html.escape(direct_trailer, quote=True)
    else:
        trailer_query = f"{raw_title} {raw_year} {raw_lang} official trailer".strip()
        trailer_url = html.escape(
            f"https://www.youtube.com/results?search_query={quote_plus(trailer_query)}",
            quote=True,
        )

    rewatch_badge = (
        '<span class="badge badge-rewatch">↺ Rewatch</span>' if is_rewatch else ""
    )
    mode_badge = ""
    if vibe_badge == "Top Rated":
        mode_badge = '<span class="badge badge-top-rated">★ Top Rated</span>'
    elif vibe_badge == "Hidden Gem":
        mode_badge = '<span class="badge badge-hidden-gem">◇ Hidden Gem</span>'
    rating_html = (
        f'<div class="movie-rating-line">★ {rating}</div>' if rating else ""
    )
    curator_html = (
        f'<p class="movie-curator-note"><strong>Curator’s note:</strong> {curator_note}</p>'
        if curator_note
        else ""
    )

    return (
        '<div class="movie-card">'
        '<div class="movie-card-top">'
        '<div>'
        f'<div class="movie-index">✦ Feature 0{index}</div>'
        f'<h3 class="movie-title">{title} ({year})</h3>'
        '</div>'
        '<div class="movie-badges">'
        f'{rewatch_badge}'
        f'{mode_badge}'
        f'<span class="badge badge-lang">{lang}</span>'
        f'<span class="badge badge-runtime">{runtime}</span>'
        f'<span class="badge badge-ott">▶ {platform}</span>'
        f'<a class="badge badge-trailer" href="{trailer_url}" target="_blank" rel="noopener noreferrer">▶ Trailer</a>'
        '</div>'
        '</div>'
        f'{rating_html}'
        f'<p class="movie-hook">“{hook}”</p>'
        f'<p class="movie-why"><strong>Why it fits:</strong> {why}</p>'
        f'{curator_html}'
        '</div>'
    )


def render_profile_bar_and_auth() -> None:
    """Render top navigation (Discover / Watchlist), profile bar, and Auth panel."""
    current_user = st.session_state.get("current_user")
    display_name = html.escape(str(st.session_state.get("display_name") or "Guest"))
    saved_count = len(st.session_state.get("feedback", {}))
    wl_count = len(st.session_state.get("wishlist", {}))
    active_view = st.session_state.get("active_view", "discover")

    nav_d, nav_w, _, chip_col, btn_col = st.columns(
        [1.55, 1.9, 2.25, 2.55, 1.75], vertical_alignment="center"
    )
    with nav_d:
        with st.container(key="top_nav_discover"):
            st.button(
                "✦ Discover",
                key="nav_discover_btn",
                type="primary" if active_view == "discover" else "secondary",
                on_click=set_active_view,
                args=("discover",),
                use_container_width=True,
            )
    with nav_w:
        wl_label = f"Watchlist ({wl_count})" if wl_count else "Watchlist"
        with st.container(key="top_nav_watchlist"):
            st.button(
                wl_label,
                key="nav_watchlist_btn",
                type="primary" if active_view == "watchlist" else "secondary",
                on_click=set_active_view,
                args=("watchlist",),
                use_container_width=True,
            )
    with chip_col:
        if current_user:
            saved_label = "1 saved" if saved_count == 1 else f"{saved_count} saved"
            st.markdown(
                '<div class="profile-chip-wrap">'
                f'<span class="profile-chip signed-in">✦ {display_name} '
                f'<span class="saved-count">· {saved_label}</span></span>'
                '</div>',
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                '<div class="profile-chip-wrap">'
                '<span class="profile-chip">Guest Mode</span>'
                '</div>',
                unsafe_allow_html=True,
            )
    with btn_col:
        with st.container(key="profile_action_btn"):
            if current_user:
                st.button(
                    "Sign Out",
                    key="logout_btn",
                    on_click=sign_out_user,
                    use_container_width=True,
                )
            else:
                btn_text = (
                    "Close" if st.session_state.get("show_auth_panel") else "Sign In"
                )
                st.button(
                    btn_text,
                    key="open_auth_btn",
                    on_click=open_auth_panel,
                    use_container_width=True,
                )

    if not current_user and st.session_state.get("show_auth_panel"):
        st.session_state.setdefault("auth_mode", "signin")
        auth_mode = st.session_state["auth_mode"]

        _, auth_col, _ = st.columns([1.3, 3.4, 1.3])
        with auth_col:
            with st.container(key="glass_auth_card"):
                backend_label = html.escape(get_storage_backend_label())
                st.markdown(
                    '<div class="auth-banner">'
                    '<h3 class="auth-title">✦ Save Your Cinema Taste</h3>'
                    '<p class="auth-sub">'
                    'Keep your Caught, Skipped, and Locked Watchlist synced across sessions.'
                    f'<br/><span style="opacity:0.72;font-size:0.74rem;">{backend_label}</span>'
                    '</p>'
                    '</div>',
                    unsafe_allow_html=True,
                )

                # Liquid-glass pill toggle: Sign In / Create Account
                with st.container(key="auth_mode_toggle"):
                    t_left, t_right = st.columns(2, gap="small")
                    with t_left:
                        if st.button(
                            "Sign In",
                            key="auth_toggle_signin",
                            type="primary" if auth_mode == "signin" else "secondary",
                            use_container_width=True,
                        ):
                            st.session_state["auth_mode"] = "signin"
                            st.rerun()
                    with t_right:
                        if st.button(
                            "Create Account",
                            key="auth_toggle_signup",
                            type="primary" if auth_mode == "signup" else "secondary",
                            use_container_width=True,
                        ):
                            st.session_state["auth_mode"] = "signup"
                            st.rerun()

                if auth_mode == "signin":
                    with st.form("signin_form"):
                        si_user = st.text_input(
                            "Username", key="si_username", placeholder="your_name"
                        )
                        si_pass = st.text_input(
                            "Password", type="password", key="si_password"
                        )
                        si_submit = st.form_submit_button(
                            "✦ Sign In", use_container_width=True
                        )
                    if si_submit:
                        ok, result, norm_user = authenticate_user(si_user, si_pass)
                        if ok:
                            db_fb, db_wl = load_user_state(norm_user)
                            db_caught, db_skipped = fetch_user_taste_lists(norm_user)
                            new_token = create_persistent_session(norm_user, result)
                            st.session_state["current_user"] = norm_user
                            st.session_state["display_name"] = result
                            st.session_state["session_token"] = new_token
                            st.session_state["feedback"] = db_fb
                            st.session_state["caught_movies"] = db_caught
                            st.session_state["skipped_movies"] = db_skipped
                            st.session_state["taste_lists_synced_user"] = norm_user
                            st.session_state["taste_lists_synced_at"] = time.time()
                            st.session_state["wishlist"] = db_wl
                            st.session_state["show_auth_panel"] = False
                            try:
                                st.query_params["session"] = new_token
                            except Exception:
                                pass
                            synced_n = len(db_fb)
                            synced_txt = (
                                f"{synced_n} taste notes synced"
                                if synced_n
                                else "ready to learn your taste"
                            )
                            st.session_state["auth_welcome"] = (
                                f"Welcome back, {result} · {synced_txt}"
                            )
                            st.rerun()
                        else:
                            st.error(result)
                else:
                    with st.form("signup_form"):
                        su_user = st.text_input(
                            "Choose a username",
                            key="su_username",
                            placeholder="letters, numbers, _ . -",
                        )
                        su_pass = st.text_input(
                            "Choose a password",
                            type="password",
                            key="su_password",
                            placeholder="at least 4 characters",
                        )
                        su_submit = st.form_submit_button(
                            "✦ Create Account", use_container_width=True
                        )
                    if su_submit:
                        ok, result, norm_user = create_user(su_user, su_pass)
                        if ok:
                            new_token = create_persistent_session(norm_user, result)
                            st.session_state["current_user"] = norm_user
                            st.session_state["display_name"] = result
                            st.session_state["session_token"] = new_token
                            try:
                                st.query_params["session"] = new_token
                            except Exception:
                                pass
                            # Preserve release year when syncing guest Caught/Skip lists
                            guest_year_map: dict[str, str] = {}
                            for raw_entry in list(
                                st.session_state.get("caught_movies", [])
                            ) + list(st.session_state.get("skipped_movies", [])):
                                ym = re.search(r"\((\d{4})\)\s*$", str(raw_entry))
                                if ym:
                                    guest_year_map[_normalize_title_key(raw_entry)] = ym.group(1)
                            for title, item in st.session_state.get("wishlist", {}).items():
                                save_user_reaction(norm_user, item, "Missed")
                            for title, rx in st.session_state.get("feedback", {}).items():
                                if rx != "Missed":
                                    yr = guest_year_map.get(_normalize_title_key(title), "")
                                    save_user_reaction(
                                        norm_user, {"title": title, "year": yr}, rx
                                    )
                            st.session_state["show_auth_panel"] = False
                            st.session_state["auth_welcome"] = (
                                f"Welcome, {result} · your account is ready"
                            )
                            st.rerun()
                        else:
                            st.error(result)

                with st.container(key="guest_continue_btn"):
                    st.button(
                        "Continue as Guest",
                        key="continue_guest_btn",
                        on_click=continue_as_guest,
                        use_container_width=True,
                    )

    welcome_msg = st.session_state.pop("auth_welcome", None)
    if welcome_msg:
        st.markdown(
            '<div class="welcome-toast">'
            '<span class="welcome-check">✓</span>'
            f'<span>{html.escape(welcome_msg)}</span>'
            '</div>',
            unsafe_allow_html=True,
        )


def run_recommendation_fetch(
    api_key: str,
    language: str,
    mood: str,
    duration: str,
    watching_with: str,
    watched_movies: list[str],
    more_count: int = 0,
    custom_note: str = "",
    audio_pref: str = "",
    watch_mode: str = "Only New",
    discovery_vibe: str = "Any Vibe",
    release_timeline: str = "Any Era",
    spinner_text: str = "Curating tonight's wave...",
) -> bool:
    """Fetch 5 movies, store them in session state, and update shown_titles history."""
    if not api_key or api_key == "your_key_here":
        st.warning(
            "Please replace `your_key_here` with your real Gemini API key inside "
            "the `.env` file (`GEMINI_API_KEY=...`) and try again."
        )
        return False

    shown_titles = list(st.session_state.get("shown_titles", []))
    feedback = dict(st.session_state.get("feedback", {}))
    caught_movies = list(st.session_state.get("caught_movies", []))
    skipped_movies = list(st.session_state.get("skipped_movies", []))

    # Reuse session-cached taste lists (refreshed on Sign In / restore / every 10 min)
    current_user = st.session_state.get("current_user")
    if current_user:
        now_ts = time.time()
        synced_user = st.session_state.get("taste_lists_synced_user")
        synced_at = float(st.session_state.get("taste_lists_synced_at") or 0.0)
        if synced_user != current_user or (now_ts - synced_at) > 600:
            db_caught, db_skipped = fetch_user_taste_lists(current_user)
            caught_movies = _merge_movie_entries(db_caught, caught_movies)
            skipped_movies = _merge_movie_entries(db_skipped, skipped_movies)
            st.session_state["caught_movies"] = caught_movies
            st.session_state["skipped_movies"] = skipped_movies
            st.session_state["taste_lists_synced_user"] = current_user
            st.session_state["taste_lists_synced_at"] = now_ts

    fetch_meta: dict = {}

    with st.spinner(spinner_text):
        try:
            movies = fetch_recommendations(
                api_key=api_key,
                language=language,
                mood=mood,
                duration=duration,
                watching_with=watching_with,
                watched_movies=watched_movies,
                shown_titles=shown_titles,
                feedback=feedback,
                more_count=more_count,
                custom_note=custom_note,
                audio_pref=audio_pref,
                watch_mode=watch_mode,
                discovery_vibe=discovery_vibe,
                release_timeline=release_timeline,
                caught_movies=caught_movies,
                skipped_movies=skipped_movies,
                metadata=fetch_meta,
            )
        except Exception as exc:
            st.error(format_api_error(exc, api_key=api_key))
            return False

    hard_excluded_titles = {
        _normalize_title_key(t)
        for t in (caught_movies + skipped_movies + list(watched_movies))
        if _normalize_title_key(t)
    }
    movie_dicts = [movie_to_dict(m) for m in movies]
    movie_dicts, tmdb_verified_count = apply_tmdb_verification(
        movie_dicts,
        mood=mood,
        duration=duration,
        release_timeline=release_timeline,
        custom_note=custom_note,
        excluded_titles=hard_excluded_titles,
        discovery_vibe=discovery_vibe,
    )
    meta_parts = [language, mood, duration, watching_with, watch_mode]
    if discovery_vibe != "Any Vibe":
        meta_parts.append(discovery_vibe)
    if release_timeline != "Any Era":
        meta_parts.append(release_timeline)
    st.session_state["last_movies"] = movie_dicts
    st.session_state["last_meta"] = " · ".join(meta_parts)
    st.session_state["last_vibe"] = discovery_vibe
    st.session_state["last_timeline"] = release_timeline
    st.session_state["last_excluded"] = (
        [] if watch_mode == "Open to Rewatch" else watched_movies
    )
    st.session_state["last_grounded"] = bool(fetch_meta.get("grounded", False))
    st.session_state["last_grounding_reason"] = str(fetch_meta.get("reason", ""))
    st.session_state["last_tmdb_count"] = tmdb_verified_count

    existing_lower = {t.lower() for t in shown_titles}
    for m in movie_dicts:
        if m["title"].lower() not in existing_lower:
            shown_titles.append(m["title"])
            existing_lower.add(m["title"].lower())
    st.session_state["shown_titles"] = shown_titles
    return True


def render_watchlist_page() -> None:
    """Dedicated, calm Watchlist view separated from the recommendation & lock flow."""
    wishlist = st.session_state.get("wishlist", {})
    logo_html = render_logo_html(compact=True)
    st.markdown(
        '<div class="step2-header-compact">'
        f'{logo_html}'
        '<h1 class="hero-title">Watchlist</h1>'
        '<p class="hero-tagline">Saved picks waiting for the right night.</p>'
        '</div>'
        '<div class="horizon-rule"></div>',
        unsafe_allow_html=True,
    )

    if not wishlist:
        st.markdown(
            '<div class="empty-state">'
            '<p>Your Watchlist is empty right now.</p>'
            '<p>Click <strong>Lock</strong> on any recommendation to save it here automatically.</p>'
            '</div>',
            unsafe_allow_html=True,
        )
        _, cta_col, _ = st.columns([3.5, 3.0, 3.5])
        with cta_col:
            with st.container(key="new_session_btn"):
                st.button(
                    "✦ Discover Movies",
                    key="wl_empty_discover_btn",
                    on_click=set_active_view,
                    args=("discover",),
                    use_container_width=True,
                )
        return

    count = len(wishlist)
    count_label = "1 film saved" if count == 1 else f"{count} films saved"
    st.markdown(
        '<div class="wishlist-header">'
        '<h3 class="wishlist-title">✦ Saved Films</h3>'
        f'<span class="wishlist-count">{count_label}</span>'
        '</div>',
        unsafe_allow_html=True,
    )

    for idx, (title, item) in enumerate(list(wishlist.items()), start=1):
        safe_title = html.escape(str(item.get("title", title)))
        safe_year = html.escape(str(item.get("year", "")))
        safe_lang = html.escape(str(item.get("language", "")))
        safe_runtime = html.escape(str(item.get("runtime", "")))
        safe_platform = html.escape(
            str(item.get("streaming_platform") or "Check local OTT availability")
        )

        item_html = (
            '<div class="wishlist-item">'
            '<div>'
            f'<span class="wishlist-item-title">{safe_title} ({safe_year})</span>'
            f'<span class="wishlist-item-meta">{safe_lang} · {safe_runtime}</span>'
            '</div>'
            f'<span class="badge badge-ott">▶ {safe_platform}</span>'
            '</div>'
        )
        info_col, lock_col, rm_col = st.columns(
            [6.8, 1.65, 1.55], vertical_alignment="center"
        )
        with info_col:
            st.markdown(item_html, unsafe_allow_html=True)
        with lock_col:
            with st.container(key=f"wl_lock_{idx}_{make_safe_key(title)}"):
                st.button(
                    "✦ Lock",
                    key=f"wl_lock_btn_{idx}_{make_safe_key(title)}",
                    type="primary",
                    on_click=lock_movie_for_tonight,
                    args=(item,),
                    use_container_width=True,
                )
        with rm_col:
            with st.container(key=f"wl_rm_{idx}_{make_safe_key(title)}"):
                st.button(
                    "Remove",
                    key=f"wl_remove_btn_{idx}_{make_safe_key(title)}",
                    on_click=remove_from_wishlist,
                    args=(title,),
                    use_container_width=True,
                )


def _render_card_actions_dock_body(round_num: int, idx: int, movie: dict) -> None:
    """Render 3 compact Dark Cinema actions: Caught, Skip, and Lock."""
    title = movie["title"]
    current_reaction = _normalize_reaction(
        str(st.session_state.get("feedback", {}).get(title, ""))
    )
    with st.container(key=f"liquid_rx_dock_{round_num}_{idx}"):
        r_cols = st.columns([1.0, 1.0, 1.08], gap="small")
        for r_col, (reaction_key, reaction_label) in zip(r_cols[:2], REACTIONS):
            is_active = current_reaction == reaction_key
            btn_label = f"✦ {reaction_label}" if is_active else reaction_label
            safe_slug = f"{round_num}_{idx}_{make_safe_key(reaction_key)}"
            with r_col:
                with st.container(key=f"react_{safe_slug}"):
                    if st.button(
                        btn_label,
                        key=f"react_btn_{safe_slug}",
                        type="primary" if is_active else "secondary",
                        use_container_width=True,
                    ):
                        set_movie_reaction(movie, reaction_key)
                        if hasattr(st, "fragment"):
                            st.rerun(scope="fragment")
                        else:
                            st.rerun()
        with r_cols[2]:
            with st.container(key=f"wl_lock_card_{round_num}_{idx}"):
                if st.button(
                    "✦ Lock",
                    key=f"lock_card_btn_{round_num}_{idx}",
                    type="primary",
                    use_container_width=True,
                ):
                    lock_movie_for_tonight(movie)
                    if hasattr(st, "fragment"):
                        st.rerun(scope="app")
                    else:
                        st.rerun()


if hasattr(st, "fragment"):
    render_card_actions_dock = st.fragment(_render_card_actions_dock_body)
else:
    render_card_actions_dock = _render_card_actions_dock_body


def main() -> None:
    st.markdown(CUSTOM_CSS, unsafe_allow_html=True)
    components.html(SPARKLE_TRAIL_HTML, height=0, width=0)

    init_db()
    api_key = _get_gemini_api_key()

    init_session_state()
    restore_session_if_available()
    render_session_sync_script()
    render_profile_bar_and_auth()

    if st.session_state.get("active_view") == "watchlist":
        render_watchlist_page()
        st.markdown(
            '<div class="app-footer">CHITRALAHARI · YOUR VIBE, OUR CINEMA WAVE</div>',
            unsafe_allow_html=True,
        )
        return

    step = st.session_state["step"]
    selected_language = st.session_state["selected_language"]
    if selected_language not in LANGUAGES:
        selected_language = LANGUAGES[0]
        st.session_state["selected_language"] = selected_language

    # Ultra-clean Lock Confirmation Screen — hides recommendations & clutter
    if st.session_state.get("locked") and st.session_state.get("locked_movie"):
        lm = st.session_state["locked_movie"]
        raw_t = str(lm.get("title", ""))
        raw_y = str(lm.get("year", ""))
        raw_l = str(lm.get("language", ""))
        safe_t = html.escape(raw_t)
        safe_y = html.escape(raw_y)
        safe_l = html.escape(raw_l)
        safe_r = html.escape(str(lm.get("runtime", "")))
        safe_p = html.escape(
            str(lm.get("streaming_platform") or "Check local OTT availability")
        )
        direct_trailer = str(lm.get("trailer_url") or "").strip()
        if direct_trailer.startswith(("https://www.youtube.com/", "https://youtu.be/")):
            t_url = html.escape(direct_trailer, quote=True)
        else:
            t_q = f"{raw_t} {raw_y} {raw_l} official trailer".strip()
            t_url = html.escape(
                f"https://www.youtube.com/results?search_query={quote_plus(t_q)}",
                quote=True,
            )

        meta_badges = ""
        if safe_l:
            meta_badges += f'<span class="badge badge-lang">{safe_l}</span>'
        if safe_r:
            meta_badges += f'<span class="badge badge-runtime">{safe_r}</span>'
        meta_badges += f'<span class="badge badge-ott">▶ {safe_p}</span>'
        meta_badges += (
            f'<a class="badge badge-trailer" href="{t_url}" target="_blank" '
            'rel="noopener noreferrer">▶ Trailer</a>'
        )

        st.markdown(
            '<div class="enjoy-card">'
            '<div class="enjoy-eyebrow">✦ Locked for Tonight</div>'
            f'<h2 class="enjoy-title">{safe_t} ({safe_y})</h2>'
            '<p class="enjoy-message">Enjoy your movie!</p>'
            f'<div class="enjoy-meta">{meta_badges}</div>'
            '</div>',
            unsafe_allow_html=True,
        )

        _, b1, b2, _ = st.columns([2.5, 2.5, 2.5, 2.5], gap="medium")
        with b1:
            with st.container(key="back_to_lang_btn"):
                st.button(
                    "Browse More",
                    key="browse_more_after_lock_btn",
                    on_click=browse_more_after_lock,
                    use_container_width=True,
                )
        with b2:
            with st.container(key="start_fresh_action"):
                st.button(
                    "↺ Start Fresh",
                    key="start_fresh_after_lock_btn",
                    on_click=start_fresh,
                    use_container_width=True,
                )

        st.markdown(
            '<div class="app-footer">CHITRALAHARI · YOUR VIBE, OUR CINEMA WAVE</div>',
            unsafe_allow_html=True,
        )
        return

    if step == 1:
        # ------------------------------------------------------------------
        # Step 1: Opening Screen — Logo, Title, Tagline & Language Pills only
        # ------------------------------------------------------------------
        st.markdown('<div style="height: 4vh;"></div>', unsafe_allow_html=True)
        logo_html = render_logo_html(compact=False)
        st.markdown(
            '<div class="hero-wrap">'
            f'{logo_html}'
            '<div class="hero-title-stage">'
            '<h1 class="hero-title">Chitralahari</h1>'
            '<span class="sparkle-runner" aria-hidden="true">✦</span>'
            '<span class="sparkle-dot s1" aria-hidden="true">✦</span>'
            '<span class="sparkle-dot s2" aria-hidden="true">✧</span>'
            '<span class="sparkle-dot s3" aria-hidden="true">✦</span>'
            '</div>'
            '<p class="hero-tagline">Your vibe, our cinema wave.</p>'
            '</div>'
            '<div class="horizon-rule"></div>'
            '<div class="lang-prompt">Choose your cinema</div>',
            unsafe_allow_html=True,
        )

        col_weights = [1.0, 0.92, 1.0, 0.92, 1.22, 1.38]
        pill_cols = st.columns(col_weights, gap="medium")
        for col, lang in zip(pill_cols, LANGUAGES):
            meta = LANG_META[lang]
            is_selected = selected_language == lang
            pill_label = f"✦ {meta['label']}" if is_selected else meta["label"]
            native_text = html.escape(meta["native"])
            native_cls = " selected" if is_selected else ""

            with col:
                with st.container(key=f"lang_pill_{lang}"):
                    st.button(
                        pill_label,
                        key=f"lang_btn_{lang}",
                        type="primary" if is_selected else "secondary",
                        on_click=select_language,
                        args=(lang,),
                        use_container_width=True,
                    )
                    st.markdown(
                        f'<div class="pill-native{native_cls}">{native_text}</div>',
                        unsafe_allow_html=True,
                    )
    else:
        # ------------------------------------------------------------------
        # Step 2: Preferences Screen & Recommendations
        # ------------------------------------------------------------------
        logo_html = render_logo_html(compact=True)
        st.markdown(
            '<div class="step2-header-compact">'
            f'{logo_html}'
            '<div class="hero-title-stage">'
            '<h1 class="hero-title">Chitralahari</h1>'
            '<span class="sparkle-runner" aria-hidden="true">✦</span>'
            '<span class="sparkle-dot s1" aria-hidden="true">✦</span>'
            '<span class="sparkle-dot s2" aria-hidden="true">✧</span>'
            '<span class="sparkle-dot s3" aria-hidden="true">✦</span>'
            '</div>'
            '<p class="hero-tagline">Your vibe, our cinema wave.</p>'
            '</div>'
            '<div class="horizon-rule"></div>',
            unsafe_allow_html=True,
        )

        if True:
            meta = LANG_META.get(selected_language, {"label": selected_language, "native": ""})
            chip_label = html.escape(meta["label"])
            chip_native = html.escape(meta["native"])
            native_span = (
                f'<span class="chip-native">· {chip_native}</span>'
                if chip_native and chip_native != chip_label
                else ""
            )

            nav_left, nav_fresh, _, nav_right = st.columns([2.2, 1.8, 2.8, 2.8])
            with nav_left:
                with st.container(key="back_to_lang_btn"):
                    st.button(
                        "← Change Language",
                        key="change_lang_btn",
                        on_click=go_to_language_step,
                        use_container_width=True,
                    )
            with nav_fresh:
                with st.container(key="start_fresh_top"):
                    st.button(
                        "↺ Start Fresh",
                        key="start_fresh_top_btn",
                        on_click=start_fresh,
                        use_container_width=True,
                    )
            with nav_right:
                st.markdown(
                    '<div class="selected-lang-chip-wrap">'
                    f'<span class="selected-lang-chip">✦ {chip_label} {native_span}</span>'
                    '</div>',
                    unsafe_allow_html=True,
                )

            saved_prefs = st.session_state.get("prefs", {})
            default_mood_idx = (
                MOODS.index(saved_prefs["mood"])
                if saved_prefs.get("mood") in MOODS
                else 0
            )
            default_dur_idx = (
                DURATIONS.index(saved_prefs["duration"])
                if saved_prefs.get("duration") in DURATIONS
                else 1
            )
            default_with_idx = (
                WATCHING_WITH.index(saved_prefs["watching_with"])
                if saved_prefs.get("watching_with") in WATCHING_WITH
                else 0
            )
            default_watch_mode_idx = (
                WATCH_MODES.index(saved_prefs["watch_mode"])
                if saved_prefs.get("watch_mode") in WATCH_MODES
                else 0
            )
            default_vibe_idx = (
                DISCOVERY_VIBES.index(saved_prefs["discovery_vibe"])
                if saved_prefs.get("discovery_vibe") in DISCOVERY_VIBES
                else 0
            )
            default_timeline_idx = (
                RELEASE_TIMELINES.index(saved_prefs["release_timeline"])
                if saved_prefs.get("release_timeline") in RELEASE_TIMELINES
                else 0
            )

            with st.form("recommendation_form"):
                row1_c1, row1_c2, row1_c3 = st.columns(3)
                with row1_c1:
                    mood = st.selectbox("Mood / Genre", MOODS, index=default_mood_idx)
                with row1_c2:
                    duration = st.selectbox("Duration", DURATIONS, index=default_dur_idx)
                with row1_c3:
                    watching_with = st.selectbox(
                        "Watching With", WATCHING_WITH, index=default_with_idx
                    )

                row2_c1, row2_c2, row2_c3 = st.columns(3)
                with row2_c1:
                    watch_mode = st.selectbox(
                        "Watch Mode",
                        WATCH_MODES,
                        index=default_watch_mode_idx,
                        help=(
                            "Only New strictly excludes your Caught & watched movies. "
                            "Open to Rewatch includes beloved favorites you've caught before."
                        ),
                    )
                with row2_c2:
                    discovery_vibe = st.selectbox(
                        "Discovery Vibe",
                        DISCOVERY_VIBES,
                        index=default_vibe_idx,
                        help=(
                            "Any Vibe has no extra restriction. Top Rated locks into "
                            "acclaimed super hits, cult classics & blockbusters (TMDB ≥ 7.2). "
                            "Open to Hidden Gems focuses on underrated, lesser-known gems (≥ 6.5)."
                        ),
                    )
                with row2_c3:
                    release_timeline = st.selectbox(
                        "Release Timeline",
                        RELEASE_TIMELINES,
                        index=default_timeline_idx,
                        help=(
                            "Keep Any Era for variety, or lock all 5 recommendations "
                            "strictly to a specific decade or period."
                        ),
                    )

                already_watched_input = st.text_area(
                    "Already watched movies (optional)",
                    value=saved_prefs.get("raw_watched", ""),
                    placeholder="e.g., Ee Nagaraniki Emaindi, Kumbalangi Nights, Inception",
                    help=(
                        "Separate movie titles with commas or new lines. Excluded in "
                        "Only New mode; ignored in Open to Rewatch mode."
                    ),
                    height=78,
                )

                submitted = st.form_submit_button(
                    "✦ Recommend Movies",
                    use_container_width=True,
                )

            if submitted:
                watched_list = parse_watched_movies(already_watched_input)
                st.session_state["prefs"] = {
                    "mood": mood,
                    "duration": duration,
                    "watching_with": watching_with,
                    "watch_mode": watch_mode,
                    "discovery_vibe": discovery_vibe,
                    "release_timeline": release_timeline,
                    "watched_movies": watched_list,
                    "raw_watched": already_watched_input,
                }
                # Fresh search resets round counter while keeping persistent Wishlist & taste memory
                st.session_state["more_count"] = 0
                st.session_state["shown_titles"] = []
                st.session_state["custom_note"] = ""
                st.session_state["audio_pref"] = ""
                st.session_state["show_rescue_card"] = False
                run_recommendation_fetch(
                    api_key=api_key,
                    language=selected_language,
                    mood=mood,
                    duration=duration,
                    watching_with=watching_with,
                    watched_movies=watched_list,
                    more_count=0,
                    watch_mode=watch_mode,
                    discovery_vibe=discovery_vibe,
                    release_timeline=release_timeline,
                    spinner_text="Curating 5 films for tonight's wave...",
                )

            movies = st.session_state.get("last_movies")
            if movies:
                more_count = st.session_state.get("more_count", 0)
                round_num = more_count + 1
                meta_text = html.escape(st.session_state.get("last_meta", ""))
                round_tag = f"Round {round_num} · {meta_text}"
                if st.session_state.get("audio_pref"):
                    round_tag += f" · {html.escape(st.session_state['audio_pref'])}"

                grounded_badge = (
                    '<span class="grounded-pill">Live Reviews</span>'
                    if st.session_state.get("last_grounded")
                    else ""
                )
                st.markdown(
                    '<div class="results-header">'
                    f'<h2 class="results-title"><span class="spark">✦</span>Tonight’s 5 Picks{grounded_badge}</h2>'
                    f'<span class="results-meta">{round_tag}</span>'
                    '</div>',
                    unsafe_allow_html=True,
                )

                feedback = st.session_state.get("feedback", {})
                caught_titles_lower = {
                    t.strip().lower()
                    for t, rx in feedback.items()
                    if rx == "Caught"
                }
                for idx, movie in enumerate(movies, start=1):
                    # Back-compat in case older Pydantic objects were still in session state
                    if isinstance(movie, MovieRecommendation):
                        movie = movie_to_dict(movie)

                    active_vibe = st.session_state.get("last_vibe", "Any Vibe")
                    active_timeline = st.session_state.get("last_timeline", "Any Era")
                    if active_vibe == "Top Rated":
                        vibe_badge = "Top Rated"
                    elif active_vibe == "Open to Hidden Gems":
                        vibe_badge = "Hidden Gem"
                    else:
                        vibe_badge = ""
                    is_rewatch = movie["title"].strip().lower() in caught_titles_lower
                    st.markdown(
                        render_movie_card(
                            idx,
                            movie,
                            is_rewatch=is_rewatch,
                            vibe_badge=vibe_badge,
                        ),
                        unsafe_allow_html=True,
                    )

                    render_card_actions_dock(round_num, idx, movie)

                    st.markdown('<div class="card-spacer"></div>', unsafe_allow_html=True)

                # Clean Bottom Action Row (More + Start Fresh)
                st.markdown('<div class="action-divider"></div>', unsafe_allow_html=True)
                more_col, fresh_col = st.columns([2.6, 1.6], gap="medium")
                with more_col:
                    with st.container(key="more_action_btn"):
                        more_clicked = st.button(
                            "More →",
                            key="more_btn_inner",
                            use_container_width=True,
                        )
                with fresh_col:
                    with st.container(key="start_fresh_action"):
                        st.button(
                            "↺ Start Fresh",
                            key="start_fresh_action_btn",
                            on_click=start_fresh,
                            use_container_width=True,
                        )

                if more_clicked:
                    prefs = st.session_state.get("prefs", {})
                    next_more = st.session_state.get("more_count", 0) + 1
                    ok = run_recommendation_fetch(
                        api_key=api_key,
                        language=selected_language,
                        mood=prefs.get("mood", MOODS[0]),
                        duration=prefs.get("duration", DURATIONS[1]),
                        watching_with=prefs.get("watching_with", WATCHING_WITH[0]),
                        watched_movies=prefs.get("watched_movies", []),
                        more_count=next_more,
                        custom_note=st.session_state.get("custom_note", ""),
                        audio_pref=st.session_state.get("audio_pref", ""),
                        watch_mode=prefs.get("watch_mode", "Only New"),
                        discovery_vibe=prefs.get("discovery_vibe", "Any Vibe"),
                        release_timeline=prefs.get("release_timeline", "Any Era"),
                        spinner_text=f"Sharpening round {next_more + 1} from your feedback...",
                    )
                    if ok:
                        st.session_state["more_count"] = next_more
                        st.rerun()

                # 10-Round Comment Box & "I don't know" Rescue Flow
                if st.session_state.get("more_count", 0) >= RESCUE_ROUND_THRESHOLD:
                    st.markdown(
                        '<div class="rescue-card">'
                        '<h3 class="rescue-title">✦ What exactly do you want to watch?</h3>'
                        '<p class="rescue-subtitle">'
                        'You’ve explored 10+ rounds! Describe the exact vibe, scene, pacing, '
                        'or story you’re craving — or just say “I don’t know” and we’ll help reset.'
                        '</p>'
                        '</div>',
                        unsafe_allow_html=True,
                    )

                    with st.form("round10_comment_form"):
                        comment_text = st.text_area(
                            "Describe your ideal movie tonight",
                            value=st.session_state.get("custom_note", ""),
                            placeholder="e.g., slow-burn coastal mystery with warm friendships, or 'I don't know'",
                            height=74,
                        )
                        comment_submitted = st.form_submit_button(
                            "✦ Submit",
                            use_container_width=True,
                        )

                    if comment_submitted:
                        if is_uncertain_response(comment_text):
                            st.session_state["show_rescue_card"] = True
                        else:
                            st.session_state["show_rescue_card"] = False
                            st.session_state["custom_note"] = comment_text.strip()
                            prefs = st.session_state.get("prefs", {})
                            next_more = st.session_state.get("more_count", 0) + 1
                            ok = run_recommendation_fetch(
                                api_key=api_key,
                                language=selected_language,
                                mood=prefs.get("mood", MOODS[0]),
                                duration=prefs.get("duration", DURATIONS[1]),
                                watching_with=prefs.get("watching_with", WATCHING_WITH[0]),
                                watched_movies=prefs.get("watched_movies", []),
                                more_count=next_more,
                                custom_note=comment_text.strip(),
                                audio_pref=st.session_state.get("audio_pref", ""),
                                watch_mode=prefs.get("watch_mode", "Only New"),
                                discovery_vibe=prefs.get("discovery_vibe", "Any Vibe"),
                                release_timeline=prefs.get("release_timeline", "Any Era"),
                                spinner_text="Locking in 5 tightly matched films...",
                            )
                            if ok:
                                st.session_state["more_count"] = next_more
                                st.rerun()

                    if st.session_state.get("show_rescue_card"):
                        st.markdown(
                            '<div class="rescue-card">'
                            '<h3 class="rescue-title">Let’s shake things up gently</h3>'
                            '<p class="rescue-subtitle">'
                            'No pressure at all — want to try suggestions in a different language?'
                            '</p>'
                            '</div>',
                            unsafe_allow_html=True,
                        )
                        other_langs = [l for l in LANGUAGES if l != selected_language]
                        r_lang = st.selectbox(
                            "Want to try suggestions in a different language?",
                            other_langs,
                            format_func=lambda x: LANG_META[x]["label"],
                            key="rescue_lang_select",
                        )
                        r_audio = st.radio(
                            "Do you prefer dubbed audio or original with subtitles?",
                            AUDIO_PREF_OPTIONS,
                            horizontal=True,
                            key="rescue_audio_radio",
                        )
                        with st.container(key="rescue_submit_btn"):
                            fresh_clicked = st.button(
                                "✦ Get Fresh Picks",
                                key="get_fresh_picks_btn",
                                use_container_width=True,
                            )

                        if fresh_clicked:
                            prefs = st.session_state.get("prefs", {})
                            next_more = st.session_state.get("more_count", 0) + 1
                            ok = run_recommendation_fetch(
                                api_key=api_key,
                                language=r_lang,
                                mood=prefs.get("mood", MOODS[0]),
                                duration=prefs.get("duration", DURATIONS[1]),
                                watching_with=prefs.get("watching_with", WATCHING_WITH[0]),
                                watched_movies=prefs.get("watched_movies", []),
                                more_count=next_more,
                                custom_note="",
                                audio_pref=r_audio,
                                watch_mode=prefs.get("watch_mode", "Only New"),
                                discovery_vibe=prefs.get("discovery_vibe", "Any Vibe"),
                                release_timeline=prefs.get("release_timeline", "Any Era"),
                                spinner_text=f"Exploring fresh {LANG_META[r_lang]['label']} picks...",
                            )
                            if ok:
                                st.session_state["selected_language"] = r_lang
                                st.session_state["audio_pref"] = r_audio
                                st.session_state["custom_note"] = ""
                                st.session_state["show_rescue_card"] = False
                                st.session_state["more_count"] = next_more
                                st.rerun()

                excluded = st.session_state.get("last_excluded") or []
                if excluded:
                    st.caption(f"Excluded from picks: {', '.join(excluded)}")
            else:
                st.markdown(
                    '<div class="empty-state">'
                    '<p>Set your mood, runtime, and company above, then hit Recommend.</p>'
                    '<p>Chitralahari will handpick <strong>5 spoiler-free movies</strong> with streaming platforms.</p>'
                    '</div>',
                    unsafe_allow_html=True,
                )

    footer_badge = ""
    if "last_grounded" in st.session_state:
        if st.session_state["last_grounded"]:
            footer_badge = (
                '<span class="status-mode-badge live" '
                'title="Google Search grounding verified ratings, runtimes, and OTT availability">'
                '● Live Verified</span>'
            )
        else:
            reason_txt = html.escape(
                st.session_state.get("last_grounding_reason") or "search_unavailable"
            )
            footer_badge = (
                f'<span class="status-mode-badge fallback" '
                f'title="Google Search grounding unavailable ({reason_txt}); using standard curation">'
                '○ Fallback Mode</span>'
            )

    tmdb_badge = ""
    tmdb_n = int(st.session_state.get("last_tmdb_count", 0) or 0)
    if tmdb_n > 0:
        tmdb_badge = (
            f'<span class="status-mode-badge live" '
            f'title="{tmdb_n} movie(s) verified via TMDB v3 (runtime, rating, trailer, IN OTT)">'
            f'● TMDB Verified ({tmdb_n})</span>'
        )

    st.markdown(
        f'<div class="app-footer">CHITRALAHARI · YOUR VIBE, OUR CINEMA WAVE{footer_badge}{tmdb_badge}</div>',
        unsafe_allow_html=True,
    )


if __name__ == "__main__":
    main()
