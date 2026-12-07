FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd --create-home appuser && mkdir -p /app/var && chown -R appuser /app/var
USER appuser
ENV BIND_HOST=0.0.0.0 PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "-m", "hub.services"]
