"""The offline simulator: a deterministic, labelled stand-in model. No model is called.

It answers in-process with the same OpenAI-shaped responses a hosted provider returns, so
experiment runs, the investigator and the demo exercise the real request and parsing code without
a network or an API key. Every call it serves is recorded with provider "simulator".

Models:
- any name (default "offline-simulator"): echoes the request's distinctive terms; no reasoning;
- "scripted-analyst": a scripted tool-calling fixture that drives the investigator through its
  tools (inspect, propose, finish). It does not emulate LLM reasoning.
"""

import json
import re
from typing import Any, Dict, Final, List

import httpx

SIMULATOR: Final = "simulator"
DEFAULT_MODEL = "offline-simulator"
SCRIPTED_ANALYST = "scripted-analyst"


def sim_tokens(text: str) -> int:
    """The simulator's own tokenizer: about 4 tokens per 3 words. Exact for the simulator."""
    return max(len(text.split()) * 4 // 3, 1)


def answer(messages: List[Dict[str, Any]]) -> str:
    user = " ".join(str(m.get("content") or "") for m in messages if m.get("role") == "user")
    context = " ".join(str(m.get("content") or "") for m in messages if m.get("role") == "system")
    terms = ", ".join(list(dict.fromkeys(re.findall(r"[A-Za-z_]{5,}", user)))[:5])
    sources = sorted(set(re.findall(r"^\[([\w./-]+\.\w+)\]$", context, re.MULTILINE)))
    text = f"[offline simulator: no model was called] Request terms: {terms or 'none'}."
    if sources:
        text += f" Context supplied from: {', '.join(sources)}."
    return text


def analyst_message(messages: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The scripted analyst's next assistant message, from the tool results so far."""
    outputs = [json.loads(message["content"]) for message in messages if message.get("role") == "tool"]
    overview = next((item for item in outputs if item.get("evidence_ref") == "comparison"), None)

    def call(name, arguments, index=1):
        return {"id": f"scripted-{len(outputs)}-{index}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)}}

    if overview is None:
        return {"role": "assistant", "content": None, "tool_calls": [call("inspect_comparison", {})]}
    if len(outputs) == 1:
        calls = []
        if overview["case_ids"]:
            calls.append(call("inspect_case", {"case_id": overview["case_ids"][0]}))
        prompt = overview["configuration"]["baseline"]["system_prompt"] or "Answer accurately and briefly."
        if (overview["can_propose_prompt_experiment"]
                and prompt != overview["configuration"]["candidate"]["system_prompt"]):
            calls.append(call("propose_experiment", {"system_prompt": prompt,
                "rationale": "Measure whether returning to the baseline instructions removes additional input cost while preserving the explicit case evaluator."}, 2))
        if calls:
            return {"role": "assistant", "content": None, "tool_calls": calls}
    metrics = overview.get("metrics")
    text = (f"Measured cost per request changed by {metrics['cost_per_request_usd']['delta_percent']}%. "
            f"The calculated policy status is {overview['policy']['status']}.") if metrics else "The comparison is inconclusive; inspect the evidence notes before deciding."
    return {"role": "assistant", "content": None, "tool_calls": [call("finish_investigation", {
        "summary": "Scripted demo investigation using the supplied economic evidence.",
        "findings": [{"text": text, "evidence": ["comparison"]}],
        "hypotheses": ["A prompt change can alter input usage; the proposed run is needed to measure its impact."],
        "next_steps": ["Run the proposed experiment if available, compare it against the original baseline, and inspect paired quality."],
    })]}


def _respond(request: httpx.Request) -> httpx.Response:
    if request.method != "POST" or not request.url.path.endswith("/chat/completions"):
        return httpx.Response(404, json={"error": {"message": "the simulator serves chat completions only"}})
    body = json.loads(request.content)
    messages = body.get("messages") or []
    model = body.get("model") or DEFAULT_MODEL
    prompt = " ".join(str(m.get("content") or "") for m in messages)
    if model == SCRIPTED_ANALYST:
        message, finish = analyst_message(messages), "tool_calls"
        output = json.dumps(message["tool_calls"])
    else:
        output, finish = answer(messages), "stop"
        limit = body.get("max_tokens")
        if isinstance(limit, int) and limit > 0 and sim_tokens(output) > limit:
            # Like a provider at max_tokens: keep what fits and report finish_reason "length".
            words = output.split()
            while len(words) > 1 and sim_tokens(" ".join(words)) > limit:
                words.pop()
            output, finish = " ".join(words), "length"
        message = {"role": "assistant", "content": output}
    usage = {"prompt_tokens": sim_tokens(prompt), "completion_tokens": sim_tokens(output)}
    usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
    return httpx.Response(200, json={"id": "simulated", "object": "chat.completion", "model": model,
                                     "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                                     "usage": usage})


def transport() -> httpx.MockTransport:
    """An httpx transport that serves chat completions from the simulator, in-process."""
    return httpx.MockTransport(_respond)
