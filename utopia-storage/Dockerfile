FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UTOPIA_DATA_DIR=/var/lib/utopia UTOPIA_BIND=0.0.0.0 UTOPIA_PORT=8080
WORKDIR /app
COPY server.py /app/server.py
RUN useradd --system --uid 10001 --home-dir /nonexistent utopia && mkdir -p /var/lib/utopia && chown -R utopia:utopia /app /var/lib/utopia
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=20s --timeout=3s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2)"
CMD ["python", "/app/server.py"]
