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

## Still open

- Prompt caching is billed at $0.03/M upstream and the deployment declares
  `cache_read_input_token_cost: 3e-8`, but no call has yet been observed with
  `cached_tokens > 0`, so the cached rate is priced from Tinker's published
  table rather than from a measured row.
- Nothing here covers the nonprod cluster: it reads a separate `nonprod/` KV
  mount that has no `john2143-com/default/litellm-secrets` at all, so this group
  does not reach it.
