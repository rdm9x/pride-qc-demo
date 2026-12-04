FROM python:3.12-slim
WORKDIR /app
COPY qc/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY qc/backend/ backend/
COPY qc/frontend/ frontend/
COPY qc/config/ config/
COPY qc/data/ data/
EXPOSE 8722
CMD ["uvicorn", "main:app", "--app-dir", "backend", "--host", "0.0.0.0", "--port", "8722"]
