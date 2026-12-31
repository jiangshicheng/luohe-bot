FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    PATH=/home/luohe/.minimax-code/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin \
    PIP_INDEX_URL=http://mirrors.tencentyun.com/pypi/simple \
    PIP_TRUSTED_HOST=mirrors.tencentyun.com

# Debian 源换到国内镜像
RUN sed -i 's|http://deb.debian.org/debian|http://mirrors.tencentyun.com/debian|g' /etc/apt/sources.list.d/debian.sources \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates tzdata procps x11-utils \
      scrot xdotool xclip wmctrl \
      tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng \
      libgl1 libglib2.0-0t64 libgomp1 \
 && rm -rf /var/lib/apt/lists/*

# 与线上环境一致的一整套 Python 依赖
RUN pip install --no-cache-dir \
      jieba==0.42.1 \
      numpy==2.5.5 \
      onnxruntime==1.32.0 \
      opencv-python==5.1.0.95 \
      pillow==13.0.0 \
      pyclipper==1.4.0 \
      PyYAML==6.0.1 \
      shapely==2.2.0 \
      six==1.16.0 \
      rapidocr-onnxruntime==1.4.4 \
      scikit-learn==1.10.0 \
      scipy==1.18.1

WORKDIR /app
RUN mkdir -p /home/luohe /data/work \
 && root_home=$(awk -F: '$3==0 {print $6}' /etc/passwd) \
 && ln -sfn /home/luohe/.minimax-code "$root_home/.minimax-code" \
 && ln -sfn /home/luohe/.minimax "$root_home/.minimax"

COPY bio_graph.py kb_search.py linux_cu.py linux_send.py luohe_daemon.py luohe_memory.py \
     luohe_rag.py luohe_trace.py luohe_watch.py /app/
RUN chmod +x /app/*.py

CMD ["python3", "-u", "luohe_watch.py"]
