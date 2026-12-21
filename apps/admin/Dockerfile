# Pinned by tag AND index digest (reproducible rebuilds; docs/ops/dependencies.md).
FROM node:20.20.2-slim@sha256:2cf067cfed83d5ea958367df9f966191a942351a2df77d6f0193e162b5febfc0 AS builder

WORKDIR /app

COPY package*.json ./
# npm ci = install exactly the committed lockfile (patched Next.js + postcss
# override) instead of re-resolving caret ranges on every image build.
RUN npm ci --no-audit --no-fund

COPY . .

ENV NEXT_TELEMETRY_DISABLED=1
ENV API_URL=http://agent:8000
ENV BASE_PATH=/ops
RUN npm run build

FROM node:20.20.2-slim@sha256:2cf067cfed83d5ea958367df9f966191a942351a2df77d6f0193e162b5febfc0

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*

COPY --from=builder /app/.next/standalone ./
COPY --from=builder /app/.next/static ./.next/static

USER node

EXPOSE 3002

HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD curl -f http://localhost:3002/ops || exit 1

CMD ["node", "server.js"]
