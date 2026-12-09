FROM python:3.14.10-slim-trixie@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements-service.txt ./
RUN python -m pip install --no-cache-dir --require-hashes -r requirements-service.txt \
    && groupadd --system app && useradd --system --gid app --home-dir /app app
COPY cwop ./cwop
USER app
EXPOSE 8080
CMD ["python", "-m", "cwop.service_main"]
