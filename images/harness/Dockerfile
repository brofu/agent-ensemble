# syntax=docker/dockerfile:1
# harness 容器：在仓库根目录用 images/build.sh 构建
FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS deps
COPY pyproject.toml uv.lock /src/
# 按 uv.lock 装依赖（带哈希）。额外的 CA 只在这一步里可见
RUN --mount=type=secret,id=ca <<'SH'
set -e
if [ -f /run/secrets/ca ]; then
  cat /etc/ssl/certs/ca-certificates.crt /run/secrets/ca > /tmp/ca.pem
  export PIP_CERT=/tmp/ca.pem
fi
pip install --no-cache-dir uv==0.9.18
cd /src
uv export --frozen --no-dev --extra harness --no-emit-project -o /tmp/requirements.txt >/dev/null
pip install --no-cache-dir --require-hashes --prefix /deps -r /tmp/requirements.txt
SH

FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f
COPY --from=deps /deps /usr/local
COPY src/agent_ensemble /usr/local/lib/python3.13/site-packages/agent_ensemble
RUN useradd --uid 1000 --no-create-home ens && python -m compileall -q /usr/local/lib/python3.13/site-packages/agent_ensemble
USER 1000:1000
ENTRYPOINT ["python", "-m", "agent_ensemble.harness", "--dir", "/run/ens"]
