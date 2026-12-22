# App telemetry: OTLP traces and Prometheus scrapes

Apps report their own telemetry; nothing instruments them from outside. Beyla (eBPF auto-instrumentation) was removed on 2026-12-20 (argo #358) because its uprobes oopsed the kernel, and `kernel.panic_on_oops=1` rebooted the node each time. Do not bring back node-level eBPF instrumentation.

## Traces

- **Path:** app → Alloy OTLP/HTTP (`alloy.observability.svc:4318`) → Tempo. Traefik emits the edge span, so an app that extracts `traceparent` joins the request's edge trace.
- **Turning it on for a workload:** set `OTEL_EXPORTER_OTLP_ENDPOINT` and `OTEL_SERVICE_NAME` on the container. Copy an existing workload; `rg -l OTEL_EXPORTER_OTLP_ENDPOINT workloads/` lists them. The variable is the on/off switch: every instrumented app exports nothing without it.
- **NetworkPolicy:** the observability namespace admits 4318 only from listed sources. Add the workload to the `allow-ingress` rules in `workloads/network-policies/observability.yaml`, or its spans are dropped silently.
- **In the app:** use the OTel SDK and extract the incoming `traceparent` on the server span. Existing patterns:
  - Rust: rots4's `telemetry` crate (`with_http_tracing`) and steam-lobby, which also emits sqlx DB spans
  - TypeScript: john2143.com's `--import` preload
  - Python: frigate-genai's `telemetry.py`
- **Deliberately untraced:**
  - rots-sync data routes (span volume)
  - the rots-web static server (std-only)
  - Odoo
  - the third-party apps that lost Beyla spans: Forgejo, Vikunja, Headscale, SeaweedFS and others. They are covered by Traefik edge spans and their own metrics.
- **Stalwart** is configured in its web admin, not in this repo: Stalwart 0.16 stores telemetry settings in its database. Metrics are pushed over OTLP to Alloy. Its tracer exports spans only at level `debug`.

### Checking that a service joins

Send a request with a known trace id, then fetch that id from Tempo:

```bash
tid=$(head -c16 /dev/urandom | od -An -tx1 | tr -d ' \n'); sid=$(head -c8 /dev/urandom | od -An -tx1 | tr -d ' \n')
# from a pod or a kubectl proxy that can reach the service:
curl -H "traceparent: 00-$tid-$sid-01" http://<svc>.<ns>.svc:<port>/otel-probe
sleep 20
kubectl get --raw "/api/v1/namespaces/observability/services/tempo:3200/proxy/api/traces/$tid" \
  | jq -r '[.. | objects | select(.key? == "service.name") | .value.stringValue] | unique'
```

The list must contain the service's `OTEL_SERVICE_NAME`. Any HTTP status is fine: a 404 still makes a server span.

## Metrics

- **Scrapes** live in `workloads/alloy/values-prod.yaml` (`prometheus.scrape` blocks). Per-pod jobs (anubis, oauth2_proxy, seaweedfs, external_secrets) reuse the shared `discovery.kubernetes "pods"`, so add new per-pod jobs there instead of opening another watch.
- **A target behind a NetworkPolicy** must admit the observability namespace on its metrics port.
- **Token-gated endpoints (Forgejo `/metrics`, Bulwark `/api/metrics`):** each app reads `METRICS_TOKEN` from its own Secret (`default/forgejo-secrets`, `default/bulwark-session`). Alloy reads the same values from `observability/app-metrics-tokens` (ExternalSecret `workloads/secrets/observability-app-metrics-tokens.yaml`, OpenBao `john2143-com/observability/app-metrics-tokens`, keys `forgejo` and `bulwark`).
  - **Rotating a token:** change the app's Secret and the OpenBao key together, then `kubectl -n observability rollout restart ds/alloy`. Alloy reads env only at start.
  - Unauthenticated public requests to either endpoint get 401.
