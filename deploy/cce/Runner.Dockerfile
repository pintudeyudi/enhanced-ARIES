# syntax=docker/dockerfile:1
FROM golang:1.26.5-bookworm AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY cmd/ ./cmd/
COPY internal/ ./internal/
COPY pkg/ ./pkg/
ENV CGO_ENABLED=0
RUN go build -trimpath -o /out/aries ./cmd/aries \
    && go build -trimpath -o /out/aries-ssh-client ./cmd/aries-ssh-client \
    && go build -trimpath -o /out/aries-model-replay ./cmd/aries-model-replay \
    && go build -trimpath -o /out/aries-perf ./cmd/aries-perf

FROM debian:bookworm-slim
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
# Official Linux amd64 kubectl, matched to the CCE 1.36 API. No kubeconfig or
# cluster credential is part of this image; the controller uses its scoped SA.
ADD --checksum=sha256:1e9045ec32bea85da43de85f0065358529ea7c7a152eca78154fba5b58c27d82 \
    https://dl.k8s.io/release/v1.36.2/bin/linux/amd64/kubectl /usr/local/bin/kubectl
RUN chmod 0555 /usr/local/bin/kubectl
WORKDIR /app
COPY --from=build --chmod=0555 /out/ /app/bin/
COPY profiles/cloud/ /app/profiles/cloud/
COPY configs/versions.json /app/configs/versions.json
ENV PATH="/app/bin:${PATH}"
ENTRYPOINT ["/app/bin/aries"]
