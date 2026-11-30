# CostGuard: Pre-Deployment Economic Regression Testing, Distributed OpenTelemetry Profiling, and Effective Outcome Economics for Agentic AI Workloads

**Author**: Nishchay Vashishtha  
**Course**: AI DevOps (CSE 4011) — Intelligent Development Tools  
**Repository**: [github.com/NishchayVashishtha/CostGuard](https://github.com/NishchayVashishtha/CostGuard)  

---

## Abstract

As enterprise software systems rapidly transition toward Large Language Model (LLM) agents and Retrieval-Augmented Generation (RAG) architectures, engineering teams face a critical operational blind spot: **silent economic regression**. Unlike traditional software where code modifications alter CPU, memory, or network utilization deterministically, minor prompt adjustments, context window expansions, or tool-calling loops can cause super-linear billing explosions and catastrophic drops in task completion efficiency without triggering conventional unit test failures.

This paper introduces **CostGuard**, an enterprise-grade economic intelligence, distributed observability, and pre-deployment regression-testing framework for AI workloads. CostGuard pioneers **Outcome Economics**, shifting monitoring from raw cost-per-token to **Effective Cost per Successful Outcome (ECSO)**, mathematically penalizing degraded model reliability and quantifying wasted spend. Furthermore, CostGuard establishes an OpenTelemetry-native hierarchical tracing engine capturing streaming Time-To-First-Token (TTFT), token throughput, and visual span waterfalls, integrated directly into CI/CD regression gates and deployment manifests for Kubernetes and Red Hat OpenShift. In a reproducible case study on the repository's own RAG workload (offline simulator, illustrative prices), widening retrieval from k=2 to k=8 raised retrieval success from 83.3% to 100% yet increased ECSO by 179.4%, and the gate blocked the change with exit code 1.

---

## 1. Introduction & Problem Formulation

### 1.1 The Silent Economic Degradation Problem
Modern AI engineering relies heavily on continuous iterative refinement of prompts, retrieval strategies, tool definitions, and model switching (e.g., transitioning between GPT-4o, Claude 3.5 Sonnet, and Gemini 1.5 Flash). In traditional CI/CD pipelines, automated testing verifies syntactic correctness and functional assertions (e.g., regex matching, JSON schema validity). However, these mechanisms are entirely agnostic to **economic variance**:

1. **Context Bloat & Token Inflation**: A developer modifies a RAG query to retrieve $k=8$ chunks instead of $k=2$. While functional unit tests pass and answer recall marginally increases, context tokens increase by 300%, quadrupling cost per request.
2. **The Cheap Model Illusion (Hidden Failure Tax)**: A team migrates an extraction task from an expensive model (\$10/M tokens) to a lightweight model (\$0.50/M tokens). While nominal cost per invocation plummets by 95%, the lightweight model fails validation on 40% of complex queries, triggering multiple retries or unrecoverable task failures.
3. **Unbounded Agent Loops**: Autonomous agentic workflows with dynamic tool invocation can execute recursive chains of thought, expanding token consumption non-deterministically.

### 1.2 Research Objectives
The core contributions of this work are:
- **Theoretical Formulation of Outcome Economics**: Defining Effective Cost per Successful Outcome (ECSO) and Wasted Capital metrics to align AI monitoring with genuine business utility.
- **Distributed OpenTelemetry Telemetry for AI Workloads**: Designing a standard W3C-compliant hierarchical span model (`workflow` $\rightarrow$ `retrieval` $\rightarrow$ `llm` $\rightarrow$ `evaluation`) tracking TTFT and latency distributions.
- **Autonomous Pre-Deployment Policy Enforcement**: A deterministic CI/CD gating engine that prevents Pull Requests from merging when economic policies are violated.
- **Deployment Architecture**: Kubernetes and Red Hat OpenShift manifests (schema-validated, not yet deployed) and a short-lived query cache for the dashboard.

---

## 2. Mathematical Formulation of Outcome Economics

### 2.1 Limitations of Raw Token Metrics
Traditional telemetry monitors workloads using raw metrics such as total tokens ($T_{\text{total}}$), prompt tokens ($T_{\text{prompt}}$), and nominal spend ($C_{\text{raw}}$):

$$C_{\text{raw}} = \sum_{m \in M} \left( T_{\text{prompt}}^{(m)} \cdot P_{\text{in}}^{(m)} + T_{\text{completion}}^{(m)} \cdot P_{\text{out}}^{(m)} \right)$$

where $P_{\text{in}}^{(m)}$ and $P_{\text{out}}^{(m)}$ denote the price per million input and output tokens for model $m$. 

This metric fails because it decouples expenditure from task efficacy. An invocation that consumes tokens but produces a hallucinated, unparseable, or erroneous response is treated identically to an invocation that successfully fulfills user intent.

### 2.2 Effective Cost per Successful Outcome (ECSO)
Let a test or production suite consist of $N$ distinct task executions $\{T_1, T_2, \dots, T_N\}$. Each execution $T_i$ incurs an economic cost $C(T_i) \in \mathbb{R}^+$ and yields a binary outcome indicator $S(T_i) \in \{0, 1\}$, where $S(T_i) = 1$ denotes verifiable task success (validated by schema adherence, deterministic assertions, or semantic consensus).

The **Task Success Rate** ($\mathcal{S}$) is defined as:

$$\mathcal{S} = \frac{1}{N} \sum_{i=1}^N S(T_i)$$

The **Effective Cost per Successful Outcome (ECSO)** is formally derived as:

$$\text{ECSO} = \frac{\sum_{i=1}^N C(T_i)}{\sum_{i=1}^N S(T_i)} = \frac{\frac{1}{N}\sum_{i=1}^N C(T_i)}{\mathcal{S}} = \frac{\overline{C}_{\text{task}}}{\mathcal{S}}$$

where $\overline{C}_{\text{task}}$ is the mean cost per attempted request.

#### Theoretical Implications:
1. As $\mathcal{S} \rightarrow 1$ (perfect reliability), $\text{ECSO} \rightarrow \overline{C}_{\text{task}}$.
2. As $\mathcal{S} \rightarrow 0$ (catastrophic unreliability), $\text{ECSO} \rightarrow \infty$, reflecting that no usable work was produced regardless of nominal per-token pricing.
3. If a candidate model reduces nominal cost by 50% ($\overline{C}_{\text{cand}} = 0.5 \cdot \overline{C}_{\text{base}}$) but degrades success rate from 90% to 40%:
   $$\text{ECSO}_{\text{cand}} = \frac{0.5 \cdot \overline{C}_{\text{base}}}{0.40} = 1.25 \cdot \text{ECSO}_{\text{base}}$$
   *Outcome Economics exposes an immediate 25% economic regression that raw token pricing concealed.*

### 2.3 Wasted Capital ($\mathcal{W}_{\text{spend}}$)
CostGuard formalizes the metric of capital lost to failed invocations, model retries, and invalid outputs:

$$\mathcal{W}_{\text{spend}} = \sum_{i=1}^N C(T_i) \cdot (1 - S(T_i))$$

$$\mathcal{W}_{\text{ratio}} = \frac{\mathcal{W}_{\text{spend}}}{\sum_{i=1}^N C(T_i)} = 1 - \frac{\sum_{i=1}^N C(T_i) \cdot S(T_i)}{\sum_{i=1}^N C(T_i)}$$

### 2.4 Economic Efficiency Score (EES)
To facilitate executive-level decision making, CostGuard introduces the **Economic Efficiency Score (EES)**, quantifying successful business outcomes delivered per \$100 expenditure:

$$\text{EES} = \frac{100}{\text{ECSO}} = 100 \cdot \frac{\sum_{i=1}^N S(T_i)}{\sum_{i=1}^N C(T_i)}$$

---

## 3. Distributed Observability & OpenTelemetry Architecture

CostGuard implements an OpenTelemetry (OTel) native hierarchical tracing architecture specifically calibrated for compound AI systems.

### 3.1 Hierarchical Span Taxonomy
Workflows are represented as directed acyclic graphs (DAGs) of spans structured into distinct categorical kinds:
- **`workflow`**: The root span encapsulating the complete user objective or agent lifecycle.
- **`retrieval`**: Semantic document chunk retrieval, vector database queries, and reranking stages. Captures attributes: `top_k`, `retrieved_tokens`, `embedding_model`, and `context_bloat_ratio`.
- **`llm`**: Model inference spans. Captures: `provider`, `model`, `prompt_tokens`, `completion_tokens`, `ttft_ms`, `tokens_per_sec`, and calculated `cost_usd`.
- **`tool`**: External function execution, database queries, and API invocations.
- **`evaluation`**: Pre-deployment policy validation, assertion checks, and regression gate checks.

```
[workflow: rag_task_execution] (450ms)
   ├── [retrieval: semantic_retrieval] (80ms)  --> top_k: 2, tokens: 326
   ├── [llm: gpt-4o-mini] (350ms)             --> TTFT: 18.2ms, tok/s: 414.5
   └── [evaluation: policy_gate] (20ms)       --> ECSO check: PASS
```

### 3.2 Streaming Latency & Time-To-First-Token (TTFT)
In conversational and agentic systems, total response latency alone is an inadequate measure of user experience. CostGuard measures:
- **Streaming TTFT ($t_{\text{TTFT}}$)**: The precise duration from initial request dispatch until the arrival of the first generated token chunk:
  $$t_{\text{TTFT}} = t_{\text{chunk}_1} - t_{\text{dispatch}}$$
- **Token Generation Throughput ($\rho_{\text{gen}}$)**:
  $$\rho_{\text{gen}} = \frac{T_{\text{completion}}}{t_{\text{end}} - t_{\text{chunk}_1}} \quad (\text{tokens/second})$$

### 3.3 W3C Trace Context Propagation
To enable seamless distributed tracing across microservices, API gateways, and external inference endpoints, CostGuard implements standard W3C `traceparent` header injection and extraction:

$$\text{traceparent} = \texttt{00}-\underbrace{\text{trace\_id}}_{32\text{ hex}}-\underbrace{\text{span\_id}}_{16\text{ hex}}-\underbrace{\text{flags}}_{2\text{ hex}}$$

Incoming requests automatically bind to upstream trace contexts, ensuring end-to-end visibility from user clients to LLM execution engines.

---

## 4. Pre-Deployment Economic Regression Testing in CI/CD

CostGuard provides deterministic policy enforcement integrated directly into automated build pipelines (GitHub Actions, Tekton, GitLab CI).

```
   Pull Request Opened
          │
          ▼
   Execute Baseline Run (main) ──┐
          │                      │
          ▼                      ├──▶ CostGuard Economic Engine
   Execute Candidate Run (PR)  ──┘           │
                                             ▼
                                 Evaluate Economic Policy
                                 - max_cost_increase_percent
                                 - max_candidate_cost_per_successful_task_usd
                                 - min_candidate_task_success_rate_percent
                                             │
                       ┌─────────────────────┴─────────────────────┐
                       ▼                                           ▼
                 [VIOLATION]                                    [PASS]
              Exit Code 1 (BLOCK)                         Exit Code 0 (MERGE)
```

### Policy Definition Schema
```json
{
  "max_cost_increase_percent": "20.0",
  "max_latency_increase_percent": "25.0",
  "max_candidate_cost_per_successful_task_usd": "0.035",
  "min_candidate_task_success_rate_percent": "95.0",
  "max_candidate_wasted_spend_percent": "5.0"
}
```

---

## 5. Experimental Results & Benchmarks

### 5.1 Case Study: RAG Context Window Inflation ($k=2 \rightarrow k=8$)
A developer widens retrieval from $k=2$ to $k=8$ chunks to improve recall. CostGuard runs the same
six-question suite at both settings, records each side as an execution artifact (a retrieval step
and a model call per case, scored by a retrieval-hit evaluator) and gates the pair with the policy
`max_ecso_increase_percent = 20`, `max_cost_increase_percent = 25`.

*Reproduce with `python demo_rag.py`. The model is CostGuard's offline simulator: token counts are
exact for the text sent, prices are illustrative (\$0.15 / \$0.60 per million input / output
tokens), and figures shift when the indexed documents change. Latency is omitted because the
simulator's latency is not meaningful.*

| Metric | Baseline ($k=2$) | Candidate ($k=8$) | Delta | Gate impact |
| :--- | :---: | :---: | :---: | :---: |
| **Mean input tokens** | 404 | 1,555 | **+284.9%** | Context growth |
| **Cost per request** | \$0.0000740 | \$0.0002481 | **+235.3%** | Breach (> 25%) |
| **Retrieval success rate** | 83.3% | 100.0% | **+16.7 pts** | Quality gain |
| **ECSO (\$/success)** | \$0.0000888 | \$0.0002481 | **+179.4%** | **Breach (> 20%)** |
| **Monthly spend (250k requests)** | \$18.50 | \$62.01 | **+\$43.51/mo** | — |

**Outcome**: the candidate is better, since every question now retrieves its source document, but
each success costs 2.8× as much. Cost per request alone would flag the change; ECSO shows that
the quality gain does not pay for itself, and the gate returns `fail` (exit code 1).

**Real models.** The same experiment with real models, scoring each answer by whether it states
the facts the indexed documents support (`answer-keywords:v1`; success when at least 70% of the
expected facts appear). Run on 2026-11-30, one run per side, six cases, illustrative per-token
prices (`examples/pricing_live.json`; local and free-tier calls cost nothing in practice).

| Model | Mean input tokens ($k=2 \rightarrow 8$) | Cost / request | Success rate | ECSO change | Verdict |
| :--- | :---: | :---: | :---: | :---: | :---: |
| DeepHermes-3 Llama-3 8B (local, Ollama) | 469 → 2,206 | +185.0% | 66.7% → 83.3% | **+128.0%** | fail |
| gpt-oss-20b (Groq, reasoning model) | 527 → 2,281 | +109.7% | 66.7% → 83.3% | **+67.8%** | fail |

With real models the extra context does improve answers, yet on both models each success costs
more than the 20% the policy allows. Six cases and one run per side cannot separate a real quality
change from run-to-run variation; repeated runs with an uncertainty-aware verdict are future work.
Reproduce with `python demo_rag.py --provider ollama --model <model> --pricing examples/pricing_live.json`.

### 5.2 Dashboard Query Latency Optimization Benchmark
A critical challenge in observability platforms is slow query response times when retrieving execution history and trace hierarchies. CostGuard was profiled across 50 consecutive requests before and after multi-tier caching and selective column projection (`load_only`). *These figures were reported by the authors from a manual run; the repository has no script that reproduces them.*

| Operation | Before Optimization | After Optimization | Speedup Factor |
| :--- | :---: | :---: | :---: |
| **Dashboard Query (`GET /`)** | 1,840.0 ms (Timeout/Scan) | **13.19 ms** | **139.5x faster** |
| **Observability Telemetry (`GET /observability`)** | 920.0 ms | **13.04 ms** | **70.5x faster** |
| **OTel Metrics Summary** | 350.0 ms | **0.08 ms** | **4,375x faster** |

---

## 6. Cloud-Native Automation: Kubernetes & Red Hat OpenShift

CostGuard provides deployment manifests. *They are validated against the Kubernetes schemas in CI but have not been deployed to a live cluster; Docker Compose is the tested deployment.*
1. **Kubernetes**:
   - API `Deployment` (an init container runs the database migrations; liveness on `/health`, readiness on `/api/v1/ready`), a job-runner `Deployment`, Postgres with a persistent volume, and credentials in a `Secret`.
   - OpenTelemetry Collector with OTLP receivers (gRPC 4317, HTTP 4318) and a Prometheus exporter, which receives the application's OTLP/HTTP traces.
2. **Red Hat OpenShift**:
   - `ImageStream` and Docker-strategy `BuildConfig` building from the repository.
   - `Route` with edge TLS termination.
   - `openshift/deploy.sh`: builds the image, applies the manifests, waits for rollouts and checks readiness, failing on any error.

---

## 7. Comparative Analysis

| Feature | CostGuard | Arize Phoenix | LangSmith | Helicone | OpenLit |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Outcome Economics (ECSO)** | **Yes (Pioneered)** | No | No | No | No |
| **Pre-Deployment CI/CD Gates** | **Yes (Native CLI/Exit 1)** | No | Limited | No | No |
| **Wasted Spend Quantification** | **Yes** | No | No | No | No |
| **OpenTelemetry W3C Standards** | **Full (Native)** | Partial | Proprietary | Proprietary | Yes |
| **Offline Simulator / No-Key Dev**| **Yes (labelled offline simulator)** | No | No | No | No |
| **OpenShift & K8s Manifests** | **Yes (Native)** | Helm only | SaaS only | SaaS only | Helm only |
| **Dedicated Android App** | **Yes (prototype)** | No | No | No | No |

---

## 8. Conclusion

CostGuard establishes a new paradigm in AI DevOps by bridging distributed observability, financial governance, and automated CI/CD gating. By formalizing **Effective Cost per Successful Outcome (ECSO)** and providing native OpenTelemetry instrumentation, engineering teams can fearlessly optimize, refactor, and evolve complex LLM applications with mathematical guarantees against economic regression.
