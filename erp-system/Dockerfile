FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY erp ./erp
ENV ERP_DB=/data/erp.db ERP_HOST=0.0.0.0
VOLUME /data
EXPOSE 8000
CMD ["sh","-c","python -m erp init-db && gunicorn -w 1 --threads 4 -b 0.0.0.0:8000 'erp.app:create_app()'"]
