Welcome to my New Repo 

# AI Workforce 

A small, self-hosted multi-agent marketing strategy workspace built with FastAPI + CrewAI + OpenAI.

## What this MVP does

- Accepts a business/marketing brief in a browser dashboard.
- Runs three agents in sequence: Researcher, Marketing Analyst, and Campaign Strategist.
- Saves each run and its outputs in a local SQLite database on a persistent Docker volume.
- Shows run status and the three agent outputs in the dashboard.

## Important limitations

- This first version does **not** connect to Meta Ads, Google Ads, TikTok Ads, or live web search.
- Live market research is available when `TAVILY_API_KEY` is configured. The Researcher can then search the web and include source URLs in its evidence memo. Without that key, it must clearly label the lack of live verification. Ad-platform account data is not connected.
- OpenAI API usage is billed separately by OpenAI. The API key is kept server-side.
- Do not expose the app publicly without changing the default dashboard password and enabling HTTPS in Coolify.

## Deploy on Coolify

1. Create a new Git repository and upload the contents of this folder, or connect Coolify to the repository.
2. In Coolify, create a **Docker Compose** resource from that repository.
3. Set the Compose file to `docker-compose.yml`.
4. Add environment variables in Coolify (or provide a `.env` file):
   - `OPENAI_API_KEY` = your OpenAI API key
   - `TAVILY_API_KEY` = your Tavily API key (optional; enables live web research for the Researcher)
   - `OPENAI_MODEL` = `openai/gpt-4.1-mini` (or another CrewAI-compatible OpenAI model you have access to)
   - `APP_USERNAME` = a username of your choice
   - `APP_PASSWORD` = a strong, unique password
   - `SESSION_SECRET` = a random secret string (at least 32 random characters)
   - `COOKIE_SECURE` = `true` when using HTTPS (recommended)
5. In the Coolify resource's **Domains** setting, assign your domain, e.g. `https://ai.example.com`, and route it to container port `8000`.
6. Deploy. Wait for the health check to pass, then open the domain.
7. Sign in with the username and password configured above.

## Local test

```bash
cp .env.example .env
# Edit .env and add your OPENAI_API_KEY, APP_PASSWORD and SESSION_SECRET
docker compose up --build -d
```

Open `http://localhost:8000`.

## Security

- Keep `.env` out of Git. The repository includes `.env.example` with variable names and safe placeholders.
- Use a long unique password.
- Use Coolify HTTPS.
- Restrict access at the proxy/firewall level if this is an internal tool.
- Rotate the OpenAI API key if it is ever exposed.
