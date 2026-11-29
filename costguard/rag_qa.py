"""
CostGuard RAG Q&A over the project's own docs and code, and a measured retrieval-depth experiment.

`CostGuardRAGBot.ask()` retrieves chunks and asks the LLM client. With a `CaseRecorder` it records
the retrieval step and the model call, so a suite of questions becomes an ExecutionArtifact.
`profile_rag_devops_workload()` runs the same suite at top_k=2 (baseline) and top_k=8 (candidate)
and gates the pair with the ECSO engine. Every number comes from the runs, none is hard-coded.
Offline, the model is the labelled `simulator` provider; its prices are illustrative.
"""

import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from time import monotonic
from typing import Any, Dict, List, Optional

from costguard.economics import ComparisonDetails, compare_artifacts
from costguard.execution import ExecutionArtifact
from costguard.hook import ArtifactRecorder, CaseRecorder
from costguard.llm import LLMClient, LLMMessage, default_llm_client
from costguard.models import ComparisonPolicy, PricingCatalog
from costguard.observability import tracer


@dataclass
class DocumentChunk:
    chunk_id: str
    source_file: str
    content: str
    token_count: int


def _estimate_tokens(text: str) -> int:
    return max(len(text.split()) * 4 // 3, 1)


class LocalSemanticRetriever:
    """Dependency-free lexical retriever: Jaccard overlap between query and chunk word sets."""

    def __init__(self):
        self.chunks: List[DocumentChunk] = []

    def add_document(self, source_file: str, content: str, chunk_size: int = 150):
        words = content.split()
        for i in range(0, len(words), chunk_size):
            text = " ".join(words[i:i + chunk_size])
            self.chunks.append(DocumentChunk(
                chunk_id=f"{source_file}#chunk_{i // chunk_size}",
                source_file=source_file, content=text, token_count=_estimate_tokens(text),
            ))

    @staticmethod
    def _tokenize(text: str) -> set[str]:
        return set(re.findall(r"\w+", text.lower()))

    def retrieve(self, query: str, top_k: int = 3) -> List[tuple[DocumentChunk, float]]:
        query_terms = self._tokenize(query)
        scored = []
        for chunk in self.chunks:
            terms = self._tokenize(chunk.content)
            overlap = len(query_terms & terms)
            union = len(query_terms | terms) or 1
            scored.append((chunk, overlap / union))
        scored.sort(key=lambda item: (-item[1], item[0].chunk_id))
        return scored[:top_k]


DEFAULT_SYSTEM_PROMPT = ("You are CostGuard's technical assistant. Answer accurately and concisely using "
                         "only the retrieved project context.")


class CostGuardRAGBot:
    """Answers questions about CostGuard using retrieved project documents."""

    DOCUMENTS = ("README.md", "VISION.md", "costguard/economics.py", "costguard/investigation.py")

    def __init__(self, repo_root: Path | None = None, client: LLMClient | None = None):
        self.retriever = LocalSemanticRetriever()
        self.repo_root = repo_root or Path(__file__).resolve().parent.parent
        self.client = client or default_llm_client
        for relative in self.DOCUMENTS:
            path = self.repo_root / relative
            if path.exists():
                self.retriever.add_document(Path(relative).name, path.read_text(encoding="utf-8", errors="ignore"))

    def ask(self, question: str, top_k: int = 2, recorder: Optional[CaseRecorder] = None,
            system_prompt: str = DEFAULT_SYSTEM_PROMPT, **llm_options) -> Dict[str, Any]:
        with tracer.start_trace("rag_codebase_qa", metadata={"question": question, "top_k": top_k}) as trace:
            started = monotonic()
            with tracer.start_span("semantic_retrieval", kind="retrieval", attributes={"top_k": top_k}) as span:
                results = self.retriever.retrieve(question, top_k=top_k)
                context = "\n---\n".join(f"[{chunk.source_file}]\n{chunk.content}" for chunk, _ in results)
                span.set_attribute("retrieved_chunks", len(results))
                span.set_attribute("context_tokens_estimate", _estimate_tokens(context))
                span.set_attribute("sources", ", ".join(chunk.source_file for chunk, _ in results))
            retrieval_step = None
            if recorder is not None:
                retrieval_step = recorder.record_step(
                    kind="retrieval", name="lexical_top_k",
                    latency_ms=Decimal(str(round((monotonic() - started) * 1000, 4))),
                    tags={"top_k": str(top_k), "chunks": str(len(results))},
                )
            messages = [
                LLMMessage(role="system", content=f"{system_prompt}\n\nRetrieved context:\n{context}"),
                LLMMessage(role="user", content=question),
            ]
            response = self.client.chat_completion(messages=messages, recorder=recorder, **llm_options)
            if recorder is not None and retrieval_step and recorder.steps:
                recorder.steps[-1].parent_step_id = retrieval_step
            return {
                "question": question,
                "top_k": top_k,
                "retrieved_chunks": len(results),
                "retrieved_tokens": _estimate_tokens(context),
                "sources": [chunk.source_file for chunk, _ in results],
                "context_preview": context[:400],
                "answer": response.content,
                "llm_telemetry": response.to_dict(),
                "trace_id": trace.trace_id,
            }


# A small evaluation suite: each question names the document that should be retrieved.
RAG_SUITE = [
    ("gate-verdict", "How does the comparison decide pass, fail or inconclusive?", "economics.py"),
    ("missing-usage", "What happens when calls have missing or estimated token usage?", "economics.py"),
    ("investigator-tools", "Which tools can the economic investigator call?", "investigation.py"),
    ("investigator-budget", "How is the investigator's model call budget and spend limited?", "investigation.py"),
    ("ecso-definition", "What is the effective cost per successful outcome?", "README.md"),
    ("product-questions", "What questions should the product answer about workloads?", "VISION.md"),
]
RAG_EVALUATOR = "retrieval-hit:v1"

# Illustrative prices for the offline simulator (it has no real price list).
RAG_PRICING = PricingCatalog(
    version="illustrative-simulator-2026",
    source="illustrative: offline simulator priced like a small hosted model",
    entries=[{"provider": "simulator", "model": "offline-simulator",
              "input_per_million_usd": Decimal("0.15"), "output_per_million_usd": Decimal("0.60")}],
)
RAG_POLICY = ComparisonPolicy(max_ecso_increase_percent=Decimal("20"), max_cost_increase_percent=Decimal("25"))


def measure_rag(top_k: int, *, name: str, bot: CostGuardRAGBot | None = None,
                pricing: PricingCatalog = RAG_PRICING, system_prompt: str = DEFAULT_SYSTEM_PROMPT,
                **llm_options) -> ExecutionArtifact:
    """Run the RAG suite at one retrieval depth and record it as an ExecutionArtifact."""
    bot = bot or CostGuardRAGBot()
    recorder = ArtifactRecorder(suite_id="rag-codebase-qa", name=name, pricing=pricing,
                                configuration={"top_k": str(top_k), "retriever": "jaccard",
                                               "system_prompt": system_prompt})
    for case_id, question, expected_source in RAG_SUITE:
        with recorder.case(case_id) as case:
            result = bot.ask(question, top_k=top_k, recorder=case, system_prompt=system_prompt, **llm_options)
            case.score(Decimal(1 if expected_source in result["sources"] else 0), RAG_EVALUATOR)
    return recorder.artifact()


# The checked-in workload configuration that CI measures on both sides of a pull request.
WORKLOAD_FIELDS = {"top_k", "system_prompt", "provider", "model", "max_tokens", "temperature"}


def measure_workload(config: Dict[str, Any], *, name: str,
                     pricing: PricingCatalog = RAG_PRICING) -> ExecutionArtifact:
    unknown = set(config) - WORKLOAD_FIELDS
    if unknown:
        raise ValueError(f"unknown workload fields: {sorted(unknown)}")
    options = {key: config[key] for key in ("provider", "model", "max_tokens", "temperature") if key in config}
    return measure_rag(int(config.get("top_k", 2)), name=name, pricing=pricing,
                       system_prompt=config.get("system_prompt", DEFAULT_SYSTEM_PROMPT),
                       allow_simulator_fallback=False, **options)


def profile_rag_devops_workload(policy: ComparisonPolicy = RAG_POLICY, *, monthly_requests: int = 250_000,
                                pricing: PricingCatalog = RAG_PRICING, **llm_options) -> Dict[str, Any]:
    """Measure top_k=2 vs top_k=8 on the same suite and gate the change."""
    bot = CostGuardRAGBot()
    baseline = measure_rag(2, name="rag-top-k-2 (baseline)", bot=bot, pricing=pricing, **llm_options)
    candidate = measure_rag(8, name="rag-top-k-8 (candidate)", bot=bot, pricing=pricing, **llm_options)
    report: ComparisonDetails = compare_artifacts(baseline, candidate, pricing, policy, monthly_requests)
    return {"report": report, "baseline": baseline, "candidate": candidate}


if __name__ == "__main__":
    profile = profile_rag_devops_workload()
    report = profile["report"]
    print(report.model_dump_json(indent=2))
