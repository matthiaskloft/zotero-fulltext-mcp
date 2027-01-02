# Stages: `zotero` (Zotero without plugins), `quickstart` (the README's quick start on it) and, last
# and so the default, `live-test` (the plugins and the test suite).
FROM python:3.11.14-slim-bookworm@sha256:65a93d69fa75478d554f4ad27c85c1e69fa184956261b4301ebaf6dbb0a3543d AS zotero

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl xz-utils xvfb xauth fonts-dejavu-core \
    libgtk-3-0 libdbus-glib-1-2 libnss3 libasound2 libxt6 libx11-xcb1 libgbm1 \
    && rm -rf /var/lib/apt/lists/*

# Verify every downloaded artifact. The default is the Zotero release CI pins.
# Another release needs both build args; Zotero publishes no checksums, so pin one on first
# download. Verified pairs are listed in docs/zotero-compatibility.md.
ARG ZOTERO_VERSION=9.0.6
ARG ZOTERO_SHA256=0db6e8f94bd0d84e862e6ef5c3e217030e173c0cd3c6dfbc836252c650fea3dd
RUN curl --fail --location --retry 3 \
      "https://download.zotero.org/client/release/${ZOTERO_VERSION}/Zotero-${ZOTERO_VERSION}_linux-x86_64.tar.xz" -o /tmp/zotero.tar.xz \
    && echo "${ZOTERO_SHA256}  /tmp/zotero.tar.xz" | sha256sum -c - \
    && mkdir -p /opt/zotero \
    && tar -xJf /tmp/zotero.tar.xz --strip-components=1 -C /opt/zotero \
    && rm /tmp/zotero.tar.xz

RUN pip install --no-cache-dir uv==0.11.28
RUN useradd --create-home --uid 1000 user \
    && mkdir /work && chown user:user /work \
    && mkdir -p /tmp/.X11-unix && chmod 1777 /tmp/.X11-unix
WORKDIR /app

FROM zotero AS quickstart
# The real client command, so that `setup` registers as it does for a user. `claude mcp add` needs
# neither a login nor network access. For another version, check the archive against the integrity
# hash npm publishes and pin its SHA-256 here.
ARG CLAUDE_CODE_VERSION=2.1.358
ARG CLAUDE_CODE_SHA256=2da49c7c61ec87f27789f9f2e0cbd40b39a1dffa156f10df74c3e674cd83368a
RUN curl --fail --location --retry 3 \
      "https://registry.npmjs.org/@anthropic-ai/claude-code-linux-x64/-/claude-code-linux-x64-${CLAUDE_CODE_VERSION}.tgz" \
      -o /tmp/claude.tgz \
    && echo "${CLAUDE_CODE_SHA256}  /tmp/claude.tgz" | sha256sum -c - \
    && tar -xzf /tmp/claude.tgz --strip-components=1 -C /usr/local/bin package/claude \
    && rm /tmp/claude.tgz
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
# The README installs from PyPI; this installs a wheel of the tested source the same way, with the
# locked dependency versions, so that an upstream release cannot fail an unrelated pull request.
RUN uv build --wheel --out-dir /opt/dist \
    && uv export --locked --extra mcp --no-emit-project --no-hashes --output-file /opt/dist/constraints.txt
USER user
RUN uv tool install --constraints /opt/dist/constraints.txt "$(ls /opt/dist/*.whl)[mcp]"
COPY containers/live-zotero/quickstart.py ./containers/live-zotero/
ENV ZOTERO_QUICKSTART_CONTAINER=1
ENTRYPOINT ["sh", "-c", "exec \"$(uv tool dir)/zotero-fulltext-mcp/bin/python\" containers/live-zotero/quickstart.py"]

FROM zotero AS live-test
RUN mkdir -p /opt/plugins \
    && curl --fail --location --retry 3 \
      https://github.com/retorquere/zotero-better-bibtex/releases/download/debug-bridge/debug-bridge-3.0.1.xpi \
      -o /opt/plugins/debug-bridge.xpi \
    && echo '11fdabba319cd9014e633350718b9ee9ac0be113e414c86f575cf998e86bd3ba  /opt/plugins/debug-bridge.xpi' | sha256sum -c - \
    && curl --fail --location --retry 3 \
      https://github.com/wileyyugioh/zotmoov/releases/download/1.2.32/zotmoov-1.2.32-fx.xpi \
      -o /opt/plugins/zotmoov.xpi \
    && echo '7770dc2c62d2aaab2662fd7402afadd058387bff69578481ac039bfc050ecc2b  /opt/plugins/zotmoov.xpi' | sha256sum -c - \
    && curl --fail --location --retry 3 \
      https://github.com/retorquere/zotero-better-bibtex/releases/download/v9.0.77/zotero-better-bibtex-9.0.77.xpi \
      -o /opt/plugins/better-bibtex.xpi \
    && echo 'a5f1d2baf8ff42c85761b7a3d8f6799ffc306f082e8024d5b83ce80e8592bd0b  /opt/plugins/better-bibtex.xpi' | sha256sum -c -

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN uv sync --extra mcp --extra test --locked
COPY tests ./tests
COPY benchmarks ./benchmarks
COPY containers ./containers
COPY tools/seed_curation_library.py ./tools/

USER user
ENV PATH="/app/.venv/bin:${PATH}" DISPLAY=:99
ENTRYPOINT ["python", "containers/live-zotero/run.py"]
