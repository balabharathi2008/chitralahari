# Chitralahari

> *Your vibe, our cinema wave.*

A clean, beginner-friendly movie recommender built with **Python**, **Streamlit**, and the official **`google-genai`** SDK using **`gemini-2.5-flash`**.

## Features
- Load your Gemini API key from a local `.env` file **or** enter it directly in the sidebar.
- Filter by **Language**, **Mood/Genre**, **Duration**, and **Watching With**.
- Exclude titles via the optional **Already watched movies** field.
- Returns **exactly 3** curated movies with:
  - Movie Name (Year)
  - Runtime
  - One-line spoiler-free hook
  - Why it fits the mood
- Graceful error handling for invalid keys, quota limits, and network issues.
- Calm, muted earthy aesthetic built with custom Streamlit CSS.

## Quick Setup

1. **Create and activate a virtual environment** (recommended):
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

2. **Install dependencies**:
   ```powershell
   pip install -r requirements.txt
   ```

3. **Configure your Gemini API key** (choose one option):
   - Copy `.env.example` to `.env` and replace `your_gemini_api_key_here` with your key from [Google AI Studio](https://aistudio.google.com/apikey), **or**
   - Paste your key into the sidebar **Gemini API Key** password field after starting the app.

4. **Run the app**:
   ```powershell
   streamlit run app.py
   ```
