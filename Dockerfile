FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -m -u 10001 openapply && mkdir /app/data && chown openapply:openapply /app/data
COPY --chown=openapply:openapply apps ./apps
COPY --chown=openapply:openapply scripts ./scripts
USER openapply
EXPOSE 8000
CMD ["python","-m","uvicorn","app.main:app","--app-dir","apps/api","--host","0.0.0.0","--port","8000","--workers","1"]
