FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY garmin ./garmin
COPY collector ./collector
# `python -m collector migrate` applies these from /app/migrations.
COPY migrations ./migrations

# Bind-mounted at run time from ./data and ./raw, so the compose path takes its
# ownership from the host. These copies only keep an ad-hoc `docker run` as the
# default UID working.
RUN mkdir -p /data /app/raw && chown 1000:1000 /data /app/raw

ENTRYPOINT ["python", "-m", "collector"]
CMD ["--help"]
