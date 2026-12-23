# Small, non-root image for the CostofExile API.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 COST_DATA=/data
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
# uid 10001: no root inside the container; /data is the persistent volume
RUN useradd -u 10001 -M app && mkdir /data && chown 10001 /data
USER 10001
EXPOSE 8080
# no access log: it would write visitor IPs to stdout
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
