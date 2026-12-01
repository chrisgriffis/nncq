# The hosted read-only demo: nncq serving the bundled orbitkit sample (demo/). Indexed and seeded at build time,
# so a cold start only boots the server.
#   docker build -t nncq-demo . && docker run --rm -p 8080:8080 nncq-demo     -> http://localhost:8080/
FROM python:3.13-slim AS base
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install -e .

# The dashboard's README link: the page is rendered here, once, with Chromium (tools/readme_pdf.py), and only the
# result is kept, so the served image ships no browser. readme.py serves it while README.md and the tool are unchanged.
FROM base AS readme
RUN apt-get update && apt-get install -y --no-install-recommends chromium fonts-dejavu-core fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/* \
    && echo 'export CHROMIUM_FLAGS="$CHROMIUM_FLAGS --no-sandbox"' > /etc/chromium.d/no-sandbox
COPY tools/screens.py tools/readme_pdf.py ./tools/
COPY docs/img ./docs/img
RUN python -c "from nncq import install, readme; install.assets(); r = readme.page(); assert 'html' in r, r"

FROM base
COPY tools/readme_pdf.py ./tools/
COPY --from=readme /app/cache/readme ./cache/readme
COPY docs/img/og.jpg ./docs/img/og.jpg
COPY demo ./demo
RUN python demo/run.py --prepare --no-browser
ENV NNCQ_HOST=0.0.0.0 NNCQ_PORT=8080 NNCQ_PUBLIC=1 NNCQ_WATCH=false
EXPOSE 8080
CMD ["python", "demo/run.py", "--no-browser"]