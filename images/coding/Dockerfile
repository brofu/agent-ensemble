# syntax=docker/dockerfile:1
# 写代码任务的沙箱镜像。完整版 python 镜像自带 git 和编译工具链，不需要访问 apt 源
FROM node:24-trixie-slim@sha256:fc3d17e5f2086c620cceb5410af6a7b1e44e6e3079865fbd991101784c896fe6 AS node

FROM python:3.13-trixie@sha256:c755b9da2bbf247d2ee0b9ea65436657f28b6e16fe086a8f5a3db99eea1d46de
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
RUN --mount=type=secret,id=ca <<'SH'
set -e
if [ -f /run/secrets/ca ]; then
  cat /etc/ssl/certs/ca-certificates.crt /run/secrets/ca > /tmp/ca.pem
  export PIP_CERT=/tmp/ca.pem
fi
pip install --no-cache-dir pytest==9.0.2
rm -f /tmp/ca.pem
useradd --uid 1000 --no-create-home ens
SH
USER 1000:1000
WORKDIR /workspace
