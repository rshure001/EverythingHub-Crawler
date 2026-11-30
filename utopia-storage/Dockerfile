FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN pip install --no-cache-dir "psycopg[binary]>=3.2,<4"
COPY utopia-storage/storage_api.py /app/storage_api.py
COPY utopia-storage/control.html /app/control.html
RUN useradd --system --uid 10002 --create-home utopia
USER 10002:10002
EXPOSE 8081
CMD ["python", "/app/storage_api.py"]
