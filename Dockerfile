FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY run.py .

ENV DA_HOST=0.0.0.0 \
    DA_PORT=8321 \
    DA_DATA_DIR=/app/data \
    PYTHONIOENCODING=utf-8

VOLUME ["/app/data"]

EXPOSE 8321

CMD ["python", "run.py"]