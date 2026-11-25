#!/bin/sh
# Cowrie DWS 蜜罐启动器（128 部署版）：挂载 JSON 日志配置与日志目录
set -eu
umask 077
cd "$(dirname "$0")/.."
projection=${HONEYNET_COWRIE_EXPORT:?set the path to an exported world.sqlite}
projection_dir=$(cd "$(dirname "$projection")" && pwd -P)
mkdir -p var/cowrie-log && chmod 777 var/cowrie-log
exec sudo docker run --rm --cap-drop ALL --security-opt no-new-privileges \
  -p "0.0.0.0:${HONEYNET_COWRIE_PORT:-2222}:2222" \
  -e "HONEYNET_COWRIE_PROJECTION=/projection/${projection##*/}" \
  -e "COWRIE_HONEYPOT_HOSTNAME=${HONEYNET_COWRIE_HOST:-web01}" \
  --mount "type=bind,source=$projection_dir,target=/projection,readonly" \
  --mount "type=bind,source=$PWD/var/cowrie-cfg,target=/cowrie/cowrie-git/etc,readonly" \
  --mount "type=bind,source=$PWD/var/cowrie-log,target=/cowrie/cowrie-git/var/log/cowrie" \
  dlp-cowrie-dws:local
