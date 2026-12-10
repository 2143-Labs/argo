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

## Blocked on a console toggle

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

| check | result |
|---|---|
| Together key path (`together_ai/…`) | `401 invalid_api_key` |
| Tinker `GET /models` with the key | `200`, key valid |
| Tinker chat for `…:peft:262144:serving` | `403` Serving Addendum |
| Tinker chat for the bare / `:peft:` ids | `400 … Use …:serving` |
| OpenRouter `thinkingmachines/inkling-2-small` via the proxy | `200`, priced |

Not yet measured: a successful completion through the new group. That is gated
by the addendum above, and lands in a follow-up once it is accepted.

## Still unverified

- Whether Tinker Serving accepts the `reasoning_effort` that OMP sends for the
  `litellm` provider type, and whether assistant tool-call turns need
  `reasoning_content` round-tripped the way DeepSeek does. The OMP pin therefore
  sets no effort ladder and no reasoning-content requirement
  (`dotfiles/nixos/modules/omp-config.nix`).
- Whether images are accepted: Tinker takes `image_url` parts as base64 data
  URLs only, which decides whether the OMP pin's `input: [text, image]` is
  honest for agent traffic.
