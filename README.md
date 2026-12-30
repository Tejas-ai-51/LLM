# LLM Gateway

One place to route, cache and track every AI request. Pick a model (Gemini or Groq) or let the smart router decide. Every request is logged for cost, token and latency analytics, and similar questions are answered from a semantic cache instead of paying for a new API call.

Built solo as a full-stack portfolio project: FastAPI + PostgreSQL backend, vanilla HTML/JS frontend.

---

## Features

- **Multi-provider chat**: Google Gemini and Groq (Llama 3.3 70B) behind one `/chat` endpoint
- **Smart router**: rule-based routing. Code-related messages go to Groq, long or complex messages go to Gemini, short general questions go to the fastest option. Users can also pick a provider manually.
- **Semantic cache**: each message is embedded with Gemini embeddings and compared by cosine similarity to earlier questions. Above the threshold (0.90), the stored answer is returned with no LLM call and no cost.
- **Usage and cost tracking**: every request logs provider, input/output tokens, latency, estimated cost and cache hit or miss
- **Analytics dashboard**: per-user dashboard (looked up by email or username) with provider split, cumulative cost, latency, tokens and cache performance
- **Public platform stats**: homepage strip showing total requests, tokens, users, spend and cache savings across all users
- **Token visualizer**: type text and see it split into colored tokens with live counts (uses a real tokenizer, see the note below)
- **Authentication**: register and login with email format validation, password rules, hashed passwords and JWT sessions
- **Conversations**: ChatGPT-style sidebar with named conversations, star/pin, rename, download as `.txt`, share (copy to clipboard) and delete

---

## Architecture

```mermaid
flowchart TD
    A[Browser: index / chat / analytics] -->|JWT in Authorization header| B[FastAPI backend]
    B --> C{Semantic cache lookup}
    C -->|similarity >= 0.90| D[Return cached answer, cost = 0]
    C -->|miss| E{Smart router}
    E -->|code / short| F[Groq - Llama 3.3 70B]
    E -->|long / complex| G[Gemini]
    F --> H[(PostgreSQL on Neon)]
    G --> H
    D --> H
    H --> I[Analytics dashboard]
```

### Request flow for `/chat`

1. Verify the JWT and find or create the conversation
2. Save the user message
3. Embed the message (Gemini embeddings) and compare it to the cache
4. On a hit, return the cached answer and log it as `$0`
5. On a miss, route to a provider (manual choice or auto), call it, log tokens, latency and cost, save the reply and add the pair to the cache

---

## Tech stack

| Layer | Technology |
|---|---|
| Backend | Python, FastAPI, Uvicorn |
| Database | PostgreSQL (Neon free tier) via `psycopg2` with connection pooling |
| LLM providers | Google Gemini (`google-genai`), Groq (`groq`) |
| Auth | PBKDF2-HMAC-SHA256 password hashing, JWT (`PyJWT`) |
| Tokenizer | `tiktoken` |
| Frontend | Vanilla HTML/CSS/JS, Chart.js |

---

## Project structure

```
LLM/
├── main.py            # FastAPI app: auth, chat, router, cache, analytics endpoints
├── requirements.txt
├── notepad.env        # secrets (NOT committed, see Setup)
├── index.html         # landing page: model cards, platform stats, analytics lookup
├── chat.html          # login/signup + chat interface with conversation sidebar
└── analytics.html     # per-user dashboard + token visualizer
```

---

## Setup (Windows)

**Prerequisites:** Python 3.11+, a free [Neon](https://neon.tech) Postgres project, a [Gemini API key](https://aistudio.google.com) and a [Groq API key](https://console.groq.com).

```bash
# 1. Create and activate a virtual environment
python -m venv venv
venv\Scripts\activate

# 2. Install dependencies
pip install -r requirements.txt
```

**3. Create `notepad.env` next to `main.py`:**

```
GEMINI_API_KEY=your_gemini_key
GROQ_API_KEY=your_groq_key
DATABASE_URL=postgresql://user:password@host.neon.tech/dbname?sslmode=require
```

`JWT_SECRET` is generated automatically on first run and appended to this file.

```bash
# 4. Run the backend
uvicorn main:app --reload
```

**5.** Open `index.html` in your browser (for example `file:///D:/LLM/index.html`). The frontend calls the backend at `http://127.0.0.1:8000`. Tables are created automatically on startup.

**Never commit `notepad.env`.** Add it to `.gitignore` together with `venv/` and `__pycache__/`.

---

## API overview

| Method | Endpoint | Auth | Purpose |
|---|---|---|---|
| POST | `/auth/register` | no | Create an account and return a JWT |
| POST | `/auth/login` | no | Log in and return a JWT |
| POST | `/chat` | yes | Send a message (cache, then router or provider) |
| GET | `/conversations` | yes | List the user's conversations |
| GET | `/conversations/{id}/messages` | yes | Messages of one conversation |
| PUT | `/conversations/{id}` | yes | Rename or pin |
| DELETE | `/conversations/{id}` | yes | Delete a conversation |
| GET | `/logs?identifier=` | no | Usage logs, optionally filtered by email or username |
| GET | `/cache/stats?identifier=` | no | Cache hit rate and savings |
| GET | `/stats/global` | no | Platform-wide totals |
| POST | `/tokenize` | no | Token breakdown for the visualizer |
| GET | `/health` | no | Backend status and key check |

Interactive docs are available at `http://127.0.0.1:8000/docs` while the server is running.

---

## Design decisions and known limitations

Stated up front so nothing here is a surprise.

- **Email verification is not implemented.** Signup is instant. Real verification needs an email service that can send to arbitrary addresses: Gmail App Passwords were unavailable, Resend's free tier only delivers to the account owner without a verified domain, and SMS OTP (for example Twilio) costs money per message. A production deployment would add a verified sending domain.
- **Neon free tier cold starts.** The database sleeps after a few minutes of inactivity, so the first request after idle can take a few extra seconds. Connection pooling removes the per-query connection overhead.
- **Semantic cache search is done in Python.** Embeddings are stored as JSON text and compared with cosine similarity in application code. This is fine at small scale. At scale it should move to `pgvector` or a vector database such as Qdrant.
- **Token counts come in two flavors.** Counts in the analytics charts come from each provider's real API response. The token visualizer uses OpenAI's `cl100k_base` tokenizer as an illustration, because Gemini and Groq use their own tokenizers and the exact splits differ slightly.
- **Costs are estimates**, based on fixed per-1K-token rates in `main.py`. Embedding calls are not included in the cost figures.
- **Analytics lookup is by identifier, not login.** Anyone who knows a username or email can view that user's usage dashboard. A production version would require authentication for per-user analytics.
- **Routing is rule-based** (keywords and message length), not learned.
- **CORS is open (`*`)** and the JWT is stored in `localStorage`. This is acceptable for local development and should be tightened (specific origins, `httpOnly` cookies) before a public deployment.

---

## Roadmap

- Deploy live (backend host plus static frontend) with a verified email domain for OTP
- Role-based access control and organization-level analytics
- `pgvector` for the semantic cache, plus cache expiry and invalidation
- Streaming responses and Markdown/code rendering in chat
- Rate limiting, budget alerts and automatic fallback between providers
- More providers (OpenAI, Claude, local models via Ollama)