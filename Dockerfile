# syntax=docker/dockerfile:1
FROM ghcr.io/coderzc/open-xiaoai-bridge:latest

# 用原镜像的 openclaw.py 做基线，patch 注入 custom_script TTS 支持
COPY core/openclaw_patched.py /app/core/openclaw.py
