FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 FASTEMBED_CACHE_PATH=/model-cache
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --system --create-home --uid 10001 copilot \
    && install -d -o copilot -g copilot /model-cache
COPY support_copilot support_copilot
COPY .streamlit/config.toml .streamlit/config.toml
COPY docs/workspace.css docs/workspace.css
COPY app.py .
USER copilot
EXPOSE 8000 8501
CMD ["uvicorn", "support_copilot.api:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
