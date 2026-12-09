FROM python:3.12-slim
WORKDIR /app
# Dependencies first: this layer is rebuilt only when pyproject.toml changes.
# pip >= 25.1 is needed for --group (PEP 735 dependency groups).
COPY pyproject.toml .
RUN pip install --no-cache-dir pip==25.3 \
 && pip install --no-cache-dir --group runtime
COPY . .
EXPOSE 8080
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]
