# Mini App ingress (ADR-016): the pinned Tailscale release, its binaries built here so that Go's
# security fixes do not wait for Tailscale (ADR-027), plus Alpine's latest fixes (ADR-017).
# Bump TAILSCALE_VERSION with Tailscale's security bulletins; the image tag follows when published.
FROM --platform=$BUILDPLATFORM golang:1.27-alpine AS build
ARG TARGETOS
ARG TARGETARCH
ARG TAILSCALE_VERSION=1.106.7
# The module proxy checks every download against the Go checksum database.
WORKDIR /src
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    go mod init build && \
    pkg=tailscale.com/cmd && \
    go get "$pkg/tailscale@v$TAILSCALE_VERSION" "$pkg/tailscaled@v$TAILSCALE_VERSION" \
      "$pkg/containerboot@v$TAILSCALE_VERSION" golang.org/x/net@v0.64.0 github.com/pkg/sftp@v1.13.13 && \
    CGO_ENABLED=0 GOOS="$TARGETOS" GOARCH="$TARGETARCH" go build -o /out/ \
      -ldflags="-s -w -X tailscale.com/version.longStamp=$TAILSCALE_VERSION -X tailscale.com/version.shortStamp=$TAILSCALE_VERSION" \
      "$pkg/tailscale" "$pkg/tailscaled" "$pkg/containerboot"

FROM tailscale/tailscale:v1.106.6
COPY --from=build /out/ /usr/local/bin/

# A new OS_REFRESH from deploy.sh re-runs this layer each day.
ARG OS_REFRESH
RUN apk upgrade --no-cache
