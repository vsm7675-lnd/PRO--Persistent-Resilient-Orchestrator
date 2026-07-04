# Optional: image that packages the PRO CLI itself.
#
# Build:
#   docker build -f Dockerfile.pro -t pro-cli:latest .
# Run:
#   docker run --rm -v %cd%:/project -w /project pro-cli:latest pro init
#
# NOTE: This container cannot itself spawn sibling docker containers unless
# you bind-mount the Docker socket, which weakens isolation. Use this only
# for development/demo convenience, not as the production runner.

FROM python:3.11-slim

WORKDIR /app

# Copy the package and install it.
COPY pyproject.toml .
COPY src/ ./src/
RUN pip install --no-cache-dir -e .

# Make `pro` available as the default command.
ENTRYPOINT ["pro"]
CMD ["--help"]
