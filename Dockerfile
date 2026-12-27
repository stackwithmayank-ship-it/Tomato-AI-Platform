# Container image recipe for Tomato AI Platform services (gateway, control, workers, migrate).
# Installs the Python package in a slim Python 3.12 container, switches to a non-root user,
# and defaults to running Alembic migrations followed by Uvicorn on $PORT (or 8000).
FROM python:3.12-slim
WORKDIR /srv
COPY . .
RUN pip install --no-cache-dir .
RUN useradd -r app
USER app
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port ${PORT:-8000} --no-access-log"]
