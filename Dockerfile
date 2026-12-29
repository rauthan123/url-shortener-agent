FROM python:3.14-slim
WORKDIR /app
ENV URL_SHORTENER_DB=/data/url_shortener.db
VOLUME ["/data"]
COPY . .
RUN pip install --no-cache-dir .
CMD ["uvicorn", "service.main:app", "--host", "0.0.0.0", "--port", "8000"]
