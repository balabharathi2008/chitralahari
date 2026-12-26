"""Chitralahari — A calm, earthy movie recommender powered by Gemini 2.5 Flash."""

import html
import json
import os
import re

import streamlit as st
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field

# Load environment variables from a local .env file (if present)
load_dotenv()

# ---------------------------------------------------------------------------
# Constants & App Configuration
# ---------------------------------------------------------------------------

MODEL_NAME = "gemini-2.5-flash"

LANGUAGES = [
    "Telugu",
    "Hindi",
    "Malayalam",
    "Tamil",
    "English",
    "Korean",
    "Any",
]

MOODS = [
    "Light Comedy",
    "Feel-Good Rom-Com",
    "Gripping Thriller",
    "Mind-bending Sci-Fi",
    "Heartwarming Drama",
    "Action",
]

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

st.set_page_config(
    page_title="Chitralahari — Your vibe, our cinema wave.",
    page_icon="🎞️",
    layout="centered",
    initial_sidebar_state="expanded",
)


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
    hook: str = Field(
        description="One crisp, spoiler-free sentence that hooks the viewer."
    )
    why_it_fits: str = Field(
        description=(
            "1 to 2 concise sentences explaining why this movie matches the "
            "requested mood, duration, and watching company."
        )
    )


class RecommendationResponse(BaseModel):
    """Wrapper containing exactly three curated movie recommendations."""

    movies: list[MovieRecommendation] = Field(
        description="Exactly 3 distinct movie recommendations."
    )


# ---------------------------------------------------------------------------
# Custom Earthy Styling
# ---------------------------------------------------------------------------

CUSTOM_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Cormorant+Garamond:ital,wght@0,500;0,600;0,700;1,500&family=DM+Sans:wght@400;500;600&display=swap');

:root {
    --bg-canvas: #F4EFE6;
    --bg-card: #FBF8F3;
    --bg-sidebar: #EAE1D2;
    --bg-input: #FFFDF9;
    --border-sand: #D9CEBC;
    --border-strong: #C4B49D;
    --text-primary: #2F2923;
    --text-secondary: #685C50;
    --text-muted: #847769;
    --accent-terracotta: #9C5A3C;
    --accent-terracotta-dark: #7E452C;
    --accent-sage: #586952;
    --accent-sage-soft: #E5EAE1;
    --accent-clay-soft: #F1E3DA;
}

/* Main canvas */
.stApp {
    background: radial-gradient(circle at top right, #EDE4D5 0%, var(--bg-canvas) 48%, #EFE9DE 100%);
    color: var(--text-primary);
    font-family: 'DM Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
}

.block-container {
    max-width: 780px;
    padding-top: 2.2rem;
    padding-bottom: 3rem;
}

/* Keep Streamlit chrome subtle and cohesive */
header[data-testid="stHeader"] {
    background: transparent;
}

#MainMenu, footer {
    visibility: hidden;
}

/* Sidebar styling */
section[data-testid="stSidebar"] {
    background-color: var(--bg-sidebar);
    border-right: 1px solid var(--border-sand);
}

section[data-testid="stSidebar"] .block-container {
    padding-top: 1.8rem;
}

section[data-testid="stSidebar"] p,
section[data-testid="stSidebar"] label,
section[data-testid="stSidebar"] span,
section[data-testid="stSidebar"] li {
    color: var(--text-primary);
}

section[data-testid="stSidebar"] h2,
section[data-testid="stSidebar"] h3 {
    font-family: 'Cormorant Garamond', Georgia, serif;
    color: var(--text-primary);
    font-weight: 600;
    letter-spacing: 0.01em;
}

section[data-testid="stSidebar"] a {
    color: var(--accent-terracotta);
    text-decoration: underline;
    text-underline-offset: 2px;
}

/* Brand Header */
.hero-wrap {
    text-align: center;
    padding: 0.4rem 0 1.6rem 0;
    border-bottom: 1px solid var(--border-sand);
    margin-bottom: 1.6rem;
}

.hero-eyebrow {
    display: inline-block;
    font-size: 0.72rem;
    font-weight: 600;
    letter-spacing: 0.16em;
    text-transform: uppercase;
    color: var(--accent-sage);
    background-color: var(--accent-sage-soft);
    padding: 0.28rem 0.85rem;
    border-radius: 999px;
    margin-bottom: 0.65rem;
}

.hero-title {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-size: 3.1rem;
    font-weight: 700;
    line-height: 1.05;
    color: var(--text-primary);
    margin: 0;
    letter-spacing: -0.01em;
}

.hero-tagline {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-style: italic;
    font-size: 1.28rem;
    color: var(--text-secondary);
    margin: 0.4rem 0 0 0;
}

/* Labels & Inputs */
div[data-testid="stSelectbox"] label p,
div[data-testid="stTextInput"] label p,
div[data-testid="stTextArea"] label p {
    font-size: 0.84rem;
    font-weight: 600;
    color: var(--text-secondary);
    letter-spacing: 0.02em;
}

div[data-baseweb="select"] > div,
div[data-baseweb="input"] > div,
div[data-baseweb="textarea"] > div {
    background-color: var(--bg-input) !important;
    border-color: var(--border-sand) !important;
    border-radius: 10px !important;
    color: var(--text-primary) !important;
    box-shadow: 0 1px 2px rgba(47, 41, 35, 0.03);
}

div[data-baseweb="select"] > div:hover,
div[data-baseweb="input"] > div:hover,
div[data-baseweb="textarea"] > div:hover {
    border-color: var(--border-strong) !important;
}

div[data-baseweb="select"] > div:focus-within,
div[data-baseweb="input"] > div:focus-within,
div[data-baseweb="textarea"] > div:focus-within {
    border-color: var(--accent-terracotta) !important;
    box-shadow: 0 0 0 1px var(--accent-terracotta) !important;
}

input, textarea {
    color: var(--text-primary) !important;
}

input::placeholder, textarea::placeholder {
    color: var(--text-muted) !important;
}

/* Form container card */
div[data-testid="stForm"] {
    background-color: var(--bg-card);
    border: 1px solid var(--border-sand);
    border-radius: 16px;
    padding: 1.5rem 1.5rem 1.25rem 1.5rem;
    box-shadow: 0 8px 24px rgba(74, 58, 42, 0.05);
}

/* Primary Recommend button */
div[data-testid="stFormSubmitButton"] > button,
div[data-testid="stButton"] > button {
    background-color: var(--accent-terracotta) !important;
    color: #FBF8F3 !important;
    border: none !important;
    border-radius: 10px !important;
    padding: 0.65rem 1.4rem !important;
    font-family: 'DM Sans', sans-serif !important;
    font-size: 0.95rem !important;
    font-weight: 600 !important;
    letter-spacing: 0.02em;
    transition: background-color 0.2s ease, transform 0.15s ease;
    box-shadow: 0 4px 12px rgba(156, 90, 60, 0.2);
}

div[data-testid="stFormSubmitButton"] > button:hover,
div[data-testid="stButton"] > button:hover {
    background-color: var(--accent-terracotta-dark) !important;
    transform: translateY(-1px);
}

div[data-testid="stFormSubmitButton"] > button:active,
div[data-testid="stButton"] > button:active {
    transform: translateY(0px);
}

/* Section heading above results */
.results-header {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 0.5rem;
    margin: 2rem 0 1rem 0;
    padding-bottom: 0.45rem;
    border-bottom: 1px solid var(--border-sand);
}

.results-title {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-size: 1.75rem;
    font-weight: 600;
    color: var(--text-primary);
    margin: 0;
}

.results-meta {
    font-size: 0.82rem;
    color: var(--text-muted);
}

/* Movie recommendation card */
.movie-card {
    background-color: var(--bg-card);
    border: 1px solid var(--border-sand);
    border-left: 4px solid var(--accent-terracotta);
    border-radius: 14px;
    padding: 1.35rem 1.5rem;
    margin-bottom: 1rem;
    box-shadow: 0 6px 20px rgba(74, 58, 42, 0.05);
}

.movie-card-top {
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    flex-wrap: wrap;
    gap: 0.65rem;
    margin-bottom: 0.7rem;
}

.movie-index {
    font-size: 0.72rem;
    font-weight: 600;
    letter-spacing: 0.14em;
    text-transform: uppercase;
    color: var(--accent-terracotta);
    margin-bottom: 0.2rem;
}

.movie-title {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-size: 1.65rem;
    font-weight: 700;
    line-height: 1.15;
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
    font-size: 0.78rem;
    font-weight: 500;
    padding: 0.24rem 0.65rem;
    border-radius: 999px;
    white-space: nowrap;
}

.badge-runtime {
    background-color: var(--accent-clay-soft);
    color: var(--accent-terracotta-dark);
}

.badge-lang {
    background-color: var(--accent-sage-soft);
    color: var(--accent-sage);
}

.movie-hook {
    font-family: 'Cormorant Garamond', Georgia, serif;
    font-style: italic;
    font-size: 1.15rem;
    line-height: 1.45;
    color: var(--text-primary);
    margin: 0.4rem 0 0.85rem 0;
}

.movie-why {
    font-size: 0.92rem;
    line-height: 1.55;
    color: var(--text-secondary);
    background-color: #F4EFE6;
    border-radius: 10px;
    padding: 0.75rem 0.95rem;
    margin: 0;
}

.movie-why strong {
    color: var(--accent-sage);
    font-weight: 600;
}

/* Sidebar status pill */
.status-pill {
    font-size: 0.78rem;
    font-weight: 500;
    padding: 0.35rem 0.7rem;
    border-radius: 8px;
    margin-top: 0.35rem;
    margin-bottom: 0.8rem;
    display: block;
}

.status-ok {
    background-color: var(--accent-sage-soft);
    color: #3D4B38;
    border: 1px solid #C8D3C2;
}

.status-missing {
    background-color: var(--accent-clay-soft);
    color: var(--accent-terracotta-dark);
    border: 1px solid #DFC5B7;
}

/* Empty state card */
.empty-state {
    text-align: center;
    padding: 2rem 1.4rem;
    margin-top: 1.4rem;
    background-color: rgba(251, 248, 243, 0.7);
    border: 1px dashed var(--border-strong);
    border-radius: 14px;
    color: var(--text-secondary);
}

.empty-state p {
    margin: 0.25rem 0;
    font-size: 0.92rem;
}

.app-footer {
    text-align: center;
    margin-top: 2.2rem;
    font-size: 0.8rem;
    color: var(--text-muted);
}

/* Alerts */
div[data-testid="stAlert"] {
    border-radius: 12px;
}
</style>
"""


# ---------------------------------------------------------------------------
# Helper Functions
# ---------------------------------------------------------------------------


def resolve_api_key(sidebar_key: str) -> tuple[str, str]:
    """Return (api_key, source_label) prioritizing the sidebar field over .env."""
    cleaned_sidebar = sidebar_key.strip()
    if cleaned_sidebar:
        return cleaned_sidebar, "sidebar"

    env_key = os.getenv("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key, ".env"

    return "", "none"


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


def build_prompts(
    language: str,
    mood: str,
    duration: str,
    watching_with: str,
    watched_movies: list[str],
) -> tuple[str, str]:
    """Build the system instruction and user prompt for Gemini."""
    system_instruction = (
        "You are Chitralahari, a thoughtful and knowledgeable film curator. "
        "Recommend real, widely acclaimed or hidden-gem movies that accurately "
        "match the user's preferences. Never invent fake movies, never guess "
        "wildly inaccurate runtimes, keep every hook strictly spoiler-free "
        "and limited to one sentence, and return exactly 3 distinct movies."
    )

    if watched_movies:
        watched_block = "\n".join(f"- {movie}" for movie in watched_movies)
        exclusion_rule = (
            "STRICT EXCLUSION — The user has already watched the movies below. "
            "Do NOT recommend any of these titles (including alternate spellings "
            "or translations):\n"
            f"{watched_block}"
        )
    else:
        exclusion_rule = "No previously watched movies were specified."

    duration_guidance = (
        "Any runtime is acceptable."
        if duration == "Any"
        else f"Target runtime strictly within: {duration}."
    )
    language_guidance = (
        "Pick from any language (a diverse mix is welcome)."
        if language == "Any"
        else f"All 3 movies must have {language} as their primary language."
    )

    user_prompt = (
        f"Recommend exactly 3 movies for the following vibe:\n"
        f"- Language: {language} ({language_guidance})\n"
        f"- Mood / Genre: {mood}\n"
        f"- Duration: {duration} ({duration_guidance})\n"
        f"- Watching With: {watching_with} (ensure tone and content suit this company)\n\n"
        f"{exclusion_rule}\n\n"
        "For each of the 3 movies, provide:\n"
        "1. title (official name, without the year)\n"
        "2. year (4-digit release year)\n"
        "3. runtime (formatted like '2h 04m (124 min)')\n"
        "4. language (primary language)\n"
        "5. hook (one-line, completely spoiler-free hook)\n"
        "6. why_it_fits (1–2 sentences on why it matches the mood, duration, and company)"
    )
    return system_instruction, user_prompt


def fetch_recommendations(
    api_key: str,
    language: str,
    mood: str,
    duration: str,
    watching_with: str,
    watched_movies: list[str],
) -> list[MovieRecommendation]:
    """Call Gemini 2.5 Flash via google-genai and return parsed movie recommendations."""
    client = genai.Client(api_key=api_key)
    system_instruction, user_prompt = build_prompts(
        language=language,
        mood=mood,
        duration=duration,
        watching_with=watching_with,
        watched_movies=watched_movies,
    )

    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=user_prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
            response_mime_type="application/json",
            response_schema=RecommendationResponse,
            temperature=0.8,
        ),
    )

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

    if len(movies) < 3:
        raise ValueError(
            f"Expected 3 movie recommendations, but received {len(movies)}. Please try again."
        )

    return movies[:3]


def format_api_error(exc: Exception) -> str:
    """Convert SDK and runtime exceptions into clear, beginner-friendly messages."""
    if isinstance(exc, errors.APIError):
        code = getattr(exc, "code", None)
        message = str(getattr(exc, "message", exc) or "").strip()
        lower_msg = message.lower()

        if code in (401, 403) or "api key" in lower_msg or "api_key_invalid" in lower_msg:
            return (
                "Your Gemini API key appears invalid or lacks permission. "
                "Double-check the key in the sidebar or your `.env` file."
            )
        if code == 429 or "quota" in lower_msg or "rate" in lower_msg:
            return (
                "Rate limit or quota exceeded for this Gemini API key. "
                "Please wait a moment and try again."
            )
        if code == 404:
            return (
                f"The model `{MODEL_NAME}` could not be found for this account/region. "
                "Please confirm your API key has access to Gemini 2.5 Flash."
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


def render_movie_card(index: int, movie: MovieRecommendation) -> str:
    """Return escaped HTML for a single movie recommendation card."""
    title = html.escape(movie.title)
    runtime = html.escape(movie.runtime)
    lang = html.escape(movie.language)
    hook = html.escape(movie.hook)
    why = html.escape(movie.why_it_fits)

    return (
        '<div class="movie-card">'
        '<div class="movie-card-top">'
        '<div>'
        f'<div class="movie-index">Pick 0{index}</div>'
        f'<h3 class="movie-title">{title} ({movie.year})</h3>'
        '</div>'
        '<div class="movie-badges">'
        f'<span class="badge badge-lang">{lang}</span>'
        f'<span class="badge badge-runtime">⏱ {runtime}</span>'
        '</div>'
        '</div>'
        f'<p class="movie-hook">“{hook}”</p>'
        f'<p class="movie-why"><strong>Why it fits:</strong> {why}</p>'
        '</div>'
    )


# ---------------------------------------------------------------------------
# UI Layout
# ---------------------------------------------------------------------------


def main() -> None:
    st.markdown(CUSTOM_CSS, unsafe_allow_html=True)

    # Sidebar — API Key & Quick Guide
    with st.sidebar:
        st.markdown("## Settings")
        sidebar_api_key = st.text_input(
            "Gemini API Key",
            type="password",
            placeholder="Paste your AIza... key",
            help=(
                "Optional if GEMINI_API_KEY is already set in your .env file. "
                "Entering a key here overrides .env for this session."
            ),
        )

        api_key, key_source = resolve_api_key(sidebar_api_key)
        if key_source == "sidebar":
            st.markdown(
                '<span class="status-pill status-ok">Using key entered in sidebar</span>',
                unsafe_allow_html=True,
            )
        elif key_source == ".env":
            st.markdown(
                '<span class="status-pill status-ok">Loaded key from .env file</span>',
                unsafe_allow_html=True,
            )
        else:
            st.markdown(
                '<span class="status-pill status-missing">No API key detected yet</span>',
                unsafe_allow_html=True,
            )

        st.markdown("---")
        st.markdown("### How to get a key")
        st.markdown(
            "1. Visit [Google AI Studio](https://aistudio.google.com/apikey).\n"
            "2. Create a Gemini API key.\n"
            "3. Paste it above, or save it in a `.env` file as:\n"
            "   `GEMINI_API_KEY=your_key`"
        )
        st.markdown("---")
        st.caption(f"Powered by `{MODEL_NAME}` via `google-genai`.")

    # Hero Header
    st.markdown(
        '<div class="hero-wrap">'
        '<span class="hero-eyebrow">Curated Cinema Picks</span>'
        '<h1 class="hero-title">Chitralahari</h1>'
        '<p class="hero-tagline">Your vibe, our cinema wave.</p>'
        '</div>',
        unsafe_allow_html=True,
    )

    # Preference Form
    with st.form("recommendation_form"):
        col1, col2 = st.columns(2)
        with col1:
            language = st.selectbox("Language", LANGUAGES, index=0)
            duration = st.selectbox("Duration", DURATIONS, index=1)
        with col2:
            mood = st.selectbox("Mood / Genre", MOODS, index=0)
            watching_with = st.selectbox("Watching With", WATCHING_WITH, index=0)

        already_watched_input = st.text_area(
            "Already watched movies (optional)",
            placeholder="e.g., Ee Nagaraniki Emaindi, Kumbalangi Nights, Inception",
            help="Separate movie titles with commas or new lines. We will strictly exclude them.",
            height=82,
        )

        submitted = st.form_submit_button(
            "Recommend Movies",
            use_container_width=True,
        )

    # Handle Submission
    if submitted:
        if not api_key:
            st.warning(
                "Please add your Gemini API key in the sidebar (or set `GEMINI_API_KEY` "
                "in a `.env` file) before requesting recommendations."
            )
        else:
            watched_list = parse_watched_movies(already_watched_input)

            with st.spinner("Catching the right cinema wave for you..."):
                try:
                    movies = fetch_recommendations(
                        api_key=api_key,
                        language=language,
                        mood=mood,
                        duration=duration,
                        watching_with=watching_with,
                        watched_movies=watched_list,
                    )
                except Exception as exc:
                    st.error(format_api_error(exc))
                else:
                    st.session_state["last_movies"] = movies
                    st.session_state["last_meta"] = (
                        f"{language} · {mood} · {duration} · {watching_with}"
                    )
                    st.session_state["last_excluded"] = watched_list

    # Render Results (persisted across minor UI interactions)
    movies = st.session_state.get("last_movies")
    if movies:
        meta_text = html.escape(st.session_state.get("last_meta", ""))
        st.markdown(
            '<div class="results-header">'
            '<h2 class="results-title">Tonight’s Trio</h2>'
            f'<span class="results-meta">{meta_text}</span>'
            '</div>',
            unsafe_allow_html=True,
        )

        cards_html = "".join(
            render_movie_card(idx, movie) for idx, movie in enumerate(movies, start=1)
        )
        st.markdown(cards_html, unsafe_allow_html=True)

        excluded = st.session_state.get("last_excluded") or []
        if excluded:
            st.caption(f"Excluded from picks: {', '.join(excluded)}")
    else:
        st.markdown(
            '<div class="empty-state">'
            '<p>Pick your language, mood, runtime, and company above.</p>'
            '<p>Chitralahari will handpick <strong>3 spoiler-free movies</strong> just for tonight.</p>'
            '</div>',
            unsafe_allow_html=True,
        )

    st.markdown(
        '<div class="app-footer">Chitralahari · Your vibe, our cinema wave.</div>',
        unsafe_allow_html=True,
    )


if __name__ == "__main__":
    main()
