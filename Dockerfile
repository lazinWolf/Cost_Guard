FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Non-root; OpenShift runs it under an arbitrary UID in group 0, which this also allows.
RUN useradd --uid 10001 --gid 0 --no-create-home --system costguard && chmod -R g=u /app
USER 10001
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]