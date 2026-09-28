FROM python:3.12-alpine3.22

ARG TRUFFLEHOG_VERSION=3.97.9
ARG TRUFFLEHOG_SHA256_AMD64=40377e6572495412fb9ba0bc21c9401f73b72f1d2afd11b9931bc4a5ed622866
ARG TRUFFLEHOG_SHA256_ARM64=372c568695d49e53517075b5f74d1ee9a19053f13661d689c7928ee1fc27d705
ARG TARGETARCH

RUN apk add --no-cache "git=~2.49"

COPY --from=ghcr.io/astral-sh/uv:0.12.17 /uv /usr/local/bin/uv

RUN set -eu; \
    apk add --no-cache --virtual .fetch curl; \
    case "${TARGETARCH:-$(uname -m)}" in \
        amd64|x86_64) arch=amd64; sum="$TRUFFLEHOG_SHA256_AMD64" ;; \
        arm64|aarch64) arch=arm64; sum="$TRUFFLEHOG_SHA256_ARM64" ;; \
        *) echo "unsupported architecture: ${TARGETARCH:-$(uname -m)}" >&2; exit 1 ;; \
    esac; \
    archive="trufflehog_${TRUFFLEHOG_VERSION}_linux_${arch}.tar.gz"; \
    curl -fsSL -o "/tmp/$archive" \
        "https://github.com/trufflesecurity/trufflehog/releases/download/v${TRUFFLEHOG_VERSION}/$archive"; \
    echo "$sum  /tmp/$archive" | sha256sum -c -; \
    tar -xzf "/tmp/$archive" -C /usr/local/bin trufflehog; \
    rm "/tmp/$archive"; \
    apk del .fetch; \
    trufflehog --version

RUN adduser -D revisionist
USER revisionist
WORKDIR /home/revisionist/app

ENV UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.12 \
    UV_LINK_MODE=copy \
    PATH=/home/revisionist/app/.venv/bin:$PATH

COPY --chown=revisionist:revisionist pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-install-project

COPY --chown=revisionist:revisionist src ./src
COPY --chown=revisionist:revisionist tests ./tests
COPY --chown=revisionist:revisionist docker ./docker
RUN uv sync --frozen

CMD ["docker/run.sh"]
