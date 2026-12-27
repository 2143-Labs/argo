# BTCPay Server with the Monero plugin. Built by .github/workflows/btcpay-image.yml into
# registry.ts.2143.me/2143-labs/btcpay:sha-<commit>.
# The plugin is compiled here because its GitHub releases carry no binaries.
# Both images are multi-arch index digests.
FROM mcr.microsoft.com/dotnet/sdk:10.0@sha256:20ea3ff66cb468380b277c332b64cf816a385e44179a11f43fbd9385de4b0f60 AS plugin
# v1.5.0. The plugin compiles against the BTCPay submodule this commit names.
ARG PLUGIN_COMMIT=0419a1e2677df18d1ee32339dd3c6bde4e9c0fd4
WORKDIR /src
RUN git clone -q https://github.com/btcpay-monero/btcpayserver-monero-plugin . \
 && git checkout -q "$PLUGIN_COMMIT" \
 && git submodule update -q --init --recursive --depth 1 \
 && dotnet publish Plugins/Monero -c Release -o /out/BTCPayServer.Plugins.Monero \
 && test -f /out/BTCPayServer.Plugins.Monero/BTCPayServer.Plugins.Monero.dll

FROM docker.io/btcpayserver/btcpayserver:2.5.1@sha256:ca65f20a6802520c3d1494242f5c47d46f33ace8109352468e34af24559cb4ce
# BTCPay loads plugins from its data volume: the Deployment's init container copies this there.
COPY --from=plugin /out/ /opt/plugins/
