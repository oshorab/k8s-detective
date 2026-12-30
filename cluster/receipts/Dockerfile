FROM python:3.13-alpine
RUN pip install --no-cache-dir boto3==1.45.8
COPY receipts.py /app/receipts.py
USER 10001
CMD ["python", "/app/receipts.py"]
