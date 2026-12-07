FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py coin_ledger.py inventory_assistant.py oidc_auth.py ./

EXPOSE 5000

CMD ["python", "app.py"]
