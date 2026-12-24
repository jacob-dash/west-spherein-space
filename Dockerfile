# west.spherein.space in the sphere k3s cluster (sphere-server/k8s/apps/west). Data in PostgreSQL (sphere_pg.py).
# Build: bash scripts/apply-west.sh in sphere-server/k8s. Only the files listed below go into the image: no
# signing keys or local data (the Fire TV app is the built, signed WestTV.apk, which holds no secrets).
FROM docker.io/library/python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1     SPHERE_LOG_STDOUT=1 WESTVIEWER_BIND=0.0.0.0 WESTVIEWER_DATA=/data
WORKDIR /app
COPY requirements.txt ./
# Every package pinned by hash (requirements.txt), wheels only: nothing unlisted or rebuilt from source gets in.
RUN pip install --require-hashes --only-binary=:all: -r requirements.txt && rm -rf /root/.cache
COPY server.py sphere_auth.py sphere_errors.py sphere_kit.py sphere_pg.py sphere_search.py watch_state.py discover.py ./
COPY search_model.bin catalogue.bin ./
COPY web ./web
COPY firetv/WestTV.apk ./firetv/WestTV.apk
RUN python -m compileall -q /app
USER 10001:10001
EXPOSE 8870
CMD ["python", "server.py"]
# Build identity for /healthz (scripts/build.sh in sphere-server/k8s passes it). It changes with every build, so it
# comes last and busts no cached layer.
ARG SPHERE_BUILD
ENV SPHERE_BUILD=$SPHERE_BUILD
