
# Tests must never reach real or rate-limited providers: ignore .env and any provider keys/URLs
# in the shell, so LLMClient resolves to the offline simulator unless a test opts in explicitly.
import os as _os

_os.environ["COSTGUARD_NO_DOTENV"] = "1"
for _name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY",
              "OLLAMA_BASE_URL", "GATEWAY_URL"):
    _os.environ.pop(_name, None)
