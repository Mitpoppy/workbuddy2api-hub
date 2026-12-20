#!/bin/bash
# WorkBuddy2API-Hub 启动包装
# 只保留 --api-key：它不会覆盖面板里保存的 Key。
# 不再传 --panel-password —— 启动参数会在每次开机时重设面板密码，
# 把用户在「设置」里改过的密码冲掉；密码哈希已存在 accounts/settings.json，交给面板维护。
cd /opt/wb-proxy || exit 1
exec /usr/bin/python3 wb_proxy.py \
  --host 127.0.0.1 \
  --port 8788 \
  --api-key "$(cat .apikey)"
