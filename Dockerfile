FROM node:24-alpine AS assets
WORKDIR /ui
COPY budget/receipt_ui/package*.json ./
RUN npm ci --omit=optional --ignore-scripts --no-audit --no-fund

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
LABEL org.opencontainers.image.source="https://github.com/joshiparth1000/actual-budget-processor"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN pip install --no-cache-dir uv==0.10.4 && uv sync --frozen --no-dev --no-cache --python /usr/local/bin/python && mkdir /data && chown 10001:10001 /data
COPY budget/*.py budget/contract.json ./budget/
COPY budget/integrations/*.py ./budget/integrations/
COPY budget/receipt_ui/*.js budget/receipt_ui/*.html budget/receipt_ui/*.css ./budget/receipt_ui/
COPY --from=assets /ui/node_modules/pdfjs-dist/legacy/build/pdf*.min.mjs ./budget/receipt_ui/node_modules/pdfjs-dist/legacy/build/
COPY --from=assets /ui/node_modules/heic-to/dist/csp/heic-to.js ./budget/receipt_ui/node_modules/heic-to/dist/csp/
COPY --from=assets /ui/node_modules/pdfjs-dist/LICENSE ./budget/receipt_ui/licenses/pdfjs.txt
COPY --from=assets /ui/node_modules/heic-to/LICENSE ./budget/receipt_ui/licenses/heic-to.txt
USER 10001:10001
EXPOSE 8080
CMD ["python","-m","budget.main"]
