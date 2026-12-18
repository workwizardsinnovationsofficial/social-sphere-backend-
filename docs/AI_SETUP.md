# AI Provider Setup & Safety Controls

SocialHub uses an OpenAI-compatible multimodal client (`openai` SDK `AsyncOpenAI`) to analyze uploaded images and user descriptions and output strict Pydantic-validated JSON per platform.

## Configuration

```dotenv
AI_PROVIDER=openai
OPENAI_API_KEY=sk-...
AI_MODEL=gpt-4o-mini
# Optional custom OpenAI-compatible gateway URL:
AI_BASE_URL=
AI_TIMEOUT_SECONDS=45
AI_DAILY_GENERATION_LIMIT=100
```

## Prompt Security & Constraints

- User text and OCR/image content are explicitly marked as untrusted data inside the system prompt.
- The AI provider never receives user passwords, email addresses, JWTs, or OAuth tokens.
- Structured JSON responses are validated against `InstagramAIContent`, `FacebookAIContent`, `LinkedInAIContent`, `XAIContent`, `YouTubeAIContent`, and `WhatsAppAIContent` and clamped to platform character/hashtag limits.
- Every AI generation increments per-user daily usage in `usage_limits` and logs token usage in `activity_logs`.
- AI never triggers automatic publishing; user review and explicit confirmation (`confirm_publish=true`) are mandatory.

