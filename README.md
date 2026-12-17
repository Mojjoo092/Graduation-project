# Smart Study Assistant

Personal Streamlit study assistant configured to use Gemini API in the hosted version.

## Run locally

```bash
pip install -r requirements.txt
streamlit run app.py
```

## Gemini API secret

In Streamlit Community Cloud, open **App settings → Secrets** and add:

```toml
GEMINI_API_KEY = "PASTE_YOUR_KEY_HERE"
```

Never commit API keys, passwords, or personal database files to GitHub.

## Important deployment notes

- This is the Gemini-only hosted code version.
- The original local Ollama version should be kept separately.
- The current SQLite data file is intentionally not included. Configure persistent storage and backups before relying on cloud-hosted user data.
- Email/password authentication has not yet been added to this code package; it must be implemented and tested before exposing the app publicly.
