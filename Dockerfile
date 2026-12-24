FROM node:24-alpine AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml constraints.txt README.md LICENSE ./
COPY bungalow/ bungalow/
# The versions the suite ran on (constraints.txt), whatever is newest today.
RUN pip install --no-cache-dir -c constraints.txt .
# main.py resolves web/dist relative to the working directory.
COPY --from=web /web/dist web/dist
# M8.10: glibc keeps freed multi-megabyte blocks (the data URLs and JSON
# of an image-bearing send) in the heap by default — measured: ~2.6× a
# send's stored bytes stayed resident after its reply. A fixed mmap
# threshold hands blocks over 1 MiB straight back to the kernel on free,
# and a zero trim threshold returns the heap's top at once.
ENV MALLOC_MMAP_THRESHOLD_=1048576 MALLOC_TRIM_THRESHOLD_=0
EXPOSE 8000
# --timeout-graceful-shutdown makes the shutdown drain REACHABLE at all:
# without it uvicorn waits unboundedly for open connections
# before firing lifespan shutdown, and a send holds its POST open for the
# whole generation — so on SIGTERM mid-generation with a client attached the
# drain never ran and Docker's stop grace SIGKILLed the process. At the 3s
# mark uvicorn cancels the request-handler tasks (subscribers only — the
# generation task is hub-owned and survives to be drained); the accepted
# trade-off is that clients attached at shutdown miss the `cancelled`
# terminal event and refetch on reconnect — the drain guarantees DB
# integrity, not delivery. Budget: 3s here + the 5s shutdown waits + the
# 5s drain bound (streamhub.WIND_DOWN_TIMEOUT_S) + client close must fit
# inside the container stop grace — compose.yml sets stop_grace_period above that sum.
CMD ["uvicorn", "--factory", "bungalow.main:create_app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "3"]
