# syntax=docker/dockerfile:1
# 做网页的沙箱镜像：微软官方 Playwright 镜像，自带 Node、git 和浏览器，不需要访问 apt 源
FROM mcr.microsoft.com/playwright:v1.66.1-noble@sha256:6e51ecafc37cbc4a35e851b5610767561f89e7f0de7d2e91032b74a24f854199
# 版本要和镜像一致，否则找不到浏览器
RUN --mount=type=secret,id=ca <<'SH'
set -e
[ ! -f /run/secrets/ca ] || export NODE_EXTRA_CA_CERTS=/run/secrets/ca
npm install -g --no-audit --no-fund --cache /tmp/npm playwright@1.66.1
rm -rf /tmp/npm
SH
# 沙箱里没有特权，也只有 16 MB 的 /dev/shm；浏览器的隔离由容器代替
ENV NODE_PATH=/usr/local/lib/node_modules PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
USER 1000:1000
WORKDIR /workspace
