ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY http_sql_server.py /app/http_sql_server.py
COPY config/db.json.example /app/config/db.json.example

EXPOSE 8787 8788

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import sys, urllib.request; resp = urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=5); sys.exit(0 if resp.status == 200 else 1)"

CMD ["python3", "/app/http_sql_server.py", "--host", "0.0.0.0", "--port", "8787"]