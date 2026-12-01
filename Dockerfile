# Save Point (FastAPI) for the hosted RAG demo. Runs as a non-root user;
# the SQLite database lives in the /data volume so it survives restarts.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/savepoint

# Runtime packages only: the pinned list minus browser-test and lint tools.
COPY requirements.txt .
RUN grep -viE '^(playwright|pytest|pylint|black|astroid|isort|pyee|greenlet|dill|mccabe|tomlkit)' \
        requirements.txt > /tmp/runtime.txt \
    && pip install --no-cache-dir -r /tmp/runtime.txt

COPY app ./app
COPY studio_tools ./studio_tools

RUN useradd --uid 10001 --no-create-home savepoint \
    && mkdir -p /data && chown savepoint:savepoint /data && chmod 700 /data
USER savepoint

EXPOSE 8000
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
