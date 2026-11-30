# Support-bot suite

A realistic, small workload for the gate: a support assistant for **Fernhill Notes**, a fictional
app whose plans, refund rules and limits are a knowledge base in the system prompt. Each of the
16 cases asks a customer question; `expected_facts` lists the facts a correct answer must state
(each with accepted spellings). The score is the fraction present; a case succeeds at 0.70
(the policy default). `unknown-linux` checks that the bot admits what the knowledge base
does not say.

| File | What |
| --- | --- |
| `baseline.json` | Vertex `gemini-3.5-flash-lite` |
| `candidate.json` | the same cases and prompt on `gemini-3.8-flash` (a "model upgrade" PR) |
| `measured/` | both runs as executed on Vertex AI on 2026-11-30 (provider-reported tokens) |

Gate the measured runs with `examples/pricing_vertex.json` and `examples/policy.json`: **fail**,
ECSO up 15× while quality stays about the same. Measure again with
`python -m costguard execute baseline.json --output base.json` (needs `VERTEX_PROJECT` and
gcloud credentials or Workload Identity), or queue either spec from the Experiments page on GKE.

## In the PR gate

`baseline.json` is the deployed configuration. A pull request that changes it must also commit a
run of the new configuration, measured on Vertex:

    python -m costguard execute examples/support_suite/baseline.json \
        --output examples/support_suite/measured/baseline.json
    python -m costguard verify --spec examples/support_suite/baseline.json \
        --artifact examples/support_suite/measured/baseline.json

The PR gate (`.github/workflows/pr-gate.yml`) checks the run with `verify` (same model, prompt and
case fingerprint, every case ok) and gates it against the base commit's recorded run with
`pricing_vertex.json` and `policy.json`, both taken from the base. A configuration change without
a matching run is inconclusive and blocks the merge. The runs committed here predate the case
fingerprint, so the next change to the spec has to be measured again.
