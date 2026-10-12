FROM python:3.12-slim AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --prefix=/install .

FROM python:3.12-slim
LABEL org.opencontainers.image.source="https://github.com/drsmin/naver-calendar-mcp" \
      org.opencontainers.image.description="Unofficial MCP server for Naver Calendar (CalDAV)" \
      org.opencontainers.image.licenses="MIT"
COPY --from=build /install /usr/local
RUN useradd --create-home --uid 10001 app && mkdir -p /data && chown app:app /data
USER app
ENV NCM_HOST=0.0.0.0 \
    NCM_PORT=8000 \
    NCM_STATE_DIR=/data \
    PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3); sys.exit(0)" || exit 1
ENTRYPOINT ["naver-calendar-mcp"]
CMD ["--transport", "http"]
