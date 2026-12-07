FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY agent_hub agent_hub
COPY bench bench
ENTRYPOINT ["python", "-u", "-m", "agent_hub.cli"]
