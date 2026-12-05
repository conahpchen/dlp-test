FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libseccomp2 openssh-client tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 honeynet \
    && useradd --uid 10001 --gid 10001 --no-create-home honeynet

COPY requirements.txt .
RUN --mount=type=secret,id=pip_ca \
    if [ -r /run/secrets/pip_ca ]; then export PIP_CERT=/run/secrets/pip_ca; fi \
    && pip install --no-cache-dir -r requirements.txt
RUN --mount=type=bind,source=.,target=/source,readonly \
    cp -R /source/agent_runtime /source/analysis /source/audit /source/business \
        /source/contracts /source/dws /source/entries /source/generation /source/identity \
        /source/judgment /source/management /source/replay /source/research /source/scorer /app/ \
    && mkdir -p deploy/docker deploy/harden tests/fixtures \
    && cp /source/deploy/docker/init-state.sh /source/deploy/docker/run.sh deploy/docker/ \
    && cp /source/deploy/harden/network.py deploy/harden/ \
    && cp /source/deploy/state_backup.py deploy/ \
    && cp /source/tests/fixtures/world_seed.demo.json tests/fixtures/ \
    && chmod -R a+rX /app

USER 10001:10001
ENTRYPOINT ["/bin/sh", "/app/deploy/docker/run.sh"]
