FROM python:3.11-slim
RUN pip install --no-cache-dir "pytest>=8,<10" "ruff>=0.11,<1" "mypy>=1.15,<3"
WORKDIR /workspace
USER 65534:65534
