FROM pytorch/pytorch:2.12.1-cuda12.6-cudnn9-runtime
ENV DEBIAN_FRONTEND=noninteractive PIP_NO_CACHE_DIR=1 PIP_BREAK_SYSTEM_PACKAGES=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends libsndfile1 ffmpeg build-essential git \
    && rm -rf /var/lib/apt/lists/*
RUN pip install Cython packaging && pip install "nemo_toolkit[asr]==3.0.0" websockets
WORKDIR /app
COPY server.py /app/server.py
CMD ["python", "/app/server.py"]
