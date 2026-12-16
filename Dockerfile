FROM python:3.12-slim AS build
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends build-essential
COPY pyproject.toml README.md LICENSE ./
COPY whats_hot_api ./whats_hot_api
RUN pip install --no-cache-dir --prefix=/install . Jinja2==3.1.6 python-multipart==0.0.34 socksio==1.0.0
FROM python:3.12-slim
WORKDIR /app
COPY --from=build /install /usr/local
COPY web ./web
RUN mkdir -p data && chown 10001:10001 data
ENV TZ=CST-8 USE_LOG_FILE=false PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
CMD ["python","-m","uvicorn","web.main:app","--host","0.0.0.0","--port","8790","--no-access-log"]
