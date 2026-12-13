ARG BASE_IMAGE=python:3.13.13-slim
FROM ${BASE_IMAGE}
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MEDINS_DB=/data/jobs.sqlite3 OPENBLAS_NUM_THREADS=1
COPY requirements*.txt ./
RUN pip install --no-cache-dir -r requirements-server.txt && mkdir /data && chown 10001:10001 /data
COPY medins/ medins/
COPY schema/ schema/
COPY server/ server/
USER 10001:10001
HEALTHCHECK --interval=15s --timeout=5s --retries=4 CMD ["python", "-c", "from server.jobs import healthy; exit(not healthy())"]
CMD ["python", "-m", "server.worker"]
