FROM python:3.14-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY converter.py .

# Last, because it changes on every build
ARG BUILD_NUMBER=dev
ENV PYTHONUNBUFFERED=1 BUILD_NUMBER=$BUILD_NUMBER
ENTRYPOINT ["python", "/app/converter.py"]
