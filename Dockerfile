FROM python:3.11-slim-bookworm

# No compiler, git or curl: every dependency installs from a wheel, nothing calls them at
# runtime, and each one only added packages to patch (build-essential brought linux-libc-dev,
# 2 of the critical CVEs on 2026-12-15). libgomp1: OpenMP runtime that implicit's ALS loads
# (it used to come with build-essential).
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# The image's own Python (not the venv) ships an old setuptools whose vendored wheel and
# jaraco.context have known CVEs.
RUN pip install --no-cache-dir --upgrade pip setuptools wheel

# mlflow-skinny imports GitPython, which looks for a git binary: stay quiet without one.
ENV GIT_PYTHON_REFRESH=quiet

WORKDIR /srv
COPY requirements.txt /srv/

RUN python -m venv /srv/venv-docker

# install the cpu-only torch (or any other torch-related packages)
# you might modify it to install another version
RUN /srv/venv-docker/bin/pip install --no-cache-dir --upgrade pip setuptools wheel
# --no-cache-dir: pip's download cache would stay in this layer (hundreds of MB on the droplet's disk)
RUN /srv/venv-docker/bin/pip install --no-cache-dir torch==2.15.0 --index-url https://download.pytorch.org/whl/cpu

RUN /srv/venv-docker/bin/pip install --no-cache-dir --upgrade pip
RUN /srv/venv-docker/bin/pip install -r requirements.txt --no-cache-dir

# Debian's security fixes published since the base image was built. The deploy passes the
# ISO week (deploy.yml), so the build cache can't keep an old layer for more than a week.
# After the Python layers on purpose: a new week rebuilds this small layer only, not the
# 1.8 GB of torch and requirements (the droplet's disk has to hold both images during a pull).
ARG APT_REFRESH=manual
RUN echo "apt refresh: $APT_REFRESH" \
    && apt-get update \
    && apt-get upgrade -y \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

COPY . /srv

EXPOSE 6061

ENV PATH="/srv/venv-docker/bin:$PATH"
# The text model (granite-embedding-107m-multilingual, ~430 MB) is kept on the model volume
# (recsys_model_data, mounted on /srv/model): in the container it would be downloaded again
# after every deploy.
ENV HF_HOME=/srv/model/huggingface

WORKDIR /srv/application/api
CMD ["/srv/venv-docker/bin/python", "app.py"]
