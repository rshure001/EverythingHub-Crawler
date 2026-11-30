FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UTOPIA_DATA_DIR=/data
WORKDIR /app
COPY server.py /app/server.py
RUN useradd --system --uid 10001 --home-dir /nonexistent utopia && mkdir -p /data && chown -R utopia:utopia /data
USER 10001:10001
EXPOSE 8080
CMD ["python","/app/server.py"]
