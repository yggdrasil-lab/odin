# Odin: AI Orchestration Stack

Odin is the lean 5-service AI routing, decision-gating, scheduled ops, and vault search stack for the Yggdrasil home server ecosystem. It runs in Docker Swarm on the Gaia host.

Interactive engineering, planning, coding, and vault curation run natively inside Antigravity IDE (`Court of Odin` specialists). The legacy `hermes-agent`, `mnemosyne`, and `docker-socket-proxy` services have been retired.

---

## Services

| Service | Image | Purpose |
|---------|-------|---------|
| muninn-db | postgres:16-alpine | LiteLLM PostgreSQL database |
| muninn | ghcr.io/berriai/litellm-database:main-latest | API proxy: routes role aliases with spend observability and fallbacks |
| jev-shim | custom (jev-shim/Dockerfile) | OpenAI-compatible shim for TypeSafe Jev System One decision gates |
| ops | custom (ops/Dockerfile) | Standalone scheduled job runner (`executive-briefing`, `daily-briefing`, `topic-watch`, `backlog-triage`) |
| qmd | custom (qmd/Dockerfile) | Containerized QMD hybrid vault search over read-only `second-brain/` mount |

External web search (`poseidon_searxng`) and stealth browser (`poseidon_camofox`) services run in the Poseidon stack and are consumed over `aether-net` via `SEARXNG_URL` and `CAMOFOX_URL`.

## Architecture

```mermaid
graph TD
    subgraph External ["External"]
        Browser[Web Browser]
        Discord[Discord REST API]
    end

    subgraph Host ["Gaia Host Storage"]
        Obsidian["Obsidian Vault"]
        OpsState["Ops State<br>/opt/odin/ops"]
        QmdState["QMD Cache/Config<br>/opt/odin/qmd"]
    end

    subgraph Aether ["aether-net (Ingress & Cross-Stack)"]
        Traefik[Traefik]
        Poseidon["Poseidon Services<br>(searxng, camofox)"]
    end

    subgraph Internal ["internal (Overlay)"]
        Muninn[Muninn Proxy]
        MuninnDB[(Muninn DB)]
        JevShim[Jev Shim]
        Ops[Odin Ops Runner]
        Qmd[QMD Search]
    end

    Browser -->|HTTPS| Traefik
    Traefik -->|muninn.DOMAIN| Muninn

    Muninn --> MuninnDB
    Muninn -->|System One| JevShim
    Muninn -.->|Cloud API| Gemini
    Muninn -.->|Safety Net| DeepSeek

    Ops -->|API| Muninn
    Ops <-->|rw| Obsidian
    Ops <-->|rw| OpsState
    Ops -->|search/browser| Poseidon
    Ops -->|REST| Discord

    Qmd -->|ro| Obsidian
    Qmd <-->|rw| QmdState
```

Two networks: `aether-net` (external, shared with Traefik and Poseidon) and `internal` (isolated overlay).

---

## Scheduled Ops Jobs (`ops/run_job.py`)

Invoke jobs inside `odin_ops` with `python3 /app/ops/run_job.py <job> [--dry-run]`:

- `executive-briefing` (`--host-telemetry-stdin`): morning executive summary across Eir, Kratos, Plutus, Chronos, Odysseus, and Gaia Swarm telemetry.
- `daily-briefing` (`--host-telemetry-stdin`): recovery directive and standup commit triage via Muninn (`jev-decision` / `app-synthesize`).
- `topic-watch`: weekly sweep across the 5 Vault watchlists with materiality triage and Discord Forum thread routing.
- `backlog-triage`: monthly read-only review scoring `second-brain/02-efforts/backlog/*/_*.md` against `second-brain/01-areas/*.md` via Muninn `jev-decision`, writing `second-brain/03-journals/reviews/YYYY-MM-Backlog-Triage.md` without moving, archiving, or deleting any effort.

---

## LLM Backend (Muninn)

Role-named aliases are defined in `config/muninn/config.yaml.template` using YAML anchors (`&gemini_38_flash`, `&gemini_35_flash_lite`, `&flash`, `&pro`):

- `agent-loop`: general fast tier on Gemini 3.8 Flash -> DeepSeek V4-Flash
- `agent-delegate`: reasoning tier on Gemini 3.8 Flash -> DeepSeek V4-Pro
- `app-synthesize`: homelab synthesis on Gemini 3.8 Flash -> DeepSeek V4-Flash
- `gemini-4-hydrogen`: Plutus receipt vision on Gemini 3.8 Flash -> Gemini 3.5 Flash-Lite -> DeepSeek V4-Flash
- `compress`: summarization tier on Gemini 3.5 Flash-Lite -> DeepSeek V4-Flash
- `memory-extract`: extraction alias on Gemini 3.8 Flash -> DeepSeek V4-Flash
- `agent-monitor` / `jev-decision`: TypeSafe Jev System One scoring and binary gating via `jev-shim`

Muninn caps Gemini API spend at USD 35/30d inside USD 40/mo Google Developer Program credits before failing over to DeepSeek.

---

## Accessing Odin

- **Muninn Dashboard**: `https://muninn.DOMAIN/ui` (LiteLLM observability).

---

## Deploying

Prerequisites: required GitHub Actions secrets and variables configured (validated in `.github/workflows/deploy.yml`).

```bash
# Direct (from Swarm manager)
docker stack deploy -c docker-compose.yml odin

# Remote trigger
gh workflow run deploy --repo yggdrasil-lab/odin
```

The deploy workflow runs on the self-hosted `gaia` runner. Pushes to `main` auto-trigger deployment and verify convergence for `odin_muninn`, `odin_jev-shim`, `odin_ops`, and `odin_qmd`.

---

## Details

Full documentation with service deep-dives, deployment pipeline, and pitfalls: see the Odin Stack reference in the vault under `04-references/systems/Odin/Odin Stack.md`.
