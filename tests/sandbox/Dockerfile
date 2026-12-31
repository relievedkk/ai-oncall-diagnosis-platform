FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
WORKDIR /lab
COPY requirements.txt .
RUN python -m pip install --disable-pip-version-check --no-cache-dir --require-hashes --no-deps --only-binary=:all: -r requirements.txt && python -m pip check
ENV PYTHONUNBUFFERED=1 PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/lab
COPY . .
USER 10001:10001
