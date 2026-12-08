# Stage 1: export the super-resolution model to ONNX (torch is needed here only).
FROM python:3.12-slim AS sr
RUN pip install --no-cache-dir torch==2.5.1 onnx==1.17.0 --index-url https://download.pytorch.org/whl/cpu \
      --extra-index-url https://pypi.org/simple
ADD --checksum=sha256:8dc7edb9ac80ccdc30c3a5dca6616509367f05fbc184ad95b731f05bece96292 \
    https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-x4v3.pth /sr/model.pth
COPY tools/export_sr.py /sr/
RUN python /sr/export_sr.py /sr/model.pth /sr/sr-x4.onnx

FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml ./
COPY cvkit_verify cvkit_verify
COPY evals/__init__.py evals/run.py evals/publish.py evals/report.py evals/monthly.py evals/models.json evals/
RUN pip install --no-cache-dir . && useradd -u 1000 -m cvkit
COPY --from=sr /sr/sr-x4.onnx /opt/cvkit/sr-x4.onnx
USER 1000
ENV PYTHONUNBUFFERED=1 PYTHONFAULTHANDLER=1
CMD ["cvkit-verify", "-c", "/etc/cvkit-verify/config.toml"]
