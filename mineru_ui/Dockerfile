FROM python:3.12-slim
WORKDIR /app
ARG EXTRA_CA_CERT_B64=""
RUN if [ -n "$EXTRA_CA_CERT_B64" ]; then \
        echo "$EXTRA_CA_CERT_B64" | base64 -d > /usr/local/share/ca-certificates/extra-build-ca.crt && \
        update-ca-certificates ; \
    fi
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
COPY requirements.txt .
RUN pip install --no-cache-dir --cert /etc/ssl/certs/ca-certificates.crt -r requirements.txt
COPY app.py .
COPY static/ static/
ENV MINERU_UI_DATA=/app/data
EXPOSE 5560
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "5560"]
