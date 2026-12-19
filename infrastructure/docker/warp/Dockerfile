# Optional Cloudflare WARP egress for yt-dlp (ADR-014): wgcf registers, wireproxy serves SOCKS5.
# Both are built here: their releases lag behind Go's security fixes (ADR-027).
FROM --platform=$BUILDPLATFORM golang:1.27-alpine AS build
ARG TARGETOS
ARG TARGETARCH
# The module proxy checks every download against the Go checksum database.
WORKDIR /src
RUN --mount=type=cache,target=/go/pkg/mod --mount=type=cache,target=/root/.cache/go-build \
    go mod init build && \
    go get github.com/ViRb3/wgcf/v2@v2.3.1 github.com/windtf/wireproxy/cmd/wireproxy@v1.1.3 \
      github.com/andybalholm/brotli@v1.2.7 github.com/klauspost/compress@v1.20.2 golang.org/x/net@v0.64.0 && \
    export CGO_ENABLED=0 GOOS="$TARGETOS" GOARCH="$TARGETARCH" && \
    go build -ldflags='-s -w' -o /out/wgcf github.com/ViRb3/wgcf/v2 && \
    go build -ldflags='-s -w -X main.version=v1.1.3' -o /out/wireproxy github.com/windtf/wireproxy/cmd/wireproxy

FROM alpine:3.22

RUN set -eu; \
    apk add --no-cache ca-certificates; \
    adduser -D -u 10002 warp; \
    mkdir -p /data; \
    chown warp:warp /data

COPY --from=build /out/wgcf /out/wireproxy /usr/local/bin/
COPY entrypoint.sh /entrypoint.sh
RUN chmod 0755 /entrypoint.sh

# Alpine fixes; a new OS_REFRESH from deploy.sh re-runs this layer each day (ADR-017).
ARG OS_REFRESH
RUN apk upgrade --no-cache

USER warp
WORKDIR /data
ENTRYPOINT ["/entrypoint.sh"]
