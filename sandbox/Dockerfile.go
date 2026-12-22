# Sandbox for Go cells. The build context holds only gomod/: the module cache, downloaded on the host by
# scripts/run-weave.ps1 -Setup (your git login reaches the private Veeam-Cloud modules; no credential enters the image).
# At run time there is no network, so GOPROXY=off and every module must already be in /gomod.
# The build cache lives in /tmp (the cell's sandbox_tmp sets its size). Same rules as sandbox/Dockerfile.
FROM golang:1.27-bookworm
COPY gomod /gomod
RUN chmod -R a+rX /gomod && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin weave
ENV GOMODCACHE=/gomod GOPROXY=off GOSUMDB=off GOTOOLCHAIN=local GOFLAGS=-mod=readonly \
    GOCACHE=/tmp/gocache GOTMPDIR=/tmp
USER 10001
WORKDIR /work
