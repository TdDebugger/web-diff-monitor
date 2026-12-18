FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY differ.py store.py monitor.py ./

ENTRYPOINT ["python", "monitor.py"]
CMD ["--help"]