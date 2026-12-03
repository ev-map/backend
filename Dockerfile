FROM python:3.14-slim

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /uvx /bin/

RUN apt-get update && apt-get install -y \
    gdal-bin \
    libgdal-dev \
    libpq-dev \
    build-essential \
    supervisor \
    git \
    less \
    --no-install-recommends \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install dependencies
COPY pyproject.toml uv.lock MANIFEST.in ./
RUN uv sync --locked --no-dev --no-install-project

# Copy code and install the project
COPY src/ ./src/
RUN uv sync --locked --no-dev --no-editable

COPY docker/supervisord.conf /etc/

ENV DJANGO_SETTINGS_MODULE=evmap_backend.settings

# Expose port
EXPOSE 8000

# Run migrations and start server
CMD .venv/bin/python -m django migrate && \
    .venv/bin/python -m django collectstatic --noinput && \
    .venv/bin/python -m django setup_data_sources && \
    supervisord -n -c /etc/supervisord.conf
