# Inkling 2 Small on llm-proxy: Tinker Serving, not Together

Date: 2026-12-10
Commits: `07984dc` (Together attempt, PR #270), `676e72d` (Tinker Serving, PR #271)

Thinking Machines' Inkling 2 Small (594B total / 17B active MoE, image input,
tool calling, variable reasoning effort) is now a model group on the proxy:

| group | upstream | context | price / M |
|---|---|---|---|
| `tinker/thinkingmachines/Inkling-2-Small` | `thinkingmachines/Inkling-2-Small:peft:262144:serving` | 256K | $0.30 in, $1.00 out, $0.03 cached |

## Why Tinker and not Together or OpenRouter

The first attempt (#270) used `together_ai/thinkingmachines/Inkling-2-Small`,
which is in litellm's cost map with exactly those prices. It never worked:
the credential in OpenBao is a **Tinker** key (`tml-…`, 73 characters), and
Together answers it with `401 invalid_api_key`. Measured through the deployed
proxy, not inferred:

```
model group 'together_ai/thinkingmachines/Inkling-2-Small' failed with
Together_aiException - {"error":{"message":"Invalid API key provided…"}}
```

Tinker Serving is OpenAI-compatible, so the group rides the `openai/` provider
with an explicit `api_base` (`https://serving.thinkingmachines.dev/prod/oai/api/v1`)
rather than a first-party adapter. The `:serving` suffix is not optional:
`thinkingmachines/Inkling-2-Small` and `…:peft:262144` are both refused with
`400 … Use thinkingmachines/Inkling-2-Small:peft:262144:serving`.

The `openrouter/*` wildcard would also serve the model, and does price it
correctly (litellm resolves the cost through the same-named `together_ai` map
entry — measured `$4.89e-05` for a 65-token call). It was still rejected as the
route: the wildcard contributes no Inkling row to `/model/info`, so OMP's
`discovery: litellm` has nothing to size the context window from. An earlier
note in the investigation claimed the OpenRouter route logs $0; that was wrong
and the config comment was corrected with it.

## Prices live on the deployment

There is no cost-map entry for the `openai/` provider under this id, so the
deployment carries `input_cost_per_token: 3e-7`, `output_cost_per_token: 1e-6`
and `cache_read_input_token_cost: 3e-8`. Without them every call logs $0 and
`litellm_zero_cost_requests_total` (`reason=missing_pricing_key`) fires on an
otherwise healthy proxy. `max_input_tokens`/`max_output_tokens: 262144` are set
for the same reason `/model/info` is the only source OMP discovery reads.

## Credential

`TINKER_API_KEY` in `consumers/data/john2143-com/default/litellm-secrets`. The
misleadingly-named `TOGETHER_API_KEY` field that held the same key was removed
from that object (read-modify-write, values never left the CLI), and the
Deployment needed no edit — `envFrom: secretRef: litellm-secrets` imports every
key in the object (`workloads/llm-proxy/deployment.yaml`).

## The console toggle that gated it (resolved 2026-12-10)

Tinker answers `403` for this model id until the organisation accepts the
Serving Addendum:

```
To use thinkingmachines/Inkling-2-Small:peft:262144:serving, accept the Tinker
Serving Addendum at https://tinker.thinkingmachines.ai/?accept=tinker_serving_addendum
```

The key itself is valid — `GET /models` on the serving base returns `200` with
an empty list (no saved checkpoints on the account, which is expected: base
models are addressable by their `:serving` id, the list is checkpoints).

## Measured

Pre-flight, before the group could answer (these ruled the wrong providers out):

| check | result |
|---|---|
| Together key path (`together_ai/…`) | `401 invalid_api_key` |
| Tinker `GET /models` with the key | `200`, key valid |
| Tinker chat for `…:peft:262144:serving` | `403` Serving Addendum |
| Tinker chat for the bare / `:peft:` ids | `400 … Use …:serving` |
| OpenRouter `thinkingmachines/inkling-2-small` via the proxy | `200`, priced `$4.89e-05` |

Through the deployed group, once the addendum was accepted:

| check | result |
|---|---|
| chat completion | `200`, `pong`, `finish_reason: stop` |
| spend row, 23 prompt + 54 completion tokens | `6.09e-05` = 23·$3e-7 + 54·$1e-6 — the deployment's rates, exactly |
| spend row, 23 prompt + 32 completion tokens | `3.89e-05` |
| `reasoning_effort` minimal / low / medium / high / xhigh / none | `200` for every level; `none` returns `finish_reason: stop` with no reasoning |
| tool calling (`multiply`) | `200`, `finish_reason: tool_calls`, call returned, `reasoning_content` present on the turn |
| base64 `image_url` (64×64 PNG) | `200`, answered `Red` |
| `litellm_zero_cost_requests_total` | no series for this model — pricing resolved, tripwire silent |

Two traps worth recording. First, `usage.cost` in the response body is absent for
this group: the `openai/` provider does not stamp it and `get_model_info` raises
`ModelNotMappedError` for the id. The spend row is still priced correctly,
because the proxy's response-cost calculator reads the deployment's own
`model_info` — `LiteLLM_SpendLogs` is the ground truth, not the response body.
Second, a hand-assembled PNG produced `400 An image in the request could not be
decoded`; a valid one is accepted, so that 400 was the test data, not the
endpoint.

## Client pin

`dotfiles/nixos/modules/omp-config.nix` pins
`tinker/thinkingmachines/Inkling-2-Small` with 256K context, the same prices, and
`compat.requiresReasoningContentForToolCalls: true` — Tinker returns
`reasoning_content` on tool-call turns and documents replaying it, while never
rejecting a turn that omits it, so the round trip is required rather than
synthesised. The effort ladder needs no remap: every level OMP sends is accepted
verbatim.

## What it actually costs

The serving tier, read from Tinker's `serverless.json` (the machine-readable
copy of the pricing page, which is the stable interface): `input $0.30`,
`cached_input $0.03`, `output $1.00` per million tokens at 256K context. The
Training table's row for the same model differs only in its **Train** column
($3.00/M); prefill and sample are identical, and `:peft:262144` there carries no
`:serving` suffix. Nothing here trains — the proxy only posts chat completions,
and per the pricing terms only a training client's forward passes bill at the
training price.

A real spend row, worked through:

| | tokens | rate / M | cost |
|---|---|---|---|
| cached prompt | 85,632 | $0.03 | $0.00256896 |
| uncached prompt | 1,100 | $0.30 | $0.00033000 |
| completion | 99 | $1.00 | $0.00009900 |
| **row** | 86,831 | | **$0.00299796** |

That matches the row's own `cost_breakdown` (`input_cost 0.00289896` +
`output_cost 0.000099`) to the last digit, and the `cache_read_cost` component
(`0.00256896`) is exactly `cached_tokens` at the deployment's
`cache_read_input_token_cost: 3e-8`. Tinker reports
`prompt_tokens_details.cached_tokens`; litellm prices precisely those tokens at
the cached rate, so the $0 spend row that this deployment's explicit pricing
exists to prevent never happens.

Caching carries an agent workload. Across the first 60+ requests — OMP sessions
with ~86K-token prompts — **96.7% of 2.97M prompt tokens were cache hits**,
which puts the blended input rate at ≈$0.039/M rather than $0.30/M, and the
total at $0.144 for the batch.

## The alternative, priced

OpenRouter lists the same model at **$0.15 in / $0.50 out**, cache read also
$0.03, routing to the cheapest of seven providers. On a 98%-cached prompt the
difference is rounding; on thinking-heavy turns it is not: a row with 2,048
uncached prompt tokens and 2,486 completion tokens (2,180 of them reasoning)
costs $0.00575 here and ≈$0.0042 on OpenRouter — 27% less, because output is
half price. Tinker direct buys one pinned provider and a complete `/model/info`
row; OpenRouter buys the cheaper token at the cost of routing across providers
that are not Tinker serving the base weights.

**Decided 2026-12-10 (owner): OpenRouter is not used unless forced.** The
comparison above is kept as the record of what the cheaper price buys and why it
is declined; it is not an option to revisit. Do not add an
`openrouter/thinkingmachines/inkling-2-small` group, and do not retarget this
group at OpenRouter to recover the 27% on output-heavy turns. The wildcard group
that already exists (`openrouter/*`) and the OMP pin on
`openrouter/deepseek/deepseek-v4.1-flash` predate this decision and are left
alone; whether they should be retired too is a separate question, tracked rather
than assumed.

## Still open

- Nothing here covers the nonprod cluster: it reads a separate `nonprod/` KV
  mount that has no `john2143-com/default/litellm-secrets` at all, so this group
  does not reach it.
- Tinker bills no separate cache-*write* rate (the terms discount cache hits and
  say nothing about creation), so `cache_creation_input_token_cost` stays unset
  at 0. If Tinker introduces one, spend silently under-reports by that amount.

## Follow-up: three more Tinker Serving groups (2026-12-10)

After the org accepted the Tinker Serving Addendum (2026-12-10), the same
pattern was applied to the rest of the Serving tier. Same route (`openai/`
provider + `api_base`, `TINKER_API_KEY` from `envFrom`, prices on the
deployment), same `model_info` sizing, same 256K context:

| group | upstream serving id | price / M (in / out / cached) | vision | reasoning levels |
|---|---|---|---|---|
| `tinker/thinkingmachines/Inkling-2-Mini` | `thinkingmachines/Inkling-2-Mini:peft:262144:serving` | $0.15 / $0.50 / $0.015 | yes | `none`,`minimal`,`low`,`medium`,`high`,`xhigh`,`max` (xhigh==max), default `high` |
| `tinker/zai-org/GLM-5.3-Flash` | `zai-org/GLM-5.3-Flash:peft:262144:serving` | $0.60 / $1.40 / $0.12 | no | `low`,`high`,`max`, default `max`, cannot turn off |
| `tinker/deepseek-ai/DeepSeek-V4.1-Flash-1017` | `deepseek-ai/DeepSeek-V4.1-Flash-1017:peft:262144:serving` | $0.35 / $1.40 / $0.035 | no | `low`,`high`,`max`, default `high`, can turn off |

Which builds, and why:

- Serving lists exactly one **DeepSeek V4.1 Flash** build: the `-1017`
  snapshot (`$0.35/$1.40`, text-only). The plain `DeepSeek-V4.1-Flash` row on
  the pricing page ($0.60/$3.60) lives in the Training/sampling table and is
  **not** callable through Serving — installing it was not possible.
- **Inkling 2 Mini** was picked over the free `…:peft:65536:free` tier
  (64K context, rate-limited, `$0`) and over the 1M-sampling allowance on
  paid Mini rows: both are SDK-sampling tiers, not OpenAI-compatible
  endpoints, so the proxy cannot reach them. This group is the Serving Mini
  at 256K, `$0.15/$0.50`.
- **GLM-5.3-Flash** is the only GLM Thinking Machines hosts on Serving; the
  GLM family card says Reasoning+Vision, but Tinker's inference APIs return
  `400` for images on non-Inkling models, so `supports_vision` is not set
  here and the OMP pin declares `input: [text]`.
- Non-Inkling serving models also reject image input with `400`, and
  multi-turn assistant turns should replay `reasoning_content` (both verified
  against the Serving features page, 2026-12-10).

Images remain accepted on the Inkling family (both Small and Mini) as base64
`data:` URLs only, ≤ 20 MiB per image — same as Small.

### Measured (2026-12-10, after PR #277 merged and ArgoCD reported Synced Healthy)

All three groups answer through the deployed proxy with HTTP 200 (`max_tokens: 256`, content `Reply with exactly: ok` unless noted):

| check | result |
|---|---|
| Mini chat completion through the proxy | `200`, content `ok`, `finish_reason: stop` (default effort); at `max_tokens: 16` the visible content came back empty with `finish_reason: length` (reasoning consumed the budget) — same shape as the Small group |
| DeepSeek-1017 chat completion through the proxy | `200`, content `ok`, `finish_reason: stop`, 16 completion tokens at `max_tokens: 16` |
| GLM-5.3-Flash chat completion through the proxy | `200`; at `max_tokens: 16` empty content with `finish_reason: length`, at `max_tokens: 256` content `ok` (default effort `max`; omitted `reasoning_effort` accepted) |
| `reasoning_effort` spot check, Mini `minimal` | `200`, content `ok` (68 completion tokens) |
| `reasoning_effort` spot check, DeepSeek `low` | `200`, content `ok` (16 completion tokens); `high` also `200` |
| `litellm_zero_cost_requests_total` (missing_pricing_key) | not queried (no CLI route to Mimir from the host; the metric has not been seen to move for the Small group since installation) |

Groups appear in proxy `/v1/models` (`tinker/thinkingmachines/Inkling-2-Mini`, `tinker/zai-org/GLM-5.3-Flash`, `tinker/deepseek-ai/DeepSeek-V4.1-Flash-1017`). Rollout measured with `kubectl -n argocd get app llm-proxy` → `Synced Healthy` at `92a7c0a` ~2.5 min after merge; pods recreated from `litellm-76c777dcc-*` to `litellm-55879fff46-*`.

The pre-existing statements in this note about the Serving Addendum being
unaccepted are superseded as of 2026-12-10 (the org accepted it); they are
kept as the record of the gate, not as current state.
