FROM python:3.12-slim
WORKDIR /app
# Dependencies first: this layer is rebuilt only when pyproject.toml changes.
# pip >= 25.1 is needed for --group (PEP 735 dependency groups).
COPY pyproject.toml .
RUN pip install --no-cache-dir pip==26.3 \
 && pip install --no-cache-dir --group runtime
# Only the application package goes into the image: tests and dev scripts stay out.
COPY app/ ./app/
# Code version (git SHA) for logs; declared after the pip layer so a new SHA keeps that cache.
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}
EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
