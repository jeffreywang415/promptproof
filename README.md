# PromptProof Studio

Create ChatGPT-style one-question recommendation mockups for ads.

## Run locally

```bash
python3 server.py
```

Open `http://127.0.0.1:8787/`.

For AI-selected recommendation details, set:

```bash
export OPENAI_API_KEY="your_api_key"
export OPENAI_MODEL="gpt-4o-mini"
python3 server.py
```

## Deploy on Render

1. Push this folder to a GitHub repository.
2. In Render, create a new Blueprint from the repo.
3. Render will read `render.yaml`.
4. Add the `OPENAI_API_KEY` environment variable when prompted.
5. Deploy.

The app serves `index.html` and the scraper endpoint from the same web service:

```text
/api/recommendation-agent
```
# promptproof
