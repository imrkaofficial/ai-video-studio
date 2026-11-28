# AI Video Studio V1
Local project foundation. Create/list/delete draft projects, check MySQL and Ollama connectivity. No video generation yet.

PowerShell from project root:
```
Copy-Item docker/.env.example docker/.env
# Edit docker/.env and set unique passwords before first startup.
docker compose -f docker/docker-compose.yml --env-file docker/.env up -d --build
```
Open http://localhost:8085, Swagger http://localhost:8005/api/docs, phpMyAdmin http://localhost:8086 (user studio, password from .env). Development Vite port 5175 is optional (`npm install; npm run dev` in frontend). Nginx serves frontend directly on 8085. If Ollama is unavailable from Docker, quit Ollama, set user environment variable OLLAMA_HOST to 0.0.0.0:11434, restart Ollama, restrict inbound access with Windows Firewall, and retest. No API key required. Do not expose this unauthenticated local prototype to the internet. Stop with docker compose -f docker/docker-compose.yml --env-file docker/.env down (without -v to preserve data). Initial schema is created on startup; formal migrations and editing are future work.

## V2 upgrade
Overlay this source on V1.0.1, keep docker/.env unchanged. Run `docker compose -f docker/docker-compose.yml --env-file docker/.env up -d --build`. The existing database volume is preserved; ai_settings is created automatically. AI Settings, Models and Playground are available in navigation. Model downloads/deletions affect the shared Windows Ollama installation. Keep the application local; no authentication yet. Provider and base URL remain environment-managed. No video rendering yet.
