# Taking the platform to the cloud

The code doesn't change between your Mac and the cloud. Only configuration and the stand-in components do. Do it in three stages, and run `make test` and `make eval` against each stage before moving on.

## Stage 1: containers on Kubernetes (same code)

1. Push the image from `Dockerfile` to ECR (AWS) or ACR (Azure).
2. Create an EKS or AKS cluster with an `ai-hub` namespace (idp, gateway, registry, rag) and one per domain (`tech-ops`, `clients`, `fincrime`). Leave the web console out: it is a dev tool.
3. One Deployment and Service per container, using the same commands as `docker-compose.yml`. Set the `*_URL` environment variables to the in-cluster service names.
4. Put the gateway behind an internal load balancer only. Use a NetworkPolicy so model endpoints and MCP servers accept traffic **only from the gateway**: this is what stops domains bypassing the hub.
5. Move secrets (`PLATFORM_JWT_SECRET`, the five agent secrets, `ANTHROPIC_API_KEY`, `AI_FACTORY_API_KEY`) to Secrets Manager / Key Vault or HashiCorp Vault via the CSI driver.
6. Mount the audit log on a persistent volume, then ship it to immutable storage (S3 Object Lock / Azure immutable Blob).
7. The monitoring agents were built for a laptop. In a cluster:
   - `host-monitor` reports its own pod, so point it at node metrics instead (Prometheus node exporter, or CloudWatch / Azure Monitor) behind the same MCP tools.
   - `docker-monitor` must not mount a Docker socket in production. Keep its Kubernetes skill and give `k8s-mcp` a ServiceAccount with a read-only ClusterRole (`get`, `list` on pods, nodes, namespaces, deployments; nothing on Secrets or ConfigMaps), and install `kubectl` in its image.
   - Local-model support (Ollama, LM Studio) is for the laptop; in the cloud, in-house models sit behind `AI_FACTORY_URL`.

## Stage 2: swap stand-ins for managed services

| Stand-in | AWS | Azure | Where to change |
|---|---|---|---|
| Dev IdP | Keycloak on EKS (token exchange enabled) or Cognito | Entra ID on-behalf-of flow | `hub/identity`, `hub/common/security.py` (verify RS256 via JWKS) |
| In-house model | vLLM or NVIDIA NIM on GPU node group | vLLM or NIM on GPU node pool | `AI_FACTORY_URL` in `.env` (already supported) |
| External model | Bedrock (Claude) | Azure AI Foundry | Add a provider class in `hub/gateway/providers.py` |
| Agent framework | LangGraph agents as they are | LangGraph agents as they are | None: `docker_agent.py` shows LangGraph using the gateway as its chat model and tools |
| RAG index | OpenSearch Service or Elastic Cloud | Azure AI Search or Elastic | Replace `HybridIndex` with an Elasticsearch client; keep the entitlement filter as a query filter |
| Workflow journal | Temporal | Temporal | Replace `hub/workflow/durable.py`; the step/compensation pattern is the same |
| Policy rules | OPA sidecar or Verified Permissions | OPA sidecar | Move `PolicyEngine` checks into Rego; keep the same inputs |
| Quotas, approvals | ElastiCache Redis / DynamoDB | Azure Cache for Redis / Cosmos DB | `hub/gateway/app.py` |
| Logs and traces | OpenTelemetry to Elastic or CloudWatch/X-Ray | OpenTelemetry to Elastic or Azure Monitor | Add the OTel SDK; trace ids already propagate via `x-trace-id` |

## Stage 3: regions and residency

- Deploy one **cell** (hub data plane + in-house models + RAG index) per jurisdiction that requires localisation.
- Keep **policy and config global** (one git repo), and enforcement regional.
- Add a `region` attribute to data classifications and models in `config/platform.yaml`, and extend `PolicyEngine.allowed_models` to match on it.
- Keep audit logs and traces in-region too; only aggregated, non-identifying metrics leave.

## CI/CD

1. On every pull request: `pytest`, then start the platform and run `python -m hub.evaluation.harness`. Block the merge if it exits 1.
   - The gate runs 43 cases in 8 categories (answer quality, access control, residency, prompt injection, PII, human approval, write-action safety, poisoned content), and `pytest` fails if a category that applies to a use case has no case.
   - Run it once per model you allow (`--model ai-factory`, `--model claude`) to compare before switching a use case to a new model.
   - Container and Kubernetes cases need LangGraph; skip them where it isn't installed with `--skip container-usage --skip k8s-usage`.
2. Treat prompts, model versions, tool definitions and domain config as versioned artefacts: any change reruns the gate.
3. Domain teams own their `config/domains/*.yaml` and `data/eval/*.yaml` through CODEOWNERS; the platform team owns `config/platform.yaml` and `hub/`.
