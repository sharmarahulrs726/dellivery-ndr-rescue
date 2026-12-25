FROM python:3.11-slim
WORKDIR /app
COPY app ./app
COPY run.py ./
ENV PORT=8000
EXPOSE 8000
CMD ["python", "run.py"]
