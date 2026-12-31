#!/bin/sh
# 构建镜像。用法：images/build.sh [--ca 额外CA文件] [--proxy 代理地址] [--label 名=值] [harness|coding|web|services ...]
set -eu
ca= proxy= label= names=
while [ $# -gt 0 ]; do
  case "$1" in
    --ca) ca=$2; shift 2 ;;
    --proxy) proxy=$2; shift 2 ;;
    --label) label=$2; shift 2 ;;
    harness|coding|web|services) names="$names $1"; shift ;;
    *) echo "用法：$0 [--ca 文件] [--proxy 地址] [--label 名=值] [harness|coding|web|services ...]" >&2; exit 2 ;;
  esac
done
cd "$(dirname "$0")/.."
set --
[ -z "$ca" ] || set -- "$@" --secret "id=ca,src=$ca"
# 代理变量是预定义构建参数，不会留在镜像里
[ -z "$proxy" ] || set -- "$@" --build-arg "HTTPS_PROXY=$proxy" --build-arg "HTTP_PROXY=$proxy"
# 代理可能只监听本机，所以构建时用宿主机网络；Docker Desktop 上经 host.docker.internal 访问，用默认网络
case "$proxy" in ""|*host.docker.internal*) ;; *) set -- "$@" --network host ;; esac
[ -z "$label" ] || set -- "$@" --label "$label"
for name in ${names:-harness coding web services}; do
  DOCKER_BUILDKIT=1 docker build "$@" -f "images/$name/Dockerfile" -t "ens-$name:dev" .
done
