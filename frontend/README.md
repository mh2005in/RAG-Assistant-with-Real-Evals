# RAG Assistant frontend

The Angular 20 web UI for the RAG Assistant: an **Ask** tab for questions and an
**Admin** tab for uploading and evaluating documents. What each tab does, and how
the UI fits the rest of the system, is in the
[root README](../README.md#frontend-angular).

Run everything below from `frontend/` (Node 20+).

| Command | What it does |
| --- | --- |
| `npm install` | Install dependencies |
| `npm start` | Dev server with live reload on <http://localhost:4200> |
| `npm run build` | Production bundle in `dist/`, the one the Docker image serves |
| `npm test` | Component unit specs (Karma) |
| `npm run e2e:install` | Fetch the browser Playwright needs (once) |
| `npm run e2e` | Offline end-to-end suite, with the API stubbed in the browser |
| `npm run e2e:stack` | End-to-end suite against the running Docker Compose stack |

The dev server proxies the API paths to a backend on port 8000
([`proxy.conf.json`](proxy.conf.json)), so start one first: from the repo root,
`docker compose up -d --build`.
