# HomeData learner. CPU only, no build tools, runs as uid 10001 on a read-only root filesystem.
# Base pinned by digest (python 3.14.11-slim-trixie); Dependabot proposes updates.
FROM python:3.15.2-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app/src
WORKDIR /app
COPY requirements.txt ./
RUN pip install --require-hashes --no-deps --only-binary=:all: -r requirements.txt
COPY src ./src

# Unit tests and the synthetic backtest. CI builds this stage first; a failing test fails the build.
FROM base AS test
COPY tests ./tests
RUN python -m unittest discover -s tests

FROM base AS runtime
RUN python -m compileall -q src
USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["python", "-m", "homedata_learner"]
CMD ["serve"]
