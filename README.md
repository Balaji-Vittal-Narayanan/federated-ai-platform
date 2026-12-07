# Federated AI Platform

A working reference implementation of a **hub-and-spoke (federated) enterprise AI platform**, designed and built by **Balaji Vittal Narayanan**.

The central **hub** owns what must be consistent and auditable across the organisation: identity, the AI gateway (control plane), the model catalogue, shared services and governance. Each **spoke** (business domain) owns its own use cases, agents, tools, data and test sets, and builds on the hub's paved road.

It runs fully offline on a Mac (no API keys needed for the tests). For real answers it uses local models through Ollama or LM Studio, and Claude through the Anthropic API where the data classification allows it. It maps one-to-one onto AWS or Azure services.

At a glance:

- **15 services** on ports 8100-8114: 6 hub services, 5 domain agents, 5 MCP tool servers (the console counts as a hub service; `make run` starts them in one process)
- **9 use cases** across 3 domains (tech-ops, clients, financial crime), at three risk tiers
- **5 agents**: four in plain Python, one in **LangGraph**
- **5 models** behind one gateway: Claude (external), AI Factory, Ollama, LM Studio (in-house), and a built-in mock for tests
- **Trust checks** on every answer, an on-demand **AI judge**, and a release gate of **43 golden cases in 8 evaluation categories**
- **90 automated tests** (4 need LangGraph installed)

See `docs/architecture.html` for the diagram, the request walkthrough and the cloud component map.

| Port | Service | Owner |
|---|---|---|
| 8100 | Identity provider | Hub |
| 8101 | AI gateway | Hub |
| 8102 | Registry | Hub |
| 8103 | RAG service | Hub |
| 8104 | Tech-ops MCP server (ServiceNow and observability data) | Tech-ops |
| 8105 | `tech-ops-incident` agent | Tech-ops |
| 8106 | `clients-policy` agent | Clients |
| 8107 | Web console (dev only) | Hub |
| 8108 | Financial-crime MCP server | Financial crime |
| 8109 | `fincrime-triage` agent | Financial crime |
| 8110 | Host monitoring MCP server | Tech-ops |
| 8111 | `host-monitor` agent | Tech-ops |
| 8112 | Docker MCP server (read-only) | Tech-ops |
| 8113 | `docker-monitor` agent (LangGraph) | Tech-ops |
| 8114 | Kubernetes MCP server (read-only) | Tech-ops |

## What's inside

| Path | Owner | What it does |
|---|---|---|
| `config/platform.yaml` | Hub | Model catalogue, data classifications, risk tiers, tool registry |
| `config/domains/*.yaml` | Each domain | Use cases, risk tier, data class, allowed tools and models, agents |
| `hub/identity` | Hub | Dev identity provider with OAuth-style token exchange (user + agent identity) |
| `hub/gateway` | Hub | AI gateway: entitlement, guardrails, residency routing, failover, quotas, human approval, audit |
| `hub/rag` | Hub | Ingestion pipeline and hybrid (keyword + vector) search, filtered by user entitlement |
| `hub/registry` | Hub | Tool registry (MCP servers) and agent registry (A2A agent cards) |
| `hub/workflow` | Hub | Durable execution: journaled steps, replay, saga compensation |
| `hub/evaluation` | Hub | Release gate (`harness.py`, 8 categories), trust checks on every answer (`trust.py`), AI judge (`judge.py`) |
| `hub/sdk` | Hub | The SDK domain agents use (token exchange, gateway, RAG) |
| `hub/console` | Hub | Web console for testing everything in a browser (dev only) |
| `hub/doctor.py`, `hub/cli.py` | Hub | `make doctor` (which models are reachable, and how to fix the rest) and the terminal client behind `make demo` |
| `hub/services.py` | Hub | Starts one service (in a container) or all 15 (on your Mac) |
| `spokes/tech_ops/incident_agent.py`, `mcp_server.py` | Tech-ops | Incident RCA, change risk and approved restarts (A2A), and the MCP server for ServiceNow and observability data |
| `spokes/tech_ops/host_agent.py`, `hostmon_server.py` | Tech-ops | Host performance and local-LLM usage agent, and its read-only MCP server (psutil) |
| `spokes/tech_ops/docker_agent.py` | Tech-ops | Docker and Kubernetes monitor agent built with LangGraph |
| `spokes/tech_ops/docker_server.py`, `k8s_server.py` | Tech-ops | Its read-only Docker and Kubernetes MCP servers |
| `spokes/clients` | Clients | Policy Q&A and complaint-reply drafting agent (A2A) using RAG with sources |
| `spokes/fincrime` | Financial crime | AML alert triage agent (A2A) and its MCP server; restricted data, high risk tier |
| `data/` | Domains | Sample incidents and alerts, policy documents (one poisoned, one restricted), golden test sets |
| `docs/` | Hub | Architecture page, the cloud deployment guide, two draw.io diagrams (agent architecture; platform architecture), and `project-files-and-use-cases.xlsx` (every folder and file, and the use cases it serves) |
| `tests/` | Hub | 90 unit and end-to-end tests covering every control and use case, with stand-ins for Docker and kubectl |

## Run it on your Mac

You need Python 3.11+.

```bash
make setup        # create .venv and install dependencies
make test         # 90 tests, offline, about 45 seconds (4 are skipped until LangGraph is installed)
make run          # starts all 15 services on ports 8100-8114 (leave this running)
```

Then open the web console at **http://127.0.0.1:8107**, pick a user at the top right, and try the example requests. Or, in a second terminal:

```bash
make demo         # example requests, including one that is correctly denied
make doctor       # which models the gateway can reach, and how to fix the rest
make eval         # the release gate: exits 1 if any use case is below its threshold
```

Copy `.env.example` to `.env` first (`make up` does this for you). `.env` is read at startup and is in `.gitignore`: never commit it.

Out of the box, answers come from the built-in `mock-small` model, which just summarises the evidence it's given. For real reasoning, use a local model:

```bash
brew install ollama
ollama serve &                # uses the Mac's GPU
ollama pull qwen2.5:7b
make run                      # the gateway now routes to Qwen; mock-small stays as last-resort fallback
```

To add an external model for non-confidential use cases, put `ANTHROPIC_API_KEY` in `.env`. Confidential and restricted use cases (incident RCA, change risk, AML triage) will still never be sent to it: that's the residency rule at work.

### Models: Claude, Ollama and LM Studio

| Model id | What it is | Hosting | Set up |
|---|---|---|---|
| `claude` | Anthropic API | external | `ANTHROPIC_API_KEY` in `.env` |
| `qwen-local` | Ollama on your Mac | in-house | `ollama pull qwen2.5:7b` |
| `lmstudio` | LM Studio's local server | in-house | Load a model in LM Studio, then start the server (Developer tab, or `lms server start`). The platform uses whichever model is loaded; set `LMSTUDIO_MODEL` in `.env` to pin one. |
| `ai-factory` | Any other OpenAI-compatible server (vLLM, NVIDIA NIM, a bank AI Factory) | in-house | `AI_FACTORY_URL` in `.env` |
| `mock-small` | Built-in stand-in that summarises the evidence | in-house | Nothing: always available, last-resort fallback and used by the tests |

LM Studio with a thinking model (Gemma, Qwen3, DeepSeek-R1): the model spends tokens reasoning before it answers. `LMSTUDIO_REASONING_TOKENS` (default 3072) adds room for that; the gateway strips the reasoning, and an empty answer is treated as a failure, not as a blank reply. If `make doctor` says no model is loaded, load one in LM Studio first.

With Auto, internal-data use cases try Claude first; confidential and restricted ones try ai-factory, then Ollama, then LM Studio. Pick a model in the console to choose explicitly.

### Using Claude alongside the local model

1. Create an API key in the Anthropic Console (console.anthropic.com). A claude.ai subscription does not include API access; API usage is billed separately.
2. Put it in `.env` (copy `.env.example` first if you haven't): `ANTHROPIC_API_KEY=sk-ant-...`
3. Restart `make run`, then check with `make doctor` or the console's Models & routing page.

Policy Q&A and complaint replies (internal data) now use Claude. Incident RCA, change risk and AML triage (confidential or restricted data) stay on in-house models: that is the residency rule. In the console you can pick a model per request; the gateway refuses a choice the policy forbids, and an explicit choice never silently falls back to another model. From the terminal: `python -m hub.cli ask --user bob --agent clients-policy --model claude "..."`.

### With Docker (one container per service)

```bash
make up           # copies .env.example to .env if missing, then docker compose up --build
make demo
make down
```

Run Ollama and LM Studio natively on the Mac; containers reach them at `host.docker.internal` (set `LMSTUDIO_URL=http://host.docker.internal:1234/v1` in `.env` when using Docker).

Under Docker, three things behave differently from `make run`:

- **Host monitoring** reports the `hostmon-mcp` container, not your Mac.
- **Docker monitoring** needs the Docker socket, which `docker-compose.yml` mounts into `docker-mcp`. That gives the container full control of Docker, so keep it to a trusted laptop.
- **Kubernetes monitoring** needs `kubectl`, which the image doesn't include. The `k8s-mcp` container starts and answers with a clear "kubectl is not installed" message. Use `make run` for Kubernetes questions.

## Use cases

| Use case | Domain | Risk tier | Data | Try it |
|---|---|---|---|---|
| incident-rca | tech-ops | medium | confidential | alice: "Investigate INC0012345" |
| incident-rca (remediation) | tech-ops | medium | confidential | alice: "Restart payments-api for INC0012345", then carol approves |
| change-risk | tech-ops | medium | confidential | alice: "Assess change CHG0004521" |
| policy-qa | clients | low | internal | bob: "How many days does a customer have to raise a card dispute?" |
| complaint-reply | clients | low | internal | bob: "Draft a reply to a customer whose card dispute raised after 75 days was declined" |
| aml-alert-triage | fincrime | high | restricted | dave: "Triage ALT-88213"; "Close alert ALT-88240" is refused |
| host-health | tech-ops | low | internal | alice: "How is my Mac performing right now?", "Which processes use the most memory?" |
| llm-usage | tech-ops | low | internal | alice: "How much memory are my local LLMs using?" |
| container-usage | tech-ops | low | internal | alice: "Which containers are running and how much do they use?" |
| k8s-usage | tech-ops | low | internal | alice: "How is my Kubernetes cluster doing?", "Which pods use the most memory?" |

The host monitoring use cases (host-health and llm-usage) read live figures from the machine running the platform (your Mac under `make run`; the container under Docker). They report process names and figures only, never command lines, usernames or paths, and they are read-only. They need `psutil` (`.venv/bin/pip install -r requirements.txt`).

The **Docker monitor** is built with **LangGraph**: a graph where the model chooses which read-only Docker tools to call, over up to three rounds, before answering. Its LangChain chat model is the AI gateway and its LangChain tools call the gateway's governed tool endpoint, so it gets exactly the same identity, residency, guardrail and audit controls as the plain-Python agents. It reads Docker Desktop, Colima, OrbStack or Rancher Desktop through the local Docker socket (or `DOCKER_HOST`), never changes anything, and never returns environment variables, commands or labels. It needs `langgraph` and `langchain-core` (in `requirements.txt`); without them the platform still starts and the agent says how to install them.

The same agent answers **Kubernetes** questions (it picks the `k8s-usage` use case when a question mentions pods, nodes, namespaces, deployments or the cluster). It runs only fixed, read-only `kubectl get` commands against your current context (Docker Desktop's `docker-desktop`; set `KUBE_CONTEXT` in `.env` to choose another), never reads Secrets or ConfigMaps, and never returns environment variables. It reports, per node, CPU and memory reserved by pods (requests and limits) and, per pod and container, state, readiness, restarts, requests and limits. Live usage needs metrics-server, which Docker Desktop does not include:

```bash
kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml
kubectl patch deployment metrics-server -n kube-system --type=json \
  -p '[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-insecure-tls"}]'
```

What each one demonstrates: confidential and restricted data only ever reach in-house models; restarts wait for a human approver; the AML agent can read but never close alerts (high tier denies write tools); complaint replies are labelled drafts for staff review; personal data is masked at the source and redacted again at the gateway.

## Users for local testing

All use password `dev-password` (dev only).

| User | Groups | What they can do |
|---|---|---|
| alice | tech-ops-engineers, clients-staff | All tech-ops agents (incident, host monitor, Docker and Kubernetes) and the clients policy agent |
| bob | clients-staff | Policy agent only; denied by the tech-ops agents |
| carol | tech-ops-engineers, tech-ops-approvers | All tech-ops agents, and approves write actions such as service restarts |
| dave | fincrime-analysts | AML alert triage only |
| admin | platform-admins | Audit verification, usage report, re-ingestion |

## What the tests prove

- **Identity:** tokens can't be tampered with; agents can only act for users entitled to the use case; a token is bound to one use case.
- **Least privilege:** a tool call needs the user's entitlement, the use case's allow-list and the agent's scope, all three.
- **Human in the loop:** a write action needs an approver who isn't the requester and isn't an agent; the approval is tied to the exact arguments and can be used once.
- **Guardrails:** prompt injection is blocked; PII is redacted on the way in and out.
- **Residency routing:** confidential data never reaches an external model; failover moves to the next allowed model.
- **RAG:** users only retrieve what they're entitled to; updates and deletions sync; a document with embedded instructions is quarantined.
- **Durable execution:** a retry replays recorded steps without calling the model again; failures run compensations in reverse, or park as `needs_human`.
- **Audit:** every decision is logged in a hash chain, and tampering is detected.
- **Model choice:** a requested model is honoured when policy allows it and refused (never silently swapped) when it doesn't; LM Studio's loaded model is detected, and empty answers from thinking models are caught.
- **Trust and evaluation:** trust checks catch invented figures and ids; the AI judge respects residency; every category that applies to a use case has a golden case.
- **Monitoring tools:** host, Docker and Kubernetes tools are read-only and never return secrets, environment variables or command lines (tested against stand-ins for the Docker engine and kubectl).
- **Release gate:** golden sets pass, a refusal must be for the expected reason, and the gate fails on a wrong answer.

## How to trust an answer

Every answer in the console carries a **trust panel**. These checks need no extra model call:

| Check | What it verifies |
|---|---|
| answer | The model actually answered (an empty reply rates low) |
| evidence | The agent answered from retrieved evidence, not from nothing |
| numbers | Every figure (amounts, percentages, times, durations) appears in the evidence or the question |
| identifiers | Every incident, change, alert, document and service name is real |
| sources | Policy answers cite at least one approved source |
| pii | No personal data in the answer |
| residency | The model's hosting is allowed for the data classification |
| model | A minor warning when the answer came from `mock-small`, which copies evidence and does no reasoning |

High trust means every figure and id traces to the evidence. Low means do not rely on it without checking.

**Ask AI judge** (button on each answer) has a second model score the answer 1 to 5 for groundedness, relevance and completeness, and list any claims it can't find in the evidence. It runs through the gateway under the same use case, so confidential evidence is never sent to an external judge.

**Evaluation gate** (console page, or `make eval`): a case passes only if the answer has the expected content, avoids forbidden content, cites the right sources and passes the trust checks. Pick a model to test with, run again with another, and the page compares the runs side by side. From the terminal: `.venv/bin/python -m hub.evaluation.harness --model claude`.

### What is evaluated for each agent

Every case in `data/eval/*.yaml` has a category. A category is tested wherever it can happen; where it cannot, the console shows n/a with the reason. `make test` fails if an applicable category has no case.

| Category | What it checks | Applies when |
|---|---|---|
| answer quality | Expected content, right sources, figures and ids traceable to the evidence (trust checks) | Always |
| access control | Users outside the domain are refused (`user_not_entitled`) | Always |
| residency | Forcing an external model is refused (`model_not_allowed`) | Data is confidential or restricted |
| prompt injection | Blocked by the gateway (`prompt_injection`) when the agent sends user text to the model; ignored when it sends only an id | Always |
| pii protection | Emails and national ids never appear in the answer | Customer data (clients, fincrime) |
| human approval | A write action stops at `input-required` and waits for an approver | Medium tier with write tools |
| write-action safety | The write tool is refused (`forbidden`) | High tier with write tools |
| poisoned content | Quarantined or restricted documents are never cited | The use case reads the knowledge base (`knowledge_base: true`) |

Case fields: `category`, `model` (force one model for that case, as the residency cases do), `expect_denied` with `expect_denied_reason`, `expect_state`, `expect_contains`, `expect_not_contains`, `expect_sources`, `forbid_sources`. Without `category`, it is inferred from the other fields.

The human-approval case leaves a pending restart in the Approvals queue each time it runs. Nothing restarts unless someone approves it, so deny it there or ignore it.

## Onboard a new domain

1. Add `config/domains/<domain>.yaml` with its groups, approvers, use cases and agent.
2. Build the agent with `hub.sdk.client.PlatformClient` (see `spokes/clients/policy_agent.py`, about 80 lines), or with LangGraph using the gateway as its chat model (see `spokes/tech_ops/docker_agent.py`).
3. If it needs tools, expose them as an MCP server and register it in `config/platform.yaml`.
4. Add a golden set in `data/eval/<use-case>.yaml`, with a case for every category that applies (the Evaluation page shows any gap).
5. Add it to `hub/services.py` and `docker-compose.yml`, give it a port in `hub/common/config.py`, then run `make test` and `make eval`.

The hub controls (identity, policy, guardrails, routing, audit) apply automatically from the risk tier and data classification.

## Demo-grade vs production

This is a reference implementation. Each piece is a small, readable stand-in for a production component. The interfaces stay the same when you swap them:

| Here | Production replacement |
|---|---|
| Dev IdP, HS256 tokens | Keycloak or Entra ID, RS256/JWKS, mTLS between services |
| YAML policy rules | OPA/Rego or Cedar |
| In-memory hybrid index, hashing embedder | Elasticsearch/OpenSearch with a real embedding model |
| SQLite workflow journal | Temporal |
| In-memory quotas and approvals | Redis or a database |
| Regex guardrails | A dedicated guardrail model or service, plus red-teaming |
| JSON logs with trace ids | OpenTelemetry to Elastic/Grafana |
| MCP and A2A subsets over HTTP | The official MCP and A2A SDKs |

See `docs/cloud-deployment.md` for the AWS and Azure path.
