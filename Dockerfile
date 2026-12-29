# Dockerfile
FROM python:3.12-slim

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV DEBIAN_FRONTEND=noninteractive

# Install system dependencies for PostGIS and GeoDjango
RUN apt-get update && apt-get install -y \
    binutils \
    ca-certificates \
    curl \
    libproj-dev \
    gdal-bin \
    libgdal-dev \
    python3-gdal \
    postgresql-client \
    gettext \
    && rm -rf /var/lib/apt/lists/*

# Install supercronic for container-native scheduled tasks
ARG SUPERCRONIC_VERSION=v0.2.51
RUN arch="$(dpkg --print-architecture)" \
    && case "$arch" in \
        amd64) sha1="1692066e350a88ff4d7d6474fe3c7a6c41ec5e89" ;; \
        arm64) sha1="9d4c2000493215a1898502b2fc2dada3e8ea8c7a" ;; \
        *) echo "Unsupported architecture: $arch" && exit 1 ;; \
    esac \
    && binary="supercronic-linux-${arch}" \
    && curl -fsSLO "https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/${binary}" \
    && echo "${sha1}  ${binary}" | sha1sum -c - \
    && chmod +x "$binary" \
    && mv "$binary" "/usr/local/bin/${binary}" \
    && ln -s "/usr/local/bin/${binary}" /usr/local/bin/supercronic

# Set work directory
WORKDIR /app

# Install uv for fast, reliable package management
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# Install Python dependencies using uv
COPY pyproject.toml requirements.txt ./
RUN uv pip install --system --no-cache -r requirements.txt

# Copy project
COPY . .

# Create media and backup directories
RUN mkdir -p media/places/photos backups

# Collect static files (fingerprinted via ManifestStaticFilesStorage in
# non-DEBUG mode; dummy env vars are only for the build step, no DB needed)
RUN DJANGO_DEBUG=False \
    DJANGO_SECRET_KEY=collectstatic-build-only \
    ALLOWED_HOSTS=localhost \
    GOOGLE_MAPS_API_KEY=collectstatic-build-only \
    DB_NAME=build DB_USER=build DB_PASSWORD=build DB_HOST=localhost \
    python manage.py collectstatic --noinput --clear

# Compile translations
# RUN python manage.py compilemessages

# Expose port
EXPOSE 8000

# Run the application
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3", "--threads", "4", "--timeout", "60", "--graceful-timeout", "30", "--keep-alive", "5", "--max-requests", "1000", "--max-requests-jitter", "100"]
