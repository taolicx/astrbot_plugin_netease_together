FROM python:3.11-slim

# 纯标准库实现 AES，不需要编译任何东西；qrcode/Pillow 只在扫码出图时可选
ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    TZ=Asia/Shanghai

WORKDIR /app

# AstrBot 本体由外部提供（同网络挂载或用官方镜像做基础镜像也行），
# 这里只演示插件目录如何放进容器并跑起来
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY . /app/astrbot_plugin_netease_together

# 推荐用法：在 AstrBot 的 docker-compose 里把本目录挂到 /AstrBot/data/plugins/
# 这一行只是让单独运行本镜像时也有个默认入口
CMD ["python", "-c", "print('把本目录挂载到 AstrBot 的 data/plugins 即可；纯 HTTP 实现，无需桌面客户端')"]
