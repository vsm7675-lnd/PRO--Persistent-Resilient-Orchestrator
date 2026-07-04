# Runner image used by PRO to execute manifest tasks.
#
# This image is referenced from pro.config.yaml:
#   sandbox:
#     image: pro-runner:latest
#
# It is intentionally minimal and non-root so it pairs safely with the
# hardened flags SecurityProfile emits (--read-only, --cap-drop=ALL, etc.).

FROM python:3.11-slim

# Create a non-root user that matches the SecurityProfile default.
RUN groupadd --gid 65532 pro-runner && \
    useradd --uid 65532 --gid pro-runner --shell /bin/false --create-home pro-runner

# Install only the tools a generic task might need. Keep the image small.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        git \
        jq \
    && rm -rf /var/lib/apt/lists/*

# Install any Python packages your runners will need globally.
# Avoid pinning secrets here; API keys must be passed via -e at runtime.
RUN pip install --no-cache-dir \
        requests \
        pyyaml

# The container is read-only at runtime, so put scratch data under /tmp
# (which is mounted as a tmpfs by SecurityProfile).
WORKDIR /workspace
USER pro-runner:pro-runner

# Default command: do nothing. The referee passes the real command via
# `docker run <image> sh -c "..."`.
CMD ["sh", "-c", "echo 'PRO runner ready'"]
